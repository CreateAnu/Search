"""One image, end to end: describe -> name -> (confirm) -> rename -> Record."""
from __future__ import annotations

import contextlib
import os
import posixpath
from concurrent.futures import Future
from datetime import datetime, timezone
from typing import Optional

from .config import DESCRIBED, ERROR, EXISTING, PROPOSED, RENAMED, REJECTED, SKIPPED
from .config import RENAME_PENDING
from .errors import AuthExpired, DescribeError, NetworkDown, RcloneError, StopRun
from .logger import L
from .brief import compose, make_short, weave_event, _stems
from .describers import fit_text
from .naming import make_slug, pick_name, slugify_plain
from .rclone import join_remote
from .smart import check_internet
from .polish import DEFAULT_SOFTEN, parse_words, polish
from .review import make_preview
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
        self.drive = None                    # DriveApi, only for --target description --apply
        self.review_dir = None               # where the browser review keeps one small preview per photo
        self.prefetched: dict = {}           # remote path -> local file from the batch download
        self.shorts: dict = {}               # remote path -> the short description made next to the full one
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
        if run.review_dir is not None and getattr(run.args, "review_previews", False):
            try:                                          # a small picture for the review page; the original is deleted below
                make_preview(local, run.review_dir, rec_key(entry))
            except Exception as exc:                      # a missing preview must never stop the run
                L.log(f"{entry['Path']}: no preview picture ({exc})", also_print=False)
        faces = getattr(run.args, "face_step", None)
        hint, names, total = "", [], None
        if faces is not None:
            run.step(entry["Path"], "recognising faces")
            hint, names, total = faces.inspect(local, f"{run.base}|{rec_key(entry)}")
        run.step(entry["Path"], "describing")
        text = run.describer.describe(local, hint)
        rewrite = run.describer.rewrite if (faces is not None and getattr(run.args, "face_names", "") == "rewrite") else None
        text = polish(text, names, rewrite, parse_words(getattr(run.args, "avoid_words", "")),
                      log=lambda m: L.log(f"{entry['Path']}: {m}", also_print=False), total=total,
                      soften_words=parse_words(getattr(run.args, "soften_words", DEFAULT_SOFTEN)),
                      skip_places=parse_words(getattr(run.args, "skip_places", "")),
                      context=getattr(run.describer, "context", "") or "")
        event = getattr(run.describer, "event", "") or ""
        if event:
            run.step(entry["Path"], "adding the event")
            text = weave_event(text, event, run.describer.rewrite, names,
                               log=lambda m: L.log(f"{entry['Path']}: {m}", also_print=False))
        text = faces.finish(text, names) if faces is not None else text
        if event and len(_stems(event) & _stems(text)) * 2 < len(_stems(event)):   # the model did not say it: we do
            text = f"{text.rstrip()} Taken: {event}."
        if getattr(run.args, "short_description", False):
            run.step(entry["Path"], "short description")
            run.shorts[entry["Path"]] = make_short(
                text, names, entry["Name"], getattr(run.args, "short_max_words", 12), run.describer.rewrite,
                log=lambda m: L.log(f"{entry['Path']}: {m}", also_print=False), event=event,
                style=getattr(run.args, "short_style", "slim"))
        return text
    finally:
        try:
            local.unlink()
        except FileNotFoundError:
            pass


def ask_user(src_name: str, new_name: str, description: str, max_chars: int, kind: str = "name"):
    """--confirm prompt. Returns (choice, edited_value_or_None). kind="description"
    asks about the Drive description text instead of a new file name."""
    if kind == "description":
        print(f"      {src_name}\n      description: \"{description}\"")
    else:
        print(f"      {src_name}\n      -> {new_name}\n      \"{description}\"")
    question = "Write description?" if kind == "description" else "Rename?"
    while True:
        try:
            ans = input(f"      {question} [y]es / [n]o (reject) / [e]dit / [q]uit: ").strip().lower()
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
                typed = input("      New description: " if kind == "description" else "      New name (no extension): ")
            except EOFError:
                return "quit", None
            value = fit_text(typed, max_chars) if kind == "description" else slugify_plain(typed, max_chars)
            if value:
                return "edit", value
            print("      (that is empty, try again)")


