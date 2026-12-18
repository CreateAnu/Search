"""The run itself, as small phases: setup -> scan -> plan -> download -> process -> summary,
repeated for every folder the run was pointed at."""
from __future__ import annotations

import copy
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


from .cleaner import clean_after_batch
from .config import DESCRIBED, ERROR, PROPOSED, REJECTED, RENAMED, SKIPPED
from .describers import build_describer
from .detect import resolve_describer
from .drive_api import DriveApi
from .errors import AuthExpired, ConfigError, DescribeError, NetworkDown, NoFolders, RcloneError, StopRun
from .folders import (DEFAULT_CONFIG, Target, build_context, extract_folder_id, find_config,
                      resolve_targets, save_folder)
from . import uiproto
from .logger import L, Progress
from .planner import known_names, list_images, make_plan
from .processor import Run, describe_entry, process_entry
from .rclone import Rclone
from .review import apply_edits, find_preview, parse_edits
from .smart import fmt_size, split_command
from .state import StateStore, rec_key, run_dir_for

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


def context_info(parts: list, text: str) -> str:
    """'context: rules.md + jaipur.md + 1 note (~1,200 tokens)' - and a hint when it is big enough to need a larger -c."""
    if not text:
        return ""
    tokens = max(1, len(text) // 4)   # rough: ~4 characters per token (more tokens for non-English text)
    info = f"context: {' + '.join(parts)} (~{tokens:,} tokens)"
    if tokens > 2500:
        info += f" - start llama-server with -c of at least {tokens + 2000:,} per request"
    return info


# (text for the log file, text for the screen) per mode
LOGIN_STOP = "Google Drive login expired - stopped. Reconnect it (rclone config reconnect), then run again; nothing was lost"

MODE_TEXT = {
    "preview": ("DRY RUN - nothing on the remote will be changed", "dry run, nothing is changed"),
    "guided": ("REVIEW - you approve every batch before anything is written", ""),    # the prompt says it; no need to repeat
    "auto": ("AUTO - every batch is applied without asking", "auto-apply, no questions"),
}


def print_banner(args, describer, position: tuple, mode: str) -> None:
    n, total = position
    what = {"description": "Drive descriptions WILL be written", "name": "files on the remote WILL be renamed",
            "both": "Drive descriptions WILL be written and files on the remote WILL be renamed"}[args.target]
    full_text, short_text = MODE_TEXT.get(mode, (f"APPLY - {what}", f"APPLY: {what}"))
    if mode in ("guided", "auto"):
        full_text += f" ({what})" if mode == "auto" else ""
    head = f"{n}/{total}  {args.label}" if total > 1 else args.label
    uiproto.emit("folder", index=n, total=total, label=args.label, target=args.target, model=describer.label,
                 event=getattr(args, "event_text", ""), mode=mode)
    L.dual(
        L.box(f"  SESSION START  ·  {args.remote}  ·  target={args.target}  ·  describer={describer.label}  ·  "
              f"batch={args.batch_size}  ·  transfers={args.transfers}  ·  model-workers={args.model_workers}", [full_text]),
        ["", L.rule(head), "  " + "  ·  ".join(x for x in (short_text, args.target, describer.label, f"{args.batch_size} per batch") if x)]
        + ([f"  {args.context_info}"] if getattr(args, "context_info", "") else []),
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
def _shorten(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def result_line(n: int, total: int, rec) -> list:
    """Two console lines per image: the file as it was, then what it becomes (new name / short line / the reason)."""
    if rec.status in (PROPOSED, RENAMED) and rec.new_name:
        tail = f"→ {rec.new_name}"
    elif rec.status in (PROPOSED, DESCRIBED) and rec.description:
        tail = rec.short or f'"{rec.description}"'
    else:
        tail = rec.reason
    head = f"{ICONS.get(rec.status, '?')} {n}/{total}  {_shorten(rec.original_path, 60)}"
    return [head, f"        {tail}"] if tail else [head]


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
        if rec.short and rec.status in (PROPOSED, RENAMED, DESCRIBED):
            full.append(f'      short: "{rec.short}"')
        if rec.description and rec.status in (PROPOSED, RENAMED, DESCRIBED):
            full.append(f'      "{rec.description}"')
        # problems are shown even with -q; everything else needs the normal level. After you have
        # just reviewed a batch, the apply step only reports problems (no second copy of every row).
        if getattr(run.args, "show_rows", True) or rec.status in (ERROR, SKIPPED):
            L.dual(full, result_line(n, total, rec), level=0 if rec.status == ERROR else 1)
        else:
            L.file(full)
        uiproto.emit("item", key=rec_key(rec), phase="write" if run.apply else "preview", n=n, total=total,
                     status=rec.status, original=rec.original_path, new_name=rec.new_name, short=rec.short,
                     description=rec.description, reason=rec.reason)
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
        if batch:
            # ONE bar for the folder: its second line says "downloading ..." and then what is
            # being described. enrich_print=False keeps our lines as written (no "on N:" prefix).
            with Progress(len(batch)) as bar:
                if run.apply:
                    bar.text("writing to Drive ...")
                download_phase(run, batch, batch_dir, bar)
                process_phase(run, batch, pool, out, bar)
    except StopRun:
        out.stopped, out.halt = "stopped at your request", True
    except NetworkDown as exc:
        out.stopped = "internet unreachable - stopped. The image in progress was not recorded, so the next run retries it"
        out.halt = True
        L.file(f"      {exc}")
    except AuthExpired as exc:
        if exc.rec is not None:
            run.state.put(exc.rec)
            out.counts[exc.rec.status] = out.counts.get(exc.rec.status, 0) + 1
        out.stopped, out.halt = LOGIN_STOP, True
        L.file(f"      {exc}")
        L.console(["", f"  ! {exc}"], level=0)
        uiproto.emit("auth_expired", message=str(exc))
    except RcloneError as exc:
        if not exc.auth:
            raise
        out.stopped, out.halt = LOGIN_STOP, True       # e.g. the download call found the login dead
        L.file(f"      {exc}")
        L.console(["", f"  ! {exc}"], level=0)
        uiproto.emit("auth_expired", message=str(exc))
    except KeyboardInterrupt:
        out.stopped, out.halt = "interrupted - progress so far is saved", True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # drop descriptions nobody will use
        shutil.rmtree(batch_dir, ignore_errors=True)
        run.state.export(run_dir / "manifest.json", run_dir / "manifest.csv")
        if getattr(run.args, "clean_after_batch", False):
            note = clean_after_batch(run, run_dir, batch_dir, Path(run.args.workdir),
                                     getattr(run.args, "face_cache_days", 30), getattr(run.args, "face_cache_max_mb", 500))
            L.log(f"  {note}", also_print=False)
            L.console(f"  {note}", level=2)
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
    uiproto.emit("summary", result=result, errors=errors, left=remaining, stopped=out.stopped, written=dict(out.counts),
                 skipped=skipped, manifest=str(run_dir / "manifest.csv"), elapsed=round(elapsed, 1))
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


# --------------------------------------------------------------------------
# one folder: open it once, then run one or more rounds on it
# --------------------------------------------------------------------------
@dataclass
class FolderCtx:
    """A folder that has been scanned. Rounds reuse it, so the (slow) listing happens once."""
    args: object
    rclone: Rclone
    state: StateStore
    run_dir: Path
    tmpdir: Path
    listing: list
    entries: list
    taken: dict
    renamed_paths: set
    drive: object = None


@dataclass
class Round:
    out: Outcome = field(default_factory=Outcome)
    skipped: dict = field(default_factory=dict)
    waiting: int = 0          # images that still needed work when the round began
    planned: int = 0          # how many of them this round took
    elapsed: float = 0.0
    failed: bool = False      # the round could not start (e.g. the model server is down)


def ensure_describer_ready(describer, batch: list) -> None:
    """Preflight once per run, and only if some image will actually be described."""
    if getattr(describer, "checked", False) or not any(action == "process" for _, action, _ in batch):
        return
    describer.preflight()
    describer.checked = True


def open_folder(args, describer, position: tuple, mode: str):
    """Scan the folder. Returns a FolderCtx, or a FolderResult when it cannot be used."""
    run_dir = run_dir_for(Path(args.workdir), args.remote)
    tmpdir = run_dir / "tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    L.register(run_dir.name, Path(args.workdir) / "logs")

    rclone = Rclone(args.rclone, split_command(args.rclone_flags) if args.rclone_flags else [])
    print_banner(args, describer, position, mode)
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
        if exc.auth:
            uiproto.emit("auth_expired", message=str(exc))
        return FolderResult(4 if exc.auth else 2, FAILED, halt=exc.auth)   # the same login serves every folder
    L.file(f"found {len(entries)} image(s) ({len(listing)} files total)")

    drive = None
    if args.target in ("description", "both") and mode != "preview":   # fail now, not after the first model call
        if entries and not entries[0].get("ID"):
            L.error("ERROR: this remote does not list file IDs (not Google Drive?) - use target = \"name\"")
            return FolderResult(2, FAILED)
        drive = DriveApi(rclone, args.remote, args.drive_api_url)
        try:
            drive.ensure_ready()
        except RcloneError as exc:
            L.error(f"ERROR: {exc}")
            return FolderResult(2, FAILED)

    taken, renamed_paths = known_names(listing, entries, state, args.remote)
    return FolderCtx(args, rclone, state, run_dir, tmpdir, listing, entries, taken, renamed_paths, drive)


def do_round(ctx: FolderCtx, describer, *, apply: bool, limit: int, retry_errors: bool,
             only_proposed: bool = False, only_keys=None, redo_proposals: bool = False, show_rows: bool = True) -> Round:
    """One batch: plan -> download -> describe/write -> record."""
    a = copy.copy(ctx.args)
    a.apply, a.only_proposed, a.batch_size, a.retry_errors = apply, only_proposed, limit, retry_errors
    a.only_keys, a.redo_proposals, a.show_rows = only_keys, redo_proposals, show_rows
    batch, skipped, waiting = make_plan(ctx.entries, ctx.state, a, ctx.renamed_paths)
    n_skipped, later = sum(skipped.values()), waiting - len(batch)
    first = not getattr(ctx, "plan_shown", False)
    if show_rows:
        ctx.plan_shown = True
    L.dual(
        f"plan: {len(batch)} to process now, {n_skipped} skipped, {later} left for later runs",
        (["  " + "  ·  ".join([f"{len(ctx.entries)} image{'s' if len(ctx.entries) != 1 else ''} found", f"{len(batch)} to do now"]
                              + ([f"{n_skipped} skipped"] if n_skipped else []) + ([f"{later} later"] if later else []))]
         if first else ["", "  " + "  ·  ".join([f"next {len(batch)}"] + ([f"{later} after that"] if later else []))])
        if show_rows else [],
    )
    rnd = Round(skipped=skipped, waiting=waiting, planned=len(batch))
    if show_rows:
        uiproto.emit("plan", found=len(ctx.entries), todo=len(batch), skipped=n_skipped, later=later, first=first)
    try:
        ensure_describer_ready(describer, batch)
    except DescribeError as exc:
        L.error(f"ERROR: {exc}")
        rnd.failed = True
        rnd.out.halt = True      # the same model serves every folder
        return rnd
    t0 = time.perf_counter()
    run = Run(a, ctx.rclone, describer, ctx.state, ctx.taken, ctx.tmpdir)
    run.drive = ctx.drive
    run.review_dir = ctx.run_dir / "review"
    rnd.out = run_batch(run, batch, ctx.run_dir)
    rnd.elapsed = time.perf_counter() - t0
    return rnd


def code_for(out: Outcome) -> int:
    if out.stopped.startswith("internet"):
        return 3
    if out.stopped == LOGIN_STOP:
        return 4
    return 1 if out.counts.get(ERROR) else 0


def single_round(ctx: FolderCtx, describer, apply: bool) -> FolderResult:
    """--dry-run (preview one batch) and --apply (write one batch, no preview): one round, one summary."""
    a = ctx.args
    rnd = do_round(ctx, describer, apply=apply, limit=a.batch_size, retry_errors=a.retry_errors,
                   only_proposed=a.only_proposed)
    if rnd.failed:
        return FolderResult(2, FAILED, halt=True)
    result = print_summary(a, rnd.out, ctx.run_dir, rnd.skipped, rnd.waiting, rnd.elapsed)
    return FolderResult(code_for(rnd.out), result, proposals=len(rnd.out.proposals), halt=rnd.out.halt)


# --------------------------------------------------------------------------
# the guided flow: preview a batch -> ask -> apply exactly that batch -> next batch
# --------------------------------------------------------------------------
def ask_batch(count: int, target: str) -> str:
    """'y' / 'n' / 'a'. Only an explicit answer counts: Enter asks again, end-of-input means no."""
    plural = "s" if count != 1 else ""
    what = {"description": f"description{plural}", "name": f"rename{plural}",
            "both": f"description{plural} + rename{plural}"}[target]
    question = f"\n  Write {count} {what}?   [y] yes   [n] stop   [a] yes to all the rest  > "
    while True:
        try:
            ans = input(question).strip().lower()
        except EOFError:
            return "n"
        if ans in ("y", "yes"):
            return "y"
        if ans in ("n", "no", "q", "quit"):
            return "n"
        if ans in ("a", "all"):
            return "a"


def ask_in_browser(ctx: FolderCtx, proposals: list, target: str) -> tuple:
    """The page shows the batch one photo at a time: a preview, the short title (it becomes the file name) and the
    description, each editable, and a tick box to leave a photo out. It sends back y / n / a plus

      * reject - the keys of the photos that were left out (marked as declined, so they are not offered again)
      * edits  - {key: {short, description}} for the photos whose text was changed

    Edits are written into the saved proposals here, before anything is written to Drive, so the write step uses
    exactly the text that was approved. Returns (answer, the proposals to write)."""
    review_dir = ctx.run_dir / "review"
    cap = ctx.args.desc_max_chars
    items = []
    for r in proposals:
        key = rec_key(r)
        thumb = find_preview(review_dir, key)
        items.append({"key": key, "original": r.original_path, "new_name": r.new_name, "short": r.short,
                      "description": r.description, "thumb_path": str(thumb) if thumb else ""})
    uiproto.emit("ask", count=len(proposals), target=target, max_chars=cap, items=items)
    msg = uiproto.read_message()
    answer = msg.get("answer") if msg.get("answer") in ("y", "n", "a") else "n"     # a closed page means stop
    if answer == "n":
        return "n", proposals
    reject = {str(k) for k in msg.get("reject", [])} if isinstance(msg.get("reject"), list) else set()
    kept = []
    for r in proposals:
        if rec_key(r) in reject:
            r.status, r.reason = REJECTED, "left out in the review"
            ctx.state.put(r)
            uiproto.emit("item", key=rec_key(r), phase="write", status=REJECTED, original=r.original_path, new_name="",
                         short=r.short, description=r.description, reason=r.reason)
        else:
            kept.append(r)
    edited = apply_edits(ctx.state, ctx.taken, kept, parse_edits(msg.get("edits")), cap)
    if edited:
        L.log(f"  {edited} photo(s) edited in the browser before writing", also_print=False)
    return answer, kept


def fmt_elapsed(seconds: float) -> str:
    return f"{seconds:.0f}s" if seconds < 120 else f"{seconds / 60:.1f} min"


def guided_folder(ctx: FolderCtx, describer, auto: bool) -> FolderResult:
    try:
        return _guided_folder(ctx, describer, auto)
    finally:
        shutil.rmtree(ctx.run_dir / "review", ignore_errors=True)     # the review pictures are only needed while asking


def _guided_folder(ctx: FolderCtx, describer, auto: bool) -> FolderResult:
    a = ctx.args
    t_start = time.perf_counter()
    applied: dict = {}              # status -> count, for what was really written
    errors, halt, stopped = 0, False, ""
    unapplied = 0                   # reviewed but not written (you said stop)
    retry = a.retry_errors          # earlier failures are retried once, at the start - not again every round
    skipped: dict = {}
    approve_all = auto

    while True:
        # 1. describe a batch and show it (nothing is written yet)
        shutil.rmtree(ctx.run_dir / "review", ignore_errors=True)
        ctx.args.review_previews = uiproto.enabled and not approve_all     # pictures are only needed when the page will ask
        pre = do_round(ctx, describer, apply=False, limit=a.batch_size, retry_errors=retry, redo_proposals=True)
        retry = False
        skipped = pre.skipped or skipped
        errors += pre.out.counts.get(ERROR, 0)
        if pre.failed or pre.out.halt:
            halt, stopped = True, pre.out.stopped
            break
        proposals = pre.out.proposals
        if proposals:
            # 2. ask
            if not approve_all:
                if uiproto.enabled:
                    answer, proposals = ask_in_browser(ctx, proposals, a.target)
                else:
                    answer = ask_batch(len(proposals), a.target)
                if answer == "n":
                    unapplied, stopped = len(proposals), "stopped - the proposals stay saved; run again to continue"
                    break
                approve_all = answer == "a"
                if not proposals:                      # every row was unticked: nothing to write, on to the next batch
                    if pre.waiting <= pre.planned:
                        break
                    continue
            # 3. write exactly those images - no more model calls, nothing you have not seen
            keys = {rec_key(r) for r in proposals}
            wr = do_round(ctx, describer, apply=True, limit=len(proposals), retry_errors=False,
                          only_proposed=True, only_keys=keys, show_rows=False)
            for status, n in wr.out.counts.items():
                if status == ERROR:
                    errors += n
                else:
                    applied[status] = applied.get(status, 0) + n
            wrote = "  ·  ".join(f"{n} {st}" for st, n in sorted(wr.out.counts.items()) if st != ERROR)
            if wrote:
                L.console(f"  ✓ written: {wrote}", level=1)
            uiproto.emit("written", counts=dict(wr.out.counts))
            if wr.out.halt:
                halt, stopped = True, wr.out.stopped
                break
        if pre.waiting <= pre.planned:     # that batch was the last one
            break

    # what is left, for the summary
    left = make_plan(ctx.entries, ctx.state, _quiet_plan_args(a), ctx.renamed_paths)[2]
    result = guided_summary(a, ctx, applied, errors, skipped, left, unapplied, stopped, time.perf_counter() - t_start)
    code = 3 if stopped.startswith("internet") else 4 if stopped == LOGIN_STOP else (1 if errors else 0)
    return FolderResult(code, result, proposals=unapplied, halt=halt)


def _quiet_plan_args(args):
    a = copy.copy(args)
    a.apply, a.only_proposed, a.only_keys, a.redo_proposals, a.retry_errors = False, False, None, False, False
    a.batch_size = 10 ** 9
    return a


def guided_summary(args, ctx: FolderCtx, applied: dict, errors: int, skipped: dict, left: int,
                   unapplied: int, stopped: str, elapsed: float) -> str:
    written = "  ·  ".join(f"{n} {st}" for st, n in sorted(applied.items()))
    result = f"{written or 'nothing written'}  ·  {errors} error{'s' if errors != 1 else ''}  ·  {fmt_elapsed(elapsed)}"
    skipped_txt = ", ".join(f"{n} ({r})" for r, n in sorted(skipped.items()))
    L.file(["", L.rule("SUMMARY", 56), f"  {result}", *([f"  ! {stopped}"] if stopped else []),
            *([f"  skipped: {skipped_txt}"] if skipped_txt else []), f"  still to do: {left}",
            f"  manifest: {ctx.run_dir / 'manifest.csv'}", "─" * 56, ""])
    uiproto.emit("summary", result=result, errors=errors, left=left, stopped=stopped, written=applied,
                 skipped=skipped_txt, manifest=str(ctx.run_dir / "manifest.csv"), elapsed=round(elapsed, 1))
    L.console(["", f"  {'✓' if not errors and not stopped else '!'} {result}"], level=0)
    if stopped:
        L.console(f"  ! {stopped}", level=0)
    details = ([f"skipped: {skipped_txt}"] if skipped_txt else []) \
        + ([f"{left} more image{'s' if left != 1 else ''} still to do - run again to continue"] if left else []) \
        + [f"manifest: {ctx.run_dir / 'manifest.csv'}"]
    L.console([f"  {d}" for d in details], level=1)
    L.master(f"{L.ts()}  {args.remote}  guided  written={sum(applied.values())} errors={errors} left={left} "
             f"elapsed={elapsed:.0f}s" + ("  STOPPED" if stopped else ""))
    return result


# --------------------------------------------------------------------------
# first run: no folder known yet -> ask for one (and offer to remember it)
# --------------------------------------------------------------------------
def first_run_prompt(args) -> bool:
    try:
        print("\nNo folder is set up yet.")
        raw = input("  Paste a Google Drive folder link or ID (Enter to quit): ").strip()
        if not raw:
            return False
        folder_id = extract_folder_id(raw)
        name = input("  A short name for it (optional): ").strip()
        args.folder_id = [folder_id]
        path = find_config(args.config, SCRIPT_DIR) or (SCRIPT_DIR / DEFAULT_CONFIG)
        if input(f"  Remember it in {path.name}, so you need not paste it again? [Y/n] ").strip().lower() in ("", "y", "yes"):
            template = SCRIPT_DIR / "settings.example.toml"
            save_folder(path, folder_id, name, template.read_text(encoding="utf-8") if template.is_file() else "")
            print(f"  saved to {path}")
        return True
    except (EOFError, ConfigError) as exc:
        if isinstance(exc, ConfigError):
            L.error(f"ERROR: {exc}")
        return False


# --------------------------------------------------------------------------
# the whole run
# --------------------------------------------------------------------------
def face_tools(args) -> int:
    """--faces-check / --faces-try: work on this computer only, no Drive and no model server."""
    from .faces import FaceStep, check_gallery, try_images
    from .folders import find_config, load_config
    from .settings import apply_settings
    try:
        config_path = find_config(args.config, SCRIPT_DIR)
        cfg = load_config(config_path) if config_path else None
        apply_settings(args, cfg.settings if cfg else {}, config_path.parent if config_path else SCRIPT_DIR)
        if not args.faces:
            raise ConfigError("no faces folder: create one next to settings.toml (faces/Phoebe/*.jpg, faces/Joey/*.jpg ...), "
                              "or pass --faces DIR")
        step = FaceStep(Path(args.faces), args.face_model, args.face_threshold, args.face_margin, args.face_min_size,
                        args.face_max_faces, args.face_det_size, args.face_det_thresh,
                        cache_dir=Path(args.workdir) / "face_cache", add_names=args.face_names in ("add", "rewrite"))
        return check_gallery(step) if args.faces_check else try_images(step, args.faces_try)
    except ConfigError as exc:
        L.error(f"ERROR: {exc}")
        return 2


def interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def choose_mode(args) -> str:
    """preview = look only | guided = look, ask, write | auto = look and write, no questions | apply = write at once."""
    if args.apply:
        return "apply"
    if args.dry_run:
        return "preview"
    if args.yes:
        return "auto"
    if getattr(args, "ui_events", False):          # the browser page answers the questions
        return "guided"
    # nobody to answer questions (cron, a pipe)? then never write without an explicit --yes
    return "guided" if interactive() else "preview"


def build_face_step(args):
    """The face-recognition step, or None when there is no faces folder (nothing is imported then)."""
    if not args.faces:
        return None
    from .faces import FaceStep
    step = FaceStep(Path(args.faces), args.face_model, args.face_threshold, args.face_margin, args.face_min_size,
                    args.face_max_faces, args.face_det_size, args.face_det_thresh,
                    cache_dir=Path(args.workdir) / "face_cache", add_names=args.face_names in ("add", "rewrite"))
    step.prepare()
    return step


def run(args) -> int:
    L.set_verbosity(0 if args.quiet else 2 if args.verbose else 1)
    if getattr(args, "ui", False):
        from .webui import serve
        return serve(args)
    uiproto.enabled = bool(getattr(args, "ui_events", False))
    if args.faces_check or args.faces_try:
        return face_tools(args)
    if getattr(args, "extract", False):                  # find the people in the Drive folder(s); describes nothing
        from .extract import run_extract
        return run_extract(args)
    try:
        try:
            targets = resolve_targets(args, SCRIPT_DIR)
        except NoFolders:
            if not (interactive() and first_run_prompt(args)):
                raise
            targets = resolve_targets(args, SCRIPT_DIR)
        if args.confirm and args.model_workers > 1:
            raise ConfigError("--confirm asks one question at a time; set model_workers to 1")
        note = resolve_describer(args)
        describer = build_describer(args)
        args.face_step = build_face_step(args)           # None unless a faces folder is set up; may download the models once
        contexts = [build_context(t) for t in targets]   # (text, [what went in]) per folder; a typo stops the run here
    except ConfigError as exc:
        L.error(f"ERROR: {exc}")
        return 2
    if note:
        L.console(f"  {note}")

    mode = choose_mode(args)
    if mode == "preview" and not args.dry_run and not args.apply:
        L.console("  not at a terminal, so this is a preview only (add --yes to write without questions)", level=1)

    results = []   # (target, FolderResult)
    for n, target in enumerate(targets, 1):
        describer.context, context_parts = contexts[n - 1]
        describer.event = target.event
        folder_args = copy.copy(args)
        folder_args.remote = target.remote if target.remote.endswith(":") else target.remote.rstrip("/\\")
        folder_args.recursive = target.recursive
        folder_args.label = display_name(target)
        folder_args.event_text = target.event
        folder_args.context_info = context_info(context_parts, describer.context)
        if target.event:
            folder_args.context_info = (folder_args.context_info + "  |  " if folder_args.context_info else "") + f"event: {target.event}"
        ctx = open_folder(folder_args, describer, (n, len(targets)), mode)
        if isinstance(ctx, FolderResult):
            result = ctx
        elif mode in ("guided", "auto"):
            result = guided_folder(ctx, describer, auto=(mode == "auto"))
        else:
            result = single_round(ctx, describer, apply=(mode == "apply"))
        results.append((target, result))
        if result.halt:
            if n < len(targets):
                L.console(f"\n  stopping - {len(targets) - n} more folder(s) not processed", level=0)
            break

    if len(results) > 1:
        L.console(["", L.rule("ALL FOLDERS")] + [f"  {display_name(t):<40.40}  {r.summary}" for t, r in results])
    if mode == "preview" and any(r.proposals for _, r in results):
        L.console(["", "Looks right? Run again without --dry-run to approve and apply "
                       "(add --yes to skip the questions)."] if args.dry_run else
                  ["", "Looks right? Run it in a terminal to approve and apply, or add --yes."])
    return max(r.code for _, r in results)
