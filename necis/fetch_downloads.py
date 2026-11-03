"""
Step 2: Fetch prepared zip files from the NECIS download history.

After submitting a download request (step 1 / request_day), NECIS prepares
the data server-side.  This module polls the history JSON API and downloads
each completed file via requests (plain HTTP GET with session cookies).

Key insight: prepared files appear as plain HTTP URLs on the history page
(http://ftp.necis.kma.go.kr:8080/...).  These do NOT fire Playwright download
events.  The correct approach is to copy Playwright session cookies into a
requests.Session and stream-GET each URL directly.

History JSON API:
  POST /necis-dbf/api/requestFilesHisAjax.do
  Returns: {"resultList": [{status, ftpUrl, downloadPath, fileGbn, ...}, ...]}
    status "C" = complete (다운로드가능)
    status "P" = processing (처리중)
    full URL = ftpUrl + downloadPath

Split archives: when NECIS packages more than ~40 MB (e.g. all-stations ~10 GB),
it produces a split ZIP: {name}_part.z01 (data) + {name}_part.zip (central dir).
The history API leaves downloadPath empty for these.  We detect them by browsing
the FTP HTTP directory listing and download both parts; unzip handles reassembly.

Stuck status (seen 2026-11-02): NECIS finished a whole-day package in 15 min but kept its
history entry at "P" for more than 8 h.  While our request is "P", _poll_for_ready therefore
also looks for our finished package on the public file list (finished = the zip's end record,
the last thing written, is present) and treats it as ready.
"""

from __future__ import annotations

import asyncio
import logging
import re
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests

from .browser import NECISBrowser
from .config import NECISConfig

logger = logging.getLogger(__name__)

HISTORY_URL  = "/necis-dbf/api/formQueryRequestFilesHis.do"
HISTORY_AJAX = "/necis-dbf/api/requestFilesHisAjax.do"

STATUS_COMPLETE   = "C"
STATUS_PROCESSING = "P"


async def _copy_cookies_to_session(browser: NECISBrowser) -> requests.Session:
    """Copy all Playwright context cookies into a requests.Session."""
    pw_cookies = await browser._ctx.cookies()
    session = requests.Session()
    for c in pw_cookies:
        session.cookies.set(c["name"], c["value"], domain=c.get("domain", ""))
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": browser.cfg.base_url + HISTORY_URL,
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    })
    return session


