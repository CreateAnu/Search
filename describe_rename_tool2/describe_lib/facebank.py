"""Face bank: find the people in a Drive folder and keep their best face crops, one folder per person.

    faces/
      Person 1/   <id>.jpg ...     the person seen in the most photos (8-20 best, sharpest, most frontal crops)
      Person 2/
      _others/                     crops you move here are never made into a person (background people, extras)
      .facebank/                   memory between runs - do not edit

This is the same layout describe_lib/faces.py reads for recognition: rename "Person 1" to "Phoebe" and the
describe step starts writing her name. Between runs the bank learns from what you do to the folders:
  * rename a folder            -> the person keeps that name
  * move a crop to another one -> it now belongs there (a crop you moved is never replaced)
  * move a crop to _others     -> faces like it are ignored from now on
  * delete a crop              -> that exact face never comes back
  * delete a whole folder      -> that person is not made again

Memory: every analysed photo is remembered (by Drive ID), so a re-run only looks at NEW photos. Faces that have
not (yet) turned up in enough photos wait in the bank as "pending" and can become a person on a later run.

Order: the first run numbers people by how many photos they appear in. Later runs add new people at the end so
the names you already use never change; --renumber re-sorts the people you have not renamed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .errors import RcloneError
from .faces import EMB, IMAGE_EXTS, OTHERS, Engine, _np, _pil, load_rgb
from .logger import L
from .rclone import join_remote

FID = re.compile(r"^([0-9a-f]{12})\.(?:jpe?g|png)$", re.I)


@dataclass
class Opts:
    keep_min: int = 8            # crops per person: at least this many (if the person has that many usable faces) ...
    keep_max: int = 20           # ... and never more than this
    min_photos: int = 3          # a face must turn up in this many photos before it becomes a person
    min_face: int = 64           # px; narrower faces are ignored (too small to be a good sample)
    min_det: float = 0.6         # detector confidence
    min_quality: float = 0.30    # 0-1, see face_quality()
    join: float = 0.45           # similarity needed to join a person / a cluster (describe's match threshold is 0.40)
    margin: float = 0.06         # ...and how much better than the second-best person
    merge: float = 0.55          # two clusters this alike are the same person
    dup: float = 0.85            # two crops this alike are near-duplicates (burst shots): one is enough
    max_faces: int = 20          # per photo: only the biggest faces are looked at
    crop_size: int = 256
    label: str = "Person {n}"
    max_pending: int = 50000


# --------------------------------------------------------------------------
# finding faces and scoring them
# --------------------------------------------------------------------------
def face_quality(img, box, kp, score) -> float:
    """0-1: how good a sample this face is. Size 30%, sharpness 35%, facing the camera 25%, detector 10%;
    x0.75 when it touches the edge of the photo."""
    np, (Image, _) = _np(), _pil()
    h, w = img.shape[:2]
    x1, y1, x2, y2 = (int(round(float(v))) for v in box)
    patch = img[max(y1, 0):max(y2, 0), max(x1, 0):max(x2, 0)]
    if min(patch.shape[:2]) < 8:
        return 0.0
    g = np.asarray(Image.fromarray(patch).convert("L").resize((112, 112)), np.float32)
    lap = g[1:-1, 1:-1] * -4 + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    sharp = min(1.0, max(0.0, (float(np.log10(lap.var() + 1)) - 1.5) / 1.2))
    eye = max(float(np.hypot(*(kp[1] - kp[0]))), 1.0)
    yaw = abs(float(kp[2][0] - (kp[0][0] + kp[1][0]) / 2)) / eye         # nose sideways of the eyes' middle = turned head
    front = min(1.0, max(0.0, 1.0 - yaw / 0.5))
    big = min(1.0, min(x2 - x1, y2 - y1) / 112)
    edge = 0.75 if (x1 <= 1 or y1 <= 1 or x2 >= w - 2 or y2 >= h - 2) else 1.0
    return round((0.30 * big + 0.35 * sharp + 0.25 * front + 0.10 * min(1.0, float(score))) * edge, 3)


def find_faces(engine: Engine, img, o: Opts) -> tuple:
    """([(box, quality, embedding)], number of faces ignored as too small / unsure / poor)."""
    boxes, kps = engine.detector.detect(img)
    side = lambda i: min(boxes[i, 2] - boxes[i, 0], boxes[i, 3] - boxes[i, 1])
    rows = [i for i in range(len(boxes)) if boxes[i, 4] >= o.min_det and side(i) >= o.min_face]
    rows.sort(key=lambda i: -(boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1]))
    rows = rows[: o.max_faces]
    if not rows:
        return [], len(boxes)
    embs = engine.embedder.embed(img, kps[rows])
    out = []
    for n, i in enumerate(rows):
        q = face_quality(img, boxes[i, :4], kps[i], boxes[i, 4])
        if q >= o.min_quality:
            out.append((boxes[i, :4], q, embs[n]))
    return out, len(boxes) - len(out)


def crop_face(img, box, size: int):
    """The face with room around it (so the face detector finds it again later), at most `size` px wide."""
    Image, _ = _pil()
    x1, y1, x2, y2 = (float(v) for v in box)
    cx, cy, half = (x1 + x2) / 2, (y1 + y2) / 2, max(x2 - x1, y2 - y1) * 0.9
    im = Image.fromarray(img).crop((round(cx - half), round(cy - half), round(cx + half), round(cy + half)))
    return im.resize((size, size), Image.LANCZOS) if im.width > size else im


# --------------------------------------------------------------------------
# the bank: what is remembered between runs
# --------------------------------------------------------------------------
class Bank:
    def __init__(self, root: Path):
        self.dir = root / ".facebank"
        self.m = {"next_num": 1, "images": [], "bad": [], "people": {}, "faces": {}, "pending": [],
                  "rejected": [], "others": []}
        self.emb: dict = {}
        self._saved = 0.0
        np = _np()
        if (self.dir / "bank.json").is_file():
            self.m.update(json.loads((self.dir / "bank.json").read_text(encoding="utf-8")))
            with np.load(self.dir / "emb.npz") as z:
                self.emb = dict(zip(z["ids"].tolist(), z["mat"]))
        self.seen = set(self.m["images"])
        self.rejected = set(self.m["rejected"])

    def vec(self, fid: str):
        np = _np()
        v = self.emb[fid].astype(np.float32)
        return v / max(float(np.linalg.norm(v)), 1e-9)

    def add_face(self, remote: str, path: str, key: str, box, q: float, emb) -> None:
        fid = hashlib.sha1(f"{key}|{[round(float(v)) for v in box]}".encode()).hexdigest()[:12]
        if fid in self.rejected or fid in self.m["faces"]:
            return
        self.m["faces"][fid] = {"r": remote, "p": path, "i": key, "b": [round(float(v), 1) for v in box], "q": q}
        self.emb[fid] = emb.astype(_np().float16)
        self.m["pending"].append(fid)

    def drop(self, fid: str) -> None:
        self.m["faces"].pop(fid, None)
        self.emb.pop(fid, None)

    def to_others(self, fid: str) -> None:
        self.emb["o:" + fid] = self.emb[fid]
        self.m["others"] = (self.m["others"] + ["o:" + fid])[-300:]
        self.emb = {k: v for k, v in self.emb.items() if not k.startswith("o:") or k in self.m["others"]}

    def save(self, force: bool = False) -> None:
        if not force and time.time() - self._saved < 30:      # a big folder would otherwise rewrite this every batch
            return
        np = _np()
        self.dir.mkdir(parents=True, exist_ok=True)
        ids = list(self.emb)
        tmp = self.dir / "emb.tmp.npz"
        np.savez(tmp, ids=np.array(ids, dtype="U40"), mat=np.array([self.emb[i] for i in ids], np.float16).reshape(-1, EMB))
        os.replace(tmp, self.dir / "emb.npz")
        self.m["images"], self.m["rejected"] = sorted(self.seen), sorted(self.rejected)
        tmp = self.dir / "bank.tmp.json"
        tmp.write_text(json.dumps(self.m), encoding="utf-8")
        os.replace(tmp, self.dir / "bank.json")                  # the json is the commit point
        self._saved = time.time()


# --------------------------------------------------------------------------
# step 1: learn from what you did to the folders since last time
# --------------------------------------------------------------------------
def scan_folders(faces_dir: Path) -> dict:
    """crop id -> name of the folder it sits in (people folders and _others; other _folders are yours)."""
    found = {}
    if faces_dir.is_dir():
        for d in faces_dir.iterdir():
            if d.is_dir() and not d.name.startswith(".") and (not d.name.startswith("_") or d.name == OTHERS):
                for f in d.rglob("*"):
                    m = FID.match(f.name)
                    if m:
                        found[m.group(1).lower()] = d.name
    return found


def sync_folders(bank: Bank, found: dict) -> list:
    people, notes = bank.m["people"], []
    by_folder = {p["folder"]: pid for pid, p in people.items()}
    for pid, p in people.items():                                # renamed folders
        tally = Counter(found[f] for f in p["kept"] if f in found and found[f] != OTHERS)
        if tally:
            top = tally.most_common(1)[0][0]
            if top != p["folder"] and top not in by_folder:
                notes.append(f"'{p['folder']}' is now called '{top}'")
                del by_folder[p["folder"]]
                by_folder[top], p["folder"] = pid, top
    for pid in list(people):
        p, sent, gone = people[pid], Counter(), []
        for fid in list(p["kept"]):
            where = found.get(fid)
            if where == p["folder"]:
                continue
            if where is None:                                    # deleted
                gone.append(fid)
            elif where == OTHERS:
                bank.to_others(fid)
                bank.drop(fid)
                p["kept"].remove(fid)
                notes.append(f"{p['folder']}: crop {fid} moved to {OTHERS}")
            elif where in by_folder:                             # moved to another person: yours now, and pinned
                dest = people[by_folder[where]]
                dest["kept"].append(fid)
                bank.m["faces"][fid]["pin"] = True
                p["kept"].remove(fid)
                sent[by_folder[where]] += 1
            else:
                notes.append(f"crop {fid} sits in '{where}', which is not a person here - left alone")
        for fid in gone:
            bank.rejected.add(fid)
            p["kept"].remove(fid)
        if gone:
            notes.append(f"{p['folder']}: {len(gone)} crop(s) deleted - those faces will not come back")
        if not p["kept"]:
            if sent:                                             # every crop went to one place: the two people are one
                dest = people[sent.most_common(1)[0][0]]
                dest["photos"] += p["photos"]
                dest["sum"] = [a + b for a, b in zip(dest["sum"], p["sum"])]
                notes.append(f"'{p['folder']}' is empty because you moved it into '{dest['folder']}' - merged")
            else:
                for fid in gone:
                    if fid in bank.emb:
                        bank.to_others(fid)
                notes.append(f"'{p['folder']}' was removed - that person will not be made again")
            del people[pid]
        for fid in gone:
            bank.drop(fid)
    return notes


# --------------------------------------------------------------------------
# step 2: put the new faces with the right people
# --------------------------------------------------------------------------
def _top2(S):
    np = _np()
    return np.sort(S, axis=1)[:, -min(2, S.shape[1]):].mean(axis=1)


def join_existing(bank: Bank, ids: list, o: Opts) -> tuple:
    """-> ({person id: [face ids that clearly belong to them]}, the rest). Same rule describe uses to recognise
    people (mean of the best two matches), only stricter."""
    np, people = _np(), bank.m["people"]
    names = [p for p in people if people[p]["kept"]]
    if not names or not ids:
        return {}, list(ids)
    E = np.stack([bank.vec(f) for f in ids])
    score = np.stack([_top2(E @ np.stack([bank.vec(f) for f in people[p]["kept"]]).T) for p in names], axis=1)
    best = score.argmax(1)
    top = score[np.arange(len(ids)), best]
    second = np.sort(score, axis=1)[:, -2] if len(names) > 1 else np.full(len(ids), -1.0)
    joined, rest = {}, []
    for i, fid in enumerate(ids):
        if top[i] >= o.join and top[i] - second[i] >= o.margin:
            joined.setdefault(names[best[i]], []).append(fid)
        else:
            rest.append(fid)
    return joined, rest


def cluster(E, q, o: Opts):
    """Groups faces: the best-quality faces found groups, the rest join the nearest one (no chaining, so two
    different people are not glued together through a blurry face in between). -> label per face."""
    np, n = _np(), len(E)
    cap = min(n, 4096)
    C, S = np.zeros((cap, EMB), np.float32), np.zeros((cap, EMB), np.float32)
    lab, k = np.full(n, -1), 0
    for i in np.argsort(-q):
        if k:
            sims = C[:k] @ E[i]
            j = int(sims.argmax())
            if sims[j] >= o.join:
                lab[i] = j
                S[j] += E[i]
                C[j] = S[j] / np.linalg.norm(S[j])
                continue
        if k == cap:
            cap = min(n, cap * 2)
            C, S = (np.concatenate([a, np.zeros((cap - len(a), EMB), np.float32)]) for a in (C, S))
        lab[i], S[k], C[k] = k, E[i], E[i]
        k += 1
    S = np.zeros((k, EMB), np.float32)                           # one pass: every face to its nearest group
    np.add.at(S, lab, E)
    C = S / np.maximum(np.linalg.norm(S, axis=1, keepdims=True), 1e-9)
    for s in range(0, n, 4096):
        sims = E[s:s + 4096] @ C.T
        j, top = sims.argmax(1), sims.max(1)
        lab[s:s + 4096] = np.where(top >= o.join, j, k + np.arange(s, s + len(j)))
    ids, lab = np.unique(lab, return_inverse=True)
    k = len(ids)
    S = np.zeros((k, EMB), np.float32)
    np.add.at(S, lab, E)
    size = np.bincount(lab, minlength=k)
    big = np.where(size >= 2)[0]                                 # groups of one are too uncertain to merge
    if 1 < len(big) <= 6000:
        C = S[big] / np.maximum(np.linalg.norm(S[big], axis=1, keepdims=True), 1e-9)
        parent = list(range(k))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for a, b in zip(*np.where(np.triu(C @ C.T, 1) >= o.merge)):
            parent[find(int(big[b]))] = find(int(big[a]))
        lab = np.array([find(int(x)) for x in lab])
    return lab


def pick(cands: list, bank: Bank, o: Opts) -> list:
    """The best, most varied crops: highest quality first, skipping near-duplicates; if that leaves fewer than
    keep_min, the next best are added anyway. Crops you moved yourself are always kept."""
    faces = bank.m["faces"]
    chosen = [f for f in cands if faces[f].get("pin")][: o.keep_max]
    order = sorted((f for f in cands if f not in chosen), key=lambda f: -faces[f]["q"])
    vec = {f: bank.vec(f) for f in cands}
    for f in order:
        if len(chosen) >= o.keep_max:
            break
        if all(float(vec[f] @ vec[c]) < o.dup for c in chosen):
            chosen.append(f)
    for f in order:
        if len(chosen) >= min(o.keep_min, len(cands)):
            break
        if f not in chosen:
            chosen.append(f)
    return chosen


def organize(bank: Bank, o: Opts) -> dict:
    """Assign pending faces, found new people, choose the crops to keep. -> what happened, for the report."""
    np, people, faces = _np(), bank.m["people"], bank.m["faces"]
    stats = {"new": [], "grown": 0}
    pend = [f for f in bank.m["pending"] if f in faces]
    if bank.m["others"] and pend:                                # faces like the ones you put in _others
        O = np.stack([bank.vec(f) for f in bank.m["others"]])
        sims = (np.stack([bank.vec(f) for f in pend]) @ O.T).max(1)
        for f, s in zip(list(pend), sims):
            if s >= o.join:
                pend.remove(f)
                bank.drop(f)
    joined, rest = join_existing(bank, pend, o)
    cands = {pid: list(p["kept"]) for pid, p in people.items()}
    for pid, fs in joined.items():
        p = people[pid]
        cands[pid] += fs
        p["photos"] += len({faces[f]["i"] for f in fs})
        p["sum"] = (np.array(p["sum"]) + np.sum([bank.vec(f) for f in fs], axis=0)).round(4).tolist()
        stats["grown"] += 1
    if rest:                                                     # unknown faces -> new people
        E, q = np.stack([bank.vec(f) for f in rest]), np.array([faces[f]["q"] for f in rest])
        lab = cluster(E, q, o)
        groups = {}
        for f, g in zip(rest, lab):
            groups.setdefault(int(g), []).append(f)
        ranked = sorted(((len({faces[f]["i"] for f in fs}), fs) for fs in groups.values()), key=lambda t: -t[0])
        rest = []
        for photos, fs in ranked:
            if photos < o.min_photos:
                rest += fs
                continue
            pid, num = f"p{bank.m['next_num']}", bank.m["next_num"]
            bank.m["next_num"] += 1
            people[pid] = {"num": num, "folder": o.label.format(n=num), "photos": photos, "kept": [],
                           "sum": np.sum([bank.vec(f) for f in fs], axis=0).round(4).tolist()}
            cands[pid] = fs
            stats["new"].append(pid)
    for pid, fs in cands.items():
        if pid not in joined and pid not in stats["new"]:
            continue
        keep = pick(fs, bank, o)
        for f in fs:
            if f not in keep:
                bank.drop(f)
        people[pid]["kept"] = keep
    pend = sorted(rest, key=lambda f: -faces[f]["q"])
    for f in pend[o.max_pending:]:
        bank.drop(f)
    bank.m["pending"] = pend[: o.max_pending]
    return stats


# --------------------------------------------------------------------------
# step 3: write the crops
# --------------------------------------------------------------------------
def write_crops(bank: Bank, rclone, faces_dir: Path, o: Opts, tmp: Path, have: dict, dry: bool) -> tuple:
    """Make the crops that are missing; move replaced ones to .facebank/spare. -> (written, failed)."""
    people, faces = bank.m["people"], bank.m["faces"]
    need = [(p["folder"], f) for p in people.values() for f in p["kept"] if f not in have]
    if dry:
        return len(need), 0
    spare = bank.dir / "spare"
    for fid, where in have.items():                              # replaced by better ones: put aside, never delete
        if fid not in faces and where != OTHERS:
            for f in (faces_dir / where).rglob(f"{fid}.*"):
                spare.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(spare / f.name))
    by_remote = {}
    for folder, fid in need:
        by_remote.setdefault(faces[fid]["r"], []).append((folder, fid))
    done = failed = 0
    for remote, items in by_remote.items():
        paths = sorted({faces[f]["p"] for _, f in items})
        for s in range(0, len(paths), 100):
            chunk, dest = paths[s:s + 100], tmp / "crops"
            shutil.rmtree(dest, ignore_errors=True)
            rclone.download_batch(remote, chunk, dest, min(len(chunk), 16), lambda n: None)
            for folder, fid in items:
                rec = faces[fid]
                if rec["p"] not in chunk:
                    continue
                try:
                    img = load_rgb(dest / rec["p"])
                    out = faces_dir / folder
                    out.mkdir(parents=True, exist_ok=True)
                    crop_face(img, rec["b"], o.crop_size).save(out / f"{fid}.jpg", quality=92)
                    done += 1
                except Exception as exc:
                    L.log(f"  crop failed for {rec['p']}: {exc}", level=1)
                    failed += 1
            shutil.rmtree(dest, ignore_errors=True)
    for p in people.values():                                    # a crop that could not be made is not "kept"
        ok = [f for f in p["kept"] if f in have or (faces_dir / p["folder"] / f"{f}.jpg").is_file()]
        for f in set(p["kept"]) - set(ok):
            bank.drop(f)
        p["kept"] = ok
    return done, failed


def renumber(bank: Bank, faces_dir: Path, o: Opts, dry: bool) -> list:
    """Re-sort the people still called 'Person N' by number of photos. People you renamed keep their name."""
    people = bank.m["people"]
    plain = [p for p in people.values() if p["folder"] == o.label.format(n=p["num"])]
    plan = list(zip(sorted(plain, key=lambda p: -p["photos"]), sorted(p["num"] for p in plain)))
    moves = [(p, n) for p, n in plan if p["num"] != n]
    lines = [f"{p['folder']} -> {o.label.format(n=n)}" for p, n in moves]
    if dry or not moves:
        return lines
    for p, _ in moves:                                           # two steps, so two folders can swap names
        if (faces_dir / p["folder"]).is_dir():
            (faces_dir / p["folder"]).rename(faces_dir / (p["folder"] + ".renumber"))
    for p, n in moves:
        old = faces_dir / (p["folder"] + ".renumber")
        p["num"], p["folder"] = n, o.label.format(n=n)
        if old.is_dir():
            old.rename(faces_dir / p["folder"])
    return lines


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------
def analyse_folder(bank: Bank, engine: Engine, rclone, remote: str, label: str, o: Opts, tmp: Path,
                   recursive: bool, batch: int, limit: int, dry: bool) -> int:
    """Download and look at every photo the bank has not seen. -> photos looked at."""
    exts = {e.lstrip(".") for e in IMAGE_EXTS}
    entries = [e for e in rclone.list_files(remote, recursive)
               if not e.get("IsDir") and e.get("Size", -1) >= 0 and e["Name"].rsplit(".", 1)[-1].lower() in exts]
    key = lambda e: e.get("ID") or f"{e['Path']}|{e['Size']}|{e['ModTime']}"
    new = [e for e in entries if key(e) not in bank.seen]
    if limit:
        new = new[:limit]
    old = sum(1 for e in entries if key(e) in bank.seen)
    L.log(f"{label}: {len(entries)} photos, {old} already looked at, {len(new)} new", level=1)
    total_faces = ignored = 0
    for s in range(0, len(new), batch):
        chunk, dest = new[s:s + batch], tmp / "batch"
        shutil.rmtree(dest, ignore_errors=True)
        rclone.download_batch(remote, [e["Path"] for e in chunk], dest, min(len(chunk), 16), lambda n: None)
        faces_here = 0
        for e in chunk:
            f = dest / e["Path"]
            if not (f.is_file() and f.stat().st_size == e["Size"]):
                try:                                             # the batch missed it: once more, on its own
                    f.parent.mkdir(parents=True, exist_ok=True)
                    rclone.download(join_remote(remote, e["Path"]), f)
                except RcloneError as exc:
                    if exc.network:
                        raise
                    L.log(f"  skipped {e['Path']}: {exc}", level=1)
                    continue
            try:
                found, small = find_faces(engine, load_rgb(f), o)
            except Exception as exc:
                L.log(f"  cannot read {e['Path']} ({str(exc)[:60]}) - skipped for good", level=1)
                bank.m["bad"].append(key(e))
                bank.seen.add(key(e))
                continue
            for box, q, emb in found:
                bank.add_face(remote, e["Path"], key(e), box, q, emb)
            faces_here += len(found)
            ignored += small
            bank.seen.add(key(e))
        shutil.rmtree(dest, ignore_errors=True)
        total_faces += faces_here
        L.log(f"  [{min(s + batch, len(new))}/{len(new)}] +{faces_here} faces", level=1)
        if not dry:
            bank.save()
    L.log(f"  {total_faces} usable faces found, {ignored} ignored (too small, unsure or poor)", level=1)
    return len(new)


def run(engine: Engine, rclone, targets: list, faces_dir: Path, tmp: Path, o: Opts, *, recursive: bool = True,
        batch: int = 50, limit: int = 0, dry: bool = False, renum: bool = False) -> None:
    """targets = [(rclone remote, label)]. Looks at new photos, updates the people, writes the crops."""
    if not dry:
        faces_dir.mkdir(parents=True, exist_ok=True)
    bank = Bank(faces_dir)
    for note in sync_folders(bank, scan_folders(faces_dir)):
        L.log(f"  folders: {note}", level=1)
    try:
        for remote, label in targets:
            analyse_folder(bank, engine, rclone, remote, label, o, tmp, recursive, batch, limit, dry)
    except (KeyboardInterrupt, RcloneError):
        if not dry:
            bank.save(force=True)                                # the photos already looked at are not lost
        raise
    stats = organize(bank, o)
    changed = renumber(bank, faces_dir, o, dry) if renum else []
    written, failed = write_crops(bank, rclone, faces_dir, o, tmp, scan_folders(faces_dir), dry)
    if not dry:
        bank.save(force=True)
    people = sorted(bank.m["people"].items(), key=lambda t: t[1]["num"])
    L.log(["", f"{'Would make' if dry else 'Made'} {written} crop(s)" + (f", {failed} failed" if failed else "")], level=1)
    for pid, p in people:
        tag = "  (new)" if pid in stats["new"] else ""
        L.log(f"  {p['folder']:<14}{p['photos']:>6} photos {len(p['kept']):>4} crops{tag}", level=1)
    for line in changed:
        L.log(f"  renumber: {line}", level=1)
    thin = [p["folder"] for _, p in people if len(p["kept"]) < o.keep_min]
    if thin:
        L.log(f"  fewer than {o.keep_min} good crops so far: {', '.join(thin)} (more photos in a later run will fill them)", level=1)
    L.log(f"  {len(bank.m['pending'])} faces are waiting for more photos of the same person"
          + ("   [dry run - nothing was written]" if dry else ""), level=1)
