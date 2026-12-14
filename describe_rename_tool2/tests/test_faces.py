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
        self.assertIn("Never name anyone who is not listed", hint)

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
        self.step(root, min_size=48)
        before = self.engine.calls
        self.step(root, min_size=60)
        self.assertGreater(self.engine.calls, before)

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
            def hint_for(self, path, key=""):
                self.key = key
                return "FACE RECOGNITION: Joey is in this photo."

        tmp = Path(tempfile.mkdtemp())
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        step = Step()
        run = Run(SimpleNamespace(apply=False, remote="gdrive,root_folder_id=X:", face_step=step), None, Describer(), None, {}, tmp)
        run.prefetched = {"a.jpg": img}
        entry = {"Path": "a.jpg", "Name": "a.jpg", "Size": 5, "ModTime": "t"}
        self.assertEqual(describe_entry(run, entry, 1), "A description.")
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
        self.assertLess(out.index("RULES"), out.index("WHO: Joey"))
        self.assertLess(out.index("WHO: Joey"), out.index("Describe it."))
        self.assertEqual(compose_prompt("", "Describe it.", ""), "Describe it.")     # unchanged without faces
        self.assertEqual(compose_prompt("", "Describe it.", "WHO: Joey"), "WHO: Joey\n\nDescribe it.")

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
                prompts.append(payload["messages"][0]["content"][0]["text"])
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
        self.assertTrue(pair.rstrip().endswith(prompts[0].rstrip().splitlines()[-1]))   # the usual task text still ends the prompt
        self.assertEqual(len(json.loads(Path(FakeDrive.store).read_text())), 2)         # descriptions written
        self.assertTrue(list((root / "work").glob("face_cache/*.npz")))                 # and the results remembered


if __name__ == "__main__":
    unittest.main()
