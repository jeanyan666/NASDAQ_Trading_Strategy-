#!/usr/bin/env bash
set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Auto-detect Python with pandas/numpy/requests installed (portable across Mac/Linux)
PY_BIN=""
for cand in "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" "python3" "python"; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import pandas, numpy, requests" >/dev/null 2>&1; then
      PY_BIN="$cand"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "Error: No Python with pandas/numpy/requests found. Run: pip3 install -r requirements.txt"
  exit 1
fi

PORT="${1:-8788}"
echo "Using Python: $PY_BIN"
echo "Starting Nasdaq ETF Workbench (v3.0) at http://127.0.0.1:${PORT} ..."
exec "$PY_BIN" server.py --port "$PORT"
