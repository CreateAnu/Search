@echo off
REM Starts the standalone Chroma server this app connects to (see AGENTS.md
REM Sec.1/Sec.4 - the API and every scripts\*.py CLI talk to this over HTTP,
REM never an embedded PersistentClient).
REM
REM Usage (from the backend\ folder, in its own terminal window - leave it
REM running):
REM   run_chroma.bat
REM
REM Invokes Chroma's CLI via `python -c ...` instead of the `chroma`
REM command directly - pip installs `chroma.exe` into Python's Scripts
REM folder, which isn't always on PATH (this is why "'chroma' is not
REM recognized" happens even though `pip install chromadb` succeeded).
REM This only needs `python` itself on PATH, same as `python server.py`
REM already requires.
REM
REM Reads CHROMA_HOST / CHROMA_PORT / SEARCH_CHROMA_PATH from .env if
REM present, otherwise falls back to localhost:8000 / .\chroma_data - same
REM defaults as run_chroma.sh / config.py.
setlocal enabledelayedexpansion

set "CHROMA_HOST=localhost"
set "CHROMA_PORT=8000"
set "SEARCH_CHROMA_PATH=.\chroma_data"

if exist .env (
  for /f "usebackq tokens=1,2 delims==" %%A in (`findstr /r "^CHROMA_HOST= ^CHROMA_PORT= ^SEARCH_CHROMA_PATH=" .env`) do (
    set "%%A=%%B"
  )
)

if not exist "%SEARCH_CHROMA_PATH%" mkdir "%SEARCH_CHROMA_PATH%"

echo [run_chroma] serving Chroma at http://%CHROMA_HOST%:%CHROMA_PORT%, data -^> %SEARCH_CHROMA_PATH%
python -c "import sys; sys.argv=['chroma','run','--host','%CHROMA_HOST%','--port','%CHROMA_PORT%','--path','%SEARCH_CHROMA_PATH%']; from chromadb.cli.cli import app; app()"
