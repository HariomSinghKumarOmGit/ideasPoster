#!/bin/bash
# Runs scraper_1 (Education & Geopolitics) independently with its own log file.
# Usage: ./Run_Scraper_1.command [pipeline|scrape]
set -u
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
mkdir -p logs

PROFILE="scraper_1"
MODE="${1:-pipeline}"
PY="$SCRIPT_DIR/.venv/bin/python3"
if [ ! -x "$PY" ]; then
  echo "Error: Virtual environment missing at $PY"
  exit 1
fi

echo "=================================================="
echo "Running $PROFILE ($MODE)"
echo "Log: $SCRIPT_DIR/logs/${MODE}_${PROFILE}.log"
echo "=================================================="

if [ "$MODE" = "scrape" ]; then
  /usr/bin/caffeinate -dims "$PY" "$SCRIPT_DIR/idea_scraper.py" --scrape --profile "$PROFILE" 2>&1 | tee -a "$SCRIPT_DIR/logs/scrape_${PROFILE}.log"
  rc=${PIPESTATUS[0]}
else
  /usr/bin/caffeinate -dims "$PY" "$SCRIPT_DIR/pipeline_runner.py" --profile "$PROFILE" --auto-pilot
  rc=$?
fi

echo ""
echo "[$PROFILE] Finished with exit code $rc."
exit $rc
