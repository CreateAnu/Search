"""The run itself, as small phases: setup -> scan -> plan -> download -> process -> summary,
repeated for every folder the run was pointed at."""
from __future__ import annotations

import copy
import os
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from alive_progress import alive_bar

from .config import DESCRIBED, ERROR, MAX_LIMIT, PROPOSED, REJECTED, RENAMED, SKIPPED
from .describers import build_describer
from .drive_api import DriveApi
from .errors import DescribeError, NetworkDown, RcloneError, StopRun
from .folders import ConfigError, Target, resolve_targets
from .logger import L
from .planner import known_names, list_images, make_plan
from .processor import Run, describe_entry, process_entry
from .rclone import Rclone
from .smart import fmt_size, split_command
from .state import StateStore, run_dir_for

SCRIPT_DIR = Path(__file__).resolve().parent.parent

FAILED = "failed - see the error above"

# One symbol per outcome, so a column of results reads at a glance.
ICONS = {PROPOSED: "○", RENAMED: "✓", DESCRIBED: "✓", SKIPPED: "–", REJECTED: "–", ERROR: "✗"}


@dataclass
class Outcome:
    """What happened in the process phase, for the summary."""
    counts: dict = field(default_factory=dict)   # status -> how many
    proposals: list = field(default_factory=list)
    processed: int = 0
    stopped: str = ""                            # why the run ended early, if it did
    halt: bool = False                           # the stop applies to the whole run, not just this folder


@dataclass
class FolderResult:
    code: int = 0
    summary: str = ""
    proposals: int = 0
    halt: bool = False


# --------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------
def open_state(args, run_dir: Path) -> StateStore:
    state_path = run_dir / "state.jsonl"
    if args.reset_state and state_path.exists():
        backup = state_path.with_name(f"state.{datetime.now():%Y%m%d-%H%M%S}.bak.jsonl")
        state_path.rename(backup)
        L.log(f"previous progress archived to {backup.name}")
    return StateStore(state_path)


def display_name(target: Target) -> str:
    """'Holiday photos (1AbCdE…wXyZ)' for a named folder ID, otherwise just the label."""
    if target.folder_id and target.label != target.folder_id:
        fid = target.folder_id
        return f"{target.label}  ({fid[:6]}…{fid[-4:]})" if len(fid) > 14 else f"{target.label}  ({fid})"
    if target.folder_id and len(target.folder_id) > 14:
        return f"{target.folder_id[:6]}…{target.folder_id[-4:]}"
    return target.label


def print_banner(args, describer, position: tuple) -> None:
    n, total = position
    what = "Drive descriptions WILL be written" if args.target == "description" else "files on the remote WILL be renamed"
    mode_text = f"APPLY - {what}" if args.apply else "DRY RUN - nothing on the remote will be changed"
    # log file (and -v): the full framed header with every setting.
    # console: a title line and one status line.
    head = f"{n}/{total}  {args.label}" if total > 1 else args.label
    status = ("APPLY: " + what) if args.apply else "DRY RUN (nothing is changed)"
    L.dual(
        L.box(f"  SESSION START  ·  {args.remote}  ·  target={args.target}  ·  describer={describer.label}  ·  "
              f"limit={args.limit}  ·  transfers={args.transfers}  ·  model-workers={args.model_workers}", [mode_text]),
        ["", L.rule(head), f"  {status}  ·  {args.target}  ·  {describer.label}  ·  batch {args.limit}"],
    )


# --------------------------------------------------------------------------
# download phase: the whole batch in one rclone call
# --------------------------------------------------------------------------
def download_phase(run: Run, batch: list, batch_dir: Path, bar) -> None:
    need = [e for e, action, _ in batch if action == "process"]  # applying a proposal needs no image
    if not need:
        return
    args = run.args
    L.dual(["", L.rule("DOWNLOAD"), f"downloading {len(need)} image(s) in one rclone call, {args.transfers} at a time"], [])
    bar.text(f"downloading {len(need)} image(s) ...")
    run.rclone.download_batch(args.remote, [e["Path"] for e in need], batch_dir, args.transfers,
                              lambda n: bar.text(f"downloading {min(n, len(need))}/{len(need)} ..."))
    for e in need:
        f = batch_dir / e["Path"]
        if f.is_file() and f.stat().st_size == e["Size"]:  # arrived complete
            run.prefetched[e["Path"]] = f
    missing = len(need) - len(run.prefetched)
    L.dual(f"downloaded {len(run.prefetched)}/{len(need)}" + (f"  ({missing} will be fetched one by one)" if missing else ""),
           f"  ! {missing} of {len(need)} did not arrive intact - fetching those one by one" if missing else [])


