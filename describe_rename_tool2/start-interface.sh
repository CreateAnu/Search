#!/bin/sh
# Opens the point-and-click page for describe_rename (macOS / Linux). Uses a .venv / venv next to this folder if present.
cd "$(dirname "$0")" || exit 1
PY=python3
for d in .venv venv ../.venv ../venv; do
  if [ -x "$d/bin/python" ]; then PY="$d/bin/python"; break; fi
done
echo "Using Python: $PY"
"$PY" -c "import loguru" 2>/dev/null || "$PY" -m pip install --quiet loguru pillow tomli
exec "$PY" describe_rename.py --ui
