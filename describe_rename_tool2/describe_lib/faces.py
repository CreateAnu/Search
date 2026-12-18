"""Face recognition: find out WHO is in a photo, so the description says "Phoebe" and not "a woman".

How it works
  * You keep one folder of sample photos per person:   faces/Phoebe/*.jpg   faces/Joey/*.jpg ...
  * Before the vision model sees an image, this module finds the faces in it, compares each one with
    your samples, and hands the model a short line such as
        "People in this photo, from left to right: Phoebe, an unrecognised person, Joey."
  * The vision model still writes the description; it just no longer has to guess names.

The face models are insightface's published "buffalo" packs (a detector plus a 512-number face
embedding). They run through onnxruntime directly, so installing needs only
    pip install onnxruntime numpy pillow
(the `insightface` Python package itself is not needed).

LICENCE NOTE: insightface's pretrained models are published for NON-COMMERCIAL RESEARCH use only.
Check their terms (github.com/deepinsight/insightface) before using this on company material.
"""
from __future__ import annotations

import hashlib
import os
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .errors import ConfigError
from .logger import L

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
OTHERS = "_others"     # optional folder of faces that must NOT be matched to anybody (extras, background people)
TOP_K = 2              # a person's score = the mean of the best two matches among their samples
EMB = 512


# --------------------------------------------------------------------------
# model files
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Pack:
    url: str
    sha256: str
    size: int
    det: str      # face detector (SCRFD)
    rec: str      # face embedding (ArcFace)


_BASE = "https://github.com/deepinsight/insightface/releases/download/v0.7/"
PACKS = {
    # accurate; the default
    "buffalo_l": Pack(_BASE + "buffalo_l.zip", "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f",
                      288621354, "det_10g.onnx", "w600k_r50.onnx"),
    # much faster (5-10x on a CPU), a little less accurate on small or turned faces
    "buffalo_s": Pack(_BASE + "buffalo_s.zip", "d85a87f503f691807cd8bb97128bdf7a0660326cd9cd02657127fa978bab8b5e",
                      127607557, "det_500m.onnx", "w600k_mbf.onnx"),
}


def models_root() -> Path:
    """Same place the insightface package uses, so a copy you already have is found."""
    return Path(os.environ.get("DESCRIBE_FACE_MODELS") or (Path.home() / ".insightface" / "models"))


