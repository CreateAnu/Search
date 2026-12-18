"""Face recognition: the matching logic (with a fake face engine) and, when the insightface model files
are on this computer, the real thing end to end.

The real-model tests use two face photos that ship with scikit-image (an astronaut and the cameraman);
they are skipped when scikit-image or the models are missing (set DESCRIBE_FACE_MODELS to a folder that
holds buffalo_l/ or buffalo_s/)."""
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

try:
    import numpy as np
    from PIL import Image
except ImportError:           # faces are optional
    np = None

from describe_lib import faces as F
from describe_lib.errors import ConfigError
from describe_lib.settings import resolve_faces_dir

needs_numpy = unittest.skipIf(np is None, "numpy/pillow not installed")


# ---------------------------------------------------------------------------
# a fake engine: the id of an image is its top-left pixel, the test says what "faces" that id has
# ---------------------------------------------------------------------------
def unit(v):
    v = np.asarray(v, np.float32)
    return v / np.linalg.norm(v)


def person_vector(seed):
    return unit(np.random.RandomState(seed).randn(F.EMB))


def face_like(base, noise, seed, x=100.0, size=90.0):
    """A face whose embedding is `base` plus some noise (more noise = less alike)."""
    rng = np.random.RandomState(seed)
    return F.Face((x, 20.0, x + size, 20.0 + size), 0.9, unit(base + noise * unit(rng.randn(F.EMB))))


class FakeEngine:
    def __init__(self):
        self.faces = {}      # image id -> list[Face]
        self.calls = 0

    def analyze(self, img, min_size=0, max_faces=0):
        self.calls += 1
        faces = [f for f in self.faces.get(int(img[0, 0, 0]), []) if f.size >= min_size]
        return faces[:max_faces] if max_faces else faces


