"""
KIGAM Quake: KG-network waveforms through the KIGAM FDSN web services.

KIGAM Quake (https://quake.kigam.re.kr) serves the KG network (KIGAM Seismic Network): station
metadata (fdsnws/station) and waveforms (fdsnws/dataselect), 2013 to about three days ago, with no
size or period limit. It has no event service, so event waveforms are cut from the continuous
stream around catalog origins. NECIS carries only KS; this module adds KG, so the two together cover
the Korean permanent networks.

Access
------
The Geo Big Data Open Platform "open API" key is sent in the X-Open-Api-Token header. It is read from
KIGAM_TOKEN (environment or .env) or the file KIGAM_TOKEN_FILE (default ~/.config/kigam/openapi_token,
which must be chmod 600), and is never logged. KIGAM accepts the key only from the IP addresses
registered with it ("Authentication failed (SSO result: 400)" from anywhere else). On another machine,
route the requests through a registered one:
    KIGAM_SSH_TUNNEL=user@host     open an SSH SOCKS tunnel to host for the run (needs key-based SSH)
    KIGAM_PROXY=socks5h://h:port   use an existing proxy

Continuous output (same naming as the NECIS KS tree, one file per channel and UTC day):
    <root>/<YYYY>/<STA>/KG.<STA>.<CHA>.<YYYY>.<DDD>.<HH>.<MM>.<SS>     HH.MM.SS = first sample
    <root>/_manifest/fetch_log.csv                                     one row per request result
Event output (next to the NECIS folders of the same event, read by the same globs):
    <out_root>/<event_id>/KIGAM.v/MSEED/KG.<STA>.<CHA>.<YYYY>.<DDD>.<HH>.<MM>.<SS>   HH.MM.SS = origin
    <out_root>/<event_id>/KIGAM.v/SAC/<band>/KG.<STA>..<CHA>.D.<YYYY>.<DDD>.<HHMMSS>.SAC
    <out_root>/<event_id>/KIGAM.a/...                                  accelerometers (HG, HA)
    <out_root>/RESP/KIGAM_KG_<YYYYMMDD>.xml                            StationXML with responses
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .config import _load_dotenv

logger = logging.getLogger(__name__)

SERVICE = "https://quake.kigam.re.kr/"
NETWORK = "KG"
# Every 100-sps sensor group. BH/BG/SL/BA are 20-sps decimated copies of HH/HG/EL/HA and are skipped.
DEFAULT_GROUPS = ("HH?", "HG?", "EL?", "HA?")
# KIGAM publishes about three days behind (measured 2026-10-15: day -3 served, day -2 not), so a
# day is fetched once it is this many days old, never while KIGAM may still be filling it.
DEFAULT_LAG_DAYS = 4
# A channel-day that returned no data is asked again on later runs until a request made at least
# this many days after the day still finds nothing; then it is recorded as a real outage.
NODATA_RETRY_DAYS = 30
# Event window, seconds before / after the origin: what NECIS event files cover (a 2020 KS event:
# -237 s .. +339 s), so the KS and KG records of one event span the same time.
EVENT_PRE_S = 240
EVENT_POST_S = 360
EVENT_DIR_PREFIX = "KIGAM"
ACCEL_BANDS = {"HG", "HA", "BG", "BA", "LG"}

DEFAULT_TOKEN_FILE = "~/.config/kigam/openapi_token"
LOG_FIELDS = ["time", "station", "group", "day", "channel", "location", "status", "npts",
              "n_segments", "first", "last", "bytes", "note"]


class KigamAuthError(RuntimeError):
    pass


class NoData(Exception):
    pass


# ---------------------------------------------------------------------------
# Configuration and client
# ---------------------------------------------------------------------------

@dataclass
class KigamConfig:
    token: str = field(repr=False)
    service: str = SERVICE
    proxy: Optional[str] = None
    ssh_tunnel: Optional[str] = None
    timeout_s: int = 300
    retries: int = 4

    @classmethod
    def from_env(cls, **overrides) -> "KigamConfig":
        """KIGAM_TOKEN or KIGAM_TOKEN_FILE; optional KIGAM_SSH_TUNNEL, KIGAM_PROXY, KIGAM_SERVICE."""
        _load_dotenv()
        tok = (os.environ.get("KIGAM_TOKEN") or os.environ.get("KIGAM_OPENAPI_TOKEN") or "").strip()
        if not tok:
            path = Path(os.path.expanduser(os.environ.get("KIGAM_TOKEN_FILE", DEFAULT_TOKEN_FILE)))
            if not path.exists():
                raise KigamAuthError(
                    f"No KIGAM key: set KIGAM_TOKEN or put the open-API key in {path} (chmod 600)")
            mode = stat.S_IMODE(path.stat().st_mode)
            if mode & 0o077:
                raise KigamAuthError(f"{path} is readable by others (mode {oct(mode)}): chmod 600 {path}")
            tok = path.read_text().strip()
            if not tok:
                raise KigamAuthError(f"{path} is empty")
        kw = dict(
            service=os.environ.get("KIGAM_SERVICE", SERVICE),
            proxy=os.environ.get("KIGAM_PROXY") or None,
            ssh_tunnel=os.environ.get("KIGAM_SSH_TUNNEL") or None,
        )
        kw.update(overrides)
        if not kw["service"].endswith("/"):
            kw["service"] += "/"
        return cls(token=tok, **kw)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _die_with_parent() -> None:
    """In the tunnel child: get SIGTERM when the Python process dies, even by SIGKILL (Linux)."""
    try:
        import ctypes, signal
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)    # PR_SET_PDEATHSIG
    except Exception:
        pass


class KigamClient:
    """FDSN station/dataselect requests to KIGAM Quake. Use as a context manager:

        with KigamClient(KigamConfig.from_env()) as c:
            inv = c.get_stations(level="channel")
            st = c.get_waveforms("KG", "MUN", "*", "HH?", t0, t1)
    """

    def __init__(self, cfg: KigamConfig):
        self.cfg = cfg
        self._proc: Optional[subprocess.Popen] = None
        self.proxies: Optional[dict] = None
        self.session = None
        self._stop = threading.Event()            # set by close(): in-flight requests stop retrying

    def __enter__(self) -> "KigamClient":
        self.open()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def open(self) -> None:
        import requests
        self.session = requests.Session()
        proxy = self.cfg.proxy
        if self.cfg.ssh_tunnel:
            port = _free_port()
            self._proc = subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                 "-o", "ServerAliveInterval=30", "-N", "-D", f"127.0.0.1:{port}", self.cfg.ssh_tunnel],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=_die_with_parent)
            proxy = f"socks5h://127.0.0.1:{port}"
        if proxy:
            self.proxies = {"https": proxy, "http": proxy}
        deadline, last = time.time() + 60, ""   # wait for the tunnel and check the service
        while True:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(f"SSH tunnel to {self.cfg.ssh_tunnel} failed "
                                   f"(exit {self._proc.returncode})")
            try:
                r = self.session.get(self.cfg.service + "fdsnws/station/1/version",
                                     proxies=self.proxies, timeout=20)
                if r.ok:
                    break
                last = f"HTTP {r.status_code}"
            except Exception as e:
                last = f"{type(e).__name__}: {str(e)[:120]}"
            if time.time() > deadline:
                self.close()
                raise RuntimeError(f"KIGAM service {self.cfg.service} not reachable"
                                   + (f" through {self.cfg.ssh_tunnel}" if self.cfg.ssh_tunnel else "")
                                   + f" within 60 s (last: {last})")
            time.sleep(1)
        route = (f"SSH tunnel via {self.cfg.ssh_tunnel}" if self.cfg.ssh_tunnel
                 else f"proxy {proxy}" if proxy else "direct")
        logger.info("KIGAM service reachable (%s)", route)

    def close(self) -> None:
        self._stop.set()
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except Exception:
                self._proc.kill()
        self._proc = None

    def _get(self, path: str, params: dict) -> bytes:
        err = ""
        for k in range(self.cfg.retries):
            if self._stop.is_set():
                raise RuntimeError("KIGAM client closed")
            try:
                r = self.session.get(self.cfg.service + path, params=params,
                                     headers={"X-Open-Api-Token": self.cfg.token},
                                     proxies=self.proxies, timeout=self.cfg.timeout_s,
                                     allow_redirects=False)
            except Exception as e:                  # network error: back off and retry
                err = f"{type(e).__name__}: {str(e)[:160]}"
            else:
                if r.status_code == 204 or (r.status_code == 404 and "no data" in r.text.lower()):
                    raise NoData()
                if r.status_code == 401:
                    raise KigamAuthError(
                        f"KIGAM refused the key ({r.text[:120]}). The key works only from the IP "
                        "addresses registered with KIGAM: set KIGAM_SSH_TUNNEL=user@registered-host "
                        "or KIGAM_PROXY.")
                if r.status_code == 200:
                    return r.content
                err = f"HTTP {r.status_code}: {r.text[:160]}"
                # KIGAM answers too many concurrent requests with 400 (8 parallel failed, 4 did not;
                # 2026-10-15), so 400 is retried like 429 and 5xx; other 4xx are final.
                if r.status_code < 500 and r.status_code not in (400, 429):
                    break
            if self._stop.wait(10 * (k + 1)):        # back off; return at once if the client closes
                raise RuntimeError("KIGAM client closed")
        raise RuntimeError(err)

    def get_stations(self, **kw):
        from obspy import read_inventory
        kw.setdefault("network", NETWORK)
        return read_inventory(io.BytesIO(self._get("fdsnws/station/1/query", dict(kw, format="xml"))))

    def get_waveforms(self, network: str, station: str, location: str, channel: str, t0, t1):
        from obspy import read
        b = self._get("fdsnws/dataselect/1/query", dict(
            network=network, station=station, location=location, channel=channel,
            starttime=t0.strftime("%Y-%m-%dT%H:%M:%S.%f"), endtime=t1.strftime("%Y-%m-%dT%H:%M:%S.%f")))
        if not b:
            raise NoData()
        return read(io.BytesIO(b), format="MSEED")


# ---------------------------------------------------------------------------
# Channel epochs
# ---------------------------------------------------------------------------

def group_epochs(inv, groups: Sequence[str]) -> dict[tuple[str, str], list[tuple[dt.datetime, Optional[dt.datetime]]]]:
    """(station, band) -> [(start, end)] for the groups' channels in an Inventory (level=channel)."""
    bands = {g[:2] for g in groups}
    ep: dict = {}
    for net in inv:
        for sta in net:
            for ch in sta:
                if ch.code[:2] in bands:
                    ep.setdefault((sta.code, ch.code[:2]), []).append(
                        (ch.start_date.datetime, ch.end_date.datetime if ch.end_date else None))
    return ep


