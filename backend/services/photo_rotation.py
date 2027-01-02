"""Saved rotation for photos.

A person can turn a photo left or right from the selection edit panel. The
turn is stored as `rotation` (0, 90, 180 or 270, clockwise) in the photo's
metadata and applied when the photo is shown. The original file, in Drive or
on disk, is never changed, and the search vector is left alone.
"""
from __future__ import annotations

from typing import Dict, List

from utils.exceptions import NotFoundError, ValidationError

ALLOWED_TURNS = (90, -90, 180)
MAX_PHOTOS_PER_CALL = 500


def saved_rotation(metadata) -> int:
    """The stored rotation of a photo row, always one of 0/90/180/270."""
    try:
        value = int((metadata or {}).get("rotation", 0))
    except (TypeError, ValueError):
        return 0
    return value % 360 if value % 90 == 0 else 0


def turned(current: int, degrees: int) -> int:
    return (saved_rotation({"rotation": current}) + degrees) % 360


async def rotate_photos(image_store, ids: List[str], degrees) -> Dict[str, int]:
    """Turn each photo by `degrees` (90, -90 or 180). Returns {id: new
    rotation}. Ids that do not exist are left out of the result; when none
    exist at all this raises NotFoundError."""
    if isinstance(degrees, bool) or degrees not in ALLOWED_TURNS:
        raise ValidationError("degrees must be 90, -90 or 180")
    clean = list(dict.fromkeys(i for i in (ids or []) if isinstance(i, str) and i.strip()))
    if not clean:
        raise ValidationError("ids is required")
    if len(clean) > MAX_PHOTOS_PER_CALL:
        raise ValidationError(f"rotate at most {MAX_PHOTOS_PER_CALL} photos at a time")
    got = await image_store.get(ids=clean, include=["metadatas"])
    if not got["ids"]:
        raise NotFoundError("photos not found")
    result: Dict[str, int] = {}
    new_metas = []
    for photo_id, meta in zip(got["ids"], got["metadatas"]):
        meta = dict(meta or {})
        meta["rotation"] = turned(meta.get("rotation", 0), degrees)
        result[photo_id] = meta["rotation"]
        new_metas.append(meta)
    await image_store.update(list(result.keys()), new_metas)
    return result
