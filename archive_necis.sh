#!/bin/bash
# archive_necis.sh — KS continuous waveforms from NECIS for a range of days (history backfill).
#
# One whole day per download_continuous.py call (NECIS's download API, necis/dataselect.py). Days that
# already have at least MIN_FILES files in the archive are skipped. NECIS allows 15 GB per account per
# day (a whole KS day is ~12 GB), and this allowance is shared with the 01:00 cron (run_daily.sh), so a
# range stops at the first day NECIS refuses; run the script again the next day and it continues where
# it stopped (the finished station batches of an interrupted day are kept and not requested again).
#
# Usage:
#   nohup ./archive_necis.sh 2026-01-01 2026-01-31 >> logs/archive_necis.log 2>&1 &
#   tail -f logs/archive_necis.log
#
# Env overrides:
#   CONTINUOUS_DIR   output root (default: …/data/necis/continuous)
#   MIN_FILES        a day with at least this many files counts as archived (default 1000)
#   NECIS_API_KEY    loaded from .env

set -uo pipefail
cd "$(dirname "$0")"
# shellcheck disable=SC1091
source .env 2>/dev/null || true

START="${1:?usage: archive_necis.sh START END (YYYY-MM-DD)}"
END="${2:?usage: archive_necis.sh START END (YYYY-MM-DD)}"
CONTINUOUS_DIR="${CONTINUOUS_DIR:-/home/msseo/works/Claude/data/necis/continuous}"
MIN_FILES="${MIN_FILES:-1000}"
PYTHON=/home/msseo/miniforge3/envs/pipeline/bin/python

mkdir -p logs
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*"; }

# The same lock as run_daily.sh: never two NECIS continuous downloads at once.
exec 9>logs/necis_continuous.lock
flock -n 9 || { log "Another NECIS continuous download holds logs/necis_continuous.lock — not starting"; exit 1; }

log "Archive range $START → $END → $CONTINUOUS_DIR"
DAY="$START"
while [[ ! "$DAY" > "$END" ]]; do
    YEAR=$(date -d "$DAY" +%Y); DOY=$(date -d "$DAY" +%j)
    N=$(compgen -G "$CONTINUOUS_DIR/$YEAR/*/*.$YEAR.$DOY.*" | wc -l)
    if (( N >= MIN_FILES )); then
        log "$DAY already archived ($N files) — skipping"
    else
        log "$DAY: downloading ($N files so far)"
        if ! "$PYTHON" download_continuous.py --date "$DAY" --continuous-dir "$CONTINUOUS_DIR"; then
            log "$DAY not complete (daily allowance used, or an error above) — stopping; run again to continue"
            exit 1
        fi
    fi
    DAY=$(date -d "$DAY + 1 day" +%Y-%m-%d)
done
log "Archive range complete: $START → $END"