def ensure_models(name: str) -> tuple:
    """(detector path, embedding path). Downloads the pack once if it is not there yet."""
    pack = PACKS[name]
    folder = models_root() / name
    det, rec = folder / pack.det, folder / pack.rec
    if det.is_file() and rec.is_file():
        return det, rec
    folder.mkdir(parents=True, exist_ok=True)
    part = folder / f"{name}.zip.part"
    L.console(f"  faces: downloading the '{name}' model pack once ({pack.size // 1_000_000} MB) ...", level=1)
    digest, got, shown = hashlib.sha256(), 0, 0
    try:
        req = urllib.request.Request(pack.url, headers={"User-Agent": "describe-rename"})
        with urllib.request.urlopen(req, timeout=60) as resp, part.open("wb") as out:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                got += len(chunk)
                if got * 10 // pack.size > shown:
                    shown = got * 10 // pack.size
                    L.console(f"    {shown * 10}%", level=1)
    except OSError as exc:
        part.unlink(missing_ok=True)
        raise ConfigError(f"could not download the face models: {exc}\n"
                          f"  download {pack.url} in a browser and unzip it so that these files exist:\n"
                          f"    {det}\n    {rec}")
    if digest.hexdigest() != pack.sha256:
        part.unlink(missing_ok=True)
        raise ConfigError("the face model download is damaged (checksum mismatch) - run again to retry")
    try:
        with zipfile.ZipFile(part) as z:
            for member in (pack.det, pack.rec):
                target = folder / member
                with z.open(member) as src, (folder / (member + ".part")).open("wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        dst.write(chunk)
                os.replace(folder / (member + ".part"), target)
    finally:
        part.unlink(missing_ok=True)
    return det, rec


# --------------------------------------------------------------------------
# detection + embedding (insightface's SCRFD and ArcFace models, run with onnxruntime)
# --------------------------------------------------------------------------
def _np():
    try:
        import numpy as np
        return np
    except ImportError:
        raise ConfigError("face recognition needs numpy, onnxruntime and pillow:  pip install onnxruntime numpy pillow")


def _pil():
    try:
        from PIL import Image, ImageOps
        return Image, ImageOps
    except ImportError:
        raise ConfigError("face recognition needs pillow:  pip install pillow")


def _session(path: Path):
    try:
        import onnxruntime as ort
    except ImportError:
        raise ConfigError("face recognition needs onnxruntime:  pip install onnxruntime  (or onnxruntime-gpu / -directml)")
    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    available = ort.get_available_providers()
    fast = [p for p in ("CUDAExecutionProvider", "DmlExecutionProvider") if p in available]
    for providers in ([*fast, "CPUExecutionProvider"], ["CPUExecutionProvider"]):
        try:
            return ort.InferenceSession(str(path), sess_options=opts, providers=providers)
        except Exception:
            if providers == ["CPUExecutionProvider"]:
                raise


def load_rgb(path: Path, max_side: int = 1600):
    """The photo as an RGB uint8 array, upright (phone photos carry a rotation flag), at most max_side wide."""
    np = _np()
    Image, ImageOps = _pil()
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((max_side, max_side))
        return np.asarray(im)


@dataclass
class Face:
    bbox: tuple          # x1, y1, x2, y2 in the (possibly downscaled) image that was analysed
    score: float         # detector confidence
    emb: object          # unit-length 512-number embedding (numpy array)

    @property
    def size(self) -> float:
        return min(self.bbox[2] - self.bbox[0], self.bbox[3] - self.bbox[1])

    @property
    def area(self) -> float:
        return (self.bbox[2] - self.bbox[0]) * (self.bbox[3] - self.bbox[1])


_ARCFACE = [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]]


def _similarity(src, dst):
    """2x3 matrix that maps the points `src` onto `dst` with only rotation, scale and shift."""
    np = _np()
    src, dst = np.asarray(src, np.float64), np.asarray(dst, np.float64)
    mu_s, mu_d = src.mean(0), dst.mean(0)
    s0, d0 = src - mu_s, dst - mu_d
    u, sv, vt = np.linalg.svd(d0.T @ s0 / len(src))
    d = np.ones(2)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        d[-1] = -1
    rot = u @ np.diag(d) @ vt
    scale = (sv * d).sum() / ((s0 ** 2).sum() / len(src))
    shift = mu_d - scale * rot @ mu_s
    return np.hstack([scale * rot, shift[:, None]])


def _align(img, kps, size: int = 112):
    """The face straightened and cropped the way the embedding model was trained."""
    np = _np()
    Image, _ = _pil()
    m = _similarity(kps, _ARCFACE)
    inv = np.linalg.inv(np.vstack([m, [0, 0, 1]]))
    (a, b, c), (d, e, f) = inv[0], inv[1]
    # Pillow samples at pixel centres; shift so the result matches OpenCV's warpAffine
    c += 0.5 - 0.5 * (a + b)
    f += 0.5 - 0.5 * (d + e)
    out = Image.fromarray(img).transform((size, size), Image.AFFINE, (a, b, c, d, e, f),
                                         resample=Image.BILINEAR, fillcolor=(0, 0, 0))
    return np.asarray(out)


