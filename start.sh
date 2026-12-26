#!/usr/bin/env bash
# Installs what the dashboard needs, starts it, and opens it in the browser. Ctrl-C stops it.
# To use another port: PORT=9000 ./start.sh
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8765}"
URL="http://127.0.0.1:$PORT"

ready() { curl -sf -m 2 "$URL/api/status" 2>/dev/null | grep -q '"authenticated"'; }

show() {
  if command -v open >/dev/null 2>&1; then open "$URL"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL"
  else echo "Open $URL"; fi
}

if ready; then
  echo "Already running at $URL"
  show
  exit 0
fi

if [ ! -x .venv/bin/python ]; then python3 -m venv .venv; fi
.venv/bin/pip install -q --disable-pip-version-check -r requirements.txt

# Open the page once the server answers. Gives up if the server (which takes over this process) exits.
(
  while kill -0 $$ 2>/dev/null; do
    if ready; then show; break; fi
    sleep 0.3
  done
) &

exec .venv/bin/python server.py --port "$PORT"
