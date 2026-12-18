"""What the browser's review step needs besides the tool itself.

  * a small preview picture per photo - the downloaded original is deleted as soon as it has been described, so the
    review page would otherwise have nothing to show
  * the edits the person made to a short title / description before pressing "Write"

Edits are applied here, in the tool, to the saved proposals. The write step afterwards reuses exactly those saved
texts (no model call), so the file name and the Drive description come from what the person approved - never from
what the page displayed.
"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Optional

from .describers import fit_text
from .state import rec_key

PREVIEW_SIDE = 900                                   # longest side of a preview, in pixels
COPYABLE = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}   # formats a browser shows as they are
COPY_MAX = 4 * 1024 * 1024                           # without Pillow, only small originals are copied as a preview
EDITABLE = ("short", "description")


def preview_id(key: str) -> str:
    """The public handle of a photo's preview (never a path)."""
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def find_preview(review_dir: Path, key: str) -> Optional[Path]:
    folder = Path(review_dir)
    if not folder.is_dir():
        return None
    return next(iter(sorted(folder.glob(preview_id(key) + ".*"))), None)


def make_preview(src: Path, review_dir: Path, key: str, side: int = PREVIEW_SIDE) -> Optional[Path]:
    """Write a downscaled picture of `src` into review_dir and return its path, or None when no preview can be made.
    Uses Pillow when it is installed (also turns the picture upright using its EXIF orientation); otherwise a small
    browser-friendly original is copied as it is."""
    review_dir = Path(review_dir)
    review_dir.mkdir(parents=True, exist_ok=True)
    dest = review_dir / f"{preview_id(key)}.jpg"
    try:
        from PIL import Image, ImageOps  # type: ignore
    except ImportError:
        Image = None
    if Image is not None:
        try:
            with Image.open(src) as im:
                try:
                    im.draft("RGB", (side * 2, side * 2))          # JPEG: decode at reduced size, much faster
                except Exception:
                    pass
                im = ImageOps.exif_transpose(im)
                im.thumbnail((side, side))
                if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                    rgba = im.convert("RGBA")
                    flat = Image.new("RGB", rgba.size, (255, 255, 255))
                    flat.paste(rgba, mask=rgba.getchannel("A"))
                    im = flat
                else:
                    im = im.convert("RGB")
                im.save(dest, "JPEG", quality=82, optimize=True)
            return dest
        except Exception:
            dest.unlink(missing_ok=True)                           # unreadable for Pillow: try the plain copy below
    ext = Path(src).suffix.lower()
    try:
        if ext in COPYABLE and Path(src).stat().st_size <= COPY_MAX:
            out = dest.with_suffix(ext)
            shutil.copyfile(src, out)
            return out
    except OSError:
        pass
    return None


def parse_edits(raw) -> dict:
    """{key: {"short": str, "description": str}} from what the page sent; anything of the wrong shape is dropped."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        item = {f: value[f] for f in EDITABLE if isinstance(value.get(f), str)}
        if item:
            out[str(key)] = item
    return out


def clean_short(text: str, max_chars: int) -> str:
    """One line, single spaces, no longer than the Drive description may be."""
    return " ".join((text or "").split())[:max_chars].strip()


def apply_edits(state, taken: dict, records: list, edits: dict, max_chars: int) -> int:
    """Put the person's edits into the saved proposals. Returns how many photos changed.

    * the short title may be emptied (the file name is then built from the description's first sentence)
    * an empty description is ignored - there would be nothing to write - and the proposed one stays
    * the file name that was reserved for the old text is released, so the write step picks a free one for the new text
    """
    changed = 0
    for rec in records:
        key = rec_key(rec)
        edit = edits.get(key)
        if not edit:
            continue
        short = clean_short(edit["short"], max_chars) if "short" in edit else rec.short
        description = fit_text(edit["description"], max_chars) if "description" in edit else rec.description
        if not description:
            description = rec.description
        if (short, description) == (rec.short, rec.description):
            continue
        rec.short, rec.description = short, description
        for slot in [slot for slot, owner in taken.items() if owner == key]:
            del taken[slot]
        state.put(rec)
        changed += 1
    return changed