class _Detector:
    """insightface's SCRFD face detector."""

    def __init__(self, path: Path, det_size: int, thresh: float):
        np = _np()
        self.sess = _session(path)
        self.input_name = self.sess.get_inputs()[0].name
        self.output_names = [o.name for o in self.sess.get_outputs()]
        n = len(self.output_names)
        if n == 9:
            self.fmc, self.strides, self.anchors = 3, (8, 16, 32), 2
        elif n == 15:
            self.fmc, self.strides, self.anchors = 5, (8, 16, 32, 64, 128), 1
        else:
            raise ConfigError(f"unexpected face detector ({n} outputs) - use the buffalo_l or buffalo_s pack")
        self.size, self.thresh, self.nms = det_size, thresh, 0.4
        self._centers: dict = {}
        self._np = np

    def _grid(self, stride: int):
        np = self._np
        key = (self.size, stride)
        if key not in self._centers:
            n = self.size // stride
            c = np.stack(np.mgrid[:n, :n][::-1], axis=-1).astype(np.float32)
            c = (c * stride).reshape(-1, 2)
            if self.anchors > 1:
                c = np.stack([c] * self.anchors, axis=1).reshape(-1, 2)
            self._centers[key] = c
        return self._centers[key]

    def detect(self, img):
        """-> (boxes (n,5): x1 y1 x2 y2 score, landmarks (n,5,2)), best first, in `img` coordinates."""
        np = self._np
        Image, _ = _pil()
        h, w = img.shape[:2]
        size = self.size
        if h / w > 1:
            new_h, new_w = size, max(1, int(size / (h / w)))
        else:
            new_w, new_h = size, max(1, int(size * (h / w)))
        scale = new_h / h
        canvas = np.zeros((size, size, 3), np.uint8)
        canvas[:new_h, :new_w] = np.asarray(Image.fromarray(img).resize((new_w, new_h), Image.BILINEAR))
        blob = ((canvas.astype(np.float32) - 127.5) / 128.0).transpose(2, 0, 1)[None]
        outs = [o[0] if o.ndim == 3 else o for o in self.sess.run(self.output_names, {self.input_name: blob})]

        boxes, kpss = [], []
        for i, stride in enumerate(self.strides):
            scores = outs[i].reshape(-1)
            keep = np.where(scores >= self.thresh)[0]
            if not keep.size:
                continue
            centers = self._grid(stride)[keep]
            dist = outs[i + self.fmc][keep] * stride
            box = np.stack([centers[:, 0] - dist[:, 0], centers[:, 1] - dist[:, 1],
                            centers[:, 0] + dist[:, 2], centers[:, 1] + dist[:, 3], scores[keep]], axis=1)
            kp = outs[i + 2 * self.fmc][keep].reshape(-1, 5, 2) * stride + centers[:, None, :]
            boxes.append(box)
            kpss.append(kp)
        if not boxes:
            return np.zeros((0, 5), np.float32), np.zeros((0, 5, 2), np.float32)
        boxes, kpss = np.vstack(boxes), np.vstack(kpss)
        order = np.argsort(-boxes[:, 4], kind="stable")
        boxes, kpss = boxes[order], kpss[order]
        boxes[:, :4] /= scale
        kpss /= scale
        keep = self._nms(boxes)
        return boxes[keep].astype(np.float32), kpss[keep].astype(np.float32)

    def _nms(self, d):
        np = self._np
        x1, y1, x2, y2, s = d[:, 0], d[:, 1], d[:, 2], d[:, 3], d[:, 4]
        areas = (x2 - x1 + 1) * (y2 - y1 + 1)
        order, keep = np.argsort(-s, kind="stable"), []
        while order.size:
            i = order[0]
            keep.append(i)
            xx1, yy1 = np.maximum(x1[i], x1[order[1:]]), np.maximum(y1[i], y1[order[1:]])
            xx2, yy2 = np.minimum(x2[i], x2[order[1:]]), np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
            order = order[np.where(inter / (areas[i] + areas[order[1:]] - inter) <= self.nms)[0] + 1]
        return keep