@needs_numpy
class Logic(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.engine = FakeEngine()
        self.next_id = 1
        self.vec = {"Phoebe": person_vector(1), "Joey": person_vector(2), "Ross": person_vector(3)}

    def photo(self, folder: Path, faces: list, name=None) -> Path:
        """Write a tiny image and register what the fake engine will 'see' in it."""
        folder.mkdir(parents=True, exist_ok=True)
        pid = self.next_id
        self.next_id += 1
        path = folder / (name or f"p{pid}.png")
        Image.new("RGB", (8, 8), (pid, 0, 0)).save(path)
        self.engine.faces[pid] = faces
        return path

    def enrol(self, people=("Phoebe", "Joey"), samples=6, noise=0.5, others=0):
        root = self.tmp / "faces"
        seed = 100
        for name in people:
            for _ in range(samples):
                seed += 1
                self.photo(root / name, [face_like(self.vec[name], noise, seed)])
        for _ in range(others):
            seed += 1
            self.photo(root / F.OTHERS, [face_like(person_vector(900 + seed), 0.0, seed)])
        return root

    def step(self, root, **kw):
        s = F.FaceStep(root, engine=self.engine, cache_dir=self.tmp / "cache", **kw)
        s.prepare(quiet=True)
        return s

    # ---- gallery
    def test_one_folder_per_person_and_unusable_samples_are_reported(self):
        root = self.enrol()
        self.photo(root / "Phoebe", [], "no_face.png")                                   # nothing detected
        self.photo(root / "Joey", [F.Face((0, 0, 20, 20), 0.9, person_vector(5))], "tiny.png")   # 20 px face
        self.photo(root / "Joey", [face_like(self.vec["Joey"], 0.5, 1, size=100),
                                   face_like(self.vec["Ross"], 0.5, 2, size=95)], "two_people.png")
        (root / ".hidden").mkdir()
        s = self.step(root)
        g = s.gallery
        self.assertEqual(sorted(g.people), ["Joey", "Phoebe"])
        self.assertEqual(len(g.people["Phoebe"]), 6)
        self.assertEqual(len(g.people["Joey"]), 7)            # 6 + the two-person photo (biggest face)
        self.assertEqual([w for w in g.unusable["Phoebe"]], [("no_face.png", "no face found")])
        self.assertIn("too small", g.unusable["Joey"][0][1])
        self.assertEqual(g.crowded["Joey"], ["two_people.png"])

    def test_a_single_person_is_refused_unless_others_exist(self):
        root = self.enrol(people=("Phoebe",))
        with self.assertRaises(ConfigError) as ctx:
            self.step(root)
        self.assertIn("only one person", str(ctx.exception))
        root = self.enrol(people=("Phoebe",), others=3)        # a second, "not anybody" class makes it workable
        self.step(root)

    def test_missing_onnxruntime_stops_the_run_at_the_start_even_with_a_warm_cache(self):
        root = self.enrol()
        self.step(root)                                   # fills the cache using the fake engine
        from unittest import mock
        with mock.patch.object(F, "Engine", side_effect=ConfigError("face recognition needs onnxruntime")):
            fresh = F.FaceStep(root, cache_dir=self.tmp / "cache")      # a real engine would be built lazily
            with self.assertRaises(ConfigError) as ctx:
                fresh.prepare(quiet=True)
        self.assertIn("onnxruntime", str(ctx.exception))

    def test_empty_folder_is_a_clear_error(self):
        (self.tmp / "faces").mkdir()
        with self.assertRaises(ConfigError):
            self.step(self.tmp / "faces")

    # ---- matching
    def test_names_the_right_person_and_leaves_strangers_alone(self):
        s = self.step(self.enrol(), threshold=0.4, margin=0.05)
        phoebe = self.photo(self.tmp / "q", [face_like(self.vec["Phoebe"], 0.5, 7001)])
        stranger = self.photo(self.tmp / "q", [face_like(self.vec["Ross"], 0.0, 7002)])
        self.assertEqual([h.name for h in s.hits_for(phoebe)], ["Phoebe"])
        hit = s.hits_for(stranger)[0]
        self.assertEqual(hit.name, "")
        self.assertIn("needs", hit.why)

    def test_look_alikes_are_not_guessed(self):
        # a face exactly between two enrolled people: refuse rather than pick one
        mid = unit(self.vec["Phoebe"] + self.vec["Joey"])
        s = self.step(self.enrol(noise=0.3), threshold=0.2, margin=0.05)
        q = self.photo(self.tmp / "q", [F.Face((0, 0, 90, 90), 0.9, mid)])
        hit = s.hits_for(q)[0]
        self.assertEqual(hit.name, "")
        self.assertIn("too close", hit.why)

    def test_others_folder_absorbs_background_people(self):
        s = self.step(self.enrol(others=4), threshold=0.1, margin=0.0)
        others = s.gallery.people[F.OTHERS][0]               # a query that is one of those background people
        q = self.photo(self.tmp / "q", [F.Face((0, 0, 90, 90), 0.9, others)])
        hit = s.hits_for(q)[0]
        self.assertEqual(hit.name, "")
        self.assertIn("_others", hit.why)

    def test_a_person_is_named_once_per_photo(self):
        s = self.step(self.enrol(), threshold=0.3, margin=0.05)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Phoebe"], 0.2, 1, x=10),
                                        face_like(self.vec["Phoebe"], 0.9, 2, x=300)])
        names = [h.name for h in sorted(s.hits_for(q), key=lambda h: h.bbox[0])]
        self.assertEqual(names, ["Phoebe", ""])               # the better match keeps the name

    def test_hint_lists_people_left_to_right(self):
        s = self.step(self.enrol(), threshold=0.4, margin=0.05)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5, x=400),
                                        face_like(self.vec["Ross"], 0.0, 6, x=200),
                                        face_like(self.vec["Phoebe"], 0.4, 7, x=20)])
        hint = s.hint_for(q)
        self.assertIn("from left to right: Phoebe, an unrecognised person, Joey.", hint)
        self.assertIn("Do not name anyone who is not listed", hint)
        self.assertIn("overrides any rule against naming people", hint)

    def test_group_hint_allows_naming_without_knowing_who_is_who(self):
        s = self.step(self.enrol(), threshold=0.4, margin=0.05)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5, x=400), face_like(self.vec["Phoebe"], 0.4, 7, x=20)])
        hint = s.hint_for(q)
        self.assertIn("still use the names together", hint)
        self.assertIn("'Phoebe and Joey are seated on a sofa'", hint)

    def test_names_are_added_only_when_the_model_left_someone_out(self):
        self.assertEqual(F.with_names("Joey and Chandler sit on a sofa.", ["Joey", "Chandler"]), "Joey and Chandler sit on a sofa.")
        self.assertEqual(F.with_names("joey sits on a sofa.", ["Joey"]), "joey sits on a sofa.")          # any capitalisation
        self.assertEqual(F.with_names("Two people sit on a sofa.", ["Joey", "Chandler"]),
                         "Pictured: Joey, Chandler. Two people sit on a sofa.")
        self.assertEqual(F.with_names("Joey sits with a woman.", ["Joey", "Monica"]),
                         "Pictured: Joey, Monica. Joey sits with a woman.")                              # one missing: list everyone
        self.assertEqual(F.with_names("Joeys shoes are red.", ["Joey"]), "Pictured: Joey. Joeys shoes are red.")   # whole words only
        self.assertEqual(F.with_names("Two people.", []), "Two people.")

    def test_names_can_be_left_to_the_model_alone(self):
        s = self.step(self.enrol())
        s.add_names = False
        self.assertEqual(s.finish("Two people.", ["Joey"]), "Two people.")
        s.add_names = True
        self.assertEqual(s.finish("Two people.", ["Joey"]), "Pictured: Joey. Two people.")

    def test_lower_case_folder_names_are_shown_as_names(self):
        self.assertEqual(F._display("chandler"), "Chandler")
        self.assertEqual(F._display("v.b. gandhi"), "V.B. Gandhi")
        self.assertEqual(F._display("McDonald"), "McDonald")          # already written the way you want it

    def test_hint_wording_for_one_face_and_for_none(self):
        s = self.step(self.enrol(), threshold=0.4, margin=0.05)
        one = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5)])
        self.assertIn("Joey is in this photo.", s.hint_for(one))
        stranger = self.photo(self.tmp / "q", [face_like(self.vec["Ross"], 0.0, 6)])
        self.assertIn("was not recognised", s.hint_for(stranger))
        self.assertIn("Do not give anyone a name", s.hint_for(stranger))
        nobody = self.photo(self.tmp / "q", [])
        self.assertEqual(s.hint_for(nobody), "")              # nothing to say -> the prompt is unchanged

    def test_an_unreadable_image_never_stops_the_run(self):
        s = self.step(self.enrol())
        bad = self.tmp / "q" / "broken.jpg"
        bad.parent.mkdir(exist_ok=True)
        bad.write_bytes(b"not an image")
        self.assertEqual(s.hint_for(bad), "")

    # ---- speed: nothing is analysed twice
    def test_results_are_cached(self):
        root = self.enrol()
        self.step(root)
        first = self.engine.calls
        s = self.step(root)                                   # new step, same folders: gallery comes from the cache
        self.assertEqual(self.engine.calls, first)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5)])
        s.hint_for(q, "remote|a.jpg|10|t")
        n = self.engine.calls
        s.hint_for(q, "remote|a.jpg|10|t")
        self.assertEqual(self.engine.calls, n)                # same key -> no second analysis

    def test_changing_a_setting_that_affects_faces_does_not_reuse_stale_results(self):
        root = self.enrol()
        self.step(root, det_size=640)
        before = self.engine.calls
        self.step(root, det_size=960)
        self.assertGreater(self.engine.calls, before)

    def test_min_size_is_applied_when_matching_so_changing_it_needs_no_reanalysis(self):
        root = self.enrol()
        s = self.step(root, min_size=80)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5, size=70)])
        self.assertEqual(s.hint_for(q, "k1"), "")                          # 70 px < 80: too small, no hint
        calls = self.engine.calls
        s2 = self.step(root, min_size=60)                                  # same cache, lower limit
        self.assertIn("Joey is in this photo.", s2.hint_for(q, "k1"))
        self.assertEqual(self.engine.calls, calls)

    def test_too_small_faces_are_reported_not_silently_ignored(self):
        lines = []
        from describe_lib.logger import L
        s = self.step(self.enrol(), min_size=80)
        q = self.photo(self.tmp / "q", [face_like(self.vec["Joey"], 0.4, 5, size=70)])
        import unittest.mock as um
        with um.patch.object(L, "console", lambda msg, level=0: lines.append(msg)), \
                um.patch.object(L, "log", lambda msg, also_print=True: lines.append(msg)):
            s.hint_for(q)
        text = " ".join(map(str, lines))
        self.assertIn("too small", text)
        self.assertIn("face_min_size", text)

    # ---- the report
    def test_check_reports_recognition_rate_and_a_threshold(self):
        lines = []
        s = F.FaceStep(self.enrol(samples=8, noise=0.4), engine=self.engine, cache_dir=self.tmp / "cache")
        self.assertEqual(F.check_gallery(s, out=lines.append), 0)
        text = "\n".join(lines)
        self.assertIn("Phoebe", text)
        self.assertIn("100%", text)
        self.assertIn("separate cleanly", text)

    def test_check_warns_about_thin_samples(self):
        lines = []
        s = F.FaceStep(self.enrol(samples=2), engine=self.engine, cache_dir=self.tmp / "cache")
        F.check_gallery(s, out=lines.append)
        self.assertTrue(any("only 2 usable sample" in x for x in lines))

    def test_try_accepts_folders_and_wildcards(self):
        a = self.photo(self.tmp / "frames", [face_like(self.vec["Phoebe"], 0.4, 5)], "a.png")
        self.photo(self.tmp / "frames" / "sub", [face_like(self.vec["Joey"], 0.4, 6)], "b.png")
        (self.tmp / "frames" / "notes.txt").write_text("x")
        self.assertEqual([Path(x).name for x in F.expand_inputs([str(self.tmp / "frames")])], ["a.png", "b.png"])
        self.assertEqual([Path(x).name for x in F.expand_inputs([str(self.tmp / "frames" / "*.png")])], ["a.png"])
        self.assertEqual(F.expand_inputs([str(a)]), [str(a)])
        lines = []
        s = F.FaceStep(self.enrol(), engine=self.engine, cache_dir=self.tmp / "cache")
        self.assertEqual(F.try_images(s, [str(self.tmp / "frames")], out=lines.append), 0)
        self.assertEqual(sum("face(s)" in x for x in lines), 2)

    def test_try_shows_names_and_scores(self):
        lines = []
        s = F.FaceStep(self.enrol(), engine=self.engine, cache_dir=self.tmp / "cache")
        q = self.photo(self.tmp / "q", [face_like(self.vec["Phoebe"], 0.4, 5)])
        self.assertEqual(F.try_images(s, [str(q), str(self.tmp / "missing.jpg")], out=lines.append), 1)
        text = "\n".join(lines)
        self.assertIn("Phoebe", text)
        self.assertIn("not found", text)


