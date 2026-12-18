"""The "Find people" tab's server side: listing the people a scan found, showing their crops, naming one (which copies the
crops into faces/<Name>/), saying "not a person", dropping a wrong crop, and starting a scan from the page.
The scan itself is tested in test_extract.py; here the store is filled by hand, like a finished scan."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    import numpy as np
except ImportError:
    np = None

from describe_lib import extract as X
from describe_lib import faces as F
from tests.test_faces import person_vector, unit
from tests.test_guided_flow import FOLDER
from tests.test_webui import TOKEN, Base

needs_numpy = unittest.skipIf(np is None, "numpy/pillow not installed")


class PageBase(Base):
    def setUp(self):
        super().setUp()
        self.cfg.write_text(f'workdir = "work"\n[[folders]]\nid = "{FOLDER}"\nname = "Founders day"\n')
        self.n = 0

    def make_scan(self, people=((1, 6), (2, 4), (3, 2))):
        """A finished scan: (seed, number of photos) per person. Returns the face ids of each person."""
        store = X.Store(X.store_dir(self.root / "work"))
        self.addCleanup(lambda: None)
        ids = []
        for seed, count in people:
            mine = []
            for _ in range(count):
                self.n += 1
                rng = np.random.RandomState(500 + self.n)
                emb = unit(person_vector(seed) + 0.4 * unit(rng.randn(F.EMB)))
                fid = store.add_face(f"photo{self.n}", "src", f"p{self.n}.jpg", 0.8, 100.0, 0.9, emb)
                store.crop_file(fid).write_bytes(b"\xff\xd8crop%d" % fid)
                mine.append(fid)
            ids.append(mine)
        store.db.commit()
        X.group_faces(store, 0.42)
        for p in X.ranked(store, 3):
            X.select_best(store, p["id"], 8, 20, 0.42)
        store.close()
        return ids

    def people(self):
        return self.call("/api/extract/people")[1]


class Nothing(PageBase):
    def test_before_any_scan_the_list_is_empty_and_nothing_is_created(self):
        code, data = self.call("/api/extract/people")
        self.assertEqual(code, 200)
        self.assertEqual((data["people"], data["named"], data["stats"], data["running"]), ([], [], None, False))
        self.assertFalse((self.root / "work").exists())

    def test_changes_need_a_scan_first(self):
        self.assertEqual(self.call("/api/extract/name", {"person": 1, "name": "Leena"})[0], 400)

    def test_the_token_is_required(self):
        self.assertEqual(self.call("/api/extract/people", token=None)[0], 403)


@needs_numpy
class Found(PageBase):
    def test_people_are_listed_by_rank_and_those_with_too_few_photos_are_left_out(self):
        self.make_scan()
        data = self.people()
        self.assertEqual([(p["label"], p["photos"]) for p in data["people"]], [("Person 1", 6), ("Person 2", 4)])   # the third has 2
        self.assertEqual(data["stats"]["faces"], 12)
        self.assertEqual(data["min_photos"], 3)

    def test_a_crop_is_served_with_the_token_in_the_address(self):
        self.make_scan()
        fid = self.people()["people"][0]["faces"][0]
        code, body = self.call(f"/api/extract/img?id={fid}&t={TOKEN}", token=None)
        self.assertEqual((code, body), (200, b"\xff\xd8crop%d" % fid))
        self.assertEqual(self.call(f"/api/extract/img?id={fid}")[0], 200)                     # the header works too
        self.assertEqual(self.call(f"/api/extract/img?id={fid}", token=None)[0], 403)

    def test_only_crop_files_can_be_asked_for(self):
        self.make_scan()
        for bad in ("../people.sqlite3", "abc", "999999", "", "1/../2"):
            self.assertEqual(self.call(f"/api/extract/img?id={bad}")[0], 404, bad)

    def test_naming_copies_the_crops_into_the_faces_folder_and_the_person_leaves_the_list(self):
        self.make_scan()
        person = self.people()["people"][0]
        code, data = self.call("/api/extract/name", {"person": person["id"], "name": "Leena"})
        self.assertEqual((code, data["ok"], data["copied"], data["name"]), (200, True, 6, "Leena"))
        self.assertEqual(len(list((self.root / "faces" / "Leena").glob("*.jpg"))), 6)
        after = self.people()
        self.assertEqual([p["label"] for p in after["people"]], ["Person 2"])                  # ... Person 2 keeps its number
        self.assertEqual(after["named"], [{"name": "Leena", "photos": 6}])
        self.assertEqual([p["name"] for p in self.call("/api/faces")[1]["people"]], ["Leena"])   # the People tab sees her too

    def test_a_person_cannot_be_named_twice_or_with_a_bad_name(self):
        self.make_scan()
        first, second = self.people()["people"]
        self.assertEqual(self.call("/api/extract/name", {"person": first["id"], "name": "../evil"})[0], 400)
        self.assertEqual(self.call("/api/extract/name", {"person": first["id"], "name": ""})[0], 400)
        self.assertEqual(self.call("/api/extract/name", {"person": first["id"], "name": "_others"})[0], 400)
        self.assertEqual(self.call("/api/extract/name", {"person": first["id"], "name": "Leena"})[0], 200)
        self.assertEqual(self.call("/api/extract/name", {"person": first["id"], "name": "Joey"})[0], 400)   # already named
        self.assertEqual(self.call("/api/extract/name", {"person": 99999, "name": "Joey"})[0], 400)
        self.assertEqual(self.call("/api/extract/name", {"person": "x", "name": "Joey"})[0], 400)
        self.assertFalse((self.root / "faces" / "Joey").exists())
        self.assertEqual(second["label"], "Person 2")

    def test_not_a_person_hides_them(self):
        self.make_scan()
        first = self.people()["people"][0]
        self.assertEqual(self.call("/api/extract/ignore", {"person": first["id"]})[0], 200)
        self.assertEqual([p["label"] for p in self.people()["people"]], ["Person 1"])           # the next one moved up
        self.assertEqual(self.people()["named"], [])

    def test_a_wrong_crop_can_be_removed_and_is_not_offered_again(self):
        self.make_scan()
        person = self.people()["people"][0]
        gone = person["faces"][0]
        self.assertEqual(self.call("/api/extract/drop", {"face": gone})[0], 200)
        now = self.people()["people"][0]["faces"]
        self.assertNotIn(gone, now)
        self.assertEqual(len(now), len(person["faces"]) - 1)
        self.assertEqual(self.call("/api/extract/drop", {"face": 999999})[0], 400)

    def test_nothing_can_change_while_a_scan_is_running(self):
        self.make_scan()
        person = self.people()["people"][0]
        with mock.patch.object(type(self.app.session), "running", new_callable=mock.PropertyMock, return_value=True):
            self.assertTrue(self.people()["running"])
            for path, body in (("name", {"person": person["id"], "name": "Leena"}), ("ignore", {"person": person["id"]}),
                               ("drop", {"face": person["faces"][0]})):
                self.assertEqual(self.call("/api/extract/" + path, body)[0], 400, path)
        self.assertEqual(len(self.people()["people"]), 2)
        self.assertFalse((self.root / "faces").exists())


class Starting(PageBase):
    """Pressing Scan starts the same tool the terminal runs, with --extract."""

    def start(self, body):
        with mock.patch.object(type(self.app.session), "start") as start:
            code, data = self.call("/api/run", body)
        return code, data, (start.call_args[0][0] if start.called else None)

    def test_a_scan_is_started_with_extract_and_nothing_that_writes_to_drive(self):
        code, data, cmd = self.start({"mode": "extract", "folders": [FOLDER]})
        self.assertEqual(code, 200)
        self.assertIn("--extract", cmd)
        self.assertIn("--ui-events", cmd)
        for flag in ("--yes", "--dry-run", "--apply", "--overwrite-description", "--reset-state", "--extract-limit", "--extract-reset"):
            self.assertNotIn(flag, cmd)

    def test_a_quick_look_and_starting_again_are_passed_on(self):
        code, data, cmd = self.start({"mode": "extract", "folders": [FOLDER], "limit": 50, "reset": True, "redo": True})
        self.assertEqual(code, 200)
        self.assertEqual(cmd[cmd.index("--extract-limit") + 1], "50")
        self.assertIn("--extract-reset", cmd)
        self.assertNotIn("--overwrite-description", cmd)                   # "redo" belongs to describing, not to scanning

    def test_a_silly_limit_is_refused(self):
        for bad in ("lots", -5, 10 ** 9):
            code, _, cmd = self.start({"mode": "extract", "folders": [FOLDER], "limit": bad})
            self.assertEqual((code, cmd), (400, None), bad)

    def test_describing_runs_are_unchanged(self):
        _, _, cmd = self.start({"mode": "auto", "folders": [FOLDER], "redo": True})
        self.assertIn("--yes", cmd)
        self.assertIn("--overwrite-description", cmd)
        self.assertNotIn("--extract", cmd)
        _, _, cmd = self.start({"mode": "preview", "folders": [FOLDER]})
        self.assertIn("--dry-run", cmd)

    def test_a_chosen_folder_is_passed_on_when_there_are_several(self):
        self.cfg.write_text(self.cfg.read_text() + '[[folders]]\nid = "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654"\nname = "Other"\n')
        _, _, cmd = self.start({"mode": "extract", "folders": [FOLDER]})
        self.assertEqual(cmd[cmd.index("--folder-id") + 1], FOLDER)


class Page(unittest.TestCase):
    """The page itself: the tab is there and the pieces the tab calls exist on the server."""

    def test_the_tab_and_its_calls_are_in_the_page(self):
        from describe_lib import webui
        html = (webui.UI_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('["find", "Find people"]', html)
        for call in ('"extract/people"', 'post("extract/" + action', '/api/extract/img', 'mode: "extract"',
                     'changePerson("name"', 'changePerson("ignore"', 'changePerson("drop"'):
            self.assertIn(call, html)
        for ev in ("x_start", "x_folder", "x_done"):                        # the events extract.py sends
            self.assertIn(f'"{ev}"', html)
            self.assertIn(f'"{ev}"', Path(X.__file__).read_text(encoding="utf-8"))
        for api in ("api_extract_people", "api_extract_img", "api_extract_name", "api_extract_ignore", "api_extract_drop"):
            self.assertTrue(hasattr(webui.Handler, api), api)


if __name__ == "__main__":
    unittest.main()
