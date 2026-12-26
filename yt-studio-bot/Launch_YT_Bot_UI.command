#!/bin/bash
# Double-click launcher for YT Studio Bot UI on macOS (runs detached so closing Terminal keeps everything running)
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"
mkdir -p logs

if lsof -i :8765 -sTCP:LISTEN >/dev/null 2>&1; then
  open "http://127.0.0.1:8765"
  echo "YT Studio Bot UI is already running at http://127.0.0.1:8765"
  exit 0
fi

PY="$SCRIPT_DIR/.venv/bin/python3"
if [ ! -x "$PY" ]; then
  echo "Error: Virtual environment missing at $PY"
  echo "Create it with: /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 -m venv \"$SCRIPT_DIR/.venv\" && \"$PY\" -m pip install -r \"$SCRIPT_DIR/requirements.txt\""
  exit 1
fi

nohup "$PY" "$SCRIPT_DIR/ui_server.py" --no-browser > "$SCRIPT_DIR/logs/ui_server.log" 2>&1 < /dev/null &

for i in $(seq 1 25); do
  if lsof -i :8765 -sTCP:LISTEN >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done

open "http://127.0.0.1:8765"
echo "AutoHub UI started in background (safe to close this Terminal window)."
