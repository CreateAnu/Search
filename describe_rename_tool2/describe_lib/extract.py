"""Find the people in a Drive folder, so you do not have to collect sample photos by hand.

THE FLOW  (python describe_rename.py --extract   -or-   the "Find people" tab of the page)

  1. LIST      the images in the Drive folder; skip the ones an earlier run already looked at
  2. DOWNLOAD  a batch (one rclone call), exactly like the describing run does
  3. DETECT    every face in every photo, and give each one a 512-number "fingerprint" (embedding)
               - the same insightface models as face recognition (faces.py)
               - each face is cropped at once (with some margin) and measured: size, sharpness, detector confidence
               - the photo is then deleted; only the crops and fingerprints are kept
  4. GROUP     faces with alike fingerprints become one person
               - a face joins the closest known person if it is alike enough, else it starts a new person
               - two faces of ONE photo are never the same person
               - people that are really the same get merged afterwards
  5. RANK      people are ranked by how many photos they appear in:  Person 1 = most photos, then Person 2 ...
               people seen in fewer than `extract_min_photos` photos are kept but not shown yet (extras, passers-by)
  6. PICK      the best 8-20 crops of each person: sharp, big, clear - and varied (different angles / light),
               not twenty copies of one burst
  7. NAME      you open the page, look at "Person 3" and call her Leena. Her crops are copied into faces/Leena/,
               and from the next describing run on, descriptions say "Leena" instead of "a woman".

It remembers across runs. Everything lives in <workdir>/extract/ (one small SQLite file + the crops):
  * photos already scanned are never scanned again (same path, size and modified time)
  * new photos join the people already found, so "Person 1" stays the same person and the ranking just gets better
  * people you named keep collecting their new faces quietly, so Leena never comes back as "Person 9"
  * people already in your faces/ folder are known from the start
  * "Not a person" (a statue, a poster) is remembered too

The unnamed "Person N" crops are ALSO copied to  <workdir>/people_found/Person N/  for people who prefer folders.
They are deliberately NOT put into faces/ until named: otherwise a description could say "Person 1".

Needs the same packages as face recognition:  pip install onnxruntime numpy pillow
LICENCE NOTE: insightface's pretrained models are for non-commercial research use - see faces.py.
"""
from __future__ import annotations

import copy
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Optional

from . import uiproto
from .errors import ConfigError, NoFolders, RcloneError
from .faces import EMB, OTHERS, Engine, FaceStep, _np, _pil
from .logger import L, Progress
from .rclone import Rclone, join_remote
from .smart import split_command

CROP_PAD = 1.6        # a saved crop is the face box x 1.6 (some hair and shoulders: re-detects reliably, looks natural)
CROP_MAX = 320        # longest side of a saved crop, in pixels
SEED_DET = 0.6        # a face must be at least this sure to be a face before it may START a new person
AMBIGUOUS = 0.04      # best and second-best person this close (and not clearly alike) = wait, decide after merging
MERGE_PLUS = 0.08     # two people are merged when their averages are alike by threshold + this
NEAR_DUPLICATE = 0.92 # two crops this alike are the same shot (a burst): only one is kept
BIG_IMAGE = 30_000_000    # pixels; above this, crops are cut from the 1600 px copy instead of the original
STAGING = "people_found"
PERSON_DIR = re.compile(r"^Person \d+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (key TEXT PRIMARY KEY, source TEXT, path TEXT, faces INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS people (id INTEGER PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
                                   status TEXT NOT NULL DEFAULT 'open', vsum BLOB);
