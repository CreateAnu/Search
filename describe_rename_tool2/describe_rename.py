#!/usr/bin/env python3
"""
describe_rename.py - describe images on Google Drive (through rclone) and write the
description into each file's Drive "Description" field (or rename the file).

QUICK START (no typing: double-click Start-Interface.bat, or run  python describe_rename.py --ui  - a page opens in your browser)
  1. Copy settings.example.toml to settings.toml and list your folders in it
     (or just run the script and paste a folder link when it asks).
  2. python describe_rename.py
     It previews a batch, shows you what it would write, asks, writes exactly that,
     and goes on to the next batch. Stop any time: finished work is saved.

Most things need no typing at all - the script works them out:
  * the Google Drive remote       (the only one rclone has)
  * the model server              (llama.cpp's llama-server if running, else Ollama)
  * the Ollama model              (a vision model you already have installed)
  * where progress is kept        (a fixed folder next to settings.toml)
  * download parallelism, retrying earlier failures, picking up context.md
Everything else has a default you can change ONCE in settings.toml.
Precedence: command-line flag > settings.toml > built-in default.

THE FEW FLAGS YOU MAY WANT
  python describe_rename.py                       all folders in settings.toml
  python describe_rename.py --folder-id ID        just one folder (an ID or a Drive link)
  python describe_rename.py gdrive:Photos         a plain rclone path
  python describe_rename.py --note "Jaipur wedding, Feb 2024"
                                                  a fact for the model about these photos
  python describe_rename.py --dry-run             look only; nothing is written
  python describe_rename.py --yes                 don't ask; do every batch until done
  python describe_rename.py -q / -v               less / more on screen (logs always have all)

WHAT HAPPENS EACH ROUND
  1. DOWNLOAD  a batch of images (one rclone call)
  2. DESCRIBE  each one with the model, and show you the result
  3. ASK       y = write these   n = stop here   a = yes to all the rest
  4. WRITE     exactly the images you just saw - no new model calls, nothing unseen
  5. RECORD    progress is saved after every image (manifest.csv/json in the work folder)
Outside a terminal (cron, a pipe) it only previews, unless you pass --yes.

YOUR OWN WORDS (context, in two layers; both are sent before every image)
  Layer 1, always on:  context.md next to settings.toml (or context_file = "..." there,
                       or --context-file FILE): standing rules, style, glossary.
  Layer 2, on top:     what you know about THESE photos: --note "..." / --extra-context FILE,
                       or per folder in settings.toml: note = "..." / extra_context = "...".

WHO IS IN THE PHOTO (optional face recognition)
  Put sample photos in faces/<Name>/ (8-20 varied shots each) next to settings.toml, then:
    python describe_rename.py --faces-check          test the samples, suggest a threshold
    python describe_rename.py --faces-try photo.jpg  see who it recognises (no Drive needed)
  From then on every run tells the model who is in each photo, so it writes names, not "a man".
  Needs  pip install onnxruntime numpy pillow  (insightface models, ~290 MB, download once).
  insightface's pretrained models are for non-commercial research use - check before company use.
Descriptions are written through the Drive API, reusing the login token your rclone
remote already holds (rclone cannot edit metadata in place). The file's modified date
is sent back unchanged. Needs an OAuth remote, not a service account.
Files that already have a description are left alone (overwrite_description = true to replace).

Needs:  pip install -r requirements.txt      (Python 3.11+, or older with tomli)
Logs:   <workdir>/logs/Master.log (one line per session), <workdir>/logs/<folder>.log (full detail)

Typical flow
  python describe_rename.py --dry-run --batch-size 3     (try it: nothing is written)
  python describe_rename.py                              (the real thing, asks each batch)
  python describe_rename.py --folder-id 1AbCdEf... --yes (one folder, unattended)
  python describe_rename.py gdrive:Photos --target name  (rename files instead)
"""
from __future__ import annotations

import sys

try:  # fail early with a clear message instead of a traceback from deep inside
    import loguru  # noqa: F401
except ImportError as exc:
    sys.exit(f"missing package '{exc.name}' - run: pip install -r requirements.txt")

from pathlib import Path

from describe_lib.envfile import candidate_files, load_env

load_env(candidate_files(Path(__file__).resolve().parent))     # .env -> DESCRIBE_API_KEY etc. (before cli reads the environment)

from describe_lib.cli import parse_args, setup_console  # noqa: E402
from describe_lib.runner import run  # noqa: E402


def main(argv=None) -> int:
    setup_console()
    try:
        return run(parse_args(argv, __doc__))
    except KeyboardInterrupt:  # Ctrl+C outside the per-image loop (which handles it itself)
        print("\ninterrupted - progress so far is saved", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
