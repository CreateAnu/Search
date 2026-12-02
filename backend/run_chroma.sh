#!/usr/bin/env bash
# Starts the standalone Chroma server this app connects to (see AGENTS.md
# Sec.1/Sec.4 — the API and every scripts/*.py CLI talk to this over HTTP,
# never an embedded PersistentClient).
#
# Usage:
#   ./run_chroma.sh              # host/port/data-dir from .env (or their defaults)
#   CHROMA_PORT=9000 ./run_chroma.sh
#
# Leave this running in its own terminal (or use docker-compose.yml
# instead) before starting `python server.py` or any `python scripts/*.py`.
set -euo pipefail
cd "$(dirname "$0")"

# Pull CHROMA_HOST / CHROMA_PORT / SEARCH_CHROMA_PATH out of .env if
# present, without requiring python-dotenv or sourcing arbitrary shell.
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source <(grep -E '^(CHROMA_HOST|CHROMA_PORT|SEARCH_CHROMA_PATH)=' .env || true)
  set +a
fi

HOST="${CHROMA_HOST:-localhost}"
PORT="${CHROMA_PORT:-8000}"
DATA_DIR="${SEARCH_CHROMA_PATH:-./chroma_data}"

mkdir -p "$DATA_DIR"
echo "[run_chroma] serving Chroma at http://${HOST}:${PORT}, data -> ${DATA_DIR}"

if command -v chroma >/dev/null 2>&1; then
  exec chroma run --host "$HOST" --port "$PORT" --path "$DATA_DIR"
else
  # `chroma` not on PATH (pip installs it into a Scripts/bin folder that
  # isn't always on PATH) - fall back to invoking the same entry point
  # directly via python, which only needs `python` itself on PATH.
  exec python3 -c "import sys; sys.argv=['chroma','run','--host','$HOST','--port','$PORT','--path','$DATA_DIR']; from chromadb.cli.cli import app; app()"
fi
