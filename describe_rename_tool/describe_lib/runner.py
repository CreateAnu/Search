"""The run itself, as small phases: setup -> scan -> plan -> download -> process -> summary."""
from __future__ import annotations

import os
import shlex
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from alive_progress import alive_bar

from .config import ERROR, MAX_LIMIT, PROPOSED, RENAMED
from .describers import build_describer
from .errors import NetworkDown, RcloneError, StopRun
from .logger import L
from .planner import known_names, list_images, make_plan
from .processor import Run, describe_entry, process_entry
from .rclone import Rclone
from .smart import fmt_size
from .state import StateStore, run_dir_for


@dataclass
class Outcome:
    """What happened in the process phase, for the summary."""
    counts: dict = field(default_factory=dict)   # status -> how many
    proposals: list = field(default_factory=list)
    processed: int = 0
    stopped: str = ""                            # why the run ended early, if it did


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


def print_banner(args, describer) -> None:
    mode_text = (
        "APPLY - files on the remote WILL be renamed" if args.apply
        else "DRY RUN - nothing on the remote will be changed"
    )
    L.banner(
        f"{args.remote}  ·  describer={describer.label}  ·  limit={args.limit}  ·  "
        f"transfers={args.transfers}  ·  model-workers={args.model_workers}", mode_text,
    )


# --------------------------------------------------------------------------
# download phase: the whole batch in one rclone call
# --------------------------------------------------------------------------
def download_phase(run: Run, batch: list, batch_dir: Path) -> None:
    need = [e for e, action, _ in batch if action == "process"]  # applying a proposal needs no image
    if not need:
        return
    args = run.args
    L.phase_header("download")
    L.log(f"downloading {len(need)} image(s) in one rclone call, {args.transfers} at a time")
    last = 0
    with alive_bar(len(need), title="DOWNLOAD", enrich_print=False) as bar:
        def progress(n: int) -> None:
            nonlocal last
            if n > last:
                bar(n - last)
                last = n
        run.rclone.download_batch(args.remote, [e["Path"] for e in need], batch_dir, args.transfers, progress)
    for e in need:
        f = batch_dir / e["Path"]
        if f.is_file() and f.stat().st_size == e["Size"]:  # arrived complete
            run.prefetched[e["Path"]] = f
    missing = len(need) - len(run.prefetched)
    L.log(f"downloaded {len(run.prefetched)}/{len(need)}"
          + (f"  ({missing} will be fetched one by one)" if missing else ""))


# --------------------------------------------------------------------------
# process phase: describe (worker threads) -> name -> rename (this thread, in order)
# --------------------------------------------------------------------------
def process_phase(run: Run, batch: list, pool: ThreadPoolExecutor, out: Outcome) -> None:
    L.phase_header("process")
    if not batch:
        return
    # Descriptions start right away and run ahead of the renaming below, which stays
    # in this thread and in order - so names get the same -2/-3 suffixes as a
    # sequential run and --confirm prompts never overlap.
    futures = {
        n: pool.submit(describe_entry, run, entry, n)
        for n, (entry, action, _) in enumerate(batch, 1) if action == "process"
    }
    mode = "apply" if run.apply else "dry-run"
    # enrich_print=False: keep our log lines exactly as written instead of having the
    # bar prefix every one with "on N:".
    with alive_bar(len(batch), title=mode.upper(), dual_line=True, enrich_print=False) as bar:
        run.step = lambda path, msg: bar.text(f"{path}  ·  {msg}")
        run.pause = bar.pause
        for n, (entry, action, prior) in enumerate(batch, 1):
            L.log(f"[{n}/{len(batch)}] {entry['Path']}  ({fmt_size(entry['Size'])})")
            t0 = time.perf_counter()
            rec = process_entry(run, entry, action, prior, futures.get(n))
            run.state.put(rec)
            out.processed += 1
            out.counts[rec.status] = out.counts.get(rec.status, 0) + 1
            L.log(f"      {rec.status.upper()} ({time.perf_counter() - t0:.1f}s): {rec.new_path or rec.reason}")
            if rec.description and rec.status in (PROPOSED, RENAMED):
                L.log(f'      "{rec.description}"')
            if rec.status == PROPOSED:
                out.proposals.append(rec)
            bar()