@needs_numpy
class ThroughTheRunner(unittest.TestCase):
    def test_hint_reaches_the_describer_for_every_image(self):
        from describe_lib.processor import Run, describe_entry

        class Describer:
            name = "fake"
            seen = []

            def describe(self, image, hint=""):
                self.seen.append(hint)
                return "A description."

        class Step:
            def inspect(self, path, key=""):
                self.key = key
                return "FACE RECOGNITION: Joey is in this photo.", ["Joey"], 1

            def finish(self, text, names):
                return F.with_names(text, names)

        tmp = Path(tempfile.mkdtemp())
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        step = Step()
        run = Run(SimpleNamespace(apply=False, remote="gdrive,root_folder_id=X:", face_step=step), None, Describer(), None, {}, tmp)
        run.prefetched = {"a.jpg": img}
        entry = {"Path": "a.jpg", "Name": "a.jpg", "Size": 5, "ModTime": "t"}
        self.assertEqual(describe_entry(run, entry, 1), "Pictured: Joey. A description.")   # model left him out: added
        self.assertEqual(Describer.seen, ["FACE RECOGNITION: Joey is in this photo."])
        self.assertEqual(step.key, "gdrive,root_folder_id=X:|a.jpg|5|t")

    def test_no_faces_folder_means_no_hint_and_no_face_code(self):
        from describe_lib.processor import Run, describe_entry

        class Describer:
            name = "fake"
            seen = []

            def describe(self, image, hint=""):
                self.seen.append(hint)
                return "x"

        tmp = Path(tempfile.mkdtemp())
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        run = Run(SimpleNamespace(apply=False, remote="gdrive:"), None, Describer(), None, {}, tmp)
        run.prefetched = {"a.jpg": img}
        describe_entry(run, {"Path": "a.jpg", "Name": "a.jpg", "Size": 1, "ModTime": "t"}, 1)
        self.assertEqual(Describer.seen, [""])


