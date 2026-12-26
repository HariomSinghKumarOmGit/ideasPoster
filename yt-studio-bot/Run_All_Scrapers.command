#!/bin/bash
# Launches ALL scraper profiles simultaneously in parallel with separate log files.
# If multiple AI Chrome profiles are enabled, they run in parallel; if only 1 is enabled,
# they automatically queue on the profile lock instead of crashing with SingletonLock.
# Usage: ./Run_All_Scrapers.command [pipeline|scrape]
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
mkdir -p logs

MODE="${1:-pipeline}"
PY="$SCRIPT_DIR/.venv/bin/python3"
if [ ! -x "$PY" ]; then
  echo "Error: Virtual environment missing at $PY"
  exit 1
fi

PROFILES=$("$PY" -c "
import json
cfg = json.load(open('idea_profiles.json', encoding='utf-8'))
for k in sorted(cfg.get('profiles', {}).keys()):
    print(k)
")

if [ -z "$PROFILES" ]; then
  echo "No scraper profiles found in idea_profiles.json."
  exit 1
fi

echo "=================================================="
echo "Starting ALL scrapers simultaneously ($MODE mode)"
echo "=================================================="

PIDS=()
NAMES=()
for PROFILE in $PROFILES; do
  LOG_FILE="$SCRIPT_DIR/logs/${MODE}_${PROFILE}.log"
  PID_FILE="$SCRIPT_DIR/logs/${PROFILE}.pid"
  echo "Launching $PROFILE -> $LOG_FILE"
  if [ "$MODE" = "scrape" ]; then
    nohup /usr/bin/caffeinate -dims "$PY" "$SCRIPT_DIR/idea_scraper.py" --scrape --profile "$PROFILE" > "$LOG_FILE" 2>&1 < /dev/null &
  else
    nohup /usr/bin/caffeinate -dims "$PY" "$SCRIPT_DIR/pipeline_runner.py" --profile "$PROFILE" --auto-pilot > "$SCRIPT_DIR/logs/launcher_${PROFILE}.log" 2>&1 < /dev/null &
  fi
  PID=$!
  echo "$PID" > "$PID_FILE"
  PIDS+=("$PID")
  NAMES+=("$PROFILE")
done

echo ""
echo "All scrapers running in parallel! Waiting for completion (safe to close — logs stay updated)..."
echo ""

EXIT_ANY=0
for i in "${!PIDS[@]}"; do
  PID="${PIDS[$i]}"
  NAME="${NAMES[$i]}"
  wait "$PID"
  RC=$?
  rm -f "$SCRIPT_DIR/logs/${NAME}.pid"
  if [ "$RC" -eq 0 ]; then
    echo "[$NAME] DONE (exit 0)"
  else
    echo "[$NAME] FAILED (exit $RC) — check logs/${MODE}_${NAME}.log"
    EXIT_ANY=1
  fi
done

echo ""
echo "=================================================="
echo "All scrapers finished (overall exit $EXIT_ANY)."
echo "=================================================="
exit $EXIT_ANY
