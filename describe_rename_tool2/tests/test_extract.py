"""Finding the people in a Drive folder: grouping, ranking, picking the best crops, remembering between runs,
and the same thing end to end against the fake rclone. The real-model test runs when the insightface files and
scikit-image are on this computer (see test_faces.py)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import numpy as np
    from PIL import Image
except ImportError:
    np = None

from describe_lib import extract as X
from describe_lib import faces as F
from describe_lib.cli import parse_args
from tests.test_faces import FakeEngine, _real_pack, face_like, person_vector, unit
from tests.test_guided_flow import FAKE_RCLONE, FOLDER

needs_numpy = unittest.skipIf(np is None, "numpy/pillow not installed")


# ---------------------------------------------------------------------------
# the store, with faces put in by hand (no pictures, no rclone)
# ---------------------------------------------------------------------------
@needs_numpy
class Grouping(unittest.TestCase):
    def setUp(self):
        self.store = X.Store(Path(tempfile.mkdtemp()) / "extract")
        self.addCleanup(self.store.close)
        self.n = 0

    def face(self, base, noise=0.4, photo=None, q=0.8, score=0.9, seed=None):
        self.n += 1
        rng = np.random.RandomState(seed if seed is not None else 1000 + self.n)
        emb = unit(base + noise * unit(rng.randn(F.EMB)))
        fid = self.store.add_face(photo or f"photo{self.n}", "src", f"p{self.n}.jpg", q, 100.0, score, emb)
        self.store.crop_file(fid).write_bytes(b"jpeg")
        return fid

    def person_of(self, fid):
        return self.store.db.execute("SELECT person FROM faces WHERE id=?", (fid,)).fetchone()[0]

    def test_alike_faces_become_one_person_and_the_ranking_counts_photos(self):
        a, b, c = person_vector(1), person_vector(2), person_vector(3)
        fa = [self.face(a) for _ in range(9)]
        fb = [self.face(b) for _ in range(5)]
        fc = [self.face(c) for _ in range(2)]
        info = X.group_faces(self.store, 0.42)
        self.assertEqual(info["new"], 3)
        self.assertEqual({self.person_of(f) for f in fa}, {self.person_of(fa[0])})
        self.assertEqual(len({self.person_of(f) for f in fa + fb + fc}), 3)
        people = X.ranked(self.store, min_photos=3)
        self.assertEqual([(p["label"], p["photos"]) for p in people], [("Person 1", 9), ("Person 2", 5)])   # c has only 2
        self.assertEqual(people[0]["id"], self.person_of(fa[0]))

    def test_two_faces_of_one_photo_are_never_one_person(self):
        a = person_vector(1)
        f1 = self.face(a, photo="one-photo", seed=1)
        f2 = self.face(a, photo="one-photo", seed=2)         # the same fingerprint twice in one picture (a mirror, a poster)
        X.group_faces(self.store, 0.42)
        self.assertNotEqual(self.person_of(f1), self.person_of(f2))

    def test_a_weak_detection_joins_a_person_but_never_starts_one(self):
        a = person_vector(1)
        good = [self.face(a) for _ in range(4)]
        weak_alike = self.face(a, score=0.52, q=0.2)
        weak_stranger = self.face(person_vector(9), score=0.52, q=0.2)
        info = X.group_faces(self.store, 0.42)
        self.assertEqual(self.person_of(weak_alike), self.person_of(good[0]))
        self.assertIsNone(self.person_of(weak_stranger))
        self.assertEqual(info["left"], 1)

    def test_people_who_are_really_one_get_merged(self):
        a = person_vector(1)
        db = self.store.db
        halves = []
        for half in range(2):                               # two people made earlier from different shots of the same person
            vsum = unit(a + 0.25 * unit(np.random.RandomState(half).randn(F.EMB))).astype(np.float32)
            db.execute("INSERT INTO people(id, name, status, vsum) VALUES (?,?,?,?)", (half + 1, "", "open", vsum.tobytes()))
            halves.append(half + 1)
        db.commit()
        for half in halves:
            for _ in range(3):
                fid = self.face(a)
                db.execute("UPDATE faces SET person=? WHERE id=?", (half, fid))
        db.commit()
        other = [self.face(person_vector(7)) for _ in range(3)]
        info = X.group_faces(self.store, 0.42)
        self.assertEqual(info["merged"], 1)
        self.assertEqual(db.execute("SELECT COUNT(DISTINCT person) FROM faces WHERE person IS NOT NULL").fetchone()[0], 2)
        self.assertEqual({self.person_of(f) for f in other}, {self.person_of(other[0])})

    def test_two_people_standing_in_one_photo_are_not_merged_even_if_alike(self):
        a = person_vector(1)
        db = self.store.db
        for pid, seed in ((1, 11), (2, 12)):
            vsum = unit(a + 0.2 * unit(np.random.RandomState(seed).randn(F.EMB))).astype(np.float32)
            db.execute("INSERT INTO people(id, name, status, vsum) VALUES (?,?,?,?)", (pid, "", "open", vsum.tobytes()))
        db.commit()
        f1, f2 = self.face(a, photo="shared"), self.face(a, photo="shared")
        db.execute("UPDATE faces SET person=1 WHERE id=?", (f1,))
        db.execute("UPDATE faces SET person=2 WHERE id=?", (f2,))
        db.commit()
        self.assertEqual(X.group_faces(self.store, 0.42)["merged"], 0)

    def test_a_named_person_absorbs_new_faces_and_two_named_people_never_merge(self):
        a, b = person_vector(1), person_vector(2)
        db = self.store.db
        for pid, name, vec in ((1, "Leena", a), (2, "Joey", a * 0.9 + b * 0.1)):     # two named people who look alike
            db.execute("INSERT INTO people(id, name, status, vsum) VALUES (?,?,?,?)", (pid, name, "named", unit(vec).astype(np.float32).tobytes()))
        db.commit()
        fid = self.face(a, noise=0.2)
        info = X.group_faces(self.store, 0.42)
        self.assertEqual(info["merged"], 0)
        self.assertIn(self.person_of(fid), (1, 2))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM people").fetchone()[0], 2)

    def test_ignored_people_are_hidden_and_collect_look_alikes(self):
        a = person_vector(1)
        first = [self.face(a) for _ in range(4)]
        X.group_faces(self.store, 0.42)
        pid = self.person_of(first[0])
        X.ignore_person(self.store, pid)
        later = self.face(a)
        X.group_faces(self.store, 0.42)
        self.assertEqual(self.person_of(later), pid)                     # it joined the ignored one ...
        self.assertEqual(X.found_people(self.store, 3), [])               # ... so nothing is offered

    # ---- picking the best crops
    def test_the_best_crops_are_varied_and_a_burst_counts_once(self):
        a = person_vector(1)
        burst = [self.face(a, noise=0.04, q=0.9) for _ in range(12)]      # twelve frames of one moment
        varied = [self.face(a, noise=0.5, q=0.5) for _ in range(12)]
        X.group_faces(self.store, 0.42)
        pid = self.person_of(burst[0])
        picked = X.select_best(self.store, pid, 8, 20, 0.42)
        ids = {r[0] for r in self.store.db.execute("SELECT id FROM faces WHERE selected=1")}
        self.assertEqual(picked, len(ids))
        self.assertGreaterEqual(picked, 8)
        self.assertLessEqual(picked, 20)
        self.assertLessEqual(len(ids & set(burst)), 4)                    # not twelve copies of one shot
        self.assertGreaterEqual(len(ids & set(varied)), 6)

    def test_a_person_with_few_faces_gets_all_of_them_and_never_more_than_the_maximum(self):
        a, b = person_vector(1), person_vector(2)
        few = [self.face(a, noise=0.6) for _ in range(5)]
        many = [self.face(b, noise=0.6) for _ in range(40)]
        X.group_faces(self.store, 0.42)
        self.assertEqual(X.select_best(self.store, self.person_of(few[0]), 8, 20, 0.42), 5)
        self.assertEqual(X.select_best(self.store, self.person_of(many[0]), 8, 20, 0.42), 20)

    def test_a_sharp_big_face_beats_a_blurry_small_one(self):
        self.assertGreater(X.quality(0.95, 200, 300), X.quality(0.95, 40, 300))
        self.assertGreater(X.quality(0.95, 200, 300), X.quality(0.95, 200, 5))
        self.assertGreater(X.quality(0.95, 200, 300), X.quality(0.55, 200, 300))

    def test_a_dropped_face_is_never_picked_again(self):
        a = person_vector(1)
        faces = [self.face(a, noise=0.5) for _ in range(10)]
        X.group_faces(self.store, 0.42)
        pid = self.person_of(faces[0])
        X.select_best(self.store, pid, 8, 20, 0.42)
        first = [f for f in X.found_people(self.store, 3)[0]["faces"]][0]
        X.drop_face(self.store, first, 8, 20, 0.42)
        now = X.found_people(self.store, 3)[0]["faces"]
        self.assertNotIn(first, now)
        self.assertEqual(len(now), 9)

    # ---- naming
    def test_naming_copies_the_picked_crops_and_the_person_leaves_the_list(self):
        a = person_vector(1)
        faces = [self.face(a, noise=0.5) for _ in range(6)]
        X.group_faces(self.store, 0.42)
        pid = self.person_of(faces[0])
        X.select_best(self.store, pid, 8, 20, 0.42)
        target = Path(tempfile.mkdtemp()) / "faces" / "Leena"
        self.assertEqual(X.name_person(self.store, pid, target), 6)
        self.assertEqual(len(list(target.glob("*.jpg"))), 6)
        self.assertEqual(X.found_people(self.store, 3), [])
        self.assertEqual(X.name_person(self.store, pid, target), 0)       # naming twice copies nothing twice
        self.assertEqual(self.store.db.execute("SELECT name, status FROM people WHERE id=?", (pid,)).fetchone()[:], ("Leena", "named"))

    def test_naming_somebody_twice_joins_the_two(self):
        a = person_vector(1)
        db = self.store.db
        known = unit(a).astype(np.float32)
        db.execute("INSERT INTO people(id, name, status, vsum) VALUES (1, 'Leena', 'named', ?)", (known.tobytes(),))
        db.commit()
        mine = [self.face(person_vector(5)) for _ in range(4)]            # a person who was not recognised as Leena
        X.group_faces(self.store, 0.42)
        pid = self.person_of(mine[0])
        X.select_best(self.store, pid, 8, 20, 0.42)
        X.name_person(self.store, pid, Path(tempfile.mkdtemp()) / "faces" / "leena")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM people WHERE lower(name)='leena'").fetchone()[0], 1)
        self.assertEqual({self.person_of(f) for f in mine}, {1})

    def test_staging_folders_are_rewritten_and_nothing_else_is_touched(self):
        a, b = person_vector(1), person_vector(2)
        fa = [self.face(a, noise=0.5) for _ in range(5)]
        [self.face(b, noise=0.5) for _ in range(4)]
        X.group_faces(self.store, 0.42)
        for p in X.ranked(self.store, 3):
            X.select_best(self.store, p["id"], 8, 20, 0.42)
        out = Path(tempfile.mkdtemp()) / "people_found"
        (out / "Person 9").mkdir(parents=True)
        (out / "Person 9" / "old.jpg").write_bytes(b"x")
        (out / "my notes").mkdir()
        shown = X.export_staging(self.store, out, 3)
        self.assertEqual([p["label"] for p in shown], ["Person 1", "Person 2"])
        self.assertFalse((out / "Person 9").exists())                     # stale auto folder replaced
        self.assertTrue((out / "my notes").is_dir())                      # somebody else's folder left alone
        self.assertEqual(len(list((out / "Person 1").glob("*.jpg"))), 5)


# ---------------------------------------------------------------------------
# the whole flow against the fake rclone and a fake face engine
# ---------------------------------------------------------------------------
class FlakyEngine(FakeEngine):
    """Raises Ctrl+C on its n-th call, like somebody pressing Stop."""

    def __init__(self, stop_at):
        super().__init__()
        self.stop_at = stop_at

    def analyze(self, img, min_size=0, max_faces=0):
        if self.stop_at and self.calls + 1 == self.stop_at:
            self.calls += 1
            raise KeyboardInterrupt
        return super().analyze(img, min_size, max_faces)


@needs_numpy
@unittest.skipIf(os.name == "nt", "the fake rclone is a POSIX script")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.drive = self.root / FOLDER
        self.drive.mkdir()
        os.chmod(FAKE_RCLONE, 0o755)
        self.settings = self.root / "settings.toml"
        self.settings.write_text(f'workdir = "work"\nrclone = "{FAKE_RCLONE}"\nextract_batch = 4\n'
                                 f'[[folders]]\nid = "{FOLDER}"\nname = "Founders day"\n')
        patcher = mock.patch.dict(os.environ, {"FAKE_ROOT": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.engine = FakeEngine()
        self.next_id = 1
        self.vec = {name: person_vector(i) for i, name in enumerate("ABCDEF", 1)}
        self.seed = 0

    # ---- helpers
    def photo(self, who, folder=None, name=None):
        """A picture on the fake Drive with these people in it (as far as the fake engine is concerned)."""
        folder = folder or self.drive
        pid = self.next_id
        self.next_id += 1
        rng = np.random.RandomState(pid)
        arr = rng.randint(0, 255, (240, 240, 3), dtype=np.uint8)
        arr[0, 0, 0] = pid
        Image.fromarray(arr).save(folder / (name or f"IMG_{pid:04d}.png"))
        faces = []
        for k, person in enumerate(who):
            self.seed += 1
            faces.append(face_like(self.vec[person], 0.45, self.seed, x=20.0 + 105 * k, size=90.0))
        self.engine.faces[pid] = faces

    def photos(self, who, n):
        for _ in range(n):
            self.photo(who)

    def go(self, *argv, engine=None):
        args = parse_args(["--config", str(self.settings), "--extract", "-q", *argv])
        return X.run_extract(args, engine=engine or self.engine)

    def store(self):
        s = X.Store(X.store_dir(self.root / "work"))
        self.addCleanup(s.close)
        return s

    def labels(self):
        return {p["label"]: p["photos"] for p in X.ranked(self.store(), 3)}

    def person_of_photo(self, name):
        row = self.store().db.execute("SELECT person FROM faces WHERE path=?", (name,)).fetchone()
        return row[0] if row else None

    # ---- the tests
    def test_people_are_found_ranked_and_their_crops_written(self):
        self.photos(["A"], 8)
        self.photos(["A", "B"], 4)             # A is in 12 photos, B in 4 + 3 more
        self.photos(["B"], 3)
        self.photos(["C"], 3)
        self.photos(["D"], 1)                  # seen once: not offered yet
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.labels(), {"Person 1": 12, "Person 2": 7, "Person 3": 3})
        stage = self.root / "work" / "people_found"
        self.assertEqual(sorted(d.name for d in stage.iterdir()), ["Person 1", "Person 2", "Person 3"])
        self.assertEqual(len(list((stage / "Person 1").glob("*.jpg"))), 12)
        self.assertEqual(len(list((stage / "Person 2").glob("*.jpg"))), 7)
        crop = Image.open(stage / "Person 1" / "01.jpg")
        self.assertLessEqual(max(crop.size), X.CROP_MAX)
        self.assertGreater(min(crop.size), 40)
        a = self.person_of_photo("IMG_0001.png")                             # the first photo has only A in it
        for n in range(1, 9):
            self.assertEqual(self.person_of_photo(f"IMG_{n:04d}.png"), a)

    def test_a_second_run_looks_at_nothing_it_has_seen(self):
        self.photos(["A"], 5)
        self.go()
        calls = self.engine.calls
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.engine.calls, calls)
        self.assertEqual(self.labels(), {"Person 1": 5})

    def test_new_photos_join_the_same_people_and_the_ranking_updates(self):
        self.photos(["A"], 5)
        self.photos(["B"], 4)
        self.go()
        a_before = self.person_of_photo("IMG_0001.png")
        b_before = self.person_of_photo("IMG_0006.png")
        self.photos(["B"], 4)                  # B is now the most photographed
        self.photos(["E"], 3)
        self.go()
        self.assertEqual(self.person_of_photo("IMG_0001.png"), a_before)     # same people ...
        self.assertEqual(self.person_of_photo("IMG_0006.png"), b_before)
        self.assertEqual(self.labels(), {"Person 1": 8, "Person 2": 5, "Person 3": 3})
        ranks = {p["id"]: p["label"] for p in X.ranked(self.store(), 3)}
        self.assertEqual(ranks[b_before], "Person 1")                        # ... but B moved up

    def test_a_person_you_named_does_not_come_back_as_somebody_new(self):
        self.photos(["A"], 6)
        self.photos(["B"], 4)
        self.go()
        store = self.store()
        a = self.person_of_photo("IMG_0001.png")
        X.name_person(store, a, self.root / "faces" / "Leena")
        self.assertEqual(len(list((self.root / "faces" / "Leena").glob("*.jpg"))), 6)
        self.photos(["A"], 5)                  # more of Leena, found later
        self.go()
        self.assertEqual(self.person_of_photo("IMG_0013.png"), a)
        shown = [p["label"] for p in X.found_people(self.store(), 3)]
        self.assertEqual(len(shown), 1)        # only B is still waiting for a name
        self.assertEqual(self.labels()["Person 1"], 11)                       # Leena keeps her place in the ranking
        self.assertEqual(shown, ["Person 2"])

    def test_people_already_in_the_faces_folder_are_known_from_the_start(self):
        samples = self.root / "faces"
        for person in ("A", "B"):
            for _ in range(6):
                self.photo([person], folder=self._mk(samples / ("Phoebe" if person == "A" else "Joey")))
        self.photos(["A"], 5)
        self.photos(["C"], 4)
        self.go()
        shown = X.found_people(self.store(), 3)
        self.assertEqual(len(shown), 1)                                       # C only: A is Phoebe, not "Person 1"
        self.assertEqual(shown[0]["photos"], 4)
        names = {r[0] for r in self.store().db.execute("SELECT name FROM people WHERE status='named'")}
        self.assertEqual(names, {"Phoebe", "Joey"})

    def _mk(self, folder):
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_stop_in_the_middle_keeps_what_was_done_and_the_next_run_finishes(self):
        self.photos(["A"], 10)
        flaky = FlakyEngine(stop_at=6)
        flaky.faces = self.engine.faces
        self.assertEqual(self.go(engine=flaky), 0)
        self.assertEqual(self.store().stats()["photos"], 5)                  # the interrupted photo was dropped
        self.assertEqual(self.labels(), {"Person 1": 5})
        self.go(engine=flaky)
        self.assertEqual(self.store().stats()["photos"], 10)
        self.assertEqual(self.store().stats()["faces"], 10)                  # nothing counted twice
        self.assertEqual(self.labels(), {"Person 1": 10})

    def test_a_quick_look_scans_a_spread_of_the_photos(self):
        self.photos(["A"], 20)
        self.go("--extract-limit", "5")
        scanned = sorted(r[0] for r in self.store().db.execute("SELECT path FROM photos"))
        self.assertEqual(len(scanned), 5)
        self.assertEqual(scanned[0], "IMG_0001.png")
        self.assertGreater(int(scanned[-1][4:8]), 14)                         # reaches into the last quarter, not just the start
        self.go()                                                            # the rest, later
        self.assertEqual(self.store().stats()["photos"], 20)

    def test_a_damaged_picture_is_skipped_and_not_tried_again(self):
        self.photos(["A"], 4)
        (self.drive / "broken.jpg").write_text("this is not a picture")
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.store().stats()["unreadable"], 1)
        calls = self.engine.calls
        self.go()
        self.assertEqual(self.engine.calls, calls)

    def test_reset_forgets_everything_but_leaves_the_faces_folder_alone(self):
        self.photos(["A"], 4)
        self.go()
        keep = self._mk(self.root / "faces" / "Leena")
        (keep / "x.jpg").write_bytes(b"x")
        calls = self.engine.calls
        self.go("--extract-reset")
        self.assertGreater(self.engine.calls, calls)                          # scanned again from scratch
        self.assertTrue((keep / "x.jpg").exists())

    def test_the_settings_change_what_is_offered(self):
        self.settings.write_text(self.settings.read_text().replace("extract_batch = 4", "extract_batch = 4\nextract_min_photos = 2\nextract_keep_max = 3"))
        self.photos(["A"], 6)
        self.photos(["B"], 2)
        self.go()
        shown = X.found_people(self.store(), 2)
        self.assertEqual([p["photos"] for p in shown], [6, 2])
        self.assertEqual(len(shown[0]["faces"]), 3)                           # extract_keep_max

    def test_the_page_protocol_gets_a_start_progress_and_done_event(self):
        from describe_lib import uiproto
        self.photos(["A"], 4)
        sent = []
        with mock.patch.object(uiproto, "enabled", True), mock.patch.object(uiproto, "emit", lambda kind, **d: sent.append((kind, d))):
            self.go()
        kinds = [k for k, _ in sent]
        self.assertEqual(kinds[0], "x_start")
        self.assertIn("x_folder", kinds)
        self.assertEqual(kinds[-1], "x_done")
        done = sent[-1][1]
        self.assertEqual((done["scanned"], done["faces"], done["people"]), (4, 4, 1))


@needs_numpy
class Command(unittest.TestCase):
    def test_flags_belong_together(self):
        for bad in (["--extract-limit", "5"], ["--extract-reset"], ["--extract", "--yes"], ["--extract", "--dry-run"],
                    ["--extract", "--extract-limit", "-1"]):
            with self.assertRaises(SystemExit, msg=bad), mock.patch("sys.stderr"):
                parse_args(bad)
        args = parse_args(["--extract", "--extract-limit", "50"])
        self.assertEqual((args.extract, args.extract_limit, args.extract_reset), (True, 50, False))

    def test_the_settings_exist_with_sensible_defaults(self):
        from describe_lib.settings import SETTINGS
        self.assertEqual(SETTINGS["extract_keep_min"].default, 8)
        self.assertEqual(SETTINGS["extract_keep_max"].default, 20)
        self.assertEqual(SETTINGS["extract_min_photos"].default, 3)


# ---------------------------------------------------------------------------
# the real models: a face is found, cropped, and the same face in several shots becomes one person
# ---------------------------------------------------------------------------
@unittest.skipUnless(_real_pack(), "insightface model files / scikit-image not available")
class RealModels(unittest.TestCase):
    def test_one_face_in_several_shots_is_one_person_with_usable_crops(self):
        import skimage.data as d
        pack = _real_pack()
        engine = F.Engine(pack)
        store = X.Store(Path(tempfile.mkdtemp()) / "extract")
        self.addCleanup(store.close)
        folder = Path(tempfile.mkdtemp())
        astro = Image.fromarray(d.astronaut())
        shots = [astro, astro.transpose(Image.FLIP_LEFT_RIGHT), astro.resize((400, 400)),
                 Image.fromarray((np.asarray(astro) * 0.8).astype(np.uint8))]
        for i, im in enumerate(shots):
            im.save(folder / f"a{i}.png")
        total = 0
        for i in range(len(shots)):
            total += X.scan_photo(store, engine, folder / f"a{i}.png", f"k{i}", "test", f"a{i}.png", 40, 8)
        self.assertGreaterEqual(total, 3)
        X.group_faces(store, 0.42)
        people = X.ranked(store, 3)
        self.assertEqual(len(people), 1)                                      # all the same person
        X.select_best(store, people[0]["id"], 8, 20, 0.42)
        crops = X.found_people(store, 3)[0]["faces"]
        self.assertGreaterEqual(len(crops), 3)
        crop = Image.open(store.crop_file(crops[0]))
        self.assertGreater(min(crop.size), 60)
        # a crop must itself be recognisable as a face, or it is useless as a sample for faces/<Name>/
        again = engine.analyze(np.asarray(crop.convert("RGB")), 0, 4)
        self.assertEqual(len(again), 1)


if __name__ == "__main__":
    unittest.main()