class _Embedder:
    """insightface's ArcFace model: a straightened 112x112 face -> 512 numbers."""

    def __init__(self, path: Path):
        self.sess = _session(path)
        self.input_name = self.sess.get_inputs()[0].name
        self.output_name = self.sess.get_outputs()[0].name

    def embed(self, img, landmarks):
        np = _np()
        if not len(landmarks):
            return np.zeros((0, EMB), np.float32)
        crops = np.stack([_align(img, kp) for kp in landmarks]).astype(np.float32)
        blob = ((crops - 127.5) / 127.5).transpose(0, 3, 1, 2)
        out = self.sess.run([self.output_name], {self.input_name: blob})[0].astype(np.float32)
        return out / np.linalg.norm(out, axis=1, keepdims=True)


class Engine:
    """Finds the faces in an image and gives each one an embedding."""

    def __init__(self, model: str = "buffalo_l", det_size: int = 640, det_thresh: float = 0.5):
        det, rec = ensure_models(model)
        self.detector = _Detector(det, det_size, det_thresh)
        self.embedder = _Embedder(rec)

    def analyze(self, img, min_size: int = 0, max_faces: int = 0) -> list:
        """Faces, biggest first. Faces narrower than min_size pixels are dropped (too small to match
        reliably); max_faces keeps only the biggest ones (a crowd shot would be slow and unreliable)."""
        boxes, kpss = self.detector.detect(img)
        rows = [i for i in range(len(boxes))
                if min(boxes[i, 2] - boxes[i, 0], boxes[i, 3] - boxes[i, 1]) >= min_size]
        rows.sort(key=lambda i: -(boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1]))
        if max_faces:
            rows = rows[:max_faces]
        embs = self.embedder.embed(img, kpss[rows])
        return [Face(tuple(float(v) for v in boxes[i, :4]), float(boxes[i, 4]), embs[n]) for n, i in enumerate(rows)]


# --------------------------------------------------------------------------
# remembering results (so re-runs and gallery edits are fast)
# --------------------------------------------------------------------------
class _Cache:
    """One small .npz per analysed image, named by a hash of (settings, file identity)."""

    def __init__(self, folder: Optional[Path], tag: str):
        self.folder, self.tag = folder, tag
        if folder:
            folder.mkdir(parents=True, exist_ok=True)

    def _file(self, ident: str) -> Optional[Path]:
        if not self.folder:
            return None
        return self.folder / (hashlib.sha1(f"{self.tag}|{ident}".encode("utf-8")).hexdigest() + ".npz")

    def get(self, ident: str) -> Optional[list]:
        f = self._file(ident)
        if not f or not f.is_file():
            return None
        np = _np()
        try:
            with np.load(f) as z:
                found = [Face(tuple(float(v) for v in b), float(s), e) for b, s, e in zip(z["boxes"], z["scores"], z["embs"])]
        except Exception:
            return None      # damaged or half-written: just analyse again
        try:
            os.utime(f)      # used just now: the cleaner (cleaner.py) removes entries nobody used for a long time
        except OSError:
            pass
        return found

    def put(self, ident: str, faces: list) -> None:
        f = self._file(ident)
        if not f:
            return
        np = _np()
        tmp = f.with_suffix(".tmp.npz")
        try:
            np.savez(tmp, boxes=np.array([x.bbox for x in faces], np.float32).reshape(-1, 4),
                     scores=np.array([x.score for x in faces], np.float32),
                     embs=np.array([x.emb for x in faces], np.float32).reshape(-1, EMB))
            os.replace(tmp, f)
        except OSError:
            pass


def _identity(path: Path) -> str:
    st = path.stat()
    return f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"


# --------------------------------------------------------------------------
# the people you enrolled, and matching
# --------------------------------------------------------------------------
@dataclass
class Hit:
    name: str            # "" = not recognised
    score: float         # best similarity found
    runner_up: str       # the next-closest person
    runner_up_score: float
    bbox: tuple
    why: str = ""        # when not recognised: the reason


class Gallery:
    def __init__(self):
        self.people: dict = {}      # name -> (n, 512) array
        self.unusable: dict = {}    # name -> [(file name, reason)]
        self.crowded: dict = {}     # name -> [file name]  (samples with another sizeable face in them)
        self.files: dict = {}       # name -> [file name] aligned with the rows of `people`


