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
  --confirm            With --apply: ask y / n / edit / quit for every image
                       (the progress bar is switched off so prompts stay clean).

Status + logging (optional extras: pip install alive-progress loguru)
  * live progress bar (alive-progress) with ETA, rate and the current file
  * Master.log + one log per remote, in the run folder (same style as your
    dedupe tool's logger.py)
  * internet check before starting, and if the connection drops mid-run the
    script waits (--net-wait) and carries on instead of failing every image
Without those two packages the script still works, using plain printed lines
and plain log files.

Re-running is safe: finished images are skipped, so repeated batches walk
through the whole folder. Errors are skipped unless you pass --retry-errors.

Exit codes: 0 ok | 1 some images failed | 2 setup problem | 3 stopped, internet lost

Typical flow
  python describe_rename.py gdrive:Photos --describer mock --limit 1
  python describe_rename.py gdrive:Photos --describer mock --limit 10
  (look at manifest.csv)
  python describe_rename.py gdrive:Photos --apply --limit 10 --confirm
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# Optional extras - the script runs fine without them.
try:
    from loguru import logger as _loguru
except ImportError:  # pragma: no cover
    _loguru = None
try:
    from alive_progress import alive_bar
except ImportError:  # pragma: no cover
    alive_bar = None

# --------------------------------------------------------------------------
# Settings you will most likely want to tweak
# --------------------------------------------------------------------------
# The instruction sent to the vision model. Edit freely, or override it per
# run with --prompt / --prompt-file.
DEFAULT_PROMPT = (
    "Describe this image the way a person would describe it to a friend, in one "
    "or two plain sentences. Start with the main subject and what it is doing, "
    "then the setting. Mention distinctive colors, lighting, or mood only if "
    "they stand out. Do not start with 'This image shows'. No preamble."
)

IMAGE_EXTS = "jpg,jpeg,png,webp,gif,bmp,tif,tiff"
MAX_LIMIT = 100

# Statuses stored in the state file
PROPOSED, RENAMED, SKIPPED, REJECTED, ERROR = (
    "proposed", "renamed", "skipped", "rejected", "error",
)
# Written just BEFORE a rename is attempted. If the run dies at that exact moment
# (crash, power cut, lost connection) the next run reconciles it against the remote.
PENDING = "renaming"
EXISTING = "<existing>"  # owner marker for names that already exist on the remote


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class RcloneError(RuntimeError):
    def __init__(self, message: str, network: bool = False):
        super().__init__(message)
        self.network = network  # True when the cause looks like a lost connection


class DescribeError(RuntimeError):
    pass


class NetworkDown(Exception):
    """Internet did not come back within --net-wait; the run stops cleanly."""


class StopRun(Exception):
    """Raised when the user chooses 'quit' at a --confirm prompt."""


# --------------------------------------------------------------------------
# Helpers reused from Smart.py (small fixes noted inline)
# --------------------------------------------------------------------------
def check_internet(host: str = "8.8.8.8", port: int = 53, timeout: float = 5) -> bool:
    """From Smart.py. Fix: uses create_connection with a timeout and closes the
    socket; the original set a process-wide default timeout and leaked it."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def fmt_size(n: "int | float") -> str:
    """From Smart.py, unchanged."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


_NETWORK_STRONG = (
    "no such host", "dial tcp", "i/o timeout", "connection refused", "connection reset",
    "network is unreachable", "temporary failure in name resolution",
    "tls handshake timeout", "broken pipe", "unexpected eof",
)
_NETWORK_WEAK = (
    "timeout", "connection", "network", "unreachable", "temporary failure",
    "resolve", "dns", "host", "socket", "refused", "reset",
)


def classify_error(stderr: str, file_path: str = "") -> "tuple[str, bool]":
    """From Smart.py: turn rclone stderr into (friendly message, is_network).
    Fixes: (1) rclone's harmless 'Config file not found' NOTICE line no longer
    makes every error read as 'file not found'; (2) an expired login
    (invalid_grant) is no longer reported as 'invalid folder ID' - the old test
    '"id" in s' matched inside the word 'invalid'; (3) clear network failures
    are recognised before the generic 'not found' check."""
    if not stderr or not stderr.strip():
        return "unknown error (no rclone output)", False
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not re.search(r"\bNOTICE\b", ln)] or lines  # harmless noise
    # keep continuation lines (rclone puts the useful JSON reply on the line AFTER
    # the ERROR line), but quote the ERROR line itself in the message
    first = next((ln for ln in lines if re.search(r"\b(ERROR|CRITICAL|FATAL)\b", ln)), lines[0])[:200]
    s = " ".join(lines).lower()

    if any(k in s for k in _NETWORK_STRONG):
        return f"network problem: {first}", True
    if "invalid_grant" in s or ("token" in s and any(k in s for k in ("expired", "revoked", "invalid"))):
        return "Drive login expired or revoked - run: rclone config reconnect <remote>:", False
    if "not found" in s or "no such file" in s or "404" in s:
        return f"file not found: {file_path}", False
    if "403" in s or "forbidden" in s or "permission" in s:
        return "permission denied - check Drive credentials", False
    if "quota" in s or "rate limit" in s or "429" in s:
        return "Drive API rate limit hit - try again later", False
    if "already exists" in s:
        return "file already exists at destination", False
    if "invalid" in s and re.search(r"(?:folder|file|root)[ _]*(?:folder[ _]*)?id\b", s):
        return "invalid folder ID - check config", False
    return f"rclone error: {first}", any(k in s for k in _NETWORK_WEAK)