CREATE TABLE IF NOT EXISTS faces (id INTEGER PRIMARY KEY, photo TEXT NOT NULL, source TEXT, path TEXT, person INTEGER,
                                  quality REAL, size REAL, score REAL, emb BLOB NOT NULL,
                                  selected INTEGER NOT NULL DEFAULT 0, rejected INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS faces_person ON faces(person);
CREATE INDEX IF NOT EXISTS faces_photo ON faces(photo);
"""
# people.status:  open = not named yet (shown on the page) | named = has a name (in faces/) | ignored = "not a person"


def store_dir(workdir) -> Path:
    return Path(workdir) / "extract"


def staging_dir(workdir) -> Path:
    return Path(workdir) / STAGING


# --------------------------------------------------------------------------
# the store: what has been found so far (survives between runs)
# --------------------------------------------------------------------------
class Store:
    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.crops = self.dir / "crops"
        self.crops.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.dir / "people.sqlite3"), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")      # the page can read while a scan writes
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def crop_file(self, face_id: int) -> Path:
        return self.crops / f"{int(face_id)}.jpg"

    def seen(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM photos WHERE key=?", (key,)).fetchone() is not None

    def mark_photo(self, key: str, source: str, path: str, faces: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO photos(key, source, path, faces, ts) VALUES (?,?,?,?,?)",
                        (key, source, path, faces, time.time()))
        self.db.commit()

    def add_face(self, photo: str, source: str, path: str, quality: float, size: float, score: float, emb) -> int:
        cur = self.db.execute("INSERT INTO faces(photo, source, path, quality, size, score, emb) VALUES (?,?,?,?,?,?,?)",
                              (photo, source, path, quality, size, score, _np().asarray(emb, _np().float32).tobytes()))
        return int(cur.lastrowid)

    def stats(self) -> dict:
        one = lambda sql: self.db.execute(sql).fetchone()[0]       # noqa: E731
        return {"photos": one("SELECT COUNT(*) FROM photos"), "photos_with_faces": one("SELECT COUNT(*) FROM photos WHERE faces > 0"),
                "faces": one("SELECT COUNT(*) FROM faces WHERE rejected=0"),
                "unreadable": one("SELECT COUNT(*) FROM photos WHERE faces < 0")}

    def wipe(self) -> None:
        self.db.close()
        shutil.rmtree(self.dir, ignore_errors=True)


# --------------------------------------------------------------------------
# one photo -> faces, crops and measurements
# --------------------------------------------------------------------------
def _open_upright(path: Path, max_side: int = 1600):
    """(picture to cut crops from, the analysed copy as an array, analysed/original scale). Phone photos carry a
    rotation flag, so the picture is turned upright first."""
    np = _np()
    Image, ImageOps = _pil()
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
    small = im.copy()
    small.thumbnail((max_side, max_side))
    if im.width * im.height > BIG_IMAGE:      # a huge scan: cutting crops from the small copy saves a lot of memory
        return small, np.asarray(small), 1.0
    return im, np.asarray(small), small.width / im.width


def _crop(img, box):
    """The face box with margin, cut out of `img` (None when there is nothing usable)."""
    x1, y1, x2, y2 = box
    side = max(x2 - x1, y2 - y1) * CROP_PAD
    side = min(side, img.width, img.height)
    if side < 8:
        return None
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    left = min(max(cx - side / 2, 0), img.width - side)
    top = min(max(cy - side / 2, 0), img.height - side)
    crop = img.crop((round(left), round(top), round(left + side), round(top + side)))
    if max(crop.size) > CROP_MAX:
        crop.thumbnail((CROP_MAX, CROP_MAX))
    return crop


def _sharpness(crop) -> float:
    """Variance of the Laplacian on a fixed-size grey copy: high = crisp, low = blurry."""
    np = _np()
    g = np.asarray(crop.convert("L").resize((96, 96)), np.float32)
    lap = 4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    return float(lap.var())


def quality(score: float, size: float, sharp: float) -> float:
    """0-1: how good this crop is as a sample of the person (confident detection, enough pixels, in focus)."""
    return float(score) * (0.4 + 0.6 * min(1.0, size / 160.0)) * (0.3 + 0.7 * min(1.0, sharp / 150.0))


def scan_photo(store: Store, engine, path: Path, key: str, source: str, rel: str, min_px: int, max_faces: int) -> int:
    """Find the faces in one downloaded photo and store them (crop + fingerprint + quality). Returns how many.
    Raises OSError / ValueError for a file that cannot be read as a picture."""
    full, arr, scale = _open_upright(path)
    found = 0
    for face in engine.analyze(arr, min_px, max_faces):
        box = [v / scale for v in face.bbox]
        crop = _crop(full, box)
        if crop is None:
            continue
        size = min(box[2] - box[0], box[3] - box[1])
        q = quality(face.score, size, _sharpness(crop))
        fid = store.add_face(key, source, rel, q, size, face.score, face.emb)
        crop.save(store.crop_file(fid), "JPEG", quality=90)
        found += 1
    store.mark_photo(key, source, rel, found)
    return found


# --------------------------------------------------------------------------
# grouping faces into people
# --------------------------------------------------------------------------
class _Pool:
    """The people, held in memory while faces are handed out. Nothing is written until save()."""

    def __init__(self, store: Store):
        np = _np()
        self.np = np
        rows = store.db.execute("SELECT id, name, status, vsum FROM people ORDER BY id").fetchall()
        self.n = len(rows)
        self.sums = np.zeros((max(64, self.n * 2), EMB), np.float32)
        self.cent = np.zeros_like(self.sums)
        self.ids = [r["id"] for r in rows]
        self.name = [r["name"] for r in rows]
        self.status = [r["status"] for r in rows]
        self.alive = [True] * self.n
        self.parent = list(range(self.n))
        self.fresh, self.dirty = set(), set()
        self.next_id = (max(self.ids) + 1) if self.ids else 1
        self.photos = [set() for _ in rows]
        self.by_photo: dict = {}
        row_of = {pid: i for i, pid in enumerate(self.ids)}
        for i, r in enumerate(rows):
            if r["vsum"]:
                self.sums[i] = np.frombuffer(r["vsum"], np.float32)
            self._norm(i)
        for r in store.db.execute("SELECT person, photo FROM faces WHERE person IS NOT NULL AND rejected=0"):
            i = row_of.get(r["person"])
            if i is not None:
                self._note(i, r["photo"])

    def _note(self, row: int, photo: str) -> None:
        self.photos[row].add(photo)
        self.by_photo.setdefault(photo, set()).add(row)

    def _norm(self, i: int) -> None:
        n = float(self.np.linalg.norm(self.sums[i]))
        self.cent[i] = self.sums[i] / n if n > 0 else 0

    def add_person(self, emb, photo: str) -> int:
        if self.n == len(self.sums):
            self.sums = self.np.vstack([self.sums, self.np.zeros_like(self.sums)])
            self.cent = self.np.vstack([self.cent, self.np.zeros_like(self.cent)])
        i = self.n
        self.n += 1
        self.ids.append(self.next_id)
        self.next_id += 1
        self.name.append("")
        self.status.append("open")
        self.alive.append(True)
        self.parent.append(i)
        self.photos.append(set())
        self.sums[i] = emb
        self._norm(i)
        self.fresh.add(i)
        self._note(i, photo)
        return i

    def join(self, row: int, emb, photo: str) -> None:
        self.sums[row] += emb
        self._norm(row)
        self.dirty.add(row)
        self._note(row, photo)

    def best(self, emb, photo: str):
        """(row, similarity, runner-up similarity) of the closest person who is not already in this photo."""
        if not self.n:
            return None
        s = self.cent[: self.n] @ emb
        for r in self.by_photo.get(photo, ()):
            s[r] = -2.0
        i = int(self.np.argmax(s))
        top = float(s[i])
        s[i] = -2.0
        return i, top, float(s.max()) if self.n > 1 else -2.0

    def root(self, row: int) -> int:
        while self.parent[row] != row:
            self.parent[row] = self.parent[self.parent[row]]
            row = self.parent[row]
        return row

    def merge_pass(self, threshold: float) -> int:
        """Merge people whose averages are alike. Returns how many merges."""
        np = self.np
        merged = 0
        for _ in range(3):                    # a merge moves an average, which can make new pairs alike
            pairs = []
            block = 1024
            for a in range(0, self.n, block):
                s = self.cent[a: a + block] @ self.cent[: self.n].T
                ii, jj = np.where(s >= threshold)
                pairs += [(float(s[i, j]), int(i + a), int(j)) for i, j in zip(ii, jj) if i + a < j]
            pairs.sort(reverse=True)
            done = 0
            for _sim, i, j in pairs:
                i, j = self.root(i), self.root(j)
                if i == j or not (self.alive[i] and self.alive[j]):
                    continue
                if float(self.cent[i] @ self.cent[j]) < threshold or self.photos[i] & self.photos[j]:
                    continue                  # drifted apart meanwhile / two different people stand in one photo
                keep, drop = self._survivor(i, j)
                if keep is None:
                    continue
                self.sums[keep] += self.sums[drop]
                self._norm(keep)
                self.cent[drop] = 0
                self.alive[drop] = False
                self.parent[drop] = keep
                self.photos[keep] |= self.photos[drop]
                for p in self.photos[drop]:
                    self.by_photo[p].discard(drop)
                    self.by_photo[p].add(keep)
                self.dirty.add(keep)
                done += 1
            merged += done
            if not done:
                break
        return merged

    def _survivor(self, i: int, j: int):
        """(row that stays, row that goes) - a named or ignored person always stays; two of those never merge."""
        special = [r for r in (i, j) if self.status[r] != "open"]
        if len(special) == 2:
            return None, None
        if special:
            keep = special[0]
        else:
            keep = i if len(self.photos[i]) >= len(self.photos[j]) else j
        return keep, (j if keep == i else i)

    def save(self, store: Store, assigned: dict) -> None:
        db = store.db
        with db:
            for row in sorted(self.fresh):
                if self.alive[row]:
                    db.execute("INSERT INTO people(id, name, status, vsum) VALUES (?,?,?,?)",
                               (self.ids[row], self.name[row], self.status[row], self.sums[row].tobytes()))
            for row in sorted(self.dirty - self.fresh):
                if self.alive[row]:
                    db.execute("UPDATE people SET vsum=? WHERE id=?", (self.sums[row].tobytes(), self.ids[row]))
            db.executemany("UPDATE faces SET person=? WHERE id=?",
                           [(self.ids[self.root(row)], fid) for fid, row in assigned.items()])
            for row in range(self.n):
                if not self.alive[row] and row not in self.fresh:
                    db.execute("UPDATE faces SET person=? WHERE person=?", (self.ids[self.root(row)], self.ids[row]))
                    db.execute("DELETE FROM people WHERE id=?", (self.ids[row],))


def seed_known_people(store: Store, gallery) -> int:
    """People already enrolled in faces/ are known from the start (named), and so are the _others faces (ignored).
    Returns how many were added."""
    np = _np()
    added = 0
    have = {r["name"].lower() for r in store.db.execute("SELECT name FROM people WHERE name != ''")}
    for name, mat in gallery.people.items():
        if name.lower() in have:
            continue
        store.db.execute("INSERT INTO people(name, status, vsum) VALUES (?,?,?)",
                         (name, "ignored" if name == OTHERS else "named", np.asarray(mat, np.float32).sum(0).tobytes()))
        added += 1
    store.db.commit()
    return added


def group_faces(store: Store, threshold: float) -> dict:
    """Hand every face that has no person yet to the closest person, or start a new one. Then merge people who are
    really one. Returns {"assigned": n, "new": n, "merged": n, "left": n}."""
    pool = _Pool(store)
    rows = store.db.execute("SELECT id, photo, quality, score, emb FROM faces WHERE person IS NULL AND rejected=0 "
                            "ORDER BY quality DESC, id").fetchall()
    np = pool.np
    assigned: dict = {}
    pending = []
    new_before = len(pool.fresh)
    for r in rows:                                         # the best faces first: they start the people
        emb = np.frombuffer(r["emb"], np.float32)
        hit = pool.best(emb, r["photo"])
        if hit and hit[1] >= threshold and not (hit[2] >= hit[1] - AMBIGUOUS and hit[1] < threshold + 0.10):
            pool.join(hit[0], emb, r["photo"])
            assigned[r["id"]] = hit[0]
        elif r["score"] >= SEED_DET and not (hit and hit[1] >= threshold):
            assigned[r["id"]] = pool.add_person(emb, r["photo"])
        else:
            pending.append((r, emb))                       # unsure: decided after the merge below
    merged = pool.merge_pass(threshold + MERGE_PLUS)
    for r, emb in pending:                                 # second chance, now that look-alike people are merged
        hit = pool.best(emb, r["photo"])
        if hit and hit[1] >= threshold:
            pool.join(hit[0], emb, r["photo"])
            assigned[r["id"]] = hit[0]
    pool.save(store, assigned)
    return {"assigned": len(assigned), "new": len(pool.fresh) - new_before, "merged": merged,
            "left": len(rows) - len(assigned)}


# --------------------------------------------------------------------------
# ranking, picking the best crops, and what the page shows
# --------------------------------------------------------------------------
def ranked(store: Store, min_photos: int) -> list:
    """People seen in at least min_photos photos, most photos first. rank 1 = the person found most often
    (named people keep their place in the ranking, so a label never changes because somebody else got a name)."""
    rows = store.db.execute(
        "SELECT p.id, p.name, p.status, COUNT(f.id) AS n FROM people p JOIN faces f ON f.person = p.id AND f.rejected = 0 "
        "WHERE p.status != 'ignored' GROUP BY p.id HAVING n >= ? ORDER BY n DESC, p.id", (min_photos,)).fetchall()
    return [{"id": r["id"], "rank": k, "label": f"Person {k}", "name": r["name"], "status": r["status"], "photos": r["n"]}
            for k, r in enumerate(rows, 1)]


def select_best(store: Store, person: int, keep_min: int, keep_max: int, threshold: float) -> int:
    """Mark the best crops of one person: good quality, typical of the person, and different from each other.
    Fewer than keep_min faces = all of them. Returns how many were picked."""
    np = _np()
    rows = store.db.execute("SELECT id, quality, emb FROM faces WHERE person=? AND rejected=0", (person,)).fetchall()
    chosen_ids = []
    if rows:
        emb = np.stack([np.frombuffer(r["emb"], np.float32) for r in rows])
        q = np.array([r["quality"] for r in rows], np.float64)
        centre = emb.sum(0)
        centre = centre / (np.linalg.norm(centre) or 1.0)
        typical = np.clip((emb @ centre - threshold) / 0.25, 0.0, 1.0)      # a stray look-alike scores low
        score = q * (0.5 + 0.5 * typical)
        remaining = [int(i) for i in np.argsort(-score, kind="stable")[:150]]
        chosen: list = []
        while remaining and len(chosen) < keep_max:
            if not chosen:
                pick = remaining[0]
            else:
                alike = (emb[remaining] @ emb[chosen].T).max(axis=1)
                k = int(np.argmax(score[remaining] * (1.02 - alike)))        # good AND unlike what is already picked
                pick = remaining[k]
                if alike[k] >= NEAR_DUPLICATE and len(chosen) >= keep_min:  # a repeat of a picked shot
                    remaining.remove(pick)
                    continue
            chosen.append(pick)
            remaining.remove(pick)
        chosen_ids = [rows[i]["id"] for i in chosen]
    with store.db:
        store.db.execute("UPDATE faces SET selected=0 WHERE person=?", (person,))
        store.db.executemany("UPDATE faces SET selected=1 WHERE id=?", [(i,) for i in chosen_ids])
    return len(chosen_ids)


def found_people(store: Store, min_photos: int) -> list:
    """The unnamed people the page offers for naming: [{id, label, photos, faces: [face ids, best first]}]."""
    out = []
    for p in ranked(store, min_photos):
        if p["status"] != "open":
            continue
        ids = [r["id"] for r in store.db.execute(
            "SELECT id FROM faces WHERE person=? AND selected=1 AND rejected=0 ORDER BY quality DESC, id", (p["id"],))]
        out.append({"id": p["id"], "label": p["label"], "photos": p["photos"], "faces": ids})
    return out


def export_staging(store: Store, out: Path, min_photos: int) -> list:
    """Write <out>/Person N/01.jpg ... for every unnamed person (replaces what an earlier run wrote)."""
    out.mkdir(parents=True, exist_ok=True)
    for d in out.iterdir():
        if d.is_dir() and PERSON_DIR.match(d.name):
            shutil.rmtree(d, ignore_errors=True)
    people = found_people(store, min_photos)
    for p in people:
        folder = out / p["label"]
        folder.mkdir(parents=True, exist_ok=True)
        for k, fid in enumerate(p["faces"], 1):
            if store.crop_file(fid).is_file():
                shutil.copyfile(store.crop_file(fid), folder / f"{k:02d}.jpg")
    return people


# ---- what the page does with a found person (webui.py calls these) ----------
def name_person(store: Store, person: int, folder: Path) -> int:
    """Copy this person's picked crops into `folder` (faces/<Name>/) and mark them as named. If somebody with that
    name already exists, the two are joined. Returns how many crops were copied."""
    name = folder.name
    ids = [r["id"] for r in store.db.execute(
        "SELECT id FROM faces WHERE person=? AND selected=1 AND rejected=0 ORDER BY quality DESC, id", (person,))]
    if not ids:
        raise ConfigError("that person has no pictures to save")
    folder.mkdir(parents=True, exist_ok=True)
    copied = 0
    for fid in ids:
        src, dst = store.crop_file(fid), folder / f"found-{person}-{fid}.jpg"
        if src.is_file() and not dst.exists():
            shutil.copyfile(src, dst)
            copied += 1
    with store.db:
        store.db.execute("UPDATE people SET name=?, status='named' WHERE id=?", (name, person))
        twin = store.db.execute("SELECT id, vsum FROM people WHERE lower(name)=lower(?) AND status='named' AND id != ? "
                                "ORDER BY id LIMIT 1", (name, person)).fetchone()
        if twin:                                           # "Person 3" turns out to be the Leena we already know
            np = _np()
            mine = np.frombuffer(store.db.execute("SELECT vsum FROM people WHERE id=?", (person,)).fetchone()[0], np.float32)
            theirs = np.frombuffer(twin["vsum"], np.float32) if twin["vsum"] else np.zeros(EMB, np.float32)
            store.db.execute("UPDATE people SET vsum=? WHERE id=?", ((mine + theirs).astype(np.float32).tobytes(), twin["id"]))
            store.db.execute("UPDATE faces SET person=? WHERE person=?", (twin["id"], person))
            store.db.execute("DELETE FROM people WHERE id=?", (person,))
    return copied


def ignore_person(store: Store, person: int) -> None:
    """'Not a person' (a statue, a poster): hidden now, and later look-alikes are hidden too."""
    with store.db:
        store.db.execute("UPDATE people SET status='ignored' WHERE id=? AND status='open'", (person,))


def drop_face(store: Store, face: int, keep_min: int, keep_max: int, threshold: float) -> None:
    """One wrong crop in a person: it is never used again, and the person's best crops are picked anew."""
    row = store.db.execute("SELECT person FROM faces WHERE id=?", (face,)).fetchone()
    if not row:
        raise ConfigError("no such picture")
    with store.db:
        store.db.execute("UPDATE faces SET rejected=1, selected=0 WHERE id=?", (face,))
    if row["person"] is not None:
        try:
            select_best(store, row["person"], keep_min, keep_max, threshold)
        except ConfigError:
            pass                                           # numpy missing in the page's Python: picked again at the next scan


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------
def _spread(entries: list, limit: int) -> list:
    """`limit` entries spread evenly over the folder (so a quick look sees every event, not just the first)."""
    if not limit or limit >= len(entries):
        return entries
    return [entries[int(i * len(entries) / limit)] for i in range(limit)]


def _chunks(items: list, n: int):
    for i in range(0, len(items), n):
        yield items[i: i + n]


def _fmt(n: int) -> str:
    return f"{n:,}"


def finalize(store: Store, args, staging: Path) -> dict:
    """Group what is not grouped yet, pick the best crops, write the folders. Quick; safe to run after a stop."""
    info = group_faces(store, args.extract_threshold)
    people = ranked(store, args.extract_min_photos)
    for p in people:
        if p["status"] == "open":
            select_best(store, p["id"], args.extract_keep_min, args.extract_keep_max, args.extract_threshold)
    shown = export_staging(store, staging, args.extract_min_photos)
    return {**info, "ranked": people, "shown": shown}


def scan_folder(args, store: Store, engine, target, position: tuple) -> tuple:
    """Look at the new photos of one Drive folder. Returns (summary dict, stop reason or '')."""
    n, total = position
    a = copy.copy(args)
    a.remote = target.remote if target.remote.endswith(":") else target.remote.rstrip("/\\")
    a.recursive = target.recursive
    rclone = Rclone(args.rclone, split_command(args.rclone_flags) if args.rclone_flags else [])
    L.console(["", L.rule(f"FIND PEOPLE{f' {n}/{total}' if total > 1 else ''}  ·  {target.label}")], level=1)
    listing = rclone.list_files(a.remote, a.recursive)
    exts = {"." + e.strip().lower().lstrip(".") for e in args.ext.split(",") if e.strip()}
    images = sorted((e for e in listing if not e.get("IsDir") and e.get("Size", -1) >= 0
                     and Path(e["Name"]).suffix.lower() in exts), key=lambda e: e["Path"].lower())
    key = lambda e: f"{a.remote}|{e['Path']}|{e['Size']}|{e['ModTime']}"      # noqa: E731
    new = [e for e in images if not store.seen(key(e))]
    todo = _spread(new, args.extract_limit)
    L.console(f"  {_fmt(len(images))} photos found · {_fmt(len(images) - len(new))} already scanned · "
              f"{_fmt(len(todo))} to scan now" + (f" (a spread of {_fmt(len(new))})" if len(todo) < len(new) else ""), level=1)
    uiproto.emit("x_folder", index=n, total=total, label=target.label, found=len(images), new=len(new), todo=len(todo))

    scanned = faces = unreadable = failed = 0
    stopped = ""
    tmp = store.dir / "tmp"
    try:
        with Progress(len(todo)) as bar:
            for batch in _chunks(todo, args.extract_batch):
                shutil.rmtree(tmp, ignore_errors=True)
                dest = tmp / "files"
                bar.text(f"downloading {len(batch)} photos ... · {_fmt(faces)} faces so far")
                rclone.download_batch(a.remote, [e["Path"] for e in batch], dest, min(args.transfers, len(batch)) or 1,
                                      lambda k: bar.text(f"downloading {min(k, len(batch))}/{len(batch)} ..."))
                for e in batch:
                    bar.text(f"{e['Path']}  ·  {_fmt(faces)} faces so far")
                    f = dest / e["Path"]
                    if not (f.is_file() and f.stat().st_size == e["Size"]):          # did not arrive: fetch it alone
                        try:
                            rclone.download(join_remote(a.remote, e["Path"]), f)
                        except RcloneError as exc:
                            if exc.auth or exc.network:
                                raise
                            failed += 1
                            L.log(f"  {e['Path']}: {exc}", also_print=False)
                            bar()
                            continue
                    try:
                        faces += scan_photo(store, engine, f, key(e), target.label, e["Path"],
                                            args.extract_min_face_px, args.face_max_faces)
                        scanned += 1
                    except (OSError, ValueError, SyntaxError) as exc:                # a damaged picture: never try it again
                        store.mark_photo(key(e), target.label, e["Path"], -1)
                        unreadable += 1
                        L.log(f"  {e['Path']}: cannot be read as a picture ({exc})", also_print=False)
                    bar()
                shutil.rmtree(tmp, ignore_errors=True)
                group_faces(store, args.extract_threshold)                            # people so far, after every batch
    except KeyboardInterrupt:
        store.db.rollback()                              # a half-scanned photo is dropped, so it is scanned again next time
        stopped = "stopped at your request - what was scanned is saved"
    except RcloneError as exc:
        if exc.auth:
            stopped = "Google Drive login expired - reconnect it (rclone config reconnect), then scan again"
            uiproto.emit("auth_expired", message=str(exc))
        elif exc.network:
            stopped = "internet unreachable - what was scanned is saved; scan again to carry on"
        else:
            raise
        L.error(f"  ! {exc}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"found": len(images), "scanned": scanned, "faces": faces, "unreadable": unreadable, "failed": failed,
            "left": len(new) - scanned - unreadable}, stopped


def run_extract(args, engine=None) -> int:
    """`describe_rename.py --extract`. `engine` is for tests (a fake face engine)."""
    from .folders import resolve_targets
    from .runner import SCRIPT_DIR, first_run_prompt, interactive
    try:
        try:
            targets = resolve_targets(args, SCRIPT_DIR)
        except NoFolders:
            if not (interactive() and first_run_prompt(args)):
                raise
            targets = resolve_targets(args, SCRIPT_DIR)
    except ConfigError as exc:                       # includes NoFolders
        L.error(f"ERROR: {exc}")
        return 2
    L.register("find-people", Path(args.workdir) / "logs")
    folder = store_dir(args.workdir)
    if args.extract_reset:
        shutil.rmtree(folder, ignore_errors=True)
        shutil.rmtree(staging_dir(args.workdir), ignore_errors=True)
        L.console("  forgot everything found so far (your faces/ folder was not touched)", level=0)
    store = Store(folder)
    try:
        try:
            engine = engine or Engine(args.face_model, args.face_det_size, args.face_det_thresh)
            if args.faces:                                   # people you already enrolled are known from the start
                step = FaceStep(Path(args.faces), args.face_model, args.face_threshold, args.face_margin, args.face_min_size,
                                args.face_max_faces, args.face_det_size, args.face_det_thresh,
                                cache_dir=Path(args.workdir) / "face_cache", engine=engine)
                try:
                    step.prepare(quiet=True)
                except ConfigError:
                    pass                                     # e.g. only one person enrolled: still usable below
                if step.gallery is not None:
                    added = seed_known_people(store, step.gallery)
                    if added:
                        L.console(f"  {added} person(s) from {args.faces} are known from the start", level=2)
        except ConfigError as exc:
            L.error(f"ERROR: {exc}")
            return 2

        uiproto.emit("x_start", folders=len(targets))
        totals = {"found": 0, "scanned": 0, "faces": 0, "unreadable": 0, "failed": 0, "left": 0}
        stopped, code = "", 0
        for n, target in enumerate(targets, 1):
            try:
                result, stopped = scan_folder(args, store, engine, target, (n, len(targets)))
            except RcloneError as exc:
                L.error(f"ERROR: {target.label}: {exc}")
                if exc.auth:
                    uiproto.emit("auth_expired", message=str(exc))
                code, stopped = (4 if exc.auth else 2), str(exc)
                break
            for k in totals:
                totals[k] += result[k]
            if stopped:
                code = 4 if stopped.startswith("Google") else 3 if stopped.startswith("internet") else 0
                break

        done = finalize(store, args, staging_dir(args.workdir))
        stats = store.stats()
        known = [p for p in done["ranked"] if p["status"] == "named"]
        shown = done["shown"]
        summary = {"scanned": totals["scanned"], "faces": totals["faces"], "photos": stats["photos"], "all_faces": stats["faces"],
                   "people": len(shown), "named": {p["name"]: p["photos"] for p in known}, "left": totals["left"],
                   "unreadable": totals["unreadable"], "failed": totals["failed"], "stopped": stopped,
                   "folder": str(staging_dir(args.workdir))}
        uiproto.emit("x_done", **summary)

        head = f"scanned {_fmt(totals['scanned'])} photo(s) · {_fmt(totals['faces'])} face(s) · {len(shown)} new person(s) to name"
        L.console(["", f"  ✓ {head}" if not stopped else f"  ! {head}"], level=0)
        if stopped:
            L.console(f"  ! {stopped}", level=0)
        for p in shown[:12]:
            L.console(f"    {p['label']:<10} {_fmt(p['photos'])} photos, {len(p['faces'])} crops", level=1)
        if len(shown) > 12:
            L.console(f"    ... and {len(shown) - 12} more", level=1)
        if known:
            L.console("  already known: " + ", ".join(f"{p['name']} ({_fmt(p['photos'])})" for p in known[:12]), level=1)
        if totals["left"]:
            L.console(f"  {_fmt(totals['left'])} more photo(s) not scanned yet - run again to carry on", level=1)
        if totals["unreadable"] or totals["failed"]:
            L.console(f"  {totals['unreadable']} unreadable picture(s), {totals['failed']} that could not be downloaded", level=1)
        if shown:
            L.console([f"  crops: {staging_dir(args.workdir)}", "  next: open the page (--ui) > Find people, and give each person a name"], level=1)
        return code
    finally:
        store.close()