def build_gallery(folder: Path, analyze: Callable, min_size: int) -> Gallery:
    """analyze(path) -> list[Face]. One sub-folder per person; the biggest face in each photo is that person."""
    g = Gallery()
    for person in sorted(p for p in folder.iterdir() if p.is_dir()):
        if person.name.startswith(".") or (person.name.startswith("_") and person.name != OTHERS):
            continue
        rows, names = [], []
        g.unusable[person.name], g.crowded[person.name] = [], []
        for f in sorted(x for x in person.rglob("*") if x.is_file() and x.suffix.lower() in IMAGE_EXTS):
            try:
                faces = analyze(f)
            except Exception as exc:
                g.unusable[person.name].append((f.name, f"cannot read ({str(exc)[:60]})"))
                continue
            if not faces:
                g.unusable[person.name].append((f.name, "no face found"))
                continue
            main = faces[0]
            if main.size < min_size:
                g.unusable[person.name].append((f.name, f"face too small ({main.size:.0f}px)"))
                continue
            if len(faces) > 1 and faces[1].area >= 0.25 * main.area:
                g.crowded[person.name].append(f.name)
            rows.append(main.emb)
            names.append(f.name)
        if rows:
            g.people[person.name] = _np().stack(rows)
            g.files[person.name] = names
    return g


def person_scores(gallery: Gallery, emb, skip: Optional[tuple] = None) -> list:
    """[(name, score)] best first. `skip=(name, row)` leaves one sample out (for the self-check)."""
    np = _np()
    out = []
    for name, mat in gallery.people.items():
        sims = mat @ emb
        if skip and skip[0] == name:
            sims = np.delete(sims, skip[1])
        if not sims.size:
            continue
        k = min(TOP_K, sims.size)
        out.append((name, float(np.sort(sims)[-k:].mean())))
    out.sort(key=lambda t: -t[1])
    return out


def decide(ranked: list, threshold: float, margin: float) -> tuple:
    """(name or "", why) for one face's ranked scores."""
    if not ranked:
        return "", "no people enrolled"
    best, score = ranked[0]
    if best == OTHERS:
        return "", "looks like one of the _others faces"
    if score < threshold:
        return "", f"closest is {best} but only {score:.2f} (needs {threshold:.2f})"
    if len(ranked) > 1 and score - ranked[1][1] < margin:
        return "", f"{best} {score:.2f} and {ranked[1][0]} {ranked[1][1]:.2f} are too close to tell apart"
    return best, ""


def match_faces(gallery: Gallery, faces: list, threshold: float, margin: float) -> list:
    hits = []
    for face in faces:
        ranked = person_scores(gallery, face.emb)
        name, why = decide(ranked, threshold, margin)
        hits.append(Hit(name, ranked[0][1] if ranked else 0.0,
                        ranked[1][0] if len(ranked) > 1 else "", ranked[1][1] if len(ranked) > 1 else 0.0,
                        face.bbox, why))
    # one person cannot be in a photo twice: if two faces got the same name, only the better match keeps it
    for name in {h.name for h in hits if h.name}:
        same = sorted((h for h in hits if h.name == name), key=lambda h: -h.score)
        for h in same[1:]:
            h.name, h.why = "", f"{name} already matched a better face in this photo"
    return hits


def make_hint(hits: list) -> str:
    """The line handed to the vision model. Empty when no face was found."""
    if not hits:
        return ""
    ordered = sorted(hits, key=lambda h: h.bbox[0] + h.bbox[2])      # left to right
    shown = [_display(h.name) for h in ordered]
    known = [n for n in shown if n]
    if len(ordered) == 1:
        line = f"{known[0]} is in this photo." if known else "One person is visible but was not recognised."
    else:
        line = "People in this photo, from left to right: " + ", ".join(n or "an unrecognised person" for n in shown) + "."
    if known:
        group = (" If you cannot tell which person is which, still use the names together, for example "
                 f"'{known[0]} and {known[1]} are seated on a sofa'." if len(known) > 1 else "")
        return (f"FACE RECOGNITION (verified and certain - this overrides any rule against naming people): {line} "
                f"Write these names in your description instead of 'a man', 'a woman' or 'two people'.{group} "
                f"Do not name anyone who is not listed, and do not mention face recognition.")
    return f"FACE RECOGNITION: {line} Do not give anyone a name."