def is_remote_path(path: str) -> bool:
    """True for 'gdrive:Photos' style paths, False for local folders
    ('/data/pics', 'C:\\pics') where no internet is needed."""
    if re.match(r"^[A-Za-z]:([\\/]|$)", path):
        return False
    return bool(re.match(r"^[^/\\]+:", path))


# --------------------------------------------------------------------------
# Logging - adapted from logger.py (P / L)
# --------------------------------------------------------------------------
class RunLog:
    """Same design as your logger.py: one Master.log plus one log per label
    (here: per remote), '[HH:MM:SS]  message' lines, session banner, phase
    headers and an end-of-run summary block. Differences: the log folder is a
    parameter (nothing is created at import time), loguru is optional, and
    handlers are removed again in close()."""

    FMT = "[{time:HH:mm:ss}]  {message}"

    def __init__(self, log_dir: Path, label: str):
        self.label = label
        self.safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", label).strip("_") or "remote"
        self.dir = log_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self.master_path = self.dir / "Master.log"
        self.run_path = self.dir / f"{self.safe}.log"
        self._ids: list = []
        self._bound = None
        if _loguru is not None:
            _loguru.remove()  # drop loguru's default console sink, as logger.py does
            self._ids.append(_loguru.add(
                self.master_path, format=self.FMT, level="INFO",
                filter=lambda rec: "label" not in rec["extra"]))
            self._ids.append(_loguru.add(
                self.run_path, format=self.FMT, level="INFO",
                filter=lambda rec, lbl=self.safe: rec["extra"].get("label") == lbl))
            self._bound = _loguru.bind(label=self.safe)

    @staticmethod
    def _append(path: Path, msg: str) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now():%H:%M:%S}]  {msg}\n")

    def info(self, msg: str, also_print: bool = True) -> None:
        if self._bound is not None:
            self._bound.info(msg)
        else:
            self._append(self.run_path, msg)
        if also_print:
            print(f"[{self.label}]  {msg}" if msg.strip() else "")

    def master(self, msg: str) -> None:
        if _loguru is not None:
            _loguru.info(msg)
        else:
            self._append(self.master_path, msg)

    def banner(self, phase: str, dry_run: bool) -> None:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d  %H:%M:%S UTC")
        dry_tag = "  ·  DRY-RUN" if dry_run else ""
        title = f"  SESSION START  ·  {self.label}  ·  phase={phase}{dry_tag}"
        border = "═" * (max(len(title), len(date_str) + 4) + 2)
        for line in ("", border, title, f"  {date_str}", border, ""):
            self.info(line)

    def phase_header(self, name: str) -> None:
        label = f"  {name.upper()}  "
        self.info("")
        self.info(f"──{label}{'─' * max(0, 52 - len(label))}")

    def session_summary(self, done: int, errors: int, elapsed: float, extra: Optional[list] = None) -> None:
        self.info("")
        self.info("── SUMMARY ─────────────────────────────────────────")
        self.info(f"  ✓  Done      {done}")
        self.info(f"  ✗  Errors    {errors}")
        self.info(f"  ⏱  Elapsed   {elapsed:.1f}s")
        for line in extra or []:
            self.info(f"  ·  {line}")
        self.info("────────────────────────────────────────────────────")
        self.info("")

    def close(self) -> None:
        if _loguru is not None:
            for hid in self._ids:
                try:
                    _loguru.remove(hid)
                except ValueError:
                    pass


# --------------------------------------------------------------------------
# rclone wrapper (every remote operation goes through here)
# --------------------------------------------------------------------------
def join_remote(base: str, rel: str) -> str:
    """'gdrive:' + 'a/b.jpg' -> 'gdrive:a/b.jpg'; 'gdrive:Photos' -> 'gdrive:Photos/a/b.jpg'."""
    if base.endswith(":") or base.endswith("/") or base.endswith("\\"):
        return base + rel
    return base + "/" + rel