# --------------------------------------------------------------------------
# process phase: describe (worker threads) -> name -> rename (this thread, in order)
# --------------------------------------------------------------------------
def result_line(n: int, total: int, rec) -> str:
    """One console line per image: icon, counter, path, then what happened to it."""
    if rec.status in (PROPOSED, RENAMED) and rec.new_name:
        tail = f"→ {rec.new_name}"
    elif rec.status in (PROPOSED, DESCRIBED) and rec.description:
        tail = f'"{rec.description}"'
    else:
        tail = rec.reason
    return f"{ICONS.get(rec.status, '?')} {n}/{total}  {rec.original_path}  {tail}".rstrip()


def process_phase(run: Run, batch: list, pool: ThreadPoolExecutor, out: Outcome, bar) -> None:
    L.dual(["", L.rule("PROCESS")], [])
    # Descriptions start right away and run ahead of the renaming below, which stays
    # in this thread and in order - so names get the same -2/-3 suffixes as a
    # sequential run and --confirm prompts never overlap.
    futures = {
        n: pool.submit(describe_entry, run, entry, n)
        for n, (entry, action, _) in enumerate(batch, 1) if action == "process"
    }
    total = len(batch)
    run.step = lambda path, msg: bar.text(f"{path}  ·  {msg}")
    run.pause = bar.pause
    for n, (entry, action, prior) in enumerate(batch, 1):
        L.dual(f"[{n}/{total}] {entry['Path']}  ({fmt_size(entry['Size'])})", [])
        t0 = time.perf_counter()
        rec = process_entry(run, entry, action, prior, futures.get(n))
        run.state.put(rec)
        out.processed += 1
        out.counts[rec.status] = out.counts.get(rec.status, 0) + 1
        full = [f"      {rec.status.upper()} ({time.perf_counter() - t0:.1f}s): {rec.new_path or rec.reason}"]
        if rec.description and rec.status in (PROPOSED, RENAMED, DESCRIBED):
            full.append(f'      "{rec.description}"')
        # problems are shown even with -q; everything else needs the normal level
        L.dual(full, result_line(n, total, rec), level=0 if rec.status == ERROR else 1)
        if rec.status == PROPOSED:
            out.proposals.append(rec)
        bar()


def run_batch(run: Run, batch: list, run_dir: Path) -> Outcome:
    """Download + process, turning Ctrl+C / quit / lost internet into a tidy early stop."""
    out = Outcome()
    batch_dir = run_dir / "batch"
    shutil.rmtree(batch_dir, ignore_errors=True)  # leftovers from an interrupted run
    pool = ThreadPoolExecutor(max_workers=run.args.model_workers)
    mode = "apply" if run.apply else "dry-run"
    try:
        if batch:
            # ONE bar for the folder: its second line says "downloading ..." and then what is
            # being described. enrich_print=False keeps our lines as written (no "on N:" prefix).
            with alive_bar(len(batch), title=mode.upper(), dual_line=True, enrich_print=False,
                           disable=L.verbosity == 0) as bar:
                download_phase(run, batch, batch_dir, bar)
                process_phase(run, batch, pool, out, bar)
    except StopRun:
        out.stopped, out.halt = "stopped at your request", True
    except NetworkDown as exc:
        out.stopped = "internet unreachable - stopped. The image in progress was not recorded, so the next run retries it"
        out.halt = True
        L.file(f"      {exc}")
    except KeyboardInterrupt:
        out.stopped, out.halt = "interrupted - progress so far is saved", True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # drop descriptions nobody will use
        shutil.rmtree(batch_dir, ignore_errors=True)
        run.state.export(run_dir / "manifest.json", run_dir / "manifest.csv")
    return out


