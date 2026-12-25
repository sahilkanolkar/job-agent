#!/usr/bin/env bash
# Daily job-agent run: collect -> feeds -> triage -> score -> dashboard -> notify.
set -uo pipefail
cd "$(dirname "$0")/.."
LOG_DIR="$HOME/.local/state/job-agent"; mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/daily-$(date +%F).log"
failed=()
step() { echo "--- $*" >> "$LOG"; uv run python "$@" >> "$LOG" 2>&1 || failed+=("$(basename "$1" .py)"); }
notify() { local id; id=$(kdeconnect-cli -a --id-only 2>/dev/null | head -1)
           [ -n "$id" ] && kdeconnect-cli -d "$id" --ping-msg "$1" >/dev/null 2>&1; }

echo "=== $(date)" >> "$LOG"
step src/job_agent/ingest.py
step src/job_agent/ats.py
step src/job_agent/triage.py run
step src/job_agent/score.py run
msg=$(uv run python src/job_agent/digest.py 2>>"$LOG" | tee -a "$LOG" | sed -n 's/^Notify: //p')

git -C "$HOME/Documents/Projects/career-data" add -A >> "$LOG" 2>&1
git -C "$HOME/Documents/Projects/career-data" commit -q -m "Daily run $(date +%F)" >> "$LOG" 2>&1
git -C "$HOME/Documents/Projects/career-data" push -q >> "$LOG" 2>&1 || failed+=("backup")

if [ ${#failed[@]} -gt 0 ]; then
  notify "Job agent: ${failed[*]} failed. Check $LOG"
elif [ -n "$msg" ] && [ "$msg" != "(nothing new)" ]; then
  notify "Job agent: $msg"
fi
exit 0
