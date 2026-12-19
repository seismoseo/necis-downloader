"""NECIS continuous waveforms through NECIS's download API (since 2026-12-10).

On 2026-12-10 NECIS replaced the continuous-waveform request page (continuouswave.do, its request
queue and the FTP packages) with a direct download service on the 연속파형자료 page:

    GET https://necis.kma.go.kr/necis-dbf/fdsnws/dataselect/1/query.do
        ?apiKey=<key>&network=KS&stations=A*,...&channels=HGZ,...
        &startTime=YYYY-MM-DDT00:00:00&endTime=YYYY-MM-DDT23:59:59&merge=false

It answers a ZIP of whole-day miniSEED files named NET.STA.CHA.YYYY.DDD.HH.MM.SS (the names the
archive already uses; a recording break starts a second file), 204 when there is no data, or JSON with
errorCode / message. checkQuota.do, with the same parameters, answers {"status": "OK"} or a refusal
before any data is sent. Limits shown on the page: 15 GB per account per day, 5 days per request, URLs
under 4000 characters. Station and channel codes take wildcards. The personal key is shown on the
연속파형자료 page after login; put it in .env as NECIS_API_KEY. No browser is involved.

A day is fetched in station batches (by first letter, or an explicit list) and staged first: files reach
the archive only when every batch of the day has arrived, so an interrupted day (quota, network) never
looks complete to run_daily.sh. Batches already downloaded are kept and not requested again.
"""
from __future__ import annotations

import logging
import os
import shutil
import string
import time
import zipfile
from datetime import date
from pathlib import Path
from typing import Iterable, Optional, Sequence

import requests

from necis.utils import organize_continuous

logger = logging.getLogger(__name__)

API_URL = "https://necis.kma.go.kr/necis-dbf/fdsnws/dataselect/1/"
SENSOR_GROUPS = ("HG", "HH", "EL")       # what the KS archive holds (EL is served though not listed)
LETTER_PATTERNS = tuple(f"{c}*" for c in string.ascii_uppercase)
MAX_URL = 4000
NO_DATA = ".nodata"                       # staging marker: this batch has no data for the day


class DataselectError(RuntimeError):
    """NECIS answered with an error (JSON errorCode / message, or an HTTP error)."""


class QuotaRefused(DataselectError):
    """checkQuota.do refused the request (e.g. the daily download limit is used up)."""


class NoData(DataselectError):
    """NECIS has no files for this batch (checkQuota.do status ERROR / query.do HTTP 412, both with
    NO_DATA_MSG): e.g. no station code starts with that letter."""


NO_DATA_MSG = "파형자료 파일이 없습니다"


def api_key() -> str:
    key = os.environ.get("NECIS_API_KEY", "").strip()
    if not key:
        raise SystemExit("NECIS_API_KEY is not set: copy the key shown on NECIS's 연속파형자료 page "
                         "(after login) into .env as NECIS_API_KEY=...")
    return key


def channel_codes(groups: Sequence[str], components: Sequence[str]) -> list[str]:
    """['HGZ', 'HGN', ...] for sensor groups x components (Z/N/E)."""
    return [g + c for g in groups for c in components]


def station_batches(stations: Optional[Sequence[str]], channels: Sequence[str], key: str) -> list[list[str]]:
    """Station batches for one day: the 26 first-letter patterns (all stations, new ones included) or
    the given stations in batches that keep the request URL under MAX_URL characters."""
    if not stations:
        return [[p] for p in LETTER_PATTERNS]
    fixed = len(API_URL) + 200 + len(key) + len(",".join(channels))
    out, cur, size = [], [], fixed
    for s in stations:
        if cur and size + len(s) + 1 > MAX_URL:
            out.append(cur)
            cur, size = [], fixed
        cur.append(s)
        size += len(s) + 1
    if cur:
        out.append(cur)
    return out


def _error_text(resp: requests.Response) -> str:
    try:
        j = resp.json()
    except ValueError:
        return resp.text[:300]
    body = j.get("body") if isinstance(j.get("body"), dict) else {}
    msg = j.get("message") or (body.get("messages") or [None])[0] or body.get("message") or ""
    code = j.get("errorCode") or body.get("errorCode") or ""
    return f"{code} {msg}".strip() or str(j)[:300]


