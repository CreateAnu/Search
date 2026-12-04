#!/usr/bin/env python3
"""
describe_rename.py - describe images on an rclone remote and rename them.

For each image, one at a time:
  1. DOWNLOAD  the image from the remote to a temp file (rclone copyto)
  2. DESCRIBE  it in plain human language (pluggable "describer")
  3. NAME      turn that description into a safe file name (pure function)
  4. APPLY     rename it on the remote (rclone moveto) - or, in a dry run,
               just record what the new name WOULD be
  5. RECORD    save everything to a local state file + manifest.json/.csv

Nothing here is tied to a particular model. Pick a describer with
--describer:
  mock     fake descriptions, for testing the logic with no model at all
  ollama   a local vision model served by Ollama (--model, --ollama-url)
  command  any program that prints a description:
           --describer command --command "python my_caption.py {image}"

Modes
  --dry-run (default)  Downloads + describes + proposes names. NEVER writes to
                       the remote. Results are saved as "proposed".
  --apply              Renames on the remote. Images that already have a
                       proposal from a dry run are applied WITHOUT calling the
                       model again, so you apply exactly what you reviewed.
  --limit N            Process at most N images this run (1-100, default 1).
  --confirm            With --apply: ask y / n / edit / quit for every image.

Speed
  --limit N is also the batch size. The N images are downloaded together in ONE
  rclone call (--transfers at a time, default 10), then described and renamed in
  order. --model-workers K lets K descriptions run at once, but only raise it if
  your model server can really serve K requests in parallel (Ollama: set
  OLLAMA_NUM_PARALLEL), otherwise requests just queue and may hit --timeout.

Re-running is safe: finished images are skipped, so repeated batches walk
through the whole folder. Errors are skipped unless you pass --retry-errors.

Needs:  pip install loguru alive-progress     (Pillow optional, for --describer ollama)
Logs:   <workdir>/logs/Master.log (one line per session) and
        <workdir>/logs/<remote>.log (full per-image detail, one block per session)

Typical flow
  python describe_rename.py gdrive:Photos --describer mock --limit 1
  python describe_rename.py gdrive:Photos --describer mock --limit 10
  (look at manifest.csv)
  python describe_rename.py gdrive:Photos --apply --limit 10 --confirm
  python describe_rename.py gdrive:Photos --describer ollama --limit 100 --transfers 32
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
    return run(parse_args(argv, __doc__))


if __name__ == "__main__":
    sys.exit(main())
