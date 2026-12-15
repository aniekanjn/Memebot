#!/usr/bin/env bash
# Mac: right-click > Open.  Android (Termux), Linux or a server: bash start.command
cd "$(dirname "$0")" || exit 1

pause() { read -r -p "Press Enter to continue..." _; }
open_url() { (termux-open-url "$1" || open "$1" || xdg-open "$1") >/dev/null 2>&1; }

# ---- Find Python 3.9+ (no extra packages needed) ----
PY=""
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 &&
     "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
    PY="$candidate"; break
  fi
done
if [ -z "$PY" ]; then
  if command -v pkg >/dev/null 2>&1; then
    echo "Installing Python (one time)..."
    pkg install -y python && PY=python
  fi
fi
if [ -z "$PY" ]; then
  echo "Python 3.9 or newer is not installed."
  echo "Opening the download page. Install it, then open start.command again."
  open_url "https://www.python.org/downloads/"
  pause; exit 1
fi

[ -f .env ] || cp .env.example .env
APP_URL="http://127.0.0.1:8080"

edit_settings() {
  if command -v open >/dev/null 2>&1 && [ "$(uname)" = "Darwin" ]; then open -e .env
  elif command -v nano >/dev/null 2>&1; then nano .env
  else ${EDITOR:-vi} .env; fi
}

# ---- Menu ----
while true; do
  clear
  echo "=========================================="
  echo "  MEME COIN BOT  (paper trading - fake money)"
  echo "=========================================="
  echo
  echo "  1. Start the bot and open the app"
  echo "  2. Open the app (if the bot is already running)"
  echo "  3. Show my results here"
  echo "  4. Quit"
  echo
  read -r -p "Type a number and press Enter: " choice || exit 0
  case "$choice" in
    1) clear
       echo "The bot is running. The app opens in your browser in a few seconds."
       echo "If it doesn't, open this address in Chrome:  $APP_URL"
       echo "Leave this window running. Press Ctrl+C to stop the bot."
       command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock
       ( sleep 4; open_url "$APP_URL" ) &
       echo
       trap 'echo; echo "Stopped."' INT
       "$PY" bot.py
       trap - INT
       command -v termux-wake-unlock >/dev/null 2>&1 && termux-wake-unlock
       pause ;;
    2) open_url "$APP_URL"; echo "Opening $APP_URL"; sleep 1 ;;
    3) clear; "$PY" report.py; echo; pause ;;
    4) exit 0 ;;
    s|S) edit_settings ;;
  esac
done