def _active(epochs, t0: dt.datetime, t1: dt.datetime) -> bool:
    return any(a < t1 and (b is None or b > t0) for a, b in epochs)


# ---------------------------------------------------------------------------
# Continuous
# ---------------------------------------------------------------------------

def _days(start: dt.date, end: dt.date) -> Iterable[dt.date]:
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


def day_file(root: Path, sta: str, cha: str, day: dt.date, first) -> Path:
    j = day.timetuple().tm_yday
    return (root / f"{day.year}" / sta /
            f"{NETWORK}.{sta}.{cha}.{day.year}.{j:03d}.{first.hour:02d}.{first.minute:02d}.{first.second:02d}")


class _Existing:
    """Which (channel, day) files are already on disk, one directory listing per station-year."""

    def __init__(self, root: Path):
        self.root, self._cache, self._lock = root, {}, threading.Lock()

    def bands(self, sta: str, day: dt.date) -> set[str]:
        key = (day.year, sta)
        with self._lock:
            if key not in self._cache:
                d = self.root / f"{day.year}" / sta
                idx: dict = {}
                if d.is_dir():
                    for name in os.listdir(d):
                        p = name.split(".")
                        if len(p) == 8 and p[0] == NETWORK and not name.endswith(".part"):
                            idx.setdefault(int(p[4]), set()).add(p[2][:2])
                self._cache[key] = idx
            return self._cache[key].get(day.timetuple().tm_yday, set())


