#!/usr/bin/env python3
"""
Download continuous waveforms from NECIS.

Default behaviour (no arguments): download yesterday's data for all KS-network
stations listed in the station CSV, then wait for the server to prepare the
zip and save it to --continuous-dir.

Usage
-----
    # Yesterday (default)
    python download_continuous.py

    # Specific date, only request (no fetch/organize)
    python download_continuous.py --date 2024-03-15 --no-fetch

    # Date range
    python download_continuous.py --start 2024-03-01 --end 2024-03-31

    # Specific stations
    python download_continuous.py --stations ADOA,AGSA,BAU

    # Show browser (useful for debugging selector issues)
    NECIS_HEADLESS=0 python download_continuous.py --date 2024-03-15

    # Also capture API calls
    python download_continuous.py --capture-api

    # KG network from KIGAM Quake: every missing day since 2024-11-01 (up to today - 4 days)
    python download_continuous.py --source kigam --start 2024-11-01
    python download_continuous.py --source kigam --start 2024-11-01 --dry-run   # plan only
    python download_continuous.py --source kigam --start 2024-11-01 --verify    # report gaps

Options
-------
    --source        necis (KS, default) | kigam (KG)
    --date          YYYY-MM-DD   Single day (overrides --start/--end)
    --start         YYYY-MM-DD   Range start (default: yesterday)
    --end           YYYY-MM-DD   Range end   (default: yesterday)
    --stations      Comma-separated station codes (no network prefix)
    --station-csv   Path to KP_station_list.csv (default: auto-detect)
    --channels      Comma-separated channels (default: HHZ,HHN,HHE)
    --output-dir    Intermediate download dir (default: data/necis)
    --capture-api   Save all XHR/Fetch calls to data/necis/api_calls.json

    --fetch/--no-fetch          Wait and download ready files (default: on)
    --poll-interval SEC         Seconds between polls (default: 30)
    --max-wait      SEC         Max seconds to wait for server (default: 600)
    --organize/--no-organize    Extract + organize into date tree (default: on)
    --continuous-dir PATH       Root for organized data (default: /data/continuous;
                                kigam: data/kigam/continuous)

KIGAM only (--source kigam; one request per station, sensor group and UTC day):
    --channel-groups  Sensor groups (default: HH?,HG?,EL?,HA? = every 100-sps sensor)
    --lag-days N      Default --end = today (UTC) - N days (default: 4; KIGAM runs ~3 days behind)
    --jobs N          Concurrent requests (default: 2)
    --dry-run         Print the plan only
    --verify          Report days expected / on disk / missing per station and sensor

Credentials: NECIS_USER and NECIS_PASS (or a .env file) for NECIS; the KIGAM open-API key
(KIGAM_TOKEN or ~/.config/kigam/openapi_token) and, from an unregistered machine,
KIGAM_SSH_TUNNEL or KIGAM_PROXY for KIGAM (see necis/kigam.py).
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def _parse_args():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", default="necis", choices=["necis", "kigam"],
                   help="necis (KS network, default) or kigam (KG network)")
    p.add_argument("--channel-groups", default="HH?,HG?,EL?,HA?",
                   help="kigam: sensor groups (default: %(default)s)")
    p.add_argument("--lag-days", type=int, default=4,
                   help="kigam: default --end is today (UTC) minus this many days (default: 4)")
    p.add_argument("--jobs", type=int, default=2, help="kigam: concurrent requests (default: 2)")
    p.add_argument("--dry-run", action="store_true", help="kigam: print the plan only")
    p.add_argument("--verify", action="store_true",
                   help="kigam: report days expected / on disk / missing, then exit")
    p.add_argument("--date",        metavar="YYYY-MM-DD")
    p.add_argument("--start",       metavar="YYYY-MM-DD")
    p.add_argument("--end",         metavar="YYYY-MM-DD")
    p.add_argument("--stations",    metavar="STA1,STA2,...")
    p.add_argument("--station-csv", metavar="PATH",
                   default="")
    p.add_argument("--channels",    default="HHZ,HHN,HHE",
                   help="necis: the components to fetch, by their last letter (default Z,N,E), for "
                        "every --sensor-groups group")
    p.add_argument("--sensor-groups", default="HG,HH,EL",
                   help="necis: sensor groups (default %(default)s, what the KS archive holds)")
    p.add_argument("--staging-dir", metavar="PATH",
                   help="necis: where a day's batches wait until all have arrived "
                        "(default: <continuous-dir>/../continuous_staging)")
    p.add_argument("--output-dir",  metavar="PATH")
    p.add_argument("--capture-api", action="store_true")

    p.add_argument("--batch-size", type=int, default=None, metavar="N",
                   help="Max stations per NECIS request. Use 2 for 3-component 100 Hz "
                        "data to stay under the 40 MB cap (default: all at once).")
    p.add_argument("--network", default="KS",
                   help="Filter station CSV to this network code (default: KS). "
                        "Pass '' to load all networks.")

    p.add_argument("--fetch",         action=argparse.BooleanOptionalAction, default=True,
                   help="Wait and fetch prepared zip files after request (default: on)")
    p.add_argument("--fetch-only",    action="store_true",
                   help="Skip the request step; poll history and download already-queued files")
    p.add_argument("--submitted-after", metavar="DATETIME",
                   help="With --fetch-only: only download jobs submitted after this datetime "
                        "(format: 'YYYY-MM-DD HH:MM:SS' or 'YYYY-MM-DD'). "
                        "Useful to avoid re-downloading old historical jobs.")
    p.add_argument("--poll-interval", type=int, default=30, metavar="SEC")
    p.add_argument("--max-wait",      type=int, default=600, metavar="SEC")
    p.add_argument("--organize",      action=argparse.BooleanOptionalAction, default=True,
                   help="Extract and organize downloaded zips into date tree (default: on)")
    p.add_argument("--continuous-dir", metavar="PATH",
                   help="Root directory for organized continuous data (default: /data/continuous)")

    return p.parse_args()


def _find_station_csv() -> str:
    candidates = [
        Path(__file__).parent / "meta" / "KP_station_list.csv",
        Path(__file__).parent.parent / "SGTL-SKP-workspace" / "meta" / "KP_station_list.csv",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return ""


def _load_stations_from_csv(csv_path: str, network: str = "KS") -> list[str]:
    try:
        import pandas as pd
        df = pd.read_csv(csv_path)
        sta_col = next(c for c in df.columns if c.lower() == "station")
        net_col = next((c for c in df.columns if c.lower() == "network"), None)
        if network and net_col:
            df = df[df[net_col].str.strip() == network]
        return sorted(df[sta_col].dropna().str.strip().tolist())
    except Exception as e:
        logger.error("Could not read station CSV %s: %s", csv_path, e)
        return []


def _main_kigam(args) -> int:
    import signal
    from datetime import datetime, timezone
    from necis import kigam

    def _term(signum, frame):                  # kill / cron stop: unwind so the tunnel is closed
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)

    if args.date:
        start = end = date.fromisoformat(args.date)
    else:
        end = (date.fromisoformat(args.end) if args.end
               else datetime.now(timezone.utc).date() - timedelta(days=args.lag_days))
        start = date.fromisoformat(args.start) if args.start else end
    if end < start:
        sys.exit("--end must be >= --start")
    root = Path(args.continuous_dir or Path(__file__).parent / "data" / "kigam" / "continuous")
    stations = [s.strip() for s in args.stations.split(",") if s.strip()] if args.stations else None
    groups = [g.strip() for g in args.channel_groups.split(",") if g.strip()]
    cfg = kigam.KigamConfig.from_env()

    if args.verify:
        rows = kigam.verify_continuous(root, start, end, cfg, stations, groups)
        n_miss = sum(r[4] for r in rows)
        for r in rows:
            print("{}.{}: days {} present {} missing {} {}".format(*r))
        print(f"{len(rows)} station-sensors, {sum(r[2] for r in rows):,} days expected, "
              f"{n_miss:,} missing ({start} .. {end}, {root})")
        return 0
    try:
        n_err = kigam.run_kigam_continuous(cfg, root, start, end, stations, groups,
                                           jobs=args.jobs, dry_run=args.dry_run)
    except KeyboardInterrupt:
        logger.warning("KIGAM run stopped by signal; finished files are kept, re-run to continue")
        return 130
    return 1 if n_err else 0


_QUEUE_ERA_FLAGS = ("--fetch", "--no-fetch", "--fetch-only", "--submitted-after", "--poll-interval",
                    "--max-wait", "--organize", "--no-organize", "--batch-size", "--capture-api",
                    "--output-dir")


def _main_necis(args) -> int:
    """KS continuous waveforms through NECIS's download API (necis/dataselect.py, since 2026-12-10)."""
    from necis import dataselect
    from necis.config import _load_dotenv
    _load_dotenv()

    yesterday = date.today() - timedelta(days=1)
    if args.date:
        start = end = date.fromisoformat(args.date)
    else:
        start = date.fromisoformat(args.start) if args.start else yesterday
        end = date.fromisoformat(args.end) if args.end else yesterday
    if end < start:
        sys.exit("--end must be >= --start")

    if args.stations:
        stations = [s.strip() for s in args.stations.split(",") if s.strip()]
    elif args.station_csv:
        stations = _load_stations_from_csv(args.station_csv, args.network)
        if not stations:
            sys.exit(f"No stations loaded from {args.station_csv}")
    else:
        stations = None                                  # every station: first-letter patterns A*..Z*
    components = list(dict.fromkeys(c.strip()[-1].upper() for c in args.channels.split(",") if c.strip()))
    groups = [g.strip().upper() for g in args.sensor_groups.split(",") if g.strip()]
    cont_root = Path(args.continuous_dir or Path(__file__).parent / "data" / "necis" / "continuous")
    staging = Path(args.staging_dir or cont_root.parent / "continuous_staging")

    used = [f for f in _QUEUE_ERA_FLAGS if any(a == f or a.startswith(f + "=") for a in sys.argv[1:])]
    if used:
        logger.info("Ignored (NECIS's request queue was replaced on 2026-12-10): %s", " ".join(used))
    logger.info("Continuous download (NECIS API) | %s → %s | %s | channels %s",
                start, end, f"{len(stations)} station(s)" if stations else "all stations",
                ",".join(dataselect.channel_codes(groups, components)))

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    results = dataselect.fetch_days(days, cont_root, staging, stations=stations, groups=groups,
                                    components=components, network=args.network)
    for d, r in zip(days, results):
        if r["complete"]:
            logger.info("[%s] Day complete — %d miniSEED file(s) organized", d, r["files"])
        else:
            logger.error("[%s] Day NOT complete: %s", d, r["error"])
    return 0 if results and all(r["complete"] for r in results) and len(results) == len(days) else 1


def main():
    args = _parse_args()
    if args.source == "kigam":
        sys.exit(_main_kigam(args))
    sys.exit(_main_necis(args))


if __name__ == "__main__":
    main()
