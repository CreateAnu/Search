"""One image, end to end: describe -> name -> (confirm) -> rename -> Record."""
from __future__ import annotations

import contextlib
import os
import posixpath
from concurrent.futures import Future
from datetime import datetime, timezone
from typing import Optional

from .config import ERROR, EXISTING, PROPOSED, RENAMED, REJECTED, SKIPPED
from .errors import DescribeError, NetworkDown, RcloneError, StopRun
from .naming import make_slug, pick_name, slugify_plain
from .rclone import join_remote
from .smart import check_internet
from .state import Record, rec_key


class Run:
    """Everything a single run needs, bundled so functions stay small."""

    def __init__(self, args, rclone, describer, state, taken, tmpdir):
        self.args = args
        self.rclone = rclone
        self.describer = describer
        self.state = state
        self.taken = taken
        self.tmpdir = tmpdir
        self.apply = args.apply
        self.base = args.remote
        self.prefetched: dict = {}           # remote path -> local file from the batch download
        # Hooks main() points at the progress bar; harmless no-ops until then.
        self.step = lambda path, msg: None   # shows "describing" / "renaming" / ...
        self.pause = contextlib.nullcontext  # suspends the bar around input() prompts


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def describe_entry(run: Run, entry: dict, counter: int) -> str:
    """STEPS 1+2: take the image from the batch download (or, if it did not arrive
    intact, download just this one), describe it, always delete the local copy.
    Runs in a worker thread when --model-workers > 1, and one image ahead of the
    renaming either way."""
    local = run.prefetched.get(entry["Path"])
    if local is None:
        ext = os.path.splitext(entry["Name"])[1].lower()
        local = run.tmpdir / f"img_{counter}{ext}"
    try:
        if not local.is_file():
            run.step(entry["Path"], "downloading")
            run.rclone.download(join_remote(run.base, entry["Path"]), local)
        run.step(entry["Path"], "describing")
        return run.describer.describe(local)
    finally:
        try:
            local.unlink()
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


def process_entry(run: Run, entry: dict, action: str, prior: Optional[Record], pending: Optional[Future]) -> Record:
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
        description = prior.description if action == "apply-proposal" and prior else pending.result()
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
            with run.pause():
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
        run.step(path, "renaming")
        src = join_remote(run.base, path)
        for _ in range(5):
            new_path = posixpath.join(dirpart, new_name) if dirpart else new_name
            dst = join_remote(run.base, new_path)
            if run.rclone.exists(dst):  # something we did not know about is there
                run.taken[(dirpart.lower(), new_name.lower())] = EXISTING
                new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key)
                reserved = (dirpart.lower(), new_name.lower())
                run.taken[reserved] = key
                continue
            run.rclone.move(src, dst)
            rec.status, rec.new_name, rec.new_path = RENAMED, new_name, new_path
            run.taken[reserved] = EXISTING  # the name is now a real file
            run.taken.pop((dirpart.lower(), name.lower()), None)  # old name is free
            return rec
        raise RcloneError("could not find a free file name after 5 attempts")

    except RcloneError as exc:
        release()
        # Only give up on the whole run if the internet is really gone - a
        # file that merely has "network" in its name must not stop everything.
        if exc.network and not check_internet():
            raise NetworkDown(str(exc))
        rec.status, rec.reason = ERROR, str(exc)
        return rec
    except DescribeError as exc:
        release()
        rec.status, rec.reason = ERROR, str(exc)
        return rec