# --------------------------------------------------------------------------
# summary
# --------------------------------------------------------------------------
def print_summary(args, out: Outcome, run_dir: Path, skipped_reasons: dict, waiting: int, elapsed: float) -> str:
    errors = out.counts.get(ERROR, 0)
    remaining = waiting - out.processed  # counts images a stopped run never reached, too
    this_run = ", ".join(f"{n} {st}" for st, n in sorted(out.counts.items())) or "nothing to do"
    shown = "  ·  ".join(f"{n} {st}" for st, n in sorted(out.counts.items()) if st != ERROR)  # errors get their own count
    skipped = ", ".join(f"{n} ({r})" for r, n in sorted(skipped_reasons.items()))

    # log file (and -v): the full block
    notes = ([f"!  {out.stopped}"] if out.stopped else []) + [f"this run: {this_run}"]
    if skipped:
        notes.append(f"skipped:  {skipped}")
    if remaining:
        notes.append(f"remaining: {remaining} more image(s) still to process")
    notes += [f"manifest: {run_dir / 'manifest.csv'}", f"          {run_dir / 'manifest.json'}"]
    full = ["", L.rule("SUMMARY", 56), f"  ✓  Done      {out.processed - errors}", f"  ✗  Errors    {errors}",
            f"  ⏱  Elapsed   {elapsed:.1f}s", *[f"  {n}" for n in notes], "─" * 56, ""]

    # console: result first (always shown), details only if there are any
    result = f"{shown or ('nothing to do' if not out.processed else '')}  ·  {errors} error{'s' if errors != 1 else ''}  ·  {elapsed:.1f}s".lstrip(" ·")
    L.file(full)
    if L.verbosity >= 2:
        L.console(full)
    else:
        L.console(f"  {result}", level=0)
        if out.stopped:
            L.console(f"  ! {out.stopped}", level=0)
        details = []
        if skipped:
            details.append(f"skipped: {skipped}")
        if remaining:
            details.append(f"{remaining} more to do in later runs")
        details.append(f"manifest: {run_dir / 'manifest.csv'}")
        L.console([f"  {d}" for d in details], level=1)

    L.master(
        f"{L.ts()}  {args.remote}  {'apply' if args.apply else 'dry-run'}  processed={out.processed} "
        f"errors={errors} remaining={remaining} elapsed={elapsed:.0f}s" + ("  STOPPED" if out.stopped else "")
    )
    return result


# The flags that must be repeated in the "apply these" command, or it would act on something else.
_CARRY_VALUES = [("--target", "target"), ("--ext", "ext"), ("--workdir", "workdir"),
                 ("--desc-max-chars", "desc_max_chars"), ("--max-words", "max_words"), ("--max-chars", "max_chars"),
                 ("--rclone", "rclone"), ("--rclone-flags", "rclone_flags"), ("--config", "config"),
                 ("--drive-remote", "drive_remote")]
_CARRY_SWITCHES = [("-R", "recursive"), ("--overwrite-description", "overwrite_description")]


def apply_command(args, limit: int, only_ids: list = None) -> str:
    """The command that applies what this dry run proposed - same settings, and (when
    `only_ids` is given) just the folders that actually have proposals."""
    parts = ["python", Path(sys.argv[0]).name]
    if args.remote:
        parts.append(args.remote)
    for fid in (only_ids if only_ids is not None else args.folder_id) or []:
        parts += ["--folder-id", fid]
    for flag, dest in _CARRY_VALUES:
        value = getattr(args, dest)
        if value not in (None, "") and value != args.defaults.get(dest):
            parts += [flag, str(value)]
    parts += [flag for flag, dest in _CARRY_SWITCHES if getattr(args, dest)]
    parts += ["--apply", "--only-proposed", "--limit", str(limit)]
    return subprocess.list2cmdline(parts) if os.name == "nt" else shlex.join(parts)


# --------------------------------------------------------------------------
# one folder
# --------------------------------------------------------------------------
def ensure_describer_ready(describer, batch: list) -> None:
    """Preflight once per run, and only if some image will actually be described."""
    if getattr(describer, "checked", False) or not any(action == "process" for _, action, _ in batch):
        return
    describer.preflight()
    describer.checked = True