class Rclone:
    def __init__(self, binary: str = "rclone", extra_flags: Optional[list] = None):
        self.binary = binary
        self.extra = extra_flags or []

    def _run(self, args: list, ok_codes=(0,)) -> subprocess.CompletedProcess:
        cmd = [self.binary, *args, *self.extra]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
            )
        except FileNotFoundError:
            raise RcloneError(
                f"rclone not found ('{self.binary}'). Install it or pass --rclone PATH."
            )
        if proc.returncode not in ok_codes:
            message, network = classify_error(proc.stderr, args[-1] if args else "")
            raise RcloneError(f"{args[0]} failed (exit {proc.returncode}): {message}", network)
        return proc

    def version(self) -> str:
        return self._run(["version"]).stdout.splitlines()[0]

    def list_files(self, base: str, recursive: bool) -> list:
        args = ["lsjson", "--files-only"]
        if recursive:
            args.append("-R")
        args.append(base)
        proc = self._run(args)
        try:
            return json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RcloneError(f"could not parse rclone listing: {exc}")

    def exists(self, remote_path: str) -> bool:
        """True if a file already exists at this exact remote path.
        Exit codes 3/4 mean 'not found'; anything else non-zero is a real error."""
        proc = self._run(["lsjson", "--stat", remote_path], ok_codes=(0, 3, 4))
        return proc.returncode == 0

    def download(self, remote_path: str, local_path: Path) -> None:
        self._run(["copyto", remote_path, str(local_path)])

    def move(self, src: str, dst: str) -> None:
        self._run(["moveto", src, dst])


# --------------------------------------------------------------------------
# STEP 2 - describers (the only part that knows about a model)
# --------------------------------------------------------------------------
def clean_description(text: str) -> str:
    text = " ".join((text or "").split())
    return text.strip().strip("\"'`").strip()


def prepare_image_bytes(path: Path, max_side: int) -> bytes:
    """Downscale big photos before sending them to a model (needs Pillow; if it
    is not installed the original bytes are sent unchanged)."""
    try:
        from PIL import Image  # type: ignore
    except ImportError:
        return path.read_bytes()
    try:
        with Image.open(path) as img:
            img = img.convert("RGB")
            img.thumbnail((max_side, max_side))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=88)
            return buf.getvalue()
    except Exception as exc:  # corrupt / unsupported image
        raise DescribeError(f"cannot read image: {exc}")


class Describer:
    name = "base"

    def describe(self, image: Path) -> str:
        raise NotImplementedError


class MockDescriber(Describer):
    """Deterministic fake descriptions - lets you test the whole pipeline
    (including name collisions) without any model."""
    name = "mock"
    _SAMPLES = [
        "A golden retriever is playing in the snow near a wooden fence.",
        "Two children building a sandcastle on a sunny beach.",
        "The photo shows a plate of pasta with fresh basil on a rustic table.",
        "A mountain lake at sunrise with mist rising off the water.",
    ]

    def describe(self, image: Path) -> str:
        digest = int(hashlib.sha1(image.name.encode()).hexdigest(), 16)
        return self._SAMPLES[digest % len(self._SAMPLES)]