class PromptAndSettings(unittest.TestCase):
    def test_hint_goes_after_the_shared_context_and_before_the_task(self):
        from describe_lib.describers import compose_prompt
        out = compose_prompt("RULES", "Describe it.", "WHO: Joey")
        self.assertLess(out.index("RULES"), out.index("Describe it."))
        self.assertLess(out.index("Describe it."), out.index("WHO: Joey"))      # last: it outweighs "never name anyone"
        self.assertTrue(out.endswith("WHO: Joey"))
        self.assertEqual(compose_prompt("", "Describe it.", ""), "Describe it.")     # unchanged without faces
        self.assertEqual(compose_prompt("", "Describe it.", "WHO: Joey"), "Describe it.\n\nWHO: Joey")

    def test_local_server_is_not_labelled_openai(self):
        from describe_lib.cli import parse_args
        from describe_lib.describers import OpenAIDescriber
        from describe_lib.settings import apply_settings
        d = OpenAIDescriber("http://127.0.0.1:1/v1", "openbmb/MiniCPM-V-4.6-gguf:Q4_K_M", "p", 5, 512)
        self.assertEqual(d.name, "llama-server")
        self.assertEqual(d.label, "MiniCPM-V-4.6-gguf:Q4_K_M")
        for word in ("local", "llama-server", "openai"):
            args = parse_args(["--describer", word])
            apply_settings(args, {}, Path(tempfile.mkdtemp()))
            self.assertEqual(args.describer, "openai")        # all three mean the same server type

    def test_faces_folder_resolution(self):
        home = Path(tempfile.mkdtemp())
        self.assertEqual(resolve_faces_dir("", home), "")                       # nothing there: off
        (home / "faces").mkdir()
        self.assertEqual(resolve_faces_dir("", home), "")                       # empty folder: still off
        (home / "faces" / "Joey").mkdir()
        self.assertEqual(resolve_faces_dir("", home), str(home / "faces"))      # looks set up: on
        self.assertEqual(resolve_faces_dir("off", home), "")
        self.assertEqual(resolve_faces_dir("faces", home), str(home / "faces"))  # relative to settings.toml
        with self.assertRaises(ConfigError):
            resolve_faces_dir("nope", home)