def _fetch_history_json(session: requests.Session, base_url: str) -> list[dict]:
    """POST to requestFilesHisAjax.do and return resultList."""
    url = base_url + HISTORY_AJAX
    resp = session.post(url, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    return data.get("resultList", [])


async def _poll_for_ready(
    browser: NECISBrowser,
    poll_interval: int = 30,
    max_wait: int = 600,
    submitted_after: Optional[datetime] = None,
) -> list[dict]:
    """Navigate to history page then poll the JSON API until files are ready.

    Returns a list of records with status == "C" (and reqDt >= submitted_after
    if provided).  Includes split-archive records (empty downloadPath) so the
    caller can handle them separately.

    Requires at least 2 polls before declaring "nothing to wait for" so the
    server has time to register the newly submitted job.
    """
    await browser.page.goto(
        browser.cfg.base_url + HISTORY_URL,
        wait_until="load",
        timeout=browser.cfg.timeout_ms,
    )
    await asyncio.sleep(2)

    session = await _copy_cookies_to_session(browser)
    deadline = time.time() + max_wait
    cutoff = submitted_after.strftime("%Y-%m-%d %H:%M:%S") if submitted_after else None
    attempt = 0
    _BROWSER_REFRESH_EVERY = 5  # navigate browser every N polls to keep session alive

    consecutive_empty = 0  # successful polls that returned no jobs at all

    while True:
        attempt += 1

        # Keep the browser session alive by navigating the history page periodically.
        # The requests.Session cookies are snapshots; without browser activity the
        # server-side session expires in ~10 min.  Refreshing every 5 polls (~5 min
        # at 60s interval) prevents expiry without a full re-login.
        if attempt % _BROWSER_REFRESH_EVERY == 0:
            try:
                await browser.page.goto(
                    browser.cfg.base_url + HISTORY_URL,
                    wait_until="load", timeout=browser.cfg.timeout_ms,
                )
                await asyncio.sleep(1)
                session = await _copy_cookies_to_session(browser)
            except Exception as refresh_err:
                logger.warning("[poll #%d] Browser refresh failed: %s", attempt, refresh_err)

        try:
            records = _fetch_history_json(session, browser.cfg.base_url)
            api_ok = True
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 403:
                logger.warning(
                    "[poll #%d] Session expired (403) — re-authenticating …", attempt
                )
                try:
                    await browser._login()
                    await browser.page.goto(
                        browser.cfg.base_url + HISTORY_URL,
                        wait_until="load", timeout=browser.cfg.timeout_ms,
                    )
                    await asyncio.sleep(2)
                    session = await _copy_cookies_to_session(browser)
                    logger.info("[poll #%d] Re-authenticated successfully.", attempt)
                except Exception as login_err:
                    logger.error("[poll #%d] Re-login failed: %s", attempt, login_err)
            else:
                logger.warning(
                    "[poll #%d] History API error: %s — will retry", attempt, e
                )
            records = []
            api_ok = False
        except Exception as e:
            logger.warning("[poll #%d] History API error: %s — will retry", attempt, e)
            records = []
            api_ok = False

        # Filter to only records submitted after the cutoff time
        if cutoff:
            records = [r for r in records if (r.get("reqDt") or "") >= cutoff]

        # All "C" records are ready — including split archives with empty downloadPath
        ready      = [r for r in records if r.get("status") == STATUS_COMPLETE]
        processing = [r for r in records if r.get("status") == STATUS_PROCESSING]

        n_normal = sum(1 for r in ready if r.get("downloadPath"))
        n_split  = len(ready) - n_normal
        logger.info(
            "[poll #%d] ready=%d (normal=%d split=%d)  processing=%d  (cutoff: %s)",
            attempt, len(ready), n_normal, n_split, len(processing), cutoff or "none",
        )

        if ready:
            return ready

        # NECIS can leave a finished package at "P" for hours: use the package if it is
        # finished on the file server (one per stuck request, else keep waiting).
        if processing and cutoff:
            found = _find_finished_packages_on_ftp(
                session, processing[0].get("ftpUrl") or "", _ftp_username(browser.cfg), submitted_after)
            if found and len(found) == len(processing):
                logger.warning(
                    "[poll #%d] NECIS still lists %d request(s) as processing, but the finished "
                    "package is on the file server: %s — downloading it",
                    attempt, len(processing), ", ".join(p.rsplit("/", 1)[-1] for p in found))
                stuck = sorted(processing, key=lambda r: r.get("reqDt") or "")
                return [dict(r, status=STATUS_COMPLETE,
                             downloadPath=None if p.endswith("_part.zip") else p)  # split → FTP-listing branch
                        for r, p in zip(stuck, found)]
            if found:
                logger.warning("[poll #%d] %d finished package(s) on the file server for %d processing "
                               "request(s) — ambiguous, still waiting", attempt, len(found), len(processing))

        # Only give up when we get consecutive *successful* empty responses — a
        # transient API error must not be treated as "nothing in progress".
        if api_ok and not processing:
            consecutive_empty += 1
        else:
            consecutive_empty = 0  # reset on error or when a job is still running

        if consecutive_empty >= 2:
            logger.info("No jobs in progress after %d successful polls — nothing to wait for.",
                        attempt)
            return []

        remaining = deadline - time.time()
        if remaining <= 0:
            logger.warning("Timed out after %ds waiting for jobs to complete.", max_wait)
            return []

        wait_secs = min(poll_interval, remaining)
        logger.info("Waiting %.0fs before next poll …", wait_secs)
        await asyncio.sleep(wait_secs)


def _filename_from_response(resp: requests.Response, url: str) -> str:
    """Determine filename from Content-Disposition header, else URL tail."""
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r'filename[^;=\n]*=(["\']?)([^"\'\n;]+)\1', cd)
    if m:
        return m.group(2).strip()
    return url.rstrip("/").split("/")[-1] or "download.zip"


