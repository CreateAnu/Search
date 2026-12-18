"""Command-line options.

Almost every option can also be set once in settings.toml, so day to day you type
very little. A flag always wins over settings.toml, which wins over the built-in
default (see settings.py). Options default to None here = "not given on the command line".
"""
from __future__ import annotations

import argparse
import os
import sys

from .config import MAX_LIMIT


def bounded(name: str, lo: int, hi: int):
    def check(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{name} must be a whole number between {lo} and {hi}")
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"{name} must be between {lo} and {hi}")
        return n
    return check


def build_parser(usage_doc: str = "") -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="describe_rename.py",
        usage="%(prog)s [folder] [--note TEXT] [--dry-run | --yes] [options]",
        description="Describe images on Google Drive (via rclone) and write the description into "
                    "Drive's Description field, or rename the file. With no options it previews a batch, "
                    "asks, applies, and carries on - folders and defaults come from settings.toml.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=usage_doc.split("Typical flow")[1] if "Typical flow" in usage_doc else "",
    )
    B = argparse.BooleanOptionalAction

    # ------------------------------------------------------------------ everyday
    g = p.add_argument_group("everyday")
    g.add_argument("remote", nargs="?", help="an rclone path such as gdrive:Photos (default: the folders in settings.toml)")
    g.add_argument("--folder-id", action="append", metavar="ID",
                   help="a Google Drive folder ID or link instead of settings.toml's list (repeat for several)")
    g.add_argument("--note", action="append", metavar="TEXT",
                   help='a quick fact about these photos for the model, e.g. --note "Jaipur wedding, Feb 2024"')
    g.add_argument("--short-style", choices=("slim", "full", "names"), default=None,
                   help="short line / file name: slim = names + a 4-word key point of the picture + event (default), "
                        "full = a longer key point, names = names + event only (no extra model call)")
    g.add_argument("--event", default="", metavar="TEXT",
                   help='where / what occasion these photos are, said in the description and the file name, '
                        'e.g. --event "Australia family trip" (in settings.toml: event = ... under [[folders]])')
    mode = g.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only preview what would be written; change nothing")
    mode.add_argument("--yes", action="store_true", help="don't ask: preview and apply every batch until the folder is done")
    g.add_argument("--batch-size", "--limit", dest="batch_size", type=bounded("--batch-size", 1, MAX_LIMIT), default=None,
                   metavar="N", help=f"images per round, 1-{MAX_LIMIT} (default 10)")
    g.add_argument("-v", "--verbose", action="store_true", help="show every detail on screen (the log files always have it)")
    g.add_argument("-q", "--quiet", action="store_true", help="only the result line and errors")

    # ------------------------------------------------------------------ advanced
    g = p.add_argument_group("advanced - each of these can be set once in settings.toml instead")
    g.add_argument("--config", metavar="FILE", help="settings file (default: settings.toml in the current folder, then next to this script)")
    g.add_argument("--target", choices=["description", "name", "both"], default=None,
                   help="what gets written: Drive's Description field (default), a new file name, or both "
                        "(description = the full text, file name = who is in it + the event)")
    g.add_argument("--describer", choices=["auto", "mock", "ollama", "openai", "llama-server", "local", "command"], default=None,
                   help="auto (default) = whichever model server is running; mock = fake text for testing")
    g.add_argument("--model", default=None, help="model name (ollama: picked automatically if you leave it out)")
    g.add_argument("--api-url", default=None, help="llama-server / LM Studio / vLLM address (default http://localhost:8080/v1)")
    g.add_argument("--ollama-url", default=None, help="Ollama address (default http://localhost:11434)")
    g.add_argument("--api-key", default=None, help="if the openai-style server needs one (or set DESCRIBE_API_KEY)")
    g.add_argument("--command", default=None, help='for --describer command, e.g. "python caption.py {image}"')
    g.add_argument("--prompt", default=None, help="override the description prompt")
    g.add_argument("--prompt-file", default=None, help="read the description prompt from a file")
    g.add_argument("--context-file", metavar="FILE", default=None,
                   help="LAYER 1, always on: your standing rules, style and glossary "
                        "(default: context.md next to settings.toml)")
    g.add_argument("--extra-context", action="append", metavar="FILE",
                   help="LAYER 2, on top of layer 1: a file with facts about these particular photos (repeatable)")
    g.add_argument("--drive-remote", metavar="NAME", default=None, help="rclone remote the folder IDs live in (default: found automatically)")
    g.add_argument("--recursive", "-R", action=B, default=None, help="include sub-folders")
    g.add_argument("--overwrite-description", action=B, default=None,
                   help="replace a description that is already there (default: leave it and skip the file)")
    g.add_argument("--retry-errors", action=B, default=None, help="try again the images that failed earlier (default: on)")
    g.add_argument("--ext", default=None, help="comma-separated extensions (default: common image types)")
    g.add_argument("--transfers", type=bounded("--transfers", 1, MAX_LIMIT), default=None, metavar="N",
                   help="parallel downloads (default: automatic)")
    g.add_argument("--model-workers", type=bounded("--model-workers", 1, 16), default=None, metavar="K",
                   help="descriptions running at once (default 1)")
    g.add_argument("--desc-max-chars", type=int, default=None, metavar="N", help="longest description to write (default 500)")
    g.add_argument("--short-description", action=B, default=None,
                   help="also write a short line (names + event) next to the full description (default: on)")
    g.add_argument("--short-max-words", type=int, default=None, metavar="N", help="most words in the short line (default 12)")
    g.add_argument("--short-layout", default=None, choices=["top", "bottom", "short", "full"],
                   help="what goes into the Drive description: short line first (top), last (bottom), only it (short) or only the full text (full)")
    g.add_argument("--clean-after-batch", action=B, default=None,
                   help="delete downloaded images, leftovers and stale face-cache entries after every batch (default: on)")
    g.add_argument("--max-words", type=int, default=None, metavar="N", help="max words in a new name (default 8)")
    g.add_argument("--max-chars", type=int, default=None, metavar="N", help="max characters in a new name, before extension (default 80)")
    g.add_argument("--timeout", type=int, default=None, help="seconds to wait for the model (default 300)")
    g.add_argument("--temperature", type=float, default=None, metavar="T",
                   help="how freely the model words things, 0-2 (default 0.2: steady and literal)")
    g.add_argument("--thinking", action=B, default=None,
                   help="let a reasoning model think before answering (default: off - faster and no leaked reasoning)")
    g.add_argument("--max-side", type=int, default=None, help="downscale images to this size before sending (needs Pillow; default 1024)")
    g.add_argument("--workdir", default=None, help="where progress/manifests/logs live (default: next to settings.toml)")
    g.add_argument("--rclone", default=None, help="path to the rclone binary")
    g.add_argument("--rclone-flags", default=None, help='extra flags for every rclone call, e.g. "--drive-shared-with-me"')

    # ------------------------------------------------------------------ faces
    g = p.add_argument_group("faces (who is in the photo)")
    g.add_argument("--faces", metavar="DIR", default=None,
                   help="folder with one sub-folder of sample photos per person (default: ./faces if it exists; 'off' = never)")
    g.add_argument("--face-threshold", type=float, default=None, metavar="T",
                   help="how alike a face must be to a person's samples, 0-1 (default 0.40)")
    g.add_argument("--face-model", choices=("buffalo_l", "buffalo_s"), default=None,
                   help="buffalo_l = accurate (default), buffalo_s = much faster (5-10x on a CPU)")
    g.add_argument("--ui", action="store_true",
                   help="open the point-and-click page in your browser (no typing needed); everything else is set on the page")
    g.add_argument("--ui-port", type=int, default=0, metavar="PORT", help=argparse.SUPPRESS)   # 0 = any free port
    g.add_argument("--ui-no-browser", action="store_true", help=argparse.SUPPRESS)
    g.add_argument("--ui-events", action="store_true", help=argparse.SUPPRESS)   # used by the page: machine-readable progress on stdout
    g.add_argument("--faces-check", action="store_true",
                   help="test your sample photos and suggest a threshold, then exit (needs no Drive)")
    g.add_argument("--faces-try", nargs="+", metavar="IMAGE",
                   help="show who would be recognised in these local images, then exit (needs no Drive); folders and wildcards work")

    # ------------------------------------------------------------------ find people
    g = p.add_argument_group("find people (no sample photos needed)")
    g.add_argument("--extract", action="store_true",
                   help="find the people in the Drive folder(s): scans the photos, groups the faces, ranks the people "
                        "(Person 1 = most photos) and saves the best crops; name them on the page (--ui > Find people)")
    g.add_argument("--extract-limit", type=bounded("--extract-limit", 0, 1_000_000), default=None, metavar="N",
                   help="with --extract: scan only N photos spread over the folder (a quick look); 0 = all (default)")
    g.add_argument("--extract-reset", action="store_true",
                   help="with --extract: forget everything found so far and start again (your faces/ folder is not touched)")

    # ------------------------------------------------------------------ rarely needed
    g = p.add_argument_group("rarely needed")
    g.add_argument("--apply", action="store_true",
                   help="no preview step: describe and write straight away (for scripts; --dry-run/--yes are friendlier)")
    g.add_argument("--only-proposed", action="store_true",
                   help="with --apply: only act on images that already have a reviewed proposal")
    g.add_argument("--confirm", action="store_true", help="with --apply: ask before every single write")
    g.add_argument("--reset-state", action="store_true", help="archive each folder's saved progress and start fresh")
    g.add_argument("--drive-api-url", default=os.environ.get("DESCRIBE_DRIVE_API_URL", "https://www.googleapis.com/drive/v3"),
                   help=argparse.SUPPRESS)   # the env var is for tests
    return p


def parse_args(argv=None, usage_doc: str = ""):
    p = build_parser(usage_doc)
    args = p.parse_args(argv)
    if args.remote and args.folder_id:
        p.error("give either an rclone path or --folder-id, not both")
    if args.apply and (args.dry_run or args.yes):
        p.error("--apply cannot be combined with --dry-run or --yes")
    if args.extract_limit is not None and not args.extract:
        p.error("--extract-limit only makes sense together with --extract")
    if args.extract_reset and not args.extract:
        p.error("--extract-reset only makes sense together with --extract")
    if args.extract and (args.yes or args.dry_run or args.apply):
        p.error("--extract only finds people; it cannot be combined with --yes, --dry-run or --apply")
    if args.only_proposed and not args.apply:
        p.error("--only-proposed only makes sense together with --apply")
    if args.confirm and not args.apply:
        p.error("--confirm only makes sense together with --apply")
    # what was actually typed (before settings.toml fills the gaps) - the "apply these" hint repeats only that
    args.cli = {k: v for k, v in vars(args).items() if v not in (None, False, [])}
    return args


def setup_console() -> None:
    """Make Windows consoles print UTF-8 (bar characters, arrows) instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