def known_names(hits: list) -> list:
    """Recognised people, left to right, as they should be written."""
    ordered = sorted(hits, key=lambda h: h.bbox[0] + h.bbox[2])
    return [_display(h.name) for h in ordered if h.name]


def with_names(description: str, names: list) -> str:
    """Safety net: if the model left any recognised person out of its description, start it with
    "Pictured: A, B." (at the start, so a length limit that cuts the end never removes it)."""
    import re
    missing = [n for n in names if not re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", description, re.I)]
    if not missing:
        return description
    return f"Pictured: {', '.join(names)}. {description}"


def _display(name: str) -> str:
    """Folder names are often typed in lower case (chandler): show them as names."""
    return name.title() if name and name.islower() else name


# --------------------------------------------------------------------------
# the step the runner uses
# --------------------------------------------------------------------------
class FaceStep:
    def __init__(self, folder: Path, model: str = "buffalo_l", threshold: float = 0.40, margin: float = 0.05,
                 min_size: int = 32, max_faces: int = 8, det_size: int = 640, det_thresh: float = 0.5,
                 cache_dir: Optional[Path] = None, engine: Optional[Engine] = None, add_names: bool = True):
        self.folder, self.model = Path(folder), model
        self.threshold, self.margin = threshold, margin
        self.min_size, self.max_faces = min_size, max_faces
        self.det_size, self.det_thresh = det_size, det_thresh
        self._engine = engine
        self.add_names = add_names
        tag = f"{model}|{det_size}|{det_thresh}|{max_faces}"      # min_size is applied when matching, not stored
        self.cache = _Cache(Path(cache_dir) if cache_dir else None, tag)
        self.gallery: Optional[Gallery] = None
        self._warned = False
        self._warned_small = False

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            self._engine = Engine(self.model, self.det_size, self.det_thresh)
        return self._engine

    def faces_in(self, path: Path, key: str = "") -> list:
        """Every face found in one photo (biggest first), from the cache when this exact file was seen before."""
        ident = key or _identity(path)
        cached = self.cache.get(ident)
        if cached is not None:
            return cached
        faces = self.engine.analyze(load_rgb(path), 0, self.max_faces)
        self.cache.put(ident, faces)
        return faces

    def prepare(self, quiet: bool = False) -> Gallery:
        """Read the sample photos (cached after the first time). Raises ConfigError if nothing is usable."""
        if not self.folder.is_dir():
            raise ConfigError(f"faces folder not found: {self.folder}")
        # load the models NOW: with a warm cache the sample photos would not need them, and a missing
        # onnxruntime would only show up later, image by image
        self.engine
        t0 = time.perf_counter()
        # samples are analysed with no size limit; build_gallery then reports a too-small main face as such, not as "no face"
        self.gallery = build_gallery(self.folder, lambda p: self._sample_faces(p), self.min_size)
        g = self.gallery
        people = {n: m for n, m in g.people.items() if n != OTHERS}
        if not people:
            raise ConfigError(f"no usable sample faces in {self.folder} - put photos in one sub-folder per person, "
                              f"e.g. {self.folder / 'Phoebe' / 'phoebe1.jpg'}")
        if len(people) == 1 and OTHERS not in g.people:
            raise ConfigError(f"only one person ({next(iter(people))}) is enrolled in {self.folder}; "
                              f"with a single person every face would match them - add at least one more, "
                              f"or put non-matching faces in {self.folder / OTHERS}")
        if not quiet:
            total = sum(len(m) for m in g.people.values())
            L.console(f"  faces: {len(people)} people · {total} sample photos · {self.model} · "
                      f"{time.perf_counter() - t0:.1f}s", level=2)
            thin = [f"{n} ({len(m)})" for n, m in people.items() if len(m) < 3]
            if thin:
                L.console(f"  faces: only 1-2 samples for {', '.join(thin)} - add more for reliable matches "
                          f"(run with --faces-check for details)", level=1)
            bad = sum(len(v) for v in g.unusable.values())
            if bad:
                L.console(f"  faces: {bad} sample photo(s) unusable (no face / too small) - see --faces-check", level=1)
        return g

    def _sample_faces(self, path: Path) -> list:
        ident = "sample|" + _identity(path)      # not shared with live photos: they are analysed with a size limit
        cached = self.cache.get(ident)
        if cached is not None:
            return cached
        # samples are analysed without a minimum size, so the report can say "too small" rather than "no face"
        faces = self.engine.analyze(load_rgb(path), 0, self.max_faces)
        self.cache.put(ident, faces)
        return faces

    def look(self, path: Path, key: str = "") -> tuple:
        """(who is in the photo, faces that were found but are too small to match)."""
        if self.gallery is None:
            self.prepare()
        faces = self.faces_in(path, key)
        big = [f for f in faces if f.size >= self.min_size]
        small = [f for f in faces if f.size < self.min_size]
        return match_faces(self.gallery, big, self.threshold, self.margin), small

    def hits_for(self, path: Path, key: str = "") -> list:
        return self.look(path, key)[0]

    def inspect(self, path: Path, key: str = "") -> tuple:
        """(line for the model, recognised names left to right, number of faces found). ("", [], 0) when there
        is nothing to say or something went wrong - a face problem never stops the run."""
        try:
            hits, small = self.look(path, key)
        except Exception as exc:
            if not self._warned:
                self._warned = True
                L.console(f"  faces: skipped for some images ({exc})", level=1)
            L.log(f"faces: {path.name}: {exc}", also_print=False)
            return "", [], 0
        shown = ", ".join(f"{h.name or '?'} {h.score:.2f}" for h in hits) or "no faces"
        if small:
            biggest = max(f.size for f in small)
            shown += f"  [{len(small)} face(s) too small, biggest {biggest:.0f}px < face_min_size {self.min_size}]"
            if not self._warned_small and not hits:
                self._warned_small = True
                L.console(f"  faces: found faces that are too small to match (biggest {biggest:.0f}px; "
                          f"face_min_size = {self.min_size}) - lower face_min_size to try them", level=1)
        L.log(f"faces: {path.name}: {shown}", also_print=False)
        return make_hint(hits), known_names(hits), len(hits) + len(small)

    def hint_for(self, path: Path, key: str = "") -> str:
        return self.inspect(path, key)[0]

    def finish(self, description: str, names: list) -> str:
        """Final text for Drive: the model's description, plus the names if it left any out."""
        return with_names(description, names) if self.add_names and names else description


# --------------------------------------------------------------------------
# tools:  --faces-check  and  --faces-try
# --------------------------------------------------------------------------
def _pct(values: list, q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def check_gallery(step: FaceStep, out: Callable = print) -> int:
    """Leave-one-out test of your samples: can each sample be recognised using the others?"""
    g = step.prepare(quiet=True)
    out(f"Faces folder: {step.folder}   model: {step.model}   threshold {step.threshold:.2f}  margin {step.margin:.2f}")
    out("")
    out(f"  {'person':<18}{'samples':>8}{'unusable':>10}{'recognised':>12}   nearest other person")
    genuine, impostor, problems = [], [], []
    for name in list(g.people):
        mat = g.people[name]
        right = tested = 0
        nearest, nearest_score = "", -1.0
        for i in range(len(mat)):
            ranked = person_scores(g, mat[i], skip=(name, i))
            if not ranked:
                continue
            tested += 1
            if name != OTHERS:
                own = next((s for n, s in ranked if n == name), None)
                if own is not None:
                    genuine.append(own)
                wrong = [(n, s) for n, s in ranked if n != name]
                if wrong:
                    impostor.append(wrong[0][1])
                    if wrong[0][1] > nearest_score:
                        nearest, nearest_score = wrong[0]
            who, _ = decide(ranked, step.threshold, step.margin)
            right += (who == name) if name != OTHERS else (who == "")
        label = name if name != OTHERS else f"{name} (not anyone)"
        rate = f"{100 * right // tested}%" if tested else "-"
        near = f"{nearest} ({nearest_score:.2f})" if nearest else ""
        out(f"  {label:<18}{len(mat):>8}{len(g.unusable.get(name, [])):>10}{rate:>12}   {near}")
        if len(mat) < 5 and name != OTHERS:
            problems.append(f"{name}: only {len(mat)} usable sample(s) - 8 to 20 varied shots work much better")
        for f, why in g.unusable.get(name, []):
            problems.append(f"{name}/{f}: {why} - not used")
        for f in g.crowded.get(name, []):
            problems.append(f"{name}/{f}: has another big face - the LARGEST face is taken as {name}; crop it if wrong")
    out("")
    if genuine and impostor:
        low, high = _pct(genuine, 0.10), max(impostor)
        out(f"  same person:      typical {_pct(genuine, 0.5):.2f}, weakest 10% below {low:.2f}")
        out(f"  different people: closest pair {high:.2f}")
        if low > high:
            suggest = round((low + high) / 2, 2)
            out(f"  -> your people separate cleanly. Threshold {step.threshold:.2f} "
                + ("is fine." if high < step.threshold <= low else f"could be {suggest:.2f} (face_threshold = {suggest})."))
        else:
            out("  -> some people overlap: a sample of one scores as high as another person. Add more varied,"
                " clear samples, or remove blurry ones.")
    else:
        out("  (add a second person to judge how well they separate)")
    for p in problems:
        out(f"  note: {p}")
    return 0


def expand_inputs(items: list) -> list:
    """Files, folders (their images, sub-folders included) and wildcards like C:\\frames\\*.jpg -> file names.
    PowerShell does not expand wildcards for programs, so it is done here."""
    import glob
    out = []
    for item in items:
        p = Path(item)
        if p.is_dir():
            out += sorted(str(x) for x in p.rglob("*") if x.is_file() and x.suffix.lower() in IMAGE_EXTS)
        elif any(c in item for c in "*?["):
            out += sorted(x for x in glob.glob(item, recursive=True) if Path(x).is_file())
        else:
            out.append(item)
    return out


def try_images(step: FaceStep, files: list, out: Callable = print) -> int:
    """Show what would be recognised in some photos on this computer (no Drive involved)."""
    step.prepare(quiet=True)
    rc = 0
    files = expand_inputs(files)
    if not files:
        out("no images found")
        return 1
    for f in files:
        p = Path(f)
        if not p.is_file():
            out(f"{f}: not found")
            rc = 1
            continue
        try:
            t0 = time.perf_counter()
            hits, small = step.look(p)
            took = time.perf_counter() - t0
        except Exception as exc:
            out(f"{p.name}: {exc}")
            rc = 1
            continue
        out(f"{p.name}: {len(hits)} face(s)  [{took * 1000:.0f} ms]"
            + (f"  + {len(small)} too small (biggest {max(f.size for f in small):.0f}px, face_min_size {step.min_size})" if small else ""))
        for h in sorted(hits, key=lambda h: h.bbox[0]):
            who = h.name or "not recognised"
            extra = f"  ({h.why})" if h.why else (f"  (next: {h.runner_up} {h.runner_up_score:.2f})" if h.runner_up else "")
            out(f"   x={h.bbox[0]:.0f}  {who:<16} score {h.score:.2f}{extra}")
        hint = make_hint(hits)
        if hint:
            out(f"   -> {hint}")
    return rc