# ---------------------------------------------------------------------------
# the real insightface models, when they are available
# ---------------------------------------------------------------------------
def _real_pack():
    if np is None:
        return None
    import importlib.util
    if not (importlib.util.find_spec("onnxruntime") and importlib.util.find_spec("skimage")):
        return None
    for name in ("buffalo_s", "buffalo_l"):
        pack = F.PACKS[name]
        if (F.models_root() / name / pack.det).is_file() and (F.models_root() / name / pack.rec).is_file():
            return name
    return None


@unittest.skipUnless(_real_pack(), "insightface model files / scikit-image not available")
class RealModels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import skimage.data as d
        cls.pack = _real_pack()
        cls.tmp = Path(tempfile.mkdtemp())
        cls.astro = d.astronaut()
        cls.cam = np.stack([d.camera()] * 3, -1)
        cls.engine = F.Engine(cls.pack)

    def variants(self, img, folder: Path, prefix: str):
        """Several different-looking shots of the same face: flipped, darker, smaller, heavily compressed."""
        folder.mkdir(parents=True, exist_ok=True)
        base = Image.fromarray(img)
        shots = [base, base.transpose(Image.FLIP_LEFT_RIGHT),
                 Image.fromarray((img * 0.75).astype(np.uint8)),
                 base.resize((int(base.width * 0.85), int(base.height * 0.85)))]
        for i, im in enumerate(shots):
            im.save(folder / f"{prefix}{i}.png")
        buf = io.BytesIO()
        base.save(buf, "JPEG", quality=35)
        (folder / f"{prefix}jpeg.jpg").write_bytes(buf.getvalue())

    def make_step(self, **kw):
        root = Path(tempfile.mkdtemp()) / "faces"
        self.variants(self.astro, root / "Astro", "a")
        self.variants(self.cam, root / "Camera", "c")
        step = F.FaceStep(root, self.pack, min_size=30, engine=self.engine, **kw)
        step.prepare(quiet=True)
        return step, root

    def test_both_people_are_enrolled_and_separate_cleanly(self):
        step, _ = self.make_step()
        self.assertEqual({n: len(m) for n, m in step.gallery.people.items()}, {"Astro": 5, "Camera": 5})
        lines = []
        F.check_gallery(step, out=lines.append)
        text = "\n".join(lines)
        self.assertIn("100%", text)
        self.assertNotIn("overlap", text)

    def test_names_people_in_a_new_photo_left_to_right(self):
        step, _ = self.make_step()
        # a new photo that was never enrolled: both faces side by side on one canvas
        canvas = np.zeros((512, 1100, 3), np.uint8)
        canvas[:, :512] = self.astro
        canvas[:, 560:1072] = self.cam
        path = Path(tempfile.mkdtemp()) / "pair.png"
        Image.fromarray(canvas).save(path)
        self.assertIn("from left to right: Astro, Camera.", step.hint_for(path))
        # and swapped
        canvas[:, :512], canvas[:, 560:1072] = self.cam, self.astro
        Image.fromarray(canvas).save(path)
        self.assertIn("from left to right: Camera, Astro.", step.hint_for(path))

    def test_a_photo_without_faces_gets_no_hint(self):
        import skimage.data as d
        step, _ = self.make_step()
        path = Path(tempfile.mkdtemp()) / "coffee.png"
        Image.fromarray(d.coffee()).save(path)
        self.assertEqual(step.hint_for(path), "")

    def test_background_person_in__others_is_not_given_a_name(self):
        root = Path(tempfile.mkdtemp()) / "faces"
        self.variants(self.astro, root / "Astro", "a")
        self.variants(self.cam, root / F.OTHERS, "c")
        step = F.FaceStep(root, self.pack, min_size=30, engine=self.engine)
        step.prepare(quiet=True)
        path = Path(tempfile.mkdtemp()) / "cam.png"
        Image.fromarray(self.cam).save(path)
        self.assertIn("not recognised", step.hint_for(path))

    def test_exif_rotation_is_applied(self):
        path = Path(tempfile.mkdtemp()) / "rot.jpg"
        im = Image.fromarray(self.astro)
        exif = Image.Exif()
        exif[0x0112] = 6                                       # "rotate 90 degrees clockwise to view"
        im.rotate(90, expand=True).save(path, exif=exif)       # stored sideways, flag says how to turn it back
        loaded = F.load_rgb(path)
        self.assertEqual(loaded.shape[:2], (512, 512))
        self.assertEqual(len(self.engine.analyze(loaded)), 1)  # upright again, so the face is found


