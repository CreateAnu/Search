"""Scan the remote and decide which images get processed in this run."""
from __future__ import annotations

import os
import posixpath
from typing import Optional

from .config import DESCRIBED, ERROR, EXISTING, PROPOSED, REJECTED, RENAME_PENDING, RENAMED, SKIPPED
from .state import Record, StateStore, rec_key


def list_images(rclone, args) -> tuple:
    """(everything on the remote, just the images we care about, sorted)."""
    listing = rclone.list_files(args.remote, args.recursive, metadata=(args.target in ("description", "both")))
    exts = {"." + e.strip().lower().lstrip(".") for e in args.ext.split(",") if e.strip()}
    entries = [
        e for e in listing
        if not e.get("IsDir") and e.get("Size", -1) >= 0
        and os.path.splitext(e["Name"])[1].lower() in exts
    ]
    entries.sort(key=lambda e: e["Path"].lower())
    return listing, entries


def known_names(listing: list, entries: list, state: StateStore, remote: str) -> tuple:
    """(taken, renamed_paths). `taken` maps (folder, name) of every name already in
    use - real files and earlier proposals - so a new name can never collide."""
    taken: dict = {}
    for e in listing:
        taken[(posixpath.dirname(e["Path"]).lower(), e["Name"].lower())] = EXISTING
    live_keys = {rec_key(e) for e in entries}
    renamed_paths = set()
    for key, rec in state.records.items():
        if rec.base != remote:
            continue
        if rec.status == RENAMED:
            renamed_paths.add(rec.new_path)
        elif rec.status == PROPOSED and key in live_keys and rec.new_name:
            # setdefault: never overwrite a name a real file already holds
            taken.setdefault((posixpath.dirname(rec.new_path).lower(), rec.new_name.lower()), key)
    return taken, renamed_paths


def decide(entry: dict, rec: Optional[Record], apply: bool, retry_errors: bool, renamed_paths: set,
           redo_proposals: bool = False):
    """Returns (action, reason). action is 'process', 'apply-proposal' or 'skip'."""
    if entry["Path"] in renamed_paths:
        return "skip", "already renamed by this tool"
    if rec is None:
        return "process", ""
    if rec.status == RENAMED:
        return "skip", "already renamed"
    if rec.status == DESCRIBED:
        return "skip", "already described"
    if rec.status in (REJECTED, SKIPPED):
        return "skip", "declined in an earlier run" if rec.status == REJECTED else "skipped in an earlier run"
    if rec.status == ERROR:
        return ("process", "") if retry_errors else ("skip", "earlier error (use --retry-errors)")
    if rec.status == PROPOSED:
        if apply:
            return "apply-proposal", ""
        # a plain --dry-run leaves earlier proposals alone, so each preview moves on to new images;
        # the guided flow describes them again so you SEE what you are approving
        return ("process", "") if redo_proposals else ("skip", "already proposed")
    return "process", ""


def make_plan(entries: list, state: StateStore, args, renamed_paths: set) -> tuple:
    """(batch, skipped_reasons, total_waiting). `batch` is the first --batch-size images
    that still need work: a list of (entry, action, prior_record)."""
    todo: list = []
    skipped_reasons: dict = {}
    only_keys = getattr(args, "only_keys", None)   # guided flow: apply exactly the images just reviewed
    for entry in entries:
        if only_keys is not None and rec_key(entry) not in only_keys:
            continue
        unfinished = state.get(rec_key(entry))
        if args.target == "both" and unfinished and unfinished.status in (DESCRIBED, PROPOSED) \
                and RENAME_PENDING in unfinished.reason:
            todo.append((entry, "rename-only", unfinished))   # description is already on Drive; just the rename is left
            continue
        if args.target in ("description", "both") and not args.overwrite_description \
                and (entry.get("Metadata") or {}).get("description", "").strip():
            skipped_reasons["already has a Drive description"] = skipped_reasons.get("already has a Drive description", 0) + 1
            continue  # never overwrite text a person wrote
        prior = state.get(rec_key(entry))
        action, reason = decide(entry, prior, args.apply, args.retry_errors, renamed_paths,
                                getattr(args, "redo_proposals", False))
        if action == "process" and args.only_proposed:
            action, reason = "skip", "no reviewed proposal (--only-proposed)"
        if action == "skip":
            skipped_reasons[reason] = skipped_reasons.get(reason, 0) + 1
        else:
            todo.append((entry, action, prior))
    return todo[: args.batch_size], skipped_reasons, len(todo)
