#!/usr/bin/env python3
"""
describe_rename.py - describe images on a Google Drive (rclone) folder and write the
description into each file's Drive "Description" field (or rename the file).

For each image, one at a time:
  1. DOWNLOAD  the image from the remote to a temp file (rclone copyto)
  2. DESCRIBE  it in plain human language (pluggable "describer")
  3. WRITE     --target description (default): put the text in the file's Google
               Drive Description field (the one in Drive's details panel).
               --target name: turn it into a safe file name and rename the file.
               In a dry run nothing is written, the result is only recorded.
  4. RECORD    save everything to a local state file + manifest.json/.csv

Nothing here is tied to a particular model. Pick a describer with
--describer:
  mock     fake descriptions, for testing the logic with no model at all
  ollama   a local vision model served by Ollama (--model, --ollama-url)
  command  any program that prints a description:
           --describer command --command "python my_caption.py {image}"

Which folders
  gdrive:Photos        an rclone path, as always
  --folder-id ID       a Google Drive folder by ID (or a pasted folder link); repeat for
                       several. A one-off: needs no config file.
  (nothing)            every folder listed in folders.toml - copy folders.example.toml,
                       put one [[folders]] id = "..." entry per folder. Looked for in the
                       current directory, then next to this script (or use --config FILE).
  Each folder keeps its own progress, so folders can be run one at a time or all together.
  --limit applies per folder.

Screen output
  One line per image by default. -v shows every detail, -q only the result and errors.
  The log files in <workdir>/logs always have the full detail either way.

Modes
  --dry-run (default)  Downloads + describes + proposes names. NEVER writes to
                       the remote. Results are saved as "proposed".
  --apply              Writes to the remote. Images that already have a
                       proposal from a dry run are applied WITHOUT calling the
                       model again, so you apply exactly what you reviewed.
  --limit N            Process at most N images this run (1-100, default 1).
  --confirm            With --apply: ask y / n / edit / quit for every image.
  --overwrite-description
                       Replace a description that is already there. Without it,
                       a file that already has one is left alone and skipped.

Descriptions are written through the Drive API, reusing the login token your
rclone remote already holds (rclone itself cannot edit metadata in place). The
file's modified date is sent back unchanged. Needs an OAuth remote, not a
service account.

Speed
  --limit N is also the batch size. The N images are downloaded together in ONE
  rclone call (--transfers at a time, default 10), then described and renamed in
  order. --model-workers K lets K descriptions run at once, but only raise it if
  your model server can really serve K requests in parallel (Ollama: set
  OLLAMA_NUM_PARALLEL), otherwise requests just queue and may hit --timeout.

Re-running is safe: finished images are skipped, so repeated batches walk
through the whole folder. Errors are skipped unless you pass --retry-errors.

Needs:  pip install -r requirements.txt      (Python 3.11+, or older with tomli, for folders.toml)
Logs:   <workdir>/logs/Master.log (one line per session) and
        <workdir>/logs/<remote>.log (full per-image detail, one block per session)

Typical flow
  python describe_rename.py gdrive:Photos --describer mock --limit 1
  python describe_rename.py gdrive:Photos --describer mock --limit 10
  (look at manifest.csv)
  python describe_rename.py gdrive:Photos --apply --limit 10 --confirm
  python describe_rename.py gdrive:Photos --target name --apply --limit 10   (rename instead)
  python describe_rename.py gdrive:Photos --describer ollama --limit 100 --transfers 32
  python describe_rename.py --folder-id 1AbCdEf... --limit 10             (one folder, by ID)
  python describe_rename.py --limit 10                                    (all folders in folders.toml)
"""
from __future__ import annotations

import sys

try:  # fail early with a clear message instead of a traceback from deep inside
    import alive_progress  # noqa: F401
    import loguru  # noqa: F401
except ImportError as exc:
    sys.exit(f"missing package '{exc.name}' - run: pip install loguru alive-progress")

from describe_lib.cli import parse_args, setup_console
from describe_lib.runner import run


def main(argv=None) -> int:
    setup_console()
    try:
        return run(parse_args(argv, __doc__))
    except KeyboardInterrupt:  # Ctrl+C outside the per-image loop (which handles it itself)
        print("\ninterrupted - progress so far is saved", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
