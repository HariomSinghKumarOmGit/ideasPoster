#!/bin/bash
# Stops the detached AutoHub UI Server cleanly
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$SCRIPT_DIR/logs/ui_server.pid"

if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE")"
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    rm -f "$PID_FILE"
    echo "Stopped AutoHub UI Server (PID $PID)."
    exit 0
  fi
  rm -f "$PID_FILE"
fi

PIDS="$(lsof -t -i :8765 -sTCP:LISTEN 2>/dev/null)"
if [ -n "$PIDS" ]; then
  kill $PIDS
  echo "Stopped AutoHub UI Server ($PIDS)."
else
  echo "AutoHub UI Server is not running."
fi
