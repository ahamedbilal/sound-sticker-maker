#!/usr/bin/env bash
# Sound Sticker Maker launcher — sets everything up on first run.
#   ./run.sh          → this computer only  (http://127.0.0.1:5000)
#   ./run.sh --phone  → also reachable from your phone on the same Wi-Fi
set -e
cd "$(dirname "$0")"
PORT="${PORT:-5000}"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi
.venv/bin/pip install -q -U yt-dlp   # YouTube/TikTok change often; keep yt-dlp fresh
[ -d wa/node_modules ] || (cd wa && npm install --no-fund --no-audit --omit=dev)

# WhatsApp sender (Baileys). Stopped automatically when this script exits.
node wa/server.js &
WA_PID=$!
trap 'kill $WA_PID 2>/dev/null' EXIT INT TERM

if [ "$1" = "--phone" ]; then
  export HOST=0.0.0.0
  WSL_IP=$(hostname -I | awk '{print $1}')
  WIN_IP=$(ipconfig.exe 2>/dev/null | tr -d '\r' | awk '/Wireless LAN adapter Wi-Fi:/{f=1} f&&/IPv4/{print $NF; exit}')
  cat <<MSG

  ── Open on your phone (same Wi-Fi):  http://${WIN_IP:-<your-PC-Wi-Fi-IP>}:$PORT

  If it can't connect (e.g. after a reboot), run in an ADMIN PowerShell:
    netsh interface portproxy add v4tov4 listenport=$PORT listenaddress=0.0.0.0 connectport=$PORT connectaddress=$WSL_IP

MSG
fi
.venv/bin/python app.py
