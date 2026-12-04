"""Command-line options."""
from __future__ import annotations

import argparse
import sys

from .config import IMAGE_EXTS, MAX_LIMIT


def limit_type(value: str) -> int:
    n = int(value)
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"--limit must be between 1 and {MAX_LIMIT}")
    return n


def bounded(name: str, lo: int, hi: int):
    def check(value: str) -> int:
        n = int(value)
        if not lo <= n <= hi:
            raise argparse.ArgumentTypeError(f"{name} must be between {lo} and {hi}")
        return n
    return check


def parse_args(argv=None, usage_doc: str = ""):
    p = argparse.ArgumentParser(
        description="Describe images on an rclone remote and rename them.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=usage_doc.split("Typical flow")[1] if "Typical flow" in usage_doc else "",
    )
    p.add_argument("remote", help="rclone path to the image folder, e.g. gdrive:Photos")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="propose names, change nothing on the remote (default)")
    mode.add_argument("--apply", action="store_true", help="actually rename on the remote")
    p.add_argument("--limit", type=limit_type, default=1, help=f"images to process this run = batch size, 1-{MAX_LIMIT} (default 1)")
    p.add_argument("--transfers", type=bounded("--transfers", 1, MAX_LIMIT), default=10,
                   help="parallel downloads inside the batch rclone call (default 10; try 32 for --limit 100)")
    p.add_argument("--model-workers", type=bounded("--model-workers", 1, 16), default=1,
                   help="descriptions running at once (default 1; only raise if the model server can really serve that many)")
    p.add_argument("--confirm", action="store_true", help="with --apply: ask before every rename")
    p.add_argument("-R", "--recursive", action="store_true", help="include sub-folders")
    p.add_argument("--ext", default=IMAGE_EXTS, help=f"comma-separated extensions (default {IMAGE_EXTS})")
    p.add_argument("--retry-errors", action="store_true", help="retry images that failed in an earlier run")
    p.add_argument("--reset-state", action="store_true", help="archive this remote's saved progress and start fresh")
    p.add_argument("--workdir", default="./describe_rename_work", help="where state/manifests/temp files live")
    p.add_argument("--max-words", type=int, default=8, help="max words in a new name (default 8)")
    p.add_argument("--max-chars", type=int, default=80, help="max characters in a new name, before extension (default 80)")
    p.add_argument("--rclone", default="rclone", help="path to the rclone binary")
    p.add_argument("--rclone-flags", default="", help='extra flags for every rclone call, e.g. "--drive-shared-with-me"')
    g = p.add_argument_group("describer")
    g.add_argument("--describer", choices=["mock", "ollama", "command"], default="mock")
    g.add_argument("--model", default="llava", help="ollama model name")
    g.add_argument("--ollama-url", default="http://localhost:11434")
    g.add_argument("--command", help='for --describer command, e.g. "python caption.py {image}"')
    g.add_argument("--prompt", help="override the description prompt")
    g.add_argument("--prompt-file", help="read the description prompt from a file")
    g.add_argument("--timeout", type=int, default=300, help="seconds to wait for the describer (default 300)")
    g.add_argument("--max-side", type=int, default=1024, help="downscale images to this size before ollama (needs Pillow)")
    args = p.parse_args(argv)
    if args.confirm and not args.apply:
        p.error("--confirm only makes sense together with --apply")
    if args.confirm and args.model_workers > 1:
        p.error("--confirm asks one question at a time; leave --model-workers at 1")
    return args


def setup_console() -> None:
    """Make Windows consoles print UTF-8 (bar characters, arrows) instead of crashing."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