def _read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


class _Log:
    def __init__(self, path: Path):
        self.path, self._lock = path, threading.Lock()

    def write(self, rows: list[dict]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            new = not self.path.exists()
            with open(self.path, "a", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=LOG_FIELDS)
                if new:
                    w.writeheader()
                for r in rows:
                    w.writerow({k: r.get(k, "") for k in LOG_FIELDS})


def plan_continuous(inv, root: Path, start: dt.date, end: dt.date,
                    stations: Optional[Sequence[str]] = None,
                    groups: Sequence[str] = DEFAULT_GROUPS) -> list[tuple[str, str, dt.date]]:
    """(station, group, day) still to fetch: the group has a channel epoch on the day, no file for it
    is on disk, and it is not a settled outage (see NODATA_RETRY_DAYS)."""
    ep = group_epochs(inv, groups)
    sta_all = sorted({s for s, _ in ep})
    use = [s for s in sta_all if not stations or s in set(stations)]
    unknown = sorted(set(stations or []) - set(sta_all))
    if unknown:
        logger.warning("Not KG stations with %s channels at KIGAM: %s", "/".join(groups), ",".join(unknown))
    settled = set()
    for r in _read_log(root / "_manifest" / "fetch_log.csv"):
        if r["status"] == "nodata":
            asked = dt.datetime.fromisoformat(r["time"]).date()
            if (asked - dt.date.fromisoformat(r["day"])).days >= NODATA_RETRY_DAYS:
                settled.add((r["station"], r["group"], r["day"]))
    have = _Existing(root)
    todo = []
    for sta in use:
        for g in groups:
            e = ep.get((sta, g[:2]))
            if not e:
                continue
            for d in _days(start, end):
                t0 = dt.datetime.combine(d, dt.time())
                if (_active(e, t0, t0 + dt.timedelta(days=1)) and g[:2] not in have.bands(sta, d)
                        and (sta, g, d.isoformat()) not in settled):
                    todo.append((sta, g, d))
    return todo


def fetch_continuous_day(client: KigamClient, sta: str, group: str, day: dt.date, root: Path) -> list[dict]:
    """One request per station, sensor group and UTC day; one file per channel. Returns log rows."""
    from obspy import Stream, UTCDateTime
    t0 = UTCDateTime(day.isoformat())
    t1 = t0 + 86400
    base = dict(time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                station=sta, group=group, day=day.isoformat())
    try:
        st = client.get_waveforms(NETWORK, sta, "*", group, t0, t1)
    except NoData:
        return [dict(base, status="nodata")]
    except KigamAuthError:
        raise
    except Exception as e:
        return [dict(base, status="error", note=f"{type(e).__name__}: {str(e)[:160]}")]
    rows = []
    for loc, cha in sorted({(tr.stats.location, tr.stats.channel) for tr in st}):
        if loc:
            logger.warning("%s.%s.%s.%s %s: location code not in the file layout; not written",
                           NETWORK, sta, loc, cha, day)
            rows.append(dict(base, channel=cha, location=loc, status="skipped",
                             note="non-empty location code"))
            continue
        s = st.select(location=loc, channel=cha).copy()
        s.trim(t0, t1 - 1e-6, nearest_sample=False)
        s = Stream([tr for tr in s if tr.stats.npts > 0])
        if not len(s):
            rows.append(dict(base, channel=cha, location=loc, status="empty"))
            continue
        s.merge(method=-1)                      # join contiguous records only; real gaps stay separate
        first = min(tr.stats.starttime for tr in s)
        p = day_file(root, sta, cha, day, first)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".part")
        s.write(str(tmp), format="MSEED")
        os.replace(tmp, p)
        prefix = ".".join(p.name.split(".")[:5]) + "."
        for old in p.parent.glob(prefix + "*"):  # a re-fetch whose first sample moved: drop the old name
            if old != p and not old.name.endswith(".part"):
                old.unlink()
        rows.append(dict(base, channel=cha, location=loc, status="ok",
                         npts=sum(tr.stats.npts for tr in s), n_segments=len(s), first=str(first),
                         last=str(max(tr.stats.endtime for tr in s)), bytes=p.stat().st_size))
    return rows


