# necis-downloader

Automated download of Korean permanent-network seismic waveforms: the KS network from the
[KMA NECIS portal](https://necis.kma.go.kr) (National Earthquake Comprehensive
Information System: continuous data by its download API, event data with Python + Playwright) and the KG network from
[KIGAM Quake](https://quake.kigam.re.kr) (FDSN web services).

> **Status**
> Continuous waveforms ✅ working (KS · KG) &nbsp;·&nbsp;
> Event waveforms ✅ working (KS · KG)

---

## Overview

**Continuous waveforms (KS).** Since 2026-12-10 NECIS serves continuous data through a download
API on its 연속파형자료 page (it replaced the old request queue and FTP packages). Each account has
a personal key; the service answers ZIPs of whole-day miniSEED files and allows 15 GB per account
per day. `download_continuous.py` uses it directly — no browser:

1. **Request** one UTC day in station batches (first-letter patterns `A*` … `Z*`, so new stations
   are included), sensor groups HG, HH and EL
2. **Stage** each batch's ZIP until every batch of the day has arrived
3. **Organize** the miniSEED files into a `YYYY/STA/` tree — only for a complete day, so a day
   stopped by the daily limit or a network error never looks archived; the next run requests only
   its missing batches

**Event waveforms (KS)** still go through the NECIS web pages (Python + Playwright). The KIGAM
KG network (61 operating stations) is fetched from KIGAM Quake's FDSN services with
`--source kigam` in the same two CLIs, into the same file layouts — see
[KG network (KIGAM Quake)](#kg-network-kigam-quake).

---

## Requirements

- Python ≥ 3.9
- Active [KMA NECIS](https://necis.kma.go.kr) account; for continuous data its API key
  (shown on 지진자료 → 연속파형자료 after login, field "인증키")
- For event waveforms: Chromium — installed via `playwright install chromium`
- For the KG network: a Geo Big Data Open Platform open-API key registered for your IP address
  (KIGAM Quake data service), and `mseed2sac` for event SAC output

---

## Installation

```bash
git clone <repository-url>
cd necis-downloader

pip install -r requirements_necis.txt
playwright install chromium          # event waveforms only

cp .env.example .env
# Edit .env — set NECIS_API_KEY (continuous) and NECIS_USER / NECIS_PASS (events)
```

---

## Quick Start

### All stations, one day (same as the daily cron)

```bash
python download_continuous.py --date 2026-01-15 --continuous-dir /data/necis/continuous
```

A whole KS day is ~1,600 files (~12 GB) and takes ~30 min.

### Specific stations

```bash
python download_continuous.py --date 2026-01-15 --stations ADOA,AGSA,ANDB \
    --continuous-dir /data/necis/continuous
```

### Date range (history backfill)

```bash
nohup ./archive_necis.sh 2026-01-01 2026-01-31 >> logs/archive_necis.log 2>&1 &
```

Skips days already archived and stops at the first day NECIS refuses (the 15 GB daily limit holds
~1.3 whole days, and the daily cron shares it); run it again the next day to continue.

### Daily cron job

```bash
crontab -e
# Add (runs at 01:00 KST every day):
0 1 * * * /path/to/necis-downloader/run_daily.sh >> /var/log/necis.log 2>&1
```

`run_daily.sh` fetches the first day missing from the archive, never one of the last two days (NECIS
may not have them yet), so after an outage it catches up one day per run. It holds
`logs/necis_continuous.lock` while it runs, so a manual run and the cron job never request the same
day twice (the cron job waits up to 6 h for the other run to finish).

---

## Output Layout

```
data/necis/continuous/
  2026/
    ADOA/
      KS.ADOA.HGZ.2026.015.00.00.00   ← miniSEED, no file extension
      KS.ADOA.HGN.2026.015.00.00.00
      KS.ADOA.HGE.2026.015.00.00.00
    BAU/
      KS.BAU.ELZ.2026.015.00.00.00
      KS.BAU.ELZ.2026.015.08.13.48    ← a recording break starts a second file
      ...
  RESP/                               ← instrument responses, if NECIS includes them
```

Filename pattern: `NET.STA.CHA.YYYY.DDD.HH.MM.SS` (NECIS's own names; the files are byte-identical to
those the old request queue delivered).

---

## Configuration

Read from `.env` (copy `.env.example` → `.env`):

| Variable | Required | Default | Description |
|---|---|---|---|
| `NECIS_API_KEY` | ✅ continuous | — | Personal key from the 연속파형자료 page |
| `NECIS_USER` | ✅ events | — | Login e-mail or username |
| `NECIS_PASS` | ✅ events | — | Password |
| `NECIS_HEADLESS` | — | `1` | Set to `0` to watch the browser window (events) |
| `NECIS_DOWNLOAD_DIR` | — | `data/necis` | Intermediate zip root (events) |

Shell environment variables for `run_daily.sh` and `archive_necis.sh`:

| Variable | Default | Description |
|---|---|---|
| `CONTINUOUS_DIR` | `data/necis/continuous` | Organized output root |

---

## Channel Selection

`--sensor-groups` (default `HG,HH,EL`: strong-motion, broadband, low-frequency) and the components of
`--channels` (by last letter; default Z, N, E) give the channel codes requested, e.g. `HGZ,HGN,HGE,…`.
Each station returns the groups it records.

---

## How It Works

```
download_continuous.py  (--source necis, the default)
  └─ necis/dataselect.py, for each day:
       ├─ for each station batch (A* … Z*, or --stations in URL-sized batches):
       │    ├─ GET …/fdsnws/dataselect/1/checkQuota.do   → {"status": "OK"} or a refusal
       │    └─ GET …/fdsnws/dataselect/1/query.do        → ZIP (204 = no data), into staging
       └─ all batches in: extract → organize into YYYY/STA/ → remove the staging folder
```

---

## `download_continuous.py` Options

```
--date YYYY-MM-DD       Single day (overrides --start/--end)
--start / --end         Date range (default: yesterday)
--stations STA1,STA2    Station codes; omit to request every station
--station-csv PATH      Load station list from CSV
--network KS            Network (default: KS)
--channels HHZ,HHN,HHE  Components, by last letter (default: Z, N, E)
--sensor-groups HG,HH,EL  Sensor groups (default: HG,HH,EL)
--continuous-dir PATH   Organized output root
--staging-dir PATH      Where a day's batches wait (default: <continuous-dir>/../continuous_staging)
```

The request-queue options of earlier versions (`--fetch`, `--fetch-only`, `--poll-interval`,
`--max-wait`, `--batch-size`, …) are accepted and ignored.

---

## Event Waveforms

`download_events.py` downloads event waveforms from the NECIS earthquake catalog
page and organizes them to match the `kma_waveforms` directory layout used in
KMA seismological workflows.

### Catalog formats

**Jangsung / split-column format (KST times):**
```
Year,Month,Day,Hour,Minute,Second,Latitude,Longitude,Depth,Magnitude
2023,5,26,20,39,54,35.46,126.81,8,1.1
```
Times are interpreted as KST and converted to UTC automatically.

**KMA catalog format (UTC datetime):**
```
datetime,event_id,...
2016-01-01 17:27:10,201601_0001,...
```

**The NECIS event list itself:** `fetch_event_catalog.py` saves the list behind
NECIS's event page as one CSV with KST and UTC times, checked against the server's
own event counts year by year:
```bash
python fetch_event_catalog.py                    # domestic events, 1978 to today
python fetch_event_catalog.py --foreign          # the foreign list instead
```
Output: `data/necis/catalog/necis_events_<domestic|foreign>_<first>_<last>.csv`.

### Usage

```bash
# Jangsung-style catalog, all events
python download_events.py \
    --catalog event_catalog.csv

# KMA catalog, date/magnitude filter, acceleration only
python download_events.py \
    --catalog meta/catalog_KMA_20160101-20260203.csv \
    --start 2024-01-01 --end 2024-12-31 \
    --min-mag 2.0 \
    --data-type a

# Velocity only, skip SAC conversion
python download_events.py \
    --catalog event_catalog.csv \
    --data-type v --no-convert-sac
```

For NECIS, `--stations` and `--pre`/`--post` have no effect — NECIS event ZIPs include
all available KS stations with the server's default time window. With `--source kigam`
they select the KG stations and the window (default −240 s … +360 s, about what NECIS
event files cover).

### Output layout

```
data/necis/events/
  20230526113954/            ← UTC origin time (YYYYMMDDHHmmss)
    2023002939.a/            ← NECIS ID + .a (acceleration)
      MSEED/
        KS.ADOA.HGE.2023.146.11.39.54
        KS.ADOA.HGZ.2023.146.11.39.54
        ...
      SAC/
        BG/  KS.ADOA..BGE.D.2023.146....SAC
        HG/  KS.ADOA..HGE.D.2023.146....SAC
    2023002939.v/            ← same NECIS ID + .v (velocity)
      MSEED/  ...
      SAC/  BH/  HH/  ...
```

The outer directory name is the UTC origin time; the inner name is the NECIS
internal event ID (e.g. `2023002939`) with `.a` or `.v` suffix. SAC files are
sorted into band sub-directories (`BG/`, `HG/`, `HH/`, …) matching the standard
`kma_waveforms` layout.

### `download_events.py` options

```
--source {necis,kigam,both}  KS from NECIS, KG from KIGAM, or both (default: necis)
--catalog PATH          Path to event catalog CSV (required)
--start YYYY-MM-DD      Filter by UTC origin time (≥)
--end   YYYY-MM-DD      Filter by UTC origin time (≤)
--min-mag FLOAT         Skip events below this magnitude (default: 0)
--data-type {a,v,both}  Acceleration, velocity, or both (default: both)
--convert-sac           Convert miniSEED → SAC via mseed2sac (default: on)
--no-convert-sac        Skip SAC conversion
--output-dir PATH       Organized output root (default: data/necis/events)
--poll-interval SEC     Seconds between download queue polls (default: 30)
--max-wait SEC          Max wait per download job (default: 600)
--pre / --post SEC      KIGAM window around the origin (default: 240 / 360)
--channel-groups LIST   KIGAM sensor groups (default: HH?,HG?,EL?,HA?)
```

---

## KG network (KIGAM Quake)

[KIGAM Quake](https://quake.kigam.re.kr) serves the KIGAM Seismic Network (KG) through
standard FDSN `station` and `dataselect` services, 2013 to about three days ago, with no
daily quota. It has no `event` service, so event waveforms are cut from the continuous
stream around the catalog origins. NECIS carries only KS; adding `--source kigam` gives
both Korean permanent networks.

**Access.** The Geo Big Data Open Platform open-API key goes in the `X-Open-Api-Token`
header. KIGAM accepts it only from the IP addresses registered with the key; requests from
any other address get `401 Authentication failed (SSO result: 400)`. On an unregistered
machine, route through a registered one:

| Variable | Default | Description |
|---|---|---|
| `KIGAM_TOKEN` | — | Open-API key (or put it in `KIGAM_TOKEN_FILE`) |
| `KIGAM_TOKEN_FILE` | `~/.config/kigam/openapi_token` | Key file; must be `chmod 600` |
| `KIGAM_SSH_TUNNEL` | — | `user@host`: open an SSH SOCKS tunnel to a registered host for the run |
| `KIGAM_PROXY` | — | `socks5h://host:port`: use an existing proxy instead |

**Channels.** By default every 100-sps sensor group is fetched: `HH?` (broadband), `EL?`
(short period), `HG?` and `HA?` (two different accelerometers). The 20-sps `BH?`, `BG?`,
`SL?`, `BA?` are decimated copies of these and are skipped (`--channel-groups` to change).
Location codes are blank for every KG channel.

**Continuous.** One request per station, sensor group and UTC day; one file per channel
and day, written in the same naming as the NECIS KS tree:

```bash
# every missing day since 2024-11-01, up to today - 4 days (KIGAM runs ~3 days behind)
python download_continuous.py --source kigam --start 2024-11-01
python download_continuous.py --source kigam --start 2024-11-01 --dry-run   # plan only
python download_continuous.py --source kigam --start 2024-11-01 --verify    # missing days

data/kigam/continuous/
  2026/MUN/KG.MUN.HHZ.2026.152.00.00.00     ← HH.MM.SS = first sample of the day file
  _manifest/fetch_log.csv                    ← one row per request result (ok / nodata / error)
```

Days already on disk are skipped, so a re-run continues where the last one stopped and
retries errors. A channel-day that returned no data is asked again on later runs until a
request made at least 30 days after the day still finds nothing. `run_daily_kigam.sh` is
the cron wrapper (08:00 KST; it fetches all missing days at once — there is no quota).
Checked against an independent copy: 36 channel-days of 7 stations (HH, HG, EL) are
identical sample for sample.

**Events.** `--source kigam` (or `both`) writes next to the NECIS folders of the same
event, so readers that glob `*.v/SAC/HH/*` pick up KS and KG alike:

```
data/necis/events/
  20260927022844/
    2026009255.v/   2026009255.a/            ← NECIS (KS)
    KIGAM.v/  MSEED/  SAC/HH/  SAC/EL/        ← KIGAM (KG velocity)
    KIGAM.a/  MSEED/  SAC/HG/  SAC/HA/        ← KIGAM (KG acceleration)
  RESP/KIGAM_KG_<YYYYMMDD>.xml                ← KG StationXML with responses
```

---

## Project Structure

```
necis-downloader/
├── necis/                    Python package
│   ├── __init__.py           Public API surface
│   ├── config.py             NECISConfig — credentials and paths
│   ├── browser.py            Playwright browser client (login, navigation)
│   ├── dataselect.py         Continuous waveforms through NECIS's download API (since 2026-12-10)
│   ├── continuous.py         Request page NECIS removed on 2026-12-10 (no longer used)
│   ├── fetch_downloads.py    History API polling + HTTP download (event waveforms)
│   ├── utils.py              Zip extraction, miniSEED organization
│   ├── events.py             Event waveform pipeline
│   └── kigam.py              KIGAM Quake (KG) client, continuous and event download
├── download_continuous.py    CLI: continuous waveforms (--source necis | kigam)
├── download_events.py        CLI: event waveforms (--source necis | kigam | both)
├── fetch_event_catalog.py    The NECIS event list (1978 onward) as one CSV
├── discover_necis.py         Browser inspection / API capture tool
├── archive_necis.sh          History backfill for a date range (skips archived days)
├── run_daily.sh              Cron wrapper (first missing day, all stations, 01:00 KST)
├── run_daily_kigam.sh        Cron wrapper for KG (every missing day, 08:00 KST)
├── 01.Test_pipeline.ipynb    Interactive test notebook
├── requirements_necis.txt    Python dependencies
├── pyproject.toml            Package metadata
├── .env.example              Credential template
└── docs/
    └── guide.md              Detailed usage guide and troubleshooting
```

---

## Limitations

- **Daily limit:** NECIS allows 15 GB per account per day; a whole KS day is ~12 GB, so about
  1.3 days fit in a day, and the daily cron and any backfill share the allowance. A day stopped by
  the limit keeps its finished batches and continues on the next run.
- **Speed:** ~8 MB/s from moho (2026-12); a whole KS day takes ~30 min.
- **Versions up to 1.1.1** used the continuous request page NECIS removed on 2026-12-10; they no
  longer download continuous data. Event downloads are unaffected.
- Requires an active NECIS account (KMA employee or registered researcher).
- **KIGAM:** the key works only from its registered IP addresses (use `KIGAM_SSH_TUNNEL`
  or `KIGAM_PROXY` elsewhere). Data appear about three days late. Eight concurrent
  requests are refused with HTTP 400 (four are fine); the client retries 400 and uses
  two at a time by default.

---

## License

[MIT](LICENSE)
