#!/bin/bash
# Double-click launcher for YT Studio Bot UI on macOS
cd "/Users/hariomsingh/Desktop/costome thumbnial/yt-studio-bot"

if lsof -i :8765 -sTCP:LISTEN >/dev/null 2>&1; then
  open "http://127.0.0.1:8765"
  echo "YT Studio Bot UI is already running at http://127.0.0.1:8765"
else
  /opt/anaconda3/bin/python3 ui_server.py
fi