@unittest.skipUnless(_real_pack() and __import__("os").name != "nt", "needs the face model files, scikit-image and a POSIX shell")
class EndToEnd(unittest.TestCase):
    """The whole tool: fake Drive + fake rclone + a fake model server, real face recognition in between."""

    def test_the_model_is_told_who_is_in_each_photo(self):
        import json
        import os
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from unittest import mock

        import skimage.data as d
        from describe_lib import runner
        from describe_lib.cli import parse_args
        from tests.test_guided_flow import FAKE_RCLONE, FOLDER, FakeDrive

        pack = _real_pack()
        prompts = []

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send({"data": [{"id": "test-model"}]})

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                content = payload["messages"][0]["content"]
                if isinstance(content, list):                  # the image request (the rewrite step sends plain text)
                    prompts.append(content[0]["text"])
                self._send({"choices": [{"message": {"content": "A scene."}}]})

        root = Path(tempfile.mkdtemp())
        drive = root / FOLDER
        drive.mkdir()
        astro, cam = d.astronaut(), np.stack([d.camera()] * 3, -1)
        Image.fromarray(astro).save(drive / "alone.png")
        canvas = np.zeros((512, 1100, 3), np.uint8)
        canvas[:, :512], canvas[:, 560:1072] = astro, cam
        Image.fromarray(canvas).save(drive / "pair.png")
        samples = root / "faces"
        for name, img in (("Astro", astro), ("Camera", cam)):
            (samples / name).mkdir(parents=True)
            for i, im in enumerate((Image.fromarray(img), Image.fromarray(img).transpose(Image.FLIP_LEFT_RIGHT),
                                    Image.fromarray((img * 0.75).astype(np.uint8)))):
                im.save(samples / name / f"{i}.png")

        FakeDrive.store = str(root / ".desc.json")
        api, model = HTTPServer(("127.0.0.1", 0), FakeDrive), HTTPServer(("127.0.0.1", 0), Model)
        for srv in (api, model):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        os.chmod(FAKE_RCLONE, 0o755)
        (root / "settings.toml").write_text(
            f'describer = "openai"\napi_url = "http://127.0.0.1:{model.server_port}/v1"\nworkdir = "work"\n'
            f'rclone = "{FAKE_RCLONE}"\nfaces = "faces"\nface_model = "{pack}"\nface_min_size = 30\n'
            f'[[folders]]\nid = "{FOLDER}"\nname = "Test photos"\n')
        args = parse_args(["--config", str(root / "settings.toml"), "--drive-api-url",
                           f"http://127.0.0.1:{api.server_port}", "-q", "--yes"])
        with mock.patch.dict(os.environ, {"FAKE_ROOT": str(root)}), \
                mock.patch.object(runner, "interactive", return_value=False):
            code = runner.run(args)
        self.assertEqual(code, 0)
        self.assertEqual(len(prompts), 2)
        alone, pair = sorted(prompts, key=lambda t: "from left to right" in t)
        self.assertIn("Astro is in this photo.", alone)
        self.assertIn("from left to right: Astro, Camera.", pair)
        self.assertTrue(pair.rstrip().endswith("do not mention face recognition."))     # the names come last
        written = json.loads(Path(FakeDrive.store).read_text())
        self.assertEqual(sorted(written.values()), [            # short line, blank line, full text (short_layout = "top")
            "Astro and Camera: a scene\n\nPictured: Astro, Camera. A scene.", "Astro: a scene\n\nPictured: Astro. A scene."])
        self.assertTrue(list((root / "work").glob("face_cache/*.npz")))                 # and the results remembered


if __name__ == "__main__":
    unittest.main()
