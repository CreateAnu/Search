"""Housekeeping at the end of every batch, so a long run does not leave a mess behind:

  * the images downloaded for the batch and anything left in the run's temp folder
  * half-written files (*.partial, *.tmp, *.tmp.npz) from a crash or Ctrl+C
  * the face cache: entries nobody used for `face_cache_days` days go, and if the folder is still bigger than
    `face_cache_max_mb` the oldest go first (a cache entry is only a speed-up, it is rebuilt when needed)
  * memory the finished batch was holding (downloaded-file table, short descriptions), then a garbage collection

Never touched: your settings, the faces folder with the sample photos, the state/manifest files, the logs.
"""
from __future__ import annotations

import gc
import shutil
import time
from pathlib import Path


def _size(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    except OSError:
        return 0


def _remove(path: Path) -> int:
    """Delete a file or folder; returns the bytes freed (0 if it could not be deleted)."""
    size = _size(path)
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError:
        return 0
    return size


def prune_face_cache(folder: Path, days: int, max_mb: int, now: float = None) -> tuple:
    """(files removed, bytes freed, bytes left) for the face cache folder."""
    if not folder.is_dir():
        return 0, 0, 0
    now = time.time() if now is None else now
    files = []
    for f in folder.glob("*.npz"):
        try:
            st = f.stat()
        except OSError:
            continue
        files.append([f, st.st_mtime, st.st_size])
    removed = freed = 0
    if days > 0:
        for item in list(files):
            if now - item[1] > days * 86400:
                got = _remove(item[0])
                if got or not item[0].exists():
                    removed += 1
                    freed += item[2]
                    files.remove(item)
    if max_mb > 0:
        limit = max_mb * 1024 * 1024
        total = sum(i[2] for i in files)
        for item in sorted(files, key=lambda i: i[1]):               # oldest first
            if total <= limit:
                break
            _remove(item[0])
            removed += 1
            freed += item[2]
            total -= item[2]
    left = sum(_size(f) for f in folder.glob("*.npz"))
    return removed, freed, left


def clean_after_batch(run, run_dir: Path, batch_dir: Path, workdir: Path, days: int = 30, max_mb: int = 500) -> str:
    """Do the housekeeping above. Returns one line for the log; never raises."""
    files = freed = 0
    try:
        for target in (batch_dir, *Path(run.tmpdir).glob("*")):
            if Path(target).exists():
                got = _remove(Path(target))
                files += 1
                freed += got
        now = time.time()
        for pattern, folder in (("*.partial", run_dir), ("*.tmp", run_dir), ("*.tmp.npz", workdir / "face_cache")):
            if not folder.is_dir():
                continue
            for f in folder.rglob(pattern):
                try:
                    old_enough = now - f.stat().st_mtime > 300       # a file written a moment ago may still be in use
                except OSError:
                    continue
                if old_enough:
                    freed += _remove(f)
                    files += 1
        cache_removed, cache_freed, cache_left = prune_face_cache(workdir / "face_cache", days, max_mb)
        files += cache_removed
        freed += cache_freed
    except Exception as exc:                                         # housekeeping must never stop a run
        return f"cleanup skipped ({exc})"
    for attr in ("prefetched", "shorts"):
        table = getattr(run, attr, None)
        if isinstance(table, dict):
            table.clear()
    gc.collect()
    return (f"cleanup: {files} item(s), {freed / 1024 / 1024:.1f} MB freed; "
            f"face cache {cache_left / 1024 / 1024:.1f} MB kept")
