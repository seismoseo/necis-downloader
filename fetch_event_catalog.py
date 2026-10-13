#!/usr/bin/env python3
"""
Fetch the earthquake list behind NECIS's event page (earthquake_event_map.do) as one CSV.

What it does
------------
The event page fills its table from one request, earthquakeForEventListAjax.do, with the
form's settings (dates, magnitude range, domestic/foreign). This script sends that same
request from inside a logged-in browser page, one calendar year at a time, and asks for
the whole year in a single page (the server returns up to the requested row count, so
no paging is needed and no row can fall between pages).

Checks, all printed:
  * every year: rows returned == the server's count (totCnt), and every event ID unique;
  * at the end: the sum over the years == the server's count for the whole period;
  * the table is sorted by time and written with both KST (as NECIS shows it) and UTC.
A year that fails a check stops the run; nothing is silently dropped.

Times: NECIS lists KST (origin_kst). origin_utc = origin_kst - 9 h.
The date filter is a KST date and both ends are inclusive.

Usage
-----
    python fetch_event_catalog.py                       # domestic events, 1978 to today
    python fetch_event_catalog.py --start-year 2016 --end-year 2016
    python fetch_event_catalog.py --foreign             # the foreign list (pEqFlag=2) instead

Output (data/ is git-ignored)
-----------------------------
    data/necis/catalog/necis_events_<domestic|foreign>_<first>_<last>.csv
    data/necis/catalog/raw/<domestic|foreign>_<year>.json   (the server's rows, non-empty fields only)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from necis.browser import NECISBrowser
from necis.config import NECISConfig

# ---------------------------------------------------------------- settings
START_YEAR = 1978                      # first year with events in the NECIS list
OUT_DIR = Path("data/necis/catalog")
EVENT_PAGE = "/necis-dbf/user/earthquake/earthquake_event_map.do"
LIST_URL = "/necis-dbf/usernl/earthquake/earthquakeForEventListAjax.do"
MAX_ROWS = 20000                       # rows asked for in one request (largest year so far: ~3,300)
PAUSE_S = 1.0                          # pause between requests

# server field -> CSV column, in output order
COLUMNS = {
    "eqId": "necis_id",
    "eqDt": "origin_kst",
    "magnitude": "magnitude",
    "depth": "depth_km",
    "lat": "latitude",
    "lon": "longitude",
    "jdLoc": "max_intensity",
    "originArea": "location",
    "areaDiv": "land_or_sea",           # A = land, S = sea
    "eqDiv": "event_type",              # 01 = natural (general), 02 = natural (micro)
    "feelingYn": "felt",                # Y / N
    "countDiv": "domestic",             # Y = domestic list
    "velFile": "vel_file",
    "accFile": "acc_file",
    "earthFile": "earth_file",
    "jindoFile": "intensity_file",
    "velFileSize": "vel_file_bytes",
    "accFileSize": "acc_file_bytes",
}
KST = timezone(timedelta(hours=9))
# --------------------------------------------------------------------------

log = logging.getLogger("fetch_event_catalog")

FETCH_JS = """async ([url, body]) => {
    const r = await fetch(url, {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest'},
        body: body});
    return [r.status, await r.text()];
}"""


def list_params(start: str, end: str, rows: int, flag: int) -> str:
    """The parameter string fn_setTableList() builds for a 'custom' date search, page 1 of `rows` rows."""
    return (f"selectDate=custom&startDate={start}&endDate={end}&searchWord=&pListTab=list&PageIndex=1&userPageUnit="
            f"&pEqFlag={flag}&startMagnitude=&endMagnitude=&searchType=1&pOrderBy=4&pSort=DESC"
            f"&firstPage=1&lastPage={rows}&startLat=&endLat=&startLon=&endLon=&lat=&lon=&pFeelRadius=")


async def query(browser: NECISBrowser, start: str, end: str, rows: int, flag: int) -> tuple[int, list[dict]]:
    status, text = await browser.page.evaluate(FETCH_JS, [browser.cfg.base_url + LIST_URL, list_params(start, end, rows, flag)])
    if status != 200:
        raise RuntimeError(f"{start}..{end}: HTTP {status}")
    try:
        res = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(f"{start}..{end}: the server did not return JSON (session expired?): {text[:200]!r}")
    return int(res.get("totCnt") or 0), list(res.get("rtn_result") or [])


async def run(first: int, last: int, flag: int) -> Path:
    kind = "domestic" if flag == 1 else "foreign"
    raw_dir = OUT_DIR / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(KST).strftime("%Y-%m-%d")
    cfg = NECISConfig.from_env()
    rows_all: list[dict] = []
    async with NECISBrowser(cfg) as b:
        await b.page.goto(cfg.base_url + EVENT_PAGE, wait_until="load", timeout=cfg.timeout_ms)
        await asyncio.sleep(2)
        for year in range(first, last + 1):
            start, end = f"{year}-01-01", min(f"{year}-12-31", today)
            total, rows = await query(b, start, end, MAX_ROWS, flag)
            ids = [r.get("eqId") for r in rows]
            ok = len(rows) == total and len(set(ids)) == total
            log.info("%d: server count %5d, returned %5d, unique IDs %5d  %s", year, total, len(rows), len(set(ids)), "ok" if ok else "MISMATCH")
            if not ok:
                raise RuntimeError(f"{year}: returned rows do not match the server's count; stopping (raise MAX_ROWS or split the year)")
            slim = [{k: v for k, v in r.items() if v not in (None, "")} for r in rows]
            (raw_dir / f"{kind}_{year}.json").write_text(json.dumps(slim, ensure_ascii=False))
            rows_all += rows
            await asyncio.sleep(PAUSE_S)
        whole, _ = await query(b, f"{first}-01-01", min(f"{last}-12-31", today), 1, flag)
    n_unique = len({r.get("eqId") for r in rows_all})
    log.info("whole period %d-%d: server count %d, fetched %d, unique IDs %d  %s", first, last, whole, len(rows_all), n_unique,
             "ok" if whole == len(rows_all) == n_unique else "MISMATCH")
    if not whole == len(rows_all) == n_unique:
        raise RuntimeError("the yearly pieces do not add up to the whole period; not writing the CSV")

    df = pd.DataFrame([{c: r.get(k) for k, c in COLUMNS.items()} for r in rows_all])
    kst = pd.to_datetime(df.origin_kst, format="%Y-%m-%d %H:%M:%S")
    df.insert(2, "origin_utc", (kst - pd.Timedelta(hours=9)).dt.strftime("%Y-%m-%d %H:%M:%S"))
    for c in ("magnitude", "depth_km", "latitude", "longitude", "vel_file_bytes", "acc_file_bytes"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["land_or_sea"] = df.land_or_sea.map({"A": "land", "S": "sea"}).fillna(df.land_or_sea)
    df["event_type"] = df.event_type.map({"01": "natural", "02": "micro"}).fillna(df.event_type)
    df = df.assign(_t=kst).sort_values(["_t", "necis_id"]).drop(columns="_t").reset_index(drop=True)
    out = OUT_DIR / f"necis_events_{kind}_{first}_{last}.csv"
    df.to_csv(out, index=False, encoding="utf-8-sig")       # utf-8-sig: Korean place names open correctly in Excel
    log.info("wrote %s (%d events, %s to %s KST)", out, len(df), df.origin_kst.iloc[0], df.origin_kst.iloc[-1])
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start-year", type=int, default=START_YEAR)
    ap.add_argument("--end-year", type=int, default=datetime.now(KST).year)
    ap.add_argument("--foreign", action="store_true", help="fetch NECIS's foreign-event list (pEqFlag=2)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    asyncio.run(run(a.start_year, a.end_year, 2 if a.foreign else 1))


if __name__ == "__main__":
    main()