class Dataselect:
    """Client for NECIS's query.do / checkQuota.do."""

    def __init__(self, key: str, network: str = "KS", read_timeout: int = 300,
                 total_timeout: int = 4 * 3600, retries: int = 4):
        self.key, self.network = key, network
        self.read_timeout, self.total_timeout, self.retries = read_timeout, total_timeout, retries
        self.session = requests.Session()
        self.session.headers["apiKey"] = key

    def params(self, day: date, stations: Sequence[str], channels: Sequence[str]) -> dict:
        d = day.isoformat()
        return dict(apiKey=self.key, network=self.network, stations=",".join(stations),
                    channels=",".join(channels), startTime=f"{d}T00:00:00",
                    endTime=f"{d}T23:59:59", merge="false")

    def check_quota(self, params: dict) -> None:
        r = self.session.get(API_URL + "checkQuota.do", params=params, timeout=60)
        if r.status_code != 200:
            raise DataselectError(f"checkQuota HTTP {r.status_code}: {_error_text(r)}")
        j = r.json()
        if j.get("status") != "OK":
            msg = j.get("message") or str(j)[:300]
            raise (NoData if NO_DATA_MSG in msg else QuotaRefused)(msg)

    def download(self, params: dict, dest: Path) -> Optional[Path]:
        """Stream query.do into dest (a ZIP). None when NECIS has no data (204). Retries a broken
        transfer from the start (the answer is generated per request, so no byte-range resume)."""
        part = dest.with_name(dest.name + ".part")
        deadline = time.time() + self.total_timeout
        for attempt in range(1, self.retries + 1):
            try:
                with self.session.get(API_URL + "query.do", params=params, stream=True,
                                      timeout=(60, self.read_timeout)) as r:
                    if r.status_code == 204:
                        return None
                    ctype = r.headers.get("Content-Type", "")
                    if r.status_code != 200 or "json" in ctype or "text/" in ctype:
                        text = _error_text(r)
                        if NO_DATA_MSG in text:
                            return None
                        raise DataselectError(f"HTTP {r.status_code}: {text}")
                    with open(part, "wb") as fh:
                        for chunk in r.iter_content(chunk_size=1 << 20):
                            fh.write(chunk)
                            if time.time() > deadline:
                                raise TimeoutError(f"download exceeded {self.total_timeout} s")
                with zipfile.ZipFile(part) as z:
                    bad = z.testzip()
                if bad is not None:
                    raise zipfile.BadZipFile(f"corrupt member {bad}")
                part.replace(dest)
                return dest
            except DataselectError:
                part.unlink(missing_ok=True)
                raise
            except (requests.RequestException, zipfile.BadZipFile, TimeoutError, OSError) as e:
                part.unlink(missing_ok=True)
                if attempt == self.retries or time.time() > deadline:
                    raise DataselectError(f"download failed after {attempt} attempt(s): {e}") from e
                wait = 30 * attempt
                logger.warning("download attempt %d failed (%s); retrying in %d s", attempt, e, wait)
                time.sleep(wait)
        return None


def _extract(zip_path: Path, mseed_dir: Path, resp_dir: Path) -> int:
    """Extract one ZIP by member base name (so nothing lands outside the two folders): RESP files
    into resp_dir, everything else (miniSEED) into mseed_dir. Returns the miniSEED count."""
    n = 0
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            name = m.filename.replace("\\", "/").split("/")[-1]
            if m.is_dir() or name in ("", ".", ".."):
                continue
            is_resp = name.upper().startswith("RESP")
            with z.open(m) as src, open((resp_dir if is_resp else mseed_dir) / name, "wb") as dst:
                shutil.copyfileobj(src, dst)
            n += not is_resp
    return n


def fetch_day(day: date, out_root: Path, staging_root: Path, *,
              stations: Optional[Sequence[str]] = None,
              groups: Sequence[str] = SENSOR_GROUPS, components: Sequence[str] = ("Z", "N", "E"),
              network: str = "KS", client: Optional[Dataselect] = None) -> dict:
    """Fetch one UTC day of continuous waveforms into out_root/YYYY/STA/.

    Returns {"files": n organized, "batches": n, "nodata": n, "complete": bool, "error": str|None}.
    The archive is touched only when every batch has arrived."""
    client = client or Dataselect(api_key(), network=network)
    channels = channel_codes(groups, components)
    batches = station_batches(stations, channels, client.key)
    stage = staging_root / day.isoformat()
    stage.mkdir(parents=True, exist_ok=True)
    res = dict(files=0, batches=len(batches), nodata=0, complete=False, error=None)
    t0, got_bytes = time.time(), 0
    for i, batch in enumerate(batches, 1):
        tag = "list%02d" % i if stations else batch[0].rstrip("*")
        zpath, nod = stage / f"{tag}.zip", stage / f"{tag}{NO_DATA}"
        if zpath.exists() or nod.exists():
            res["nodata"] += nod.exists()
            continue                                            # fetched by an earlier run
        params = client.params(day, batch, channels)
        try:
            client.check_quota(params)
            got = client.download(params, zpath)
        except NoData:
            got = None
        except DataselectError as e:
            res["error"] = f"batch {tag}: {e}"
            logger.error("[%s] %s — stopping; %d of %d batches staged in %s",
                         day, res["error"], i - 1, len(batches), stage)
            return res
        if got is None:
            nod.touch()
            res["nodata"] += 1
            logger.info("[%s] batch %s (%d/%d): no data", day, tag, i, len(batches))
            continue
        size = zpath.stat().st_size
        got_bytes += size
        logger.info("[%s] batch %s (%d/%d): %.0f MB, %.0f s so far", day, tag, i, len(batches),
                    size / 1e6, time.time() - t0)

    if not any(stage.glob("*.zip")):                           # NECIS has nothing for this day (yet)
        res["error"] = f"NECIS has no data for {day} in any batch"
        logger.error("[%s] %s", day, res["error"])
        return res

    # every batch is in: extract and move into the archive, then drop the staging folder
    flat, resp = stage / "mseed", stage / "resp"
    flat.mkdir(exist_ok=True)
    resp.mkdir(exist_ok=True)
    for z in sorted(stage.glob("*.zip")):
        _extract(z, flat, resp)
    organized = organize_continuous(flat, out_root, move=True)
    resp_files = sorted(resp.iterdir())
    if resp_files:                                              # instrument responses, if NECIS sends them
        (out_root / "RESP").mkdir(parents=True, exist_ok=True)
        for f in resp_files:
            f.replace(out_root / "RESP" / f.name)
    res.update(files=len(organized), complete=True)
    shutil.rmtree(stage, ignore_errors=True)
    logger.info("[%s] day complete: %d miniSEED file(s) → %s (%.1f GB downloaded this run, %.0f s)",
                day, len(organized), out_root, got_bytes / 1e9, time.time() - t0)
    return res


def fetch_days(days: Iterable[date], out_root: Path, staging_root: Path, **kw) -> list[dict]:
    """fetch_day for each day; stops at the first day that does not complete."""
    out = []
    for d in days:
        r = fetch_day(d, out_root, staging_root, **kw)
        out.append(r)
        if not r["complete"]:
            break
    return out