def _download_file(session: requests.Session, url: str, out_dir: Path,
                   download_timeout: int = 600,
                   total_timeout: int = 86400) -> Optional[Path]:
    """Stream-GET a single URL and save to out_dir, resuming on connection drops.

    Uses HTTP Range requests so each retry continues from the byte offset
    already written to the .part file rather than restarting from zero.
    Retries indefinitely until total_timeout seconds have elapsed (default 24 h).
    download_timeout resets on each received chunk; raises if no data arrives
    for that many seconds (guards against TCP-keepalive stalls).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp:  Optional[Path] = None
    dest: Optional[Path] = None
    attempt  = 0
    deadline = time.time() + total_timeout

    while time.time() < deadline:
        attempt += 1
        offset = tmp.stat().st_size if (tmp is not None and tmp.exists()) else 0
        req_headers = {"Range": f"bytes={offset}-"} if offset > 0 else {}
        if attempt > 1:
            logger.info("[attempt %d] %s (offset %.1f MB)", attempt, url, offset / 1e6)
        else:
            logger.info("Downloading %s …", url)
        try:
            with session.get(url, stream=True, timeout=60, headers=req_headers) as resp:
                # 416 = our offset is past EOF — .part is corrupt; restart
                if resp.status_code == 416:
                    logger.warning("Range not satisfiable — restarting from zero")
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
                    offset = 0
                    continue
                resp.raise_for_status()

                if dest is None:
                    fname = _filename_from_response(resp, url)
                    dest = out_dir / fname
                    if dest.exists():
                        logger.info("Already exists, skipping: %s", dest)
                        return dest
                    tmp = dest.with_suffix(dest.suffix + ".part")
                    offset = tmp.stat().st_size if tmp.exists() else 0

                is_resume = resp.status_code == 206
                if offset and not is_resume:
                    logger.info("Server does not support Range; restarting")
                    if tmp is not None:
                        tmp.unlink(missing_ok=True)
                    offset = 0

                cl    = int(resp.headers.get("Content-Length", 0))
                total = (offset + cl) if is_resume else cl
                if attempt == 1 and total:
                    logger.info("  File size: %.1f MB", total / 1e6)
                elif attempt > 1 and total:
                    logger.info("  Resuming %.1f / %.1f MB", offset / 1e6, total / 1e6)

                downloaded = offset
                chunk_deadline = time.time() + download_timeout
                mode = "ab" if (is_resume and offset > 0) else "wb"
                with tmp.open(mode) as f:
                    for chunk in resp.iter_content(chunk_size=1 << 20):
                        if time.time() > chunk_deadline:
                            raise TimeoutError(
                                f"No progress for {download_timeout}s")
                        if chunk:
                            downloaded += len(chunk)
                            f.write(chunk)
                            chunk_deadline = time.time() + download_timeout
                            if total and downloaded % (10 << 20) < (1 << 20):
                                logger.info("  %.0f / %.0f MB (%.0f%%)",
                                            downloaded / 1e6, total / 1e6,
                                            100 * downloaded / total)
                tmp.rename(dest)
                logger.info("Saved → %s  (%.1f MB)", dest, dest.stat().st_size / 1e6)
                return dest

        except requests.exceptions.HTTPError as http_err:
            if http_err.response is not None and 400 <= http_err.response.status_code < 500:
                logger.error("[attempt %d] Permanent HTTP %d for %s — giving up",
                             attempt, http_err.response.status_code, url)
                break
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            logger.warning("[attempt %d] %s — retrying in 30s (%.0fh remaining)",
                           attempt, http_err, remaining / 3600)
            time.sleep(min(30, remaining))
        except Exception as e:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            logger.warning("[attempt %d] %s — retrying in 30s (%.0fh remaining)",
                           attempt, e, remaining / 3600)
            time.sleep(min(30, remaining))

    logger.error("Failed to download %s after %d attempts (total_timeout=%ds)",
                 url, attempt, total_timeout)
    if tmp is not None and tmp.exists():
        tmp.unlink(missing_ok=True)
    return None


def _ftp_username(cfg: NECISConfig) -> Optional[str]:
    """NECIS login as it appears in FTP file names ({reqId}_{username}[_part].zip)."""
    raw = getattr(cfg, "username", None)
    return raw.split("@")[0] if raw else None


def _zip_entry_count(session: requests.Session, url: str) -> Optional[int]:
    """Number of files in the zip's end record (read from the last 64 KB), or None if the
    end record is not there yet.  A zip writer puts the end record down last, so its
    presence means the package (all split parts) is finished."""
    try:
        resp = session.get(url, headers={"Range": "bytes=-65536"}, timeout=60)
        resp.raise_for_status()
    except Exception as e:
        logger.warning("Cannot read the end of %s: %s", url, e)
        return None
    tail = resp.content
    i = tail.rfind(b"PK\x05\x06")
    # The end record must close the file exactly (22 bytes + comment), not just occur in the data.
    if i < 0 or len(tail) < i + 22 or i + 22 + struct.unpack("<H", tail[i + 20:i + 22])[0] != len(tail):
        return None
    n = struct.unpack("<H", tail[i + 10:i + 12])[0]
    j = tail.rfind(b"PK\x06\x06", 0, i)
    if n == 0xFFFF and j >= 0 and len(tail) >= j + 40:      # zip64: true count in the zip64 end record
        n = struct.unpack("<Q", tail[j + 32:j + 40])[0]
    return n


def _find_finished_packages_on_ftp(
    session: requests.Session,
    ftp_base: str,
    username: Optional[str],
    submitted_after: datetime,
) -> list[str]:
    """Our finished packages on the public file list, as history-style download paths.

    Candidates are {reqId}_{username}.zip and {reqId}_{username}_part.zip (+ .z01) listed at or
    after submitted_after (listing times are KST with minute resolution, like reqDt); a candidate
    counts only when its zip end record is present.  Returns paths like
    '/data/ftp/mseed/427399_user_part.zip', ordered by request ID.
    """
    if not ftp_base or not username:
        return []
    try:
        resp = session.get(ftp_base.rstrip("/") + "/mseed/", timeout=30)
        resp.raise_for_status()
    except Exception as e:
        logger.warning("Cannot browse FTP directory: %s", e)
        return []
    html = resp.text
    floor = submitted_after.replace(second=0, microsecond=0)
    found = []
    for name, ts in re.findall(
            rf'href="(\d+_{re.escape(username)}(?:_part)?\.zip)"[^\n]*?(\d{{2}}-\w{{3}}-\d{{4}} \d{{2}}:\d{{2}})', html):
        if datetime.strptime(ts, "%d-%b-%Y %H:%M") < floor:
            continue
        if name.endswith("_part.zip") and f'href="{name[:-4]}.z01"' not in html:
            continue
        n = _zip_entry_count(session, ftp_base.rstrip("/") + "/mseed/" + name)
        if n:
            logger.info("Finished package on the file server: %s (%d files, listed %s)", name, n, ts)
            found.append("/data/ftp/mseed/" + name)
    return sorted(found, key=lambda p: int(p.rsplit("/", 1)[-1].split("_")[0]))


def _extract_req_id(record: dict) -> Optional[str]:
    """Try to extract the numeric request ID from a history API record.

    The FTP filename pattern is {reqId}_{userSuffix}_part.zip, where reqId is
    a server-assigned integer (e.g. 419570).  The field name in the API response
    is unknown until we see the raw record; try the most likely names.
    """
    for field in ("reqNo", "reqFileId", "fileId", "requestNo", "reqId",
                  "downLoadReqId", "downReqNo", "reqFileNo"):
        val = record.get(field)
        if val is not None and str(val).strip().isdigit():
            logger.debug("Found req_id=%s via field '%s'", val, field)
            return str(val).strip()
    return None


def _find_split_parts_on_ftp(
    session: requests.Session,
    ftp_base: str,
    req_id: Optional[str] = None,
    username: Optional[str] = None,
    submitted_after: Optional[datetime] = None,
) -> list[tuple[str, str]]:
    """Browse the FTP HTTP directory listing to find split archive part pairs.

    NECIS split archives are named {reqId}_{suffix}_part.z01 (data) and
    {reqId}_{suffix}_part.zip (central directory).  Both must be downloaded
    before unzip can reassemble them.  The FTP server is shared by all NECIS
    users, so we filter in priority order:
      1. req_id prefix (most precise — catches our file by request number)
      2. username suffix (reliable — FTP filename embeds the NECIS username)
      3. submitted_after timestamp (fragile fallback — HTML timestamp parsing
         is inherently brittle; only used when req_id and username both unknown)

    Parameters
    ----------
    session         : authenticated requests.Session (with NECIS cookies)
    ftp_base        : FTP HTTP base URL, e.g. "http://ftp.necis.kma.go.kr:8080"
    req_id          : numeric request ID (e.g. "419570") — used as filename prefix
    username        : NECIS login name — appears in FTP filename as {reqId}_{username}_part.zip
    submitted_after : last-resort filter: skip pairs whose listing timestamp < this

    Returns
    -------
    List of (z01_url, zip_url) tuples — one per split archive pair found.
    """
    listing_url = ftp_base.rstrip("/") + "/mseed/"
    try:
        resp = session.get(listing_url, timeout=30)
        resp.raise_for_status()
    except Exception as e:
        logger.warning("Cannot browse FTP directory %s: %s", listing_url, e)
        return []

    html = resp.text

    if req_id:
        # Most precise: match by numeric request ID prefix.
        pattern = rf'href="({re.escape(req_id)}_[^"]*_part\.zip)"'
        zip_names = re.findall(pattern, html)
        if not zip_names:
            logger.warning(
                "No file matching req_id=%s found in FTP listing at %s",
                req_id, listing_url,
            )
            return []
        logger.info("req_id=%s → matched %d file(s) in FTP listing", req_id, len(zip_names))

    elif username:
        # Reliable fallback: NECIS embeds the username in the FTP filename.
        # Pattern: {reqId}_{username}_part.zip  (e.g. 420626_36wnfgodfkd_part.zip)
        pattern = rf'href="(\d+_{re.escape(username)}_part\.zip)"'
        zip_names = re.findall(pattern, html)
        if not zip_names:
            logger.warning(
                "No file matching username=%s found in FTP listing at %s",
                username, listing_url,
            )
            return []
        logger.info(
            "username=%s → matched %d file(s) in FTP listing", username, len(zip_names)
        )

        # When multiple of our files are on FTP (3-day retention), narrow down by
        # the FTP upload timestamp so we only fetch the file for this request.
        # The Apache listing puts the timestamp in the SAME <tr> as the href.
        if submitted_after and len(zip_names) > 1:
            file_times: dict[str, datetime] = {}
            for fname in zip_names:
                m = re.search(
                    rf'href="{re.escape(fname)}"[^<]*</a>[^\n]*'
                    r'<td[^>]*>(\d{2}-\w{3}-\d{4}\s+\d{2}:\d{2}|\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})',
                    html,
                )
                if m:
                    ts_str = m.group(1).strip()
                    for fmt in ("%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M"):
                        try:
                            file_times[fname] = datetime.strptime(ts_str, fmt)
                            break
                        except ValueError:
                            pass
            filtered = [z for z in zip_names
                        if z not in file_times or file_times[z] >= submitted_after]
            if filtered:
                logger.info(
                    "Timestamp filter (cutoff=%s) narrowed %d → %d file(s)",
                    submitted_after, len(zip_names), len(filtered),
                )
                zip_names = filtered
            else:
                logger.warning(
                    "Timestamp filter eliminated all %d username-matched file(s) "
                    "— keeping all matches to avoid silent failure",
                    len(zip_names),
                )

    else:
        # Last resort: timestamp filtering.  The Apache directory listing puts the
        # timestamp on the SAME table row as the href, not the next line, so the
        # regex extracts it inline.  Filter to files modified after submitted_after.
        logger.warning(
            "Request ID and username unknown — falling back to timestamp filtering. "
            "This may pick up other users' files. Check 'Split archive record fields' "
            "in the log to find the req_id field name."
        )
        # Extract (filename, timestamp) pairs from the same HTML row.
        # Apache listing format: href="name">name</a></td><td ...>DD-Mon-YYYY HH:MM
        zip_names_all = re.findall(r'href="([^"/?][^"]*_part\.zip)"', html)
        if not zip_names_all:
            logger.warning("No *_part.zip entries found in FTP listing at %s", listing_url)
            return []

        file_times: dict[str, datetime] = {}
        for fname in zip_names_all:
            # Find this filename in the HTML and grab the timestamp from the same row.
            pattern_ts = (
                rf'href="{re.escape(fname)}"[^<]*</a>[^\n]*'
                r'(\d{{2}}-\w{{3}}-\d{{4}}\s+\d{{2}}:\d{{2}}|\d{{4}}-\d{{2}}-\d{{2}}\s+\d{{2}}:\d{{2}})'
            )
            m = re.search(pattern_ts, html)
            if m:
                ts_str = m.group(1).strip()
                for fmt in ("%d-%b-%Y %H:%M", "%Y-%m-%d %H:%M"):
                    try:
                        file_times[fname] = datetime.strptime(ts_str, fmt)
                        break
                    except ValueError:
                        pass

        if submitted_after:
            zip_names = [
                z for z in zip_names_all
                if z not in file_times or file_times[z] >= submitted_after
            ]
        else:
            zip_names = zip_names_all

    base = ftp_base.rstrip("/") + "/mseed/"
    pairs = [
        (base + re.sub(r'\.zip$', '.z01', z), base + z)
        for z in zip_names
    ]
    if pairs:
        logger.info("Found %d split archive pair(s) in FTP listing", len(pairs))
    else:
        logger.warning("No split archive pairs matched (req_id=%s, username=%s, cutoff=%s)",
                       req_id, username, submitted_after)
    return pairs


async def fetch_ready_downloads(
    browser: NECISBrowser,
    out_dir: Optional[Path] = None,
    poll_interval: int = 30,
    max_wait: int = 600,
    file_gbn: Optional[str] = None,
    submitted_after: Optional[datetime] = None,
    download_timeout: int = 600,
) -> list[Path]:
    """Poll history API and download all completed files.

    Handles both normal single-file ZIPs (downloadPath populated) and split
    archives (downloadPath empty) by browsing the FTP HTTP directory.

    Parameters
    ----------
    browser          : active NECISBrowser session (must be logged in)
    out_dir          : directory to save zip files (default: cfg.download_dir/zips)
    poll_interval    : seconds between polls (default 30)
    max_wait         : maximum total seconds to wait (default 600 = 10 min)
    file_gbn         : filter by job type ("C"=continuous, "E"=events, None=all)
    submitted_after  : if given, only download records with reqDt >= this time;
                       pass datetime.now() captured just before request_day() to
                       avoid downloading old queued jobs from previous sessions

    Returns
    -------
    List of Path objects for successfully saved files (both .zip and .z01 parts).
    """
    out_dir = out_dir or (browser.cfg.download_dir / "zips")
    out_dir.mkdir(parents=True, exist_ok=True)

    ready_records = await _poll_for_ready(
        browser, poll_interval, max_wait, submitted_after=submitted_after
    )

    if file_gbn:
        ready_records = [r for r in ready_records if r.get("fileGbn") == file_gbn]

    if not ready_records:
        logger.info("No ready downloads found.")
        return []

    session = await _copy_cookies_to_session(browser)
    saved = []

    # --- Normal records: downloadPath is populated ---
    normal_records = [r for r in ready_records if r.get("downloadPath")]
    for record in normal_records:
        ftp_url  = (record.get("ftpUrl") or "").rstrip("/")
        dl_path  = record.get("downloadPath") or ""
        if not ftp_url or not dl_path:
            logger.warning("Incomplete record (no ftpUrl or downloadPath): %s", record)
            continue
        # The API returns an internal filesystem path like /data/ftp/mseed/...
        # but the HTTP server serves it under /mseed/... — strip the /data/ftp prefix.
        if dl_path.startswith("/data/ftp/"):
            dl_path = dl_path[len("/data/ftp"):]
        full_url = ftp_url + dl_path
        path = _download_file(session, full_url, out_dir,
                              download_timeout=download_timeout)
        if path:
            saved.append(path)

    # --- Split archive records: downloadPath is empty ---
    split_records = [r for r in ready_records if not r.get("downloadPath")]
    if split_records:
        logger.info(
            "%d split archive record(s) detected — browsing FTP directory for parts",
            len(split_records),
        )
        # Log all fields so we can confirm (or discover) the req_id field name.
        logger.info("Split archive record fields: %s", split_records[0])

        for record in split_records:
            ftp_base = (record.get("ftpUrl") or "").rstrip("/")
            if not ftp_base:
                continue
            req_id = _extract_req_id(record)
            if req_id:
                logger.info("Using req_id=%s to filter FTP listing", req_id)
            pairs = _find_split_parts_on_ftp(
                session, ftp_base,
                req_id=req_id,
                username=_ftp_username(browser.cfg),
                submitted_after=submitted_after,
            )
            for z01_url, zip_url in pairs:
                z01_path = _download_file(session, z01_url, out_dir,
                                          download_timeout=download_timeout)
                zip_path = _download_file(session, zip_url, out_dir,
                                          download_timeout=download_timeout)
                if z01_path:
                    saved.append(z01_path)
                if zip_path:
                    saved.append(zip_path)

    logger.info("Total files saved: %d", len(saved))
    return saved


async def run_fetch(
    config: NECISConfig,
    out_dir: Optional[Path] = None,
    poll_interval: int = 30,
    max_wait: int = 600,
) -> list[Path]:
    """Convenience runner: open browser, fetch all ready downloads, close."""
    async with NECISBrowser(config) as browser:
        return await fetch_ready_downloads(
            browser, out_dir, poll_interval, max_wait
        )