def run_one(args, describer, position: tuple) -> FolderResult:
    run_dir = run_dir_for(Path(args.workdir), args.remote)
    tmpdir = run_dir / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    L.register(run_dir.name, Path(args.workdir) / "logs")

    rclone = Rclone(args.rclone, split_command(args.rclone_flags) if args.rclone_flags else [])
    print_banner(args, describer, position)
    try:
        L.log(f"rclone: {rclone.version()}", level=2)
    except RcloneError as exc:
        L.error(f"ERROR: {exc}")
        return FolderResult(2, FAILED, halt=True)   # no rclone = no point trying the other folders
    state = open_state(args, run_dir)

    L.dual(["", L.rule("SCAN")], [])
    try:
        listing, entries = list_images(rclone, args)
    except RcloneError as exc:
        L.error(f"ERROR: {args.label}: {exc}")
        return FolderResult(2, FAILED)
    L.file(f"found {len(entries)} image(s) ({len(listing)} files total)")

    drive = None
    if args.target == "description" and args.apply:  # fail now, not after the first model call
        if entries and not entries[0].get("ID"):
            L.error("ERROR: this remote does not list file IDs (not Google Drive?) - use --target name")
            return FolderResult(2, FAILED)
        drive = DriveApi(rclone, args.remote, args.drive_api_url)
        try:
            drive.ensure_ready()
        except RcloneError as exc:
            L.error(f"ERROR: {exc}")
            return FolderResult(2, FAILED)

    taken, renamed_paths = known_names(listing, entries, state, args.remote)
    batch, skipped_reasons, waiting = make_plan(entries, state, args, renamed_paths)
    n_skipped = sum(skipped_reasons.values())
    later = waiting - len(batch)
    L.dual(
        f"plan: {len(batch)} to process now, {n_skipped} skipped, {later} left for later runs",
        "  " + "  ·  ".join([f"{len(entries)} image{'s' if len(entries) != 1 else ''} found", f"{len(batch)} to do now"]
                            + ([f"{n_skipped} skipped"] if n_skipped else []) + ([f"{later} later"] if later else [])),
    )

    try:
        ensure_describer_ready(describer, batch)
    except DescribeError as exc:
        L.error(f"ERROR: {exc}")
        return FolderResult(2, FAILED, halt=True)   # same describer for every folder

    t_start = time.perf_counter()
    ctx = Run(args, rclone, describer, state, taken, tmpdir)
    ctx.drive = drive
    out = run_batch(ctx, batch, run_dir)
    result = print_summary(args, out, run_dir, skipped_reasons, waiting, time.perf_counter() - t_start)

    if out.stopped.startswith("internet"):
        code = 3
    else:
        code = 1 if out.counts.get(ERROR) else 0
    return FolderResult(code, result, proposals=len(out.proposals), halt=out.halt)


# --------------------------------------------------------------------------
# the whole run
# --------------------------------------------------------------------------
def run(args) -> int:
    L.set_verbosity(0 if args.quiet else 2 if args.verbose else 1)
    try:
        targets = resolve_targets(args, SCRIPT_DIR)
    except ConfigError as exc:
        L.error(f"ERROR: {exc}")
        return 2
    describer = build_describer(args)

    results = []   # (target, FolderResult)
    for n, target in enumerate(targets, 1):
        folder_args = copy.copy(args)            # per-folder copy: the originals feed the "apply" hint
        folder_args.remote = target.remote if target.remote.endswith(":") else target.remote.rstrip("/\\")
        folder_args.recursive = target.recursive
        folder_args.label = display_name(target)
        result = run_one(folder_args, describer, (n, len(targets)))
        results.append((target, result))
        if result.halt:
            if n < len(targets):
                L.console(f"\n  stopping - {len(targets) - n} more folder(s) not processed", level=0)
            break

    if len(results) > 1:
        L.console(["", L.rule("ALL FOLDERS")] + [f"  {display_name(t):<40.40}  {r.summary}" for t, r in results])

    with_proposals = [(t, r) for t, r in results if r.proposals]
    if with_proposals and not args.apply:
        # every folder has some -> the original selection (or none: "all folders in the config") still fits;
        # otherwise name just the ones that do, so the broken/empty ones are not dragged along
        only_ids = None
        if len(with_proposals) < len(targets) and not args.remote:
            only_ids = [t.folder_id for t, _ in with_proposals]
        limit = min(max(r.proposals for _, r in with_proposals), MAX_LIMIT)
        L.console(["", "Happy with the proposals? Apply exactly these (no model calls repeated):",
                   f"  {apply_command(args, limit, only_ids)}"])
    return max(r.code for _, r in results)