def describe_in_drive(run: Run, entry: dict, rec: Record, description: str, layout: str = "") -> Record:
    """--target description: put the text in Drive's own Description field. No file
    name is touched, so there is nothing to collide with and a repeat is harmless."""
    cap = run.args.desc_max_chars
    rec.description = fit_text(description, cap)
    text = compose(rec.short, description, layout or getattr(run.args, "short_layout", "top"), cap)   # what goes into Drive
    if not run.apply:
        rec.status, rec.reason = PROPOSED, "dry run: would set the Drive description"
        return rec
    if not entry.get("ID"):
        raise RcloneError("this remote does not list file IDs (not Google Drive?) - use --target name")
    if run.args.confirm:
        with run.pause():
            choice, typed = ask_user(entry["Name"], "", text, cap, kind="description")
        if choice == "quit":
            raise StopRun()
        if choice == "no":
            rec.status, rec.reason = REJECTED, "declined at prompt"
            return rec
        if choice == "edit":
            text = rec.description = typed
            rec.short = ""                         # you wrote the whole Drive text yourself
    run.step(entry["Path"], "writing description")
    current = run.drive.get_description(entry["ID"])  # re-check right now, not just at listing time
    if current.strip() and not run.args.overwrite_description:
        rec.status, rec.reason = SKIPPED, "already has a description (use --overwrite-description)"
        return rec
    run.drive.set_description(entry["ID"], text, entry.get("ModTime", ""))
    rec.status, rec.reason = DESCRIBED, "Drive description set"
    return rec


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
        reuse = action in ("apply-proposal", "rename-only") and prior          # the text is already made: no model call
        description = prior.description if reuse else pending.result()
        rec.description = description
        rec.short = prior.short if reuse else run.shorts.pop(path, "")
        both = run.args.target == "both"
        if run.args.target == "description":
            return describe_in_drive(run, entry, rec, description)
        if both:
            # the description goes in first (the full text only: the short line becomes the file name),
            # then the file is renamed. If the description is not written (declined, already there), nothing is renamed.
            if action == "rename-only":                      # an earlier run wrote the description and was cut off
                rec.status, rec.reason = DESCRIBED, "Drive description set"
            else:
                rec = describe_in_drive(run, entry, rec, description, layout="full")
            if rec.status not in (PROPOSED, DESCRIBED):
                return rec

        def no_rename(reason: str) -> Record:
            """The file keeps its name. In `both` mode the description is already written, so that stays the result."""
            if both:
                rec.reason = f"{rec.reason}; file not renamed: {reason}"
            else:
                rec.status, rec.reason = SKIPPED, reason
            return rec

        # STEP 3 - name: who is in the photo + the event (the short line), else the first sentence of the description
        slug = make_slug(rec.short or description, run.args.max_words, run.args.max_chars)
        if not slug:
            return no_rename("could not build a name from the description")
        cur_slug = slug
        new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key, own_name=name)
        if new_name.lower() == name.lower():
            return no_rename("name already matches the description")
        reserved = (dirpart.lower(), new_name.lower())
        run.taken[reserved] = key

        # DRY RUN stops here - nothing is written to the remote.
        if not run.apply:
            rec.status = PROPOSED
            rec.new_name = new_name
            rec.new_path = posixpath.join(dirpart, new_name) if dirpart else new_name
            if both:
                rec.reason = ("dry run: would set the Drive description and rename the file" if action != "rename-only"
                              else f"{RENAME_PENDING}: dry run, would rename the file (the description is already on Drive)")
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
                if both:
                    return no_rename("declined at prompt")
                rec.status, rec.reason = REJECTED, "declined at prompt"
                return rec
            if choice == "edit":
                release()
                cur_slug = typed
                new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key, own_name=name)
                if new_name.lower() == name.lower():  # typed the name it already has
                    return no_rename("name already matches")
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
                new_name = pick_name(dirpart, cur_slug, ext, run.taken, owner=key, own_name=name)
                reserved = (dirpart.lower(), new_name.lower())
                run.taken[reserved] = key
                continue
            run.rclone.move(src, dst)
            rec.status, rec.new_name, rec.new_path = RENAMED, new_name, new_path
            if both:
                rec.reason = "Drive description set; file renamed"
            run.taken[reserved] = EXISTING  # the name is now a real file
            run.taken.pop((dirpart.lower(), name.lower()), None)  # old name is free
            return rec
        raise RcloneError("could not find a free file name after 5 attempts")

    except RcloneError as exc:
        release()
        if exc.auth:                                    # a dead Google login fails every image: stop, keep this one for next time
            if rec.status == DESCRIBED and run.args.target == "both":     # description is on Drive already: only the rename is left
                rec.reason = f"Drive description set; {RENAME_PENDING}: Google login expired"
                raise AuthExpired(str(exc), rec)
            raise AuthExpired(str(exc))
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
