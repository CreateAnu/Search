"""Command-line options."""
from __future__ import annotations

import argparse
import sys

from .config import DRIVE_API_URL, IMAGE_EXTS, MAX_LIMIT


def limit_type(value: str) -> int:
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--limit must be a whole number between 1 and {MAX_LIMIT}")
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"--limit must be between 1 and {MAX_LIMIT}")
    return n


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
        usage="%(prog)s [remote | --folder-id ID ...] [--apply] [--limit N] [options]",
        description="Describe images on Google Drive (via rclone) and write the description "
                    "into Drive's Description field, or rename the file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=usage_doc.split("Typical flow")[1] if "Typical flow" in usage_doc else "",
    )

    # -- what to process ------------------------------------------------------
    g = p.add_argument_group("what to process (pick one; with none, every folder in folders.toml)")
    g.add_argument("remote", nargs="?", help="rclone path to the image folder, e.g. gdrive:Photos")
    g.add_argument("--folder-id", action="append", metavar="ID",
                   help="Google Drive folder ID or folder link (repeat for several). One-off: works without "
                        "a config file, and reuses the name/settings if the ID is listed in one")
    g.add_argument("--config", metavar="FILE", help="folder list to use (default: ./folders.toml, then next to this script)")
    g.add_argument("--drive-remote", metavar="NAME", help="rclone remote the folder IDs live in (default: from the config, else gdrive)")
    g.add_argument("-R", "--recursive", action="store_true", help="include sub-folders")
    g.add_argument("--ext", default=IMAGE_EXTS, help="comma-separated extensions (default: common image types)")

    # -- what to do -------------------------------------------------------------
    g = p.add_argument_group("what to do")
    mode = g.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="propose results, change nothing on the remote (default)")
    mode.add_argument("--apply", action="store_true", help="actually write to the remote")
    g.add_argument("--target", choices=["description", "name"], default="description",
                   help="what --apply writes: Drive's Description field (default) or a new file name")
    g.add_argument("--confirm", action="store_true", help="with --apply: ask before every write")
    g.add_argument("--overwrite-description", action="store_true",
                   help="replace a description that is already there (default: leave it and skip the file)")
    g.add_argument("--only-proposed", action="store_true",
                   help="with --apply: only act on images that already have a reviewed dry-run proposal; "
                        "leave every other image untouched")
    g.add_argument("--retry-errors", action="store_true", help="retry images that failed in an earlier run")
    g.add_argument("--reset-state", action="store_true", help="archive this folder's saved progress and start fresh")

    # -- batch & speed ----------------------------------------------------------
    g = p.add_argument_group("batch & speed")
    g.add_argument("--limit", type=limit_type, default=1, metavar="N",
                   help=f"images to process per folder this run = batch size, 1-{MAX_LIMIT} (default 1)")
    g.add_argument("--transfers", type=bounded("--transfers", 1, MAX_LIMIT), default=10, metavar="N",
                   help="parallel downloads inside the batch (default 10; try 32 for --limit 100)")
    g.add_argument("--model-workers", type=bounded("--model-workers", 1, 16), default=1, metavar="K",
                   help="descriptions running at once (default 1; only raise if the model server can serve that many)")

    # -- text limits ------------------------------------------------------------
    g = p.add_argument_group("text limits")
    g.add_argument("--desc-max-chars", type=int, default=500, metavar="N", help="longest description to write (default 500)")
    g.add_argument("--max-words", type=int, default=8, metavar="N", help="max words in a new name (default 8)")
    g.add_argument("--max-chars", type=int, default=80, metavar="N", help="max characters in a new name, before extension (default 80)")

    # -- describer --------------------------------------------------------------
    g = p.add_argument_group("describer")
    g.add_argument("--describer", choices=["mock", "ollama", "command"], default="mock")
    g.add_argument("--model", default="llava", help="ollama model name")
    g.add_argument("--ollama-url", default="http://localhost:11434")
    g.add_argument("--command", help='for --describer command, e.g. "python caption.py {image}"')
    g.add_argument("--prompt", help="override the description prompt")
    g.add_argument("--prompt-file", help="read the description prompt from a file")
    g.add_argument("--timeout", type=int, default=300, help="seconds to wait for the describer (default 300)")
    g.add_argument("--max-side", type=int, default=1024, help="downscale images to this size before ollama (needs Pillow)")

    # -- output & files ---------------------------------------------------------
    g = p.add_argument_group("output & files")
    loud = g.add_mutually_exclusive_group()
    loud.add_argument("-v", "--verbose", action="store_true", help="show every detail on screen (the log files always have it)")
    loud.add_argument("-q", "--quiet", action="store_true", help="only the result line and errors")
    g.add_argument("--workdir", default="./describe_rename_work", help="where state/manifests/logs/temp files live")
    g.add_argument("--rclone", default="rclone", help="path to the rclone binary")
    g.add_argument("--rclone-flags", default="", help='extra flags for every rclone call, e.g. "--drive-shared-with-me"')
    g.add_argument("--drive-api-url", default=DRIVE_API_URL, help=argparse.SUPPRESS)
    return p


def parse_args(argv=None, usage_doc: str = ""):
    p = build_parser(usage_doc)
    args = p.parse_args(argv)
    if args.remote and args.folder_id:
        p.error("give either an rclone path or --folder-id, not both")
    if args.remote and args.config:
        p.error("--config lists folders by ID and cannot be combined with an rclone path")
    if args.only_proposed and not args.apply:
        p.error("--only-proposed only makes sense together with --apply")
    if args.confirm and not args.apply:
        p.error("--confirm only makes sense together with --apply")
    if args.confirm and args.model_workers > 1:
        p.error("--confirm asks one question at a time; leave --model-workers at 1")
    args.defaults = vars(p.parse_args([]))  # for the "apply these" hint: which flags were changed
    return args


def setup_console() -> None:
    """Make Windows consoles print UTF-8 (bar characters, arrows) instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