class CommandDescriber(Describer):
    """Runs any program. Use {image} where the image path should go."""
    name = "command"

    def __init__(self, template: str, timeout: int):
        if "{image}" not in template:
            raise SystemExit("--command must contain the {image} placeholder")
        self.template = template
        self.timeout = timeout

    def describe(self, image: Path) -> str:
        parts = shlex.split(self.template, posix=(os.name != "nt"))
        cmd = [p.replace("{image}", str(image)) for p in parts]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=self.timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DescribeError(f"describer command failed: {exc}")
        if proc.returncode != 0:
            raise DescribeError(f"describer exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
        text = clean_description(proc.stdout)
        if not text:
            raise DescribeError("describer printed nothing")
        return text


class OllamaDescriber(Describer):
    name = "ollama"

    def __init__(self, url: str, model: str, prompt: str, timeout: int, max_side: int, retries: int = 2):
        self.url = url.rstrip("/")
        self.model = model
        self.prompt = prompt
        self.timeout = timeout
        self.max_side = max_side
        self.retries = retries

    def describe(self, image: Path) -> str:
        data = prepare_image_bytes(image, self.max_side)
        payload = {
            "model": self.model,
            "prompt": self.prompt,
            "images": [base64.b64encode(data).decode("ascii")],
            "stream": False,
            "options": {"temperature": 0.2},
        }
        req = urllib.request.Request(
            f"{self.url}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        last: Optional[Exception] = None
        for attempt in range(1, self.retries + 2):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = json.load(resp)
                text = clean_description(body.get("response", ""))
                if not text:
                    raise DescribeError("model returned an empty description")
                return text
            except urllib.error.HTTPError as exc:  # 4xx/5xx - retrying will not help
                detail = exc.read().decode("utf-8", "replace")[:200]
                raise DescribeError(f"Ollama HTTP {exc.code}: {detail}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
                last = exc
            except DescribeError as exc:
                last = exc
            if attempt <= self.retries:
                time.sleep(2 * attempt)
        raise DescribeError(f"Ollama failed after {self.retries + 1} tries: {last}")


# --------------------------------------------------------------------------
# STEP 3 - description -> file name (pure functions, no I/O)
# --------------------------------------------------------------------------
_LEAD_IMAGE = re.compile(
    r"^(?:(?:this|the|an?)\s+)?(?:image|photo|photograph|picture|screenshot)\s+"
    r"(?:shows|showing|depicts|depicting|features|captures|displays|contains|of)\s+",
    re.I,
)
_LEAD_THERE = re.compile(r"^there\s+(?:is|are)\s+", re.I)
_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "being", "been",
    "it", "its", "this", "that", "these", "those", "there", "which", "who",
}


def make_slug(description: str, max_words: int, max_chars: int) -> str:
    """'A golden retriever is playing in the snow.' -> 'golden-retriever-playing-in-snow'"""
    text = unicodedata.normalize("NFKD", description).encode("ascii", "ignore").decode("ascii")
    text = text.replace("'", "").replace("\u2019", "")
    sentences = [s for s in re.split(r"[.!?\n]", text) if s.strip()]
    sentence = sentences[0].strip() if sentences else ""
    sentence = _LEAD_IMAGE.sub("", sentence, count=1)
    sentence = _LEAD_THERE.sub("", sentence, count=1)
    words = [w for w in re.findall(r"[a-z0-9]+", sentence.lower()) if w not in _STOPWORDS]
    words = words[:max_words]
    while len(words) > 1 and len("-".join(words)) > max_chars:
        words.pop()
    return "-".join(words)[:max_chars].strip("-")


def slugify_plain(text: str, max_chars: int) -> str:
    """Used for names typed by hand at the --confirm prompt (no word dropping)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return "-".join(re.findall(r"[a-z0-9]+", text.lower()))[:max_chars].strip("-")


def pick_name(dirpart: str, slug: str, ext: str, taken: dict, owner: str, max_tries: int = 1000) -> str:
    """First free name: slug.ext, slug-2.ext, slug-3.ext ... Case-insensitive,
    because Google Drive and Windows treat 'A.jpg' and 'a.jpg' as clashing."""
    for n in range(1, max_tries + 1):
        cand = f"{slug}{ext}" if n == 1 else f"{slug}-{n}{ext}"
        holder = taken.get((dirpart.lower(), cand.lower()))
        if holder is None or holder == owner:
            return cand
    raise RcloneError("could not find a free file name")


# --------------------------------------------------------------------------
# STEP 5 - state + manifest (local files only)
# --------------------------------------------------------------------------
@dataclass
class Record:
    base: str
    original_path: str
    original_name: str
    size: int
    modtime: str
    status: str
    mime: str = ""
    description: str = ""
    new_name: str = ""
    new_path: str = ""
    mode: str = ""
    describer: str = ""
    reason: str = ""
    ts: str = ""


CSV_FIELDS = [
    "status", "original_path", "new_path", "description", "reason",
    "mode", "describer", "size", "modtime", "mime", "ts",
]


def rec_key(entry_or_rec) -> str:
    """A file is identified by path + size + modtime, so a different file that
    later reuses the same path is never confused with one already handled."""
    if isinstance(entry_or_rec, Record):
        return f"{entry_or_rec.original_path}|{entry_or_rec.size}|{entry_or_rec.modtime}"
    return f"{entry_or_rec['Path']}|{entry_or_rec['Size']}|{entry_or_rec['ModTime']}"


class StateStore:
    """Append-only JSONL. One line is written per image the moment it is
    finished, so a crash or Ctrl+C never loses completed work."""

    def __init__(self, path: Path):
        self.path = path
        self.records: dict = {}
        if path.exists():
            with path.open(encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = Record(**json.loads(line))
                    except (json.JSONDecodeError, TypeError):
                        print(f"  ! ignoring unreadable state line {lineno}", file=sys.stderr)
                        continue
                    self.records[rec_key(rec)] = rec  # latest line wins

    def put(self, rec: Record) -> None:
        self.records[rec_key(rec)] = rec
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
            fh.flush()

    def get(self, key: str) -> Optional[Record]:
        return self.records.get(key)

    def export(self, json_path: Path, csv_path: Path) -> None:
        rows = sorted(self.records.values(), key=lambda r: (r.original_path.lower(), r.ts))
        json_path.write_text(
            json.dumps([asdict(r) for r in rows], indent=2, ensure_ascii=False), encoding="utf-8"
        )
        with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:  # utf-8-sig: opens cleanly in Excel
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for r in rows:
                writer.writerow(asdict(r))


# --------------------------------------------------------------------------
# Planning: what should happen to each listed image?
# --------------------------------------------------------------------------
def decide(entry: dict, rec: Optional[Record], apply: bool, retry_errors: bool, renamed_paths: set):
    """Returns (action, reason). action is 'process', 'apply-proposal' or 'skip'."""
    if entry["Path"] in renamed_paths:
        return "skip", "already renamed by this tool"
    if rec is None:
        return "process", ""
    if rec.status == RENAMED:
        return "skip", "already renamed"
    if rec.status in (REJECTED, SKIPPED):
        return "skip", rec.status
    if rec.status == ERROR:
        return ("process", "") if retry_errors else ("skip", "earlier error (use --retry-errors)")
    if rec.status == PROPOSED:
        return ("apply-proposal", "") if apply else ("skip", "already proposed")
    if rec.status == PENDING:
        return ("apply-proposal", "") if apply else ("skip", "rename pending (apply to finish)")
    return "process", ""


def build_plan(entries: list, state: StateStore, args, renamed_paths: set):
    """Decide up front what this run will do, so the progress bar knows its total."""
    plan, skipped, remaining = [], {}, 0
    for entry in entries:
        prior = state.get(rec_key(entry))
        action, reason = decide(entry, prior, args.apply, args.retry_errors, renamed_paths)
        if action == "skip":
            skipped[reason] = skipped.get(reason, 0) + 1
        elif len(plan) >= args.limit:
            remaining += 1
        else:
            plan.append((entry, action, prior))
    return plan, skipped, remaining


# --------------------------------------------------------------------------
# One image, end to end
# --------------------------------------------------------------------------
class Run:
    """Everything a single run needs, bundled so functions stay small."""

    def __init__(self, args, rclone, describer, state, taken, tmpdir, log):
        self.args = args
        self.rclone = rclone
        self.describer = describer
        self.state = state
        self.taken = taken
        self.tmpdir = tmpdir
        self.log = log
        self.apply = args.apply
        self.base = args.remote
        host, _, port = args.net_host.rpartition(":")
        self.net_host, self.net_port = host, int(port)
        self.status = lambda text: None  # main() points this at the progress bar
        self.backoff = 2  # seconds, multiplied by the attempt number

    # -- internet awareness ------------------------------------------------
    def internet_ok(self) -> bool:
        return check_internet(self.net_host, self.net_port)

    def wait_for_internet(self) -> bool:
        """Poll until the connection is back, for at most --net-wait seconds."""
        wait = self.args.net_wait
        self.log.info(f"  ! connection problem - waiting up to {wait}s for the internet ...")
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            self.status("waiting for internet ...")
            if self.internet_ok():
                self.log.info("  ✓ internet is back, continuing")
                return True
            time.sleep(min(5, max(0.5, deadline - time.monotonic())))
        return False

    def net_call(self, fn, *a, attempts: int = 3):
        """Run a safe-to-repeat rclone call. On a network failure: wait for the
        internet, back off a little (the service can stay unreachable for a few
        seconds even when the internet is up), then try again. After `attempts`
        failures - or if the internet never returns - stop the whole run."""
        for attempt in range(1, attempts + 1):
            try:
                return fn(*a)
            except RcloneError as exc:
                if not exc.network:
                    raise
                if not self.wait_for_internet() or attempt == attempts:
                    raise NetworkDown(str(exc)) from exc
                self.status(f"retrying ({attempt}/{attempts - 1}) ...")
                time.sleep(self.backoff * attempt)

    def move_safely(self, src: str, dst: str) -> None:
        """moveto is not safe to blindly repeat: the connection may drop AFTER
        the rename succeeded. So after an outage, look before moving again."""
        try:
            self.rclone.move(src, dst)
        except RcloneError as exc:
            if not exc.network:
                raise
            if not self.wait_for_internet():
                raise NetworkDown(str(exc)) from exc
            dst_there = self.net_call(self.rclone.exists, dst)
            src_there = self.net_call(self.rclone.exists, src)
            if dst_there and not src_there:
                return  # it had already gone through
            self.net_call(self.rclone.move, src, dst)  # provably not done yet, so repeating is safe


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def describe_entry(run: Run, entry: dict, counter: int) -> str:
    """STEPS 1+2: download to a temp file, describe, always clean the temp file."""
    ext = os.path.splitext(entry["Name"])[1].lower()
    tmp = run.tmpdir / f"img_{counter}{ext}"
    try:
        run.net_call(run.rclone.download, join_remote(run.base, entry["Path"]), tmp)
        return run.describer.describe(tmp)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def ask_user(src_name: str, new_name: str, description: str, max_chars: int):
    """--confirm prompt. Returns (choice, new_slug_or_None)."""
    print(f"      {src_name}\n      -> {new_name}\n      \"{description}\"")
    while True:
        try:
            ans = input("      Rename? [y]es / [n]o (reject) / [e]dit / [q]uit: ").strip().lower()
        except EOFError:
            return "quit", None
        if ans in ("y", "yes"):
            return "yes", None
        if ans in ("n", "no"):
            return "no", None
        if ans in ("q", "quit"):
            return "quit", None
        if ans in ("e", "edit"):
            try:
                typed = input("      New name (no extension): ")
            except EOFError:
                return "quit", None
            slug = slugify_plain(typed, max_chars)
            if slug:
                return "edit", slug
            print("      (that produced an empty name, try again)")


def process_entry(run: Run, entry: dict, action: str, prior: Optional[Record], counter: int) -> Record:
    path, name = entry["Path"], entry["Name"]
    dirpart = posixpath.dirname(path)
    ext = os.path.splitext(name)[1]
    key = rec_key(entry)
    rec = Record(
        base=run.base, original_path=path, original_name=name, size=entry["Size"],
        modtime=entry["ModTime"], status=ERROR, mime=entry.get("MimeType", ""),
        mode="apply" if run.apply else "dry-run", describer=run.describer.name, ts=now(),
    )
    reserved = None  # the taken-key we reserved, so we can release it on failure

    def release():
        nonlocal reserved
        if reserved and run.taken.get(reserved) == key:
            del run.taken[reserved]
        reserved = None

    try:
        # STEPS 1+2 - description (a dry-run proposal is reused as-is, no model call)
        description = prior.description if action == "apply-proposal" and prior else describe_entry(run, entry, counter)
        rec.description = description

        # STEP 3 - name
        slug = make_slug(description, run.args.max_words, run.args.max_chars)
        if not slug:
            rec.status, rec.reason = SKIPPED, "could not build a name from the description"
            return rec
        cur_slug = slug
        new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key)
        if new_name.lower() == name.lower():
            rec.status, rec.reason = SKIPPED, "name already matches the description"
            return rec
        reserved = (dirpart.lower(), new_name.lower())
        run.taken[reserved] = key

        # DRY RUN stops here - nothing is written to the remote.
        if not run.apply:
            rec.status = PROPOSED
            rec.new_name = new_name
            rec.new_path = posixpath.join(dirpart, new_name) if dirpart else new_name
            return rec

        # STEP 4 - optional human confirmation
        if run.args.confirm:
            choice, typed = ask_user(name, new_name, description, run.args.max_chars)
            if choice == "quit":
                release()
                raise StopRun()
            if choice == "no":
                release()
                rec.status, rec.reason = REJECTED, "declined at prompt"
                return rec
            if choice == "edit":
                release()
                cur_slug = typed
                new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key)
                reserved = (dirpart.lower(), new_name.lower())
                run.taken[reserved] = key

        # STEP 4 - rename, guarding against overwriting anything. rclone's
        # moveto silently overwrites an existing target, so we check first.
        src = join_remote(run.base, path)
        for _ in range(5):
            new_path = posixpath.join(dirpart, new_name) if dirpart else new_name
            dst = join_remote(run.base, new_path)
            if run.net_call(run.rclone.exists, dst):  # something we did not know about is there
                run.taken[(dirpart.lower(), new_name.lower())] = EXISTING
                new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key)
                reserved = (dirpart.lower(), new_name.lower())
                run.taken[reserved] = key
                continue
            # Record the intent first: if we die between the move and the final
            # record below, the next run can tell the rename really happened.
            run.state.put(replace(rec, status=PENDING, new_name=new_name, new_path=new_path))
            run.move_safely(src, dst)
            rec.status, rec.new_name, rec.new_path = RENAMED, new_name, new_path
            run.taken[reserved] = EXISTING  # the name is now a real file
            run.taken.pop((dirpart.lower(), name.lower()), None)  # old name is free
            return rec
        raise RcloneError("could not find a free file name after 5 attempts")

    except (DescribeError, RcloneError) as exc:
        release()
        rec.status, rec.reason = ERROR, str(exc)
        return rec
    except NetworkDown:
        release()  # nothing was recorded for this image, so the next run retries it
        raise


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def limit_type(value: str) -> int:
    n = int(value)
    if not 1 <= n <= MAX_LIMIT:
        raise argparse.ArgumentTypeError(f"--limit must be between 1 and {MAX_LIMIT}")
    return n


def host_port_type(value: str) -> str:
    host, sep, port = value.rpartition(":")
    if not sep or not host or not port.isdigit():
        raise argparse.ArgumentTypeError("expected HOST:PORT, e.g. 8.8.8.8:53")
    return value


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Describe images on an rclone remote and rename them.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Typical flow")[1] if "Typical flow" in __doc__ else "",
    )
    p.add_argument("remote", help="rclone path to the image folder, e.g. gdrive:Photos")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="propose names, change nothing on the remote (default)")
    mode.add_argument("--apply", action="store_true", help="actually rename on the remote")
    p.add_argument("--limit", type=limit_type, default=1, help=f"images to process this run, 1-{MAX_LIMIT} (default 1)")
    p.add_argument("--confirm", action="store_true", help="with --apply: ask before every rename")
    p.add_argument("-R", "--recursive", action="store_true", help="include sub-folders")
    p.add_argument("--ext", default=IMAGE_EXTS, help=f"comma-separated extensions (default {IMAGE_EXTS})")
    p.add_argument("--retry-errors", action="store_true", help="retry images that failed in an earlier run")
    p.add_argument("--reset-state", action="store_true", help="archive this remote's saved progress and start fresh")
    p.add_argument("--workdir", default="./describe_rename_work", help="where state/manifests/logs/temp files live")
    p.add_argument("--max-words", type=int, default=8, help="max words in a new name (default 8)")
    p.add_argument("--max-chars", type=int, default=80, help="max characters in a new name, before extension (default 80)")
    p.add_argument("--rclone", default="rclone", help="path to the rclone binary")
    p.add_argument("--rclone-flags", default="", help='extra flags for every rclone call, e.g. "--drive-shared-with-me"')
    s = p.add_argument_group("status / connection")
    s.add_argument("--no-bar", action="store_true", help="plain text progress instead of the live bar")
    s.add_argument("--net-wait", type=int, default=300, help="seconds to wait for a dropped connection to return (default 300)")
    s.add_argument("--net-host", type=host_port_type, default="8.8.8.8:53", help="HOST:PORT used for the internet check (default 8.8.8.8:53)")
    s.add_argument("--skip-net-check", action="store_true", help="do not check the internet before starting")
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
    return args


def build_describer(args) -> Describer:
    if args.describer == "mock":
        return MockDescriber()
    if args.describer == "command":
        if not args.command:
            raise SystemExit("--describer command needs --command")
        return CommandDescriber(args.command, args.timeout)
    prompt = DEFAULT_PROMPT
    if args.prompt_file:
        prompt = Path(args.prompt_file).read_text(encoding="utf-8").strip()
    elif args.prompt:
        prompt = args.prompt
    return OllamaDescriber(args.ollama_url, args.model, prompt, args.timeout, args.max_side)


def run_dir_for(workdir: Path, base: str) -> Path:
    label = re.sub(r"[^A-Za-z0-9]+", "_", base).strip("_")[:40] or "remote"
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:8]
    return workdir / f"{label}-{digest}"


class _NoBar:
    """Stand-in for the progress bar when it is off or not installed."""
    def __call__(self, *a, **k):
        pass

    def text(self, *a, **k):
        pass


def make_bar(args, total: int):
    """Context manager yielding a bar-like object. The live bar is skipped for
    --confirm (prompts would fight with it), --no-bar, or when alive-progress
    is not installed."""
    if total and alive_bar is not None and not args.no_bar and not args.confirm:
        return alive_bar(
            total, title="APPLY  " if args.apply else "DRY RUN",
            unit=" img", dual_line=True, enrich_print=False,
        )
    return nullcontext(_NoBar())


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles
        except Exception:
            pass
    args = parse_args(argv)
    args.remote = args.remote.rstrip("/\\") if not args.remote.endswith(":") else args.remote
    started = time.monotonic()

    rclone = Rclone(args.rclone, shlex.split(args.rclone_flags, posix=(os.name != "nt")))
    describer = build_describer(args)
    try:
        version = rclone.version()
    except RcloneError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if alive_bar is None or _loguru is None:
        print("tip: pip install alive-progress loguru   (live progress bar + log files)", file=sys.stderr)

    run_dir = run_dir_for(Path(args.workdir), args.remote)
    tmpdir = run_dir / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    state_path = run_dir / "state.jsonl"
    if args.reset_state and state_path.exists():
        backup = state_path.with_name(f"state.{datetime.now():%Y%m%d-%H%M%S}.bak.jsonl")
        state_path.rename(backup)
    state = StateStore(state_path)

    log = RunLog(run_dir / "logs", args.remote)
    mode_name = "apply" if args.apply else "dry-run"
    log.master(f"run start  remote={args.remote}  mode={mode_name}  limit={args.limit}  describer={describer.name}")
    log.banner(mode_name, dry_run=not args.apply)
    log.info(version)
    log.info("APPLY - files on the remote WILL be renamed" if args.apply
             else "DRY RUN - nothing on the remote will be changed")
    if args.reset_state and not state.records:
        log.info("previous progress archived, starting fresh")

    run = Run(args, rclone, describer, state, {}, tmpdir, log)
    counts: dict = {}
    skipped_reasons: dict = {}
    remaining = 0
    bytes_done = 0
    proposals: list = []
    stop_reason = ""
    exit_code = 0

    try:
        # ---- preflight ---------------------------------------------------
        if is_remote_path(args.remote) and not args.skip_net_check:
            if not run.internet_ok():
                log.info(f"ERROR: no internet connection (could not reach {args.net_host}). "
                         "Use --skip-net-check or --net-host to change the test.")
                return 2

        # ---- scan --------------------------------------------------------
        log.phase_header("scan")
        try:
            listing = run.net_call(rclone.list_files, args.remote, args.recursive)
        except (RcloneError, NetworkDown) as exc:
            log.info(f"ERROR: {exc}")
            return 2

        exts = {"." + e.strip().lower().lstrip(".") for e in args.ext.split(",") if e.strip()}
        entries = [
            e for e in listing
            if not e.get("IsDir") and e.get("Size", -1) >= 0
            and os.path.splitext(e["Name"])[1].lower() in exts
        ]
        entries.sort(key=lambda e: e["Path"].lower())
        log.info(f"found {len(entries)} image(s) ({len(listing)} files total)")

        # Reconcile: a rename that finished on the remote but was never recorded
        # (crash, power cut, connection lost at the worst moment) is detected by
        # the old path being gone and the new path holding the same size + modtime.
        by_path = {e["Path"]: e for e in listing}
        for rec in list(state.records.values()):
            if rec.base != args.remote or rec.status not in (PROPOSED, PENDING) or not rec.new_path:
                continue
            moved = by_path.get(rec.new_path)
            if rec.original_path not in by_path and moved \
                    and moved["Size"] == rec.size and moved["ModTime"] == rec.modtime:
                rec.status, rec.ts = RENAMED, now()
                rec.reason = "reconciled: rename had finished before the previous run stopped"
                state.put(rec)
                log.info(f"  reconciled: {rec.original_path} was already renamed to {rec.new_path}")

        # Names already in use, so a new name can never collide with anything.
        taken = run.taken
        for e in listing:
            taken[(posixpath.dirname(e["Path"]).lower(), e["Name"].lower())] = EXISTING
        live_keys = {rec_key(e) for e in entries}
        renamed_paths = set()
        for key, rec in state.records.items():
            if rec.base != args.remote:
                continue
            if rec.status == RENAMED:
                renamed_paths.add(rec.new_path)
            elif rec.status in (PROPOSED, PENDING) and key in live_keys and rec.new_name:
                # setdefault: never overwrite a name a real file already holds
                taken.setdefault((posixpath.dirname(rec.new_path).lower(), rec.new_name.lower()), key)

        # ---- plan --------------------------------------------------------
        log.phase_header("plan")
        plan, skipped_reasons, remaining = build_plan(entries, state, args, renamed_paths)
        log.info(f"this run will process {len(plan)} image(s)  (limit {args.limit})")
        for reason, n in sorted(skipped_reasons.items()):
            log.info(f"  skipping {n}: {reason}")
        if remaining:
            log.info(f"  {remaining} more image(s) wait for a later run")

        # ---- process -----------------------------------------------------
        if plan:
            log.phase_header("process")
        with make_bar(args, len(plan)) as bar:
            run.status = lambda text: bar.text(text)
            try:
                for i, (entry, action, prior) in enumerate(plan, 1):
                    bar.text(f"{entry['Name']}  ({fmt_size(entry['Size'])})")
                    log.info(f"[{i}/{len(plan)}] {entry['Path']}  ({fmt_size(entry['Size'])})")
                    try:
                        rec = process_entry(run, entry, action, prior, i)
                    except NetworkDown as exc:
                        stop_reason = f"internet lost: {exc}"
                        log.info(f"      STOPPED: {stop_reason}")
                        exit_code = 3
                        break
                    state.put(rec)
                    counts[rec.status] = counts.get(rec.status, 0) + 1
                    bytes_done += entry["Size"]
                    log.info(f"      {rec.status.upper()}: {rec.new_path or rec.reason}")
                    if rec.description and rec.status in (PROPOSED, RENAMED):
                        log.info(f"      \"{rec.description}\"")
                    if rec.status == PROPOSED:
                        proposals.append(rec)
                    bar()
            except StopRun:
                stop_reason = "stopped at your request"
                log.info(f"\n{stop_reason}")
            except KeyboardInterrupt:
                stop_reason = "interrupted - progress so far is saved"
                log.info(f"\n{stop_reason}")
                exit_code = 130
    finally:
        manifest_json = run_dir / "manifest.json"
        manifest_csv = run_dir / "manifest.csv"
        state.export(manifest_json, manifest_csv)

    done = counts.get(PROPOSED, 0) + counts.get(RENAMED, 0)
    errors = counts.get(ERROR, 0)
    extra = []
    for status in (PROPOSED, RENAMED, SKIPPED, REJECTED):
        if counts.get(status):
            extra.append(f"{counts[status]} {status}")
    if bytes_done:
        extra.append(f"data pulled   {fmt_size(bytes_done)}")
    if remaining:
        extra.append(f"remaining     {remaining} image(s)")
    if stop_reason:
        extra.append(stop_reason)
    extra.append(f"manifest      {manifest_csv}")
    extra.append(f"log           {log.run_path}")
    log.session_summary(done, errors, time.monotonic() - started, extra)
    log.master(f"run end  done={done} errors={errors} {stop_reason}".rstrip())

    if proposals and not args.apply:
        log.info("Happy with the proposals? Apply exactly these (no model calls repeated):")
        log.info(f"  python {Path(sys.argv[0]).name} {args.remote} --apply --limit {min(len(proposals), MAX_LIMIT)}")
    log.close()

    if exit_code:
        return exit_code
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