def run_batch(run: Run, batch: list, run_dir: Path) -> Outcome:
    """Download + process, turning Ctrl+C / quit / lost internet into a tidy early stop."""
    out = Outcome()
    batch_dir = run_dir / "batch"
    shutil.rmtree(batch_dir, ignore_errors=True)  # leftovers from an interrupted run
    pool = ThreadPoolExecutor(max_workers=run.args.model_workers)
    try:
        download_phase(run, batch, batch_dir)
        process_phase(run, batch, pool, out)
    except StopRun:
        out.stopped = "stopped at your request"
    except NetworkDown as exc:
        out.stopped = "internet unreachable - stopped. The image in progress was not recorded, so the next run retries it"
        L.log(f"      {exc}", also_print=False)
    except KeyboardInterrupt:
        out.stopped = "interrupted - progress so far is saved"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # drop descriptions nobody will use
        shutil.rmtree(batch_dir, ignore_errors=True)
        run.state.export(run_dir / "manifest.json", run_dir / "manifest.csv")
    return out


# --------------------------------------------------------------------------
# summary
# --------------------------------------------------------------------------
def print_summary(args, out: Outcome, run_dir: Path, skipped_reasons: dict, waiting: int, elapsed: float) -> None:
    errors = out.counts.get(ERROR, 0)
    remaining = waiting - out.processed  # counts images a stopped run never reached, too
    notes = []
    if out.stopped:
        notes.append(f"!  {out.stopped}")
    notes.append("this run: " + (", ".join(f"{n} {st}" for st, n in sorted(out.counts.items())) or "nothing to do"))
    if skipped_reasons:
        notes.append("skipped:  " + ", ".join(f"{n} ({r})" for r, n in sorted(skipped_reasons.items())))
    if remaining:
        notes.append(f"remaining: {remaining} more image(s) still to process")
    notes.append(f"manifest: {run_dir / 'manifest.csv'}")
    notes.append(f"          {run_dir / 'manifest.json'}")
    L.session_summary(out.processed - errors, errors, elapsed, notes)
    L.master(
        f"{L.ts()}  {args.remote}  {'apply' if args.apply else 'dry-run'}  processed={out.processed} "
        f"errors={errors} remaining={remaining} elapsed={elapsed:.0f}s" + ("  STOPPED" if out.stopped else "")
    )
    if out.proposals and not args.apply:
        L.log("Happy with the proposals? Apply exactly these (no model calls repeated):")
        L.log(f"  python {Path(sys.argv[0]).name} {args.remote} --apply --limit {min(len(out.proposals), MAX_LIMIT)}")


# --------------------------------------------------------------------------
# the whole run
# --------------------------------------------------------------------------
def run(args) -> int:
    args.remote = args.remote.rstrip("/\\") if not args.remote.endswith(":") else args.remote
    run_dir = run_dir_for(Path(args.workdir), args.remote)
    tmpdir = run_dir / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    L.register(run_dir.name, Path(args.workdir) / "logs")

    rclone = Rclone(args.rclone, shlex.split(args.rclone_flags, posix=(os.name != "nt")))
    describer = build_describer(args)
    print_banner(args, describer)
    try:
        L.log(f"rclone: {rclone.version()}")
    except RcloneError as exc:
        L.error(f"ERROR: {exc}")
        return 2
    state = open_state(args, run_dir)

    L.phase_header("scan")
    try:
        listing, entries = list_images(rclone, args)
    except RcloneError as exc:
        L.error(f"ERROR: {exc}")
        return 2
    L.log(f"found {len(entries)} image(s) ({len(listing)} files total)")

    taken, renamed_paths = known_names(listing, entries, state, args.remote)
    batch, skipped_reasons, waiting = make_plan(entries, state, args, renamed_paths)
    L.log(f"plan: {len(batch)} to process now, {sum(skipped_reasons.values())} skipped, {waiting - len(batch)} left for later runs")

    t_start = time.perf_counter()
    out = run_batch(Run(args, rclone, describer, state, taken, tmpdir), batch, run_dir)
    print_summary(args, out, run_dir, skipped_reasons, waiting, time.perf_counter() - t_start)

    if out.stopped.startswith("internet"):
        return 3
    return 1 if out.counts.get(ERROR) else 0