def run_kigam_continuous(cfg: KigamConfig, root: Path, start: dt.date, end: dt.date,
                         stations: Optional[Sequence[str]] = None,
                         groups: Sequence[str] = DEFAULT_GROUPS,
                         jobs: int = 2, dry_run: bool = False) -> int:
    """Fetch every missing (station, group, day) from start to end. Returns the number of errors."""
    root = Path(root)
    with KigamClient(cfg) as c:
        inv = c.get_stations(level="channel")
        todo = plan_continuous(inv, root, start, end, stations, groups)
        n_sta = len({s for s, _, _ in todo})
        logger.info("KIGAM continuous %s .. %s, groups %s: %d station-group-days to fetch (%d stations) -> %s",
                    start, end, ",".join(groups), len(todo), n_sta, root)
        if dry_run or not todo:
            return 0
        log = _Log(root / "_manifest" / "fetch_log.csv")
        n_ok = n_err = n_nodata = 0
        nbytes = 0
        t_start = time.time()
        step = max(1, min(200, len(todo) // 20))
        ex = ThreadPoolExecutor(max_workers=jobs)
        try:
            futs = [ex.submit(fetch_continuous_day, c, s, g, d, root) for s, g, d in todo]
            for i, f in enumerate(as_completed(futs), 1):
                rows = f.result()
                log.write(rows)
                n_ok += sum(r["status"] == "ok" for r in rows)
                n_err += sum(r["status"] == "error" for r in rows)
                n_nodata += sum(r["status"] == "nodata" for r in rows)
                nbytes += sum(int(r.get("bytes") or 0) for r in rows)
                if i % step == 0 or i == len(todo):
                    el = time.time() - t_start
                    eta = el / i * (len(todo) - i)
                    logger.info("  %d/%d requests (%.0f%%): %d files, %.1f GB, %d no-data, %d errors; "
                                "%.2f h elapsed, ETA %s",
                                i, len(todo), 100 * i / len(todo), n_ok, nbytes / 1e9, n_nodata, n_err,
                                el / 3600, (dt.datetime.now() + dt.timedelta(seconds=eta)).strftime("%m-%d %H:%M"))
        except BaseException:
            # stop at once: drop the queued requests (shutdown would otherwise run all of them);
            # files are written as <name>.part and renamed, so nothing half-written is left as done
            ex.shutdown(wait=False, cancel_futures=True)
            logger.warning("KIGAM continuous interrupted after %d files; re-run to continue", n_ok)
            raise
        ex.shutdown(wait=True)
        logger.info("KIGAM continuous done: %d files (%.1f GB), %d no-data, %d errors%s",
                    n_ok, nbytes / 1e9, n_nodata, n_err, " (re-run to retry the errors)" if n_err else "")
        return n_err


def verify_continuous(root: Path, start: dt.date, end: dt.date, cfg: Optional[KigamConfig] = None,
                      stations: Optional[Sequence[str]] = None,
                      groups: Sequence[str] = DEFAULT_GROUPS) -> list[tuple]:
    """Per station and sensor: days with a channel epoch, days on disk, days missing.
    Needs the service for the epochs (one station query)."""
    with KigamClient(cfg or KigamConfig.from_env()) as c:
        inv = c.get_stations(level="channel")
    ep = group_epochs(inv, groups)
    have = _Existing(Path(root))
    rows = []
    for (sta, band), e in sorted(ep.items()):
        if stations and sta not in set(stations):
            continue
        exp = [d for d in _days(start, end)
               if _active(e, dt.datetime.combine(d, dt.time()), dt.datetime.combine(d, dt.time()) + dt.timedelta(days=1))]
        if not exp:
            continue
        miss = [d for d in exp if band not in have.bands(sta, d)]
        rows.append((sta, band, len(exp), len(exp) - len(miss), len(miss),
                     f"{miss[0]}..{miss[-1]}" if miss else ""))
    return rows


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def _band_type(band: str) -> str:
    return "a" if band in ACCEL_BANDS else "v"


def save_responses(client: KigamClient, out_root: Path, stations: Optional[Sequence[str]] = None) -> Path:
    """KG StationXML with responses, once per day, in <out_root>/RESP/."""
    p = Path(out_root) / "RESP" / f"KIGAM_KG_{dt.date.today():%Y%m%d}.xml"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        kw = dict(level="response")
        if stations:
            kw["station"] = ",".join(stations)
        inv = client.get_stations(**kw)
        tmp = p.with_name(p.name + ".part")
        inv.write(str(tmp), format="STATIONXML")
        os.replace(tmp, p)
        logger.info("KG responses -> %s", p)
    return p


def download_kigam_event(client: KigamClient, event_id: str, origin_time: dt.datetime, out_root: Path,
                         inv, pre_sec: float = EVENT_PRE_S, post_sec: float = EVENT_POST_S,
                         data_types: Sequence[str] = ("a", "v"), convert_sac: bool = True,
                         stations: Optional[Sequence[str]] = None,
                         groups: Sequence[str] = DEFAULT_GROUPS, jobs: int = 2) -> dict[str, int]:
    """KG waveforms of one event into <out_root>/<event_id>/KIGAM.{a,v}/. Returns files per type.

    inv: channel-level KG Inventory; each group is requested for the stations that have it at the
    origin, named explicitly (3.4x faster than station=* at KIGAM), `jobs` groups at a time."""
    from obspy import UTCDateTime
    from .utils import _convert_mseed_to_sac
    out_root = Path(out_root)
    ot = UTCDateTime(origin_time)
    t0, t1 = ot - pre_sec, ot + post_sec
    todo = []
    for typ in data_types:
        mdir = out_root / event_id / f"{EVENT_DIR_PREFIX}.{typ}" / "MSEED"
        if mdir.is_dir() and any(f.is_file() for f in mdir.iterdir()):
            logger.info("[%s] KIGAM.%s already downloaded — skipping", event_id, typ)
        else:
            todo.append(typ)
    out: dict[str, int] = {}
    if not todo:
        return out
    ep = group_epochs(inv, groups)
    want = set(stations) if stations else None

    def fetch(g):
        stas = sorted(s for (s, b), e in ep.items()
                      if b == g[:2] and (want is None or s in want) and _active(e, t0.datetime, t1.datetime))
        if not stas:
            return None
        try:
            return client.get_waveforms(NETWORK, ",".join(stas), "*", g, t0, t1)
        except NoData:
            return None

    reqs = [g for typ in todo for g in groups if _band_type(g[:2]) == typ]
    with ThreadPoolExecutor(max_workers=max(1, min(jobs, len(reqs)))) as ex:
        streams = dict(zip(reqs, ex.map(fetch, reqs)))
    tail = f"{ot.hour:02d}.{ot.minute:02d}.{ot.second:02d}"
    for typ in todo:
        mdir = out_root / event_id / f"{EVENT_DIR_PREFIX}.{typ}" / "MSEED"
        part = mdir.with_name("MSEED.part")         # renamed to MSEED only when the type is complete
        if part.exists():
            shutil.rmtree(part)
        n = 0
        for g in [g for g in groups if _band_type(g[:2]) == typ]:
            st = streams.get(g)
            if st is None:
                continue
            st.trim(t0, t1, nearest_sample=False)
            for (sta, loc, cha) in sorted({(tr.stats.station, tr.stats.location, tr.stats.channel) for tr in st}):
                if loc:
                    logger.warning("[%s] %s.%s.%s.%s: location code not in the file layout; not written",
                                   event_id, NETWORK, sta, loc, cha)
                    continue
                s = st.select(station=sta, location=loc, channel=cha).copy()
                s.merge(method=-1)
                part.mkdir(parents=True, exist_ok=True)
                s.write(str(part / f"{NETWORK}.{sta}.{cha}.{ot.year}.{ot.julday:03d}.{tail}"), format="MSEED")
                n += 1
        if n:
            if mdir.exists():                       # an empty MSEED folder left by an older run
                shutil.rmtree(mdir)
            os.replace(part, mdir)
        if n and convert_sac:
            _convert_mseed_to_sac(mdir, mdir.parent / "SAC")
        out[typ] = n
        logger.info("[%s] KIGAM.%s: %d channel file(s)%s", event_id, typ, n,
                    "" if n else " (no KG data in the window)")
    return out


def run_kigam_events(cfg: KigamConfig, catalog, out_root: Path,
                     pre_sec: float = EVENT_PRE_S, post_sec: float = EVENT_POST_S,
                     data_types: Sequence[str] = ("a", "v"), convert_sac: bool = True,
                     stations: Optional[Sequence[str]] = None,
                     groups: Sequence[str] = DEFAULT_GROUPS,
                     save_resp: bool = True, jobs: int = 2) -> dict[str, int]:
    """KG waveforms for every event of a filtered catalog (DataFrame from events.load_catalog)."""
    out_root = Path(out_root)
    logger.info("KIGAM events: %d | window -%gs .. +%gs | types %s | groups %s | SAC: %s -> %s",
                len(catalog), pre_sec, post_sec, list(data_types), ",".join(groups), convert_sac, out_root)
    totals = {"events": 0, "with_data": 0, "files": 0}
    with KigamClient(cfg) as c:
        if not len(catalog):
            return totals
        inv = c.get_stations(level="channel")
        if save_resp:
            save_responses(c, out_root, stations)
        t_start = time.time()
        for i, (_, row) in enumerate(catalog.iterrows(), 1):
            res = download_kigam_event(c, str(row["event_id"]), row["origin_time"].to_pydatetime(), out_root,
                                       inv, pre_sec, post_sec, data_types, convert_sac, stations, groups, jobs)
            totals["events"] += 1
            totals["files"] += sum(res.values())
            totals["with_data"] += bool(sum(res.values()))
            if len(catalog) > 1:
                el = time.time() - t_start
                eta = dt.datetime.now() + dt.timedelta(seconds=el / i * (len(catalog) - i))
                logger.info("  %d/%d events (%.0f%%), ETA %s", i, len(catalog), 100 * i / len(catalog),
                            eta.strftime("%m-%d %H:%M"))
    logger.info("KIGAM events done: %d events, %d with new KG files, %d files",
                totals["events"], totals["with_data"], totals["files"])
    return totals
