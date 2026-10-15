#!/bin/bash
# run_daily_kigam.sh — Daily KG (KIGAM Quake) continuous waveform download (cron wrapper).
#
# Fetches every station-group-day still missing from KIGAM_START up to today (UTC) minus
# KIGAM_LAG_DAYS. KIGAM has no daily quota, so a run catches up all missing days at once
# (unlike the NECIS cron, which is limited to one day per run). Days already on disk are
# skipped; a day that returned no data is asked again on later runs until it is 30 days old.
#
# KIGAM publishes about 3 days behind, so the newest day fetched is today - 4 (KIGAM_LAG_DAYS).
# A run that is still going (the first backfill takes ~2 days) makes later runs exit at once.
#
# Cron entry (8 AM KST every day, after the NECIS run):
#   0 8 * * * /home/msseo/works/Claude/run_daily_kigam.sh >> /home/msseo/works/Claude/logs/kigam.log 2>&1
#
# Env (set in .env or shell):
#   KIGAM_TOKEN or KIGAM_TOKEN_FILE   open-API key (default file ~/.config/kigam/openapi_token)
#   KIGAM_SSH_TUNNEL=user@host        needed when this machine's IP is not registered with KIGAM
#   KIGAM_CONTINUOUS_DIR              output root (default: data/kigam/continuous)
#   KIGAM_START                       first day of the archive (default: 2024-11-01, the day after
#                                     MARA's KG archive ends)
#   KIGAM_JOBS                        concurrent requests (default 2; KIGAM refuses 8)

set -uo pipefail
cd "$(dirname "$0")"
# shellcheck disable=SC1091
source .env 2>/dev/null || true

export PATH="/home/msseo/miniforge3/bin:/home/msseo/bin:$PATH"
PYTHON=/home/msseo/miniforge3/envs/pipeline/bin/python
KIGAM_CONTINUOUS_DIR="${KIGAM_CONTINUOUS_DIR:-/home/msseo/works/Claude/data/kigam/continuous}"
KIGAM_START="${KIGAM_START:-2024-11-01}"
KIGAM_LAG_DAYS="${KIGAM_LAG_DAYS:-4}"
KIGAM_JOBS="${KIGAM_JOBS:-2}"

mkdir -p logs
exec 9>logs/run_daily_kigam.lock
if ! flock -n 9; then
    echo "=== $(date '+%Y-%m-%d %H:%M:%S') previous KIGAM run still going — skipping ==="
    exit 0
fi

echo "=== $(date '+%Y-%m-%d %H:%M:%S') KIGAM KG download $KIGAM_START .. today-${KIGAM_LAG_DAYS}d ==="
"$PYTHON" download_continuous.py \
    --source         kigam \
    --start          "$KIGAM_START" \
    --lag-days       "$KIGAM_LAG_DAYS" \
    --jobs           "$KIGAM_JOBS" \
    --continuous-dir "$KIGAM_CONTINUOUS_DIR"
rc=$?
echo "=== $(date '+%Y-%m-%d %H:%M:%S') Done (rc=$rc) ==="
exit $rc
