"""The review step: a preview picture per photo, and edits to the title / description that are written for real.
The unit tests cover the helpers; WholeReview drives the whole page API against the fake rclone and fake Drive."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from describe_lib import review
from describe_lib.state import Record, StateStore, rec_key
from tests.test_guided_flow import FOLDER, FakeDrive
from tests.test_webui import TOKEN, RunBase

try:
    from PIL import Image
except ImportError:                                   # pragma: no cover
    Image = None


def rec(path="a/IMG_1.jpg", short="Old title", description="Old description."):
    return Record(base="gdrive:", original_path=path, original_name="IMG_1.jpg", size=1, modtime="t",
                  status="proposed", short=short, description=description)


@unittest.skipIf(Image is None, "Pillow is needed for real preview pictures")
class Previews(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_a_big_photo_becomes_a_small_jpeg(self):
        src = self.dir / "big.png"
        Image.new("RGB", (3000, 2000), (200, 30, 30)).save(src)
        out = review.make_preview(src, self.dir / "review", "k1")
        self.assertEqual(out, review.find_preview(self.dir / "review", "k1"))
        with Image.open(out) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertLessEqual(max(im.size), review.PREVIEW_SIDE)
            self.assertEqual(im.size[0] / im.size[1], 1.5)

    def test_exif_orientation_is_applied(self):
        src = self.dir / "turned.jpg"
        im = Image.new("RGB", (400, 200), (10, 120, 10))
        exif = Image.Exif()
        exif[0x0112] = 6                                          # "rotate 90 degrees clockwise to view"
        im.save(src, exif=exif)
        out = review.make_preview(src, self.dir / "review", "k2")
        with Image.open(out) as shown:
            self.assertEqual(shown.size, (200, 400))

    def test_transparent_png_is_flattened_onto_white(self):
        src = self.dir / "logo.png"
        Image.new("RGBA", (40, 40), (0, 0, 0, 0)).save(src)
        out = review.make_preview(src, self.dir / "review", "k3")
        with Image.open(out) as shown:
            self.assertEqual(shown.getpixel((5, 5)), (255, 255, 255))

    def test_what_pillow_cannot_read_falls_back_to_a_small_copy_or_nothing(self):
        small = self.dir / "weird.jpg"
        small.write_bytes(b"not really a jpeg")
        self.assertEqual(review.make_preview(small, self.dir / "review", "k4").suffix, ".jpg")
        tiff = self.dir / "scan.tif"
        tiff.write_bytes(b"not a tiff either")
        self.assertIsNone(review.make_preview(tiff, self.dir / "review", "k5"))         # a browser cannot show a .tif as it is

    def test_the_public_id_never_contains_a_path(self):
        tid = review.preview_id("folder/../../secret.jpg|1|t")
        self.assertRegex(tid, r"^[0-9a-f]{16}$")


class Edits(unittest.TestCase):
    def setUp(self):
        self.state = StateStore(Path(tempfile.mkdtemp()) / "state.jsonl")
        self.r = rec()

    def apply(self, edits, taken=None):
        return review.apply_edits(self.state, {} if taken is None else taken, [self.r], review.parse_edits(edits), 500)

    def test_title_and_description_are_replaced_and_saved(self):
        n = self.apply({rec_key(self.r): {"short": "  Leena   cutting the cake ", "description": "Leena cuts a cake.\n\nEveryone claps."}})
        self.assertEqual(n, 1)
        self.assertEqual((self.r.short, self.r.description), ("Leena cutting the cake", "Leena cuts a cake. Everyone claps."))
        reloaded = StateStore(self.state.path).get(rec_key(self.r))                   # it survives a restart
        self.assertEqual(reloaded.short, "Leena cutting the cake")

    def test_the_title_may_be_cleared_but_the_description_may_not(self):
        self.apply({rec_key(self.r): {"short": "", "description": "   "}})
        self.assertEqual((self.r.short, self.r.description), ("", "Old description."))

    def test_nothing_changes_for_an_unchanged_or_unknown_photo(self):
        self.assertEqual(self.apply({rec_key(self.r): {"short": "Old title", "description": "Old description."}}), 0)
        self.assertEqual(self.apply({"somewhere/else.jpg|9|t": {"short": "x"}}), 0)
        self.assertEqual(self.state.records, {})

    def test_the_description_is_trimmed_to_the_drive_limit(self):
        from describe_lib.describers import fit_text
        self.apply({rec_key(self.r): {"description": "word " * 400}})
        self.assertEqual(self.r.description, fit_text("word " * 400, 500))           # the same trimming rule as a model's text
        self.assertLess(len(self.r.description), 510)

    def test_the_name_reserved_for_the_old_text_is_released(self):
        key = rec_key(self.r)
        taken = {("a", "old-title.jpg"): key, ("a", "other.jpg"): "<existing>", ("a", "x.jpg"): "another|1|t"}
        self.apply({key: {"short": "New title"}}, taken)
        self.assertEqual(taken, {("a", "other.jpg"): "<existing>", ("a", "x.jpg"): "another|1|t"})

    def test_garbage_from_the_page_is_dropped(self):
        self.assertEqual(review.parse_edits("nope"), {})
        self.assertEqual(review.parse_edits({"k": "nope", "j": {"short": 5, "description": None}, "m": {"short": "ok"}}),
                         {"m": {"short": "ok"}})


@unittest.skipIf(os.name == "nt", "the fake rclone is a POSIX script")
class WholeReview(RunBase):
    def setUp(self):
        super().setUp()
        if Image is not None:                                    # real pictures, so the preview step has something to shrink
            for i in range(1, 6):
                Image.new("RGB", (1600, 1000), (40 * i, 80, 160)).save(self.root / FOLDER / f"IMG_{i:04d}.jpg")

    def open_review(self):
        self.assertEqual(self.call("/api/run", {"mode": "review"})[0], 200)
        return self.pump(lambda ev, r: next((e for e in ev if e["kind"] == "ask"), None))

    def finish(self, answer):
        self.call("/api/answer", answer)
        self.pump(lambda ev, r: not r["running"])
        self.assertEqual(self.kinds("summary")[-1]["errors"], 0)

    def descriptions(self):
        return list(json.loads(Path(FakeDrive.store).read_text()).values())

    def test_each_photo_in_the_review_has_an_openable_preview(self):
        ask = self.open_review()
        self.assertEqual(ask["max_chars"], 500)
        for item in ask["items"]:
            self.assertNotIn("thumb_path", item)                                       # the page never sees a file path
            self.assertRegex(item["thumb"], r"^[0-9a-f]{16}$")
        code, data = self.call(f"/api/preview?id={ask['items'][0]['thumb']}&t={TOKEN}", token=None)
        self.assertEqual((code, data[:2]), (200, b"\xff\xd8"))
        if Image is not None:
            import io
            with Image.open(io.BytesIO(data)) as im:
                self.assertLessEqual(max(im.size), review.PREVIEW_SIDE)
        self.assertEqual(self.call(f"/api/preview?id={ask['items'][0]['thumb']}", token=None)[0], 403)    # token needed
        self.assertEqual(self.call("/api/preview?id=0123456789abcdef")[0], 404)
        self.assertEqual(self.call("/api/preview?id=..%2F..%2Fsettings.toml")[0], 404)
        self.call("/api/stop", {})
        self.pump(lambda ev, r: not r["running"])

    def test_edited_title_and_description_are_what_reaches_drive_and_the_file_name(self):
        ask = self.open_review()
        first, rest = ask["items"][0], ask["items"][1:]
        text = "Leena cuts the founders day cake while everyone claps."
        self.finish({"answer": "y", "reject": [], "edits": {first["key"]: {"short": "Leena cutting the cake, Founders day",
                                                                          "description": text}}})
        names = self.jpgs()
        self.assertIn("leena-cutting-cake-founders-day.jpg", names)                    # the file name follows the edited title
        self.assertNotIn(Path(first["original"]).name, names)                          # ... instead of the old one
        written = self.descriptions()
        self.assertIn(text, written)                                                   # the Drive description is the edited text
        self.assertFalse([d for d in written if d == first["description"]])
        self.assertEqual(len(written), 5)
        for item in rest:                                                              # untouched photos got what was proposed
            self.assertIn(item["new_name"], names)
            self.assertIn(item["description"], written)

    def test_leave_one_out_and_edit_another_in_the_same_answer(self):
        ask = self.open_review()
        out, edited = ask["items"][0], ask["items"][1]
        self.finish({"answer": "y", "reject": [out["key"]],
                     "edits": {edited["key"]: {"description": "A completely different description."},
                               out["key"]: {"short": "Should never be written"}}})
        mine = [e for e in self.kinds("item") if e["key"] == out["key"]][-1]
        self.assertEqual((mine["status"], mine["new_name"]), ("rejected", ""))          # the page is told, so it stops showing a rename
        names = self.jpgs()
        self.assertIn(Path(out["original"]).name, names)                               # left out: untouched
        self.assertFalse([n for n in names if "never-be-written" in n])
        written = self.descriptions()
        self.assertEqual(len(written), 4)
        self.assertIn("A completely different description.", written)
        self.assertIn(edited["new_name"], names)                                       # name came from the (unchanged) title

    def test_two_photos_given_the_same_title_get_different_names(self):
        ask = self.open_review()
        a, b = ask["items"][0], ask["items"][1]
        self.finish({"answer": "y", "reject": [],
                     "edits": {a["key"]: {"short": "Group photo"}, b["key"]: {"short": "Group photo"}}})
        names = self.jpgs()
        self.assertIn("group-photo.jpg", names)
        self.assertIn("group-photo-2.jpg", names)

    def test_a_blank_description_never_blanks_the_proposal(self):
        ask = self.open_review()
        item = ask["items"][0]
        self.finish({"answer": "y", "reject": [], "edits": {item["key"]: {"description": "   "}}})
        self.assertIn(item["description"], self.descriptions())

    def test_write_all_without_review_applies_this_batchs_edits_too(self):
        ask = self.open_review()
        item = ask["items"][2]
        self.finish({"answer": "a", "reject": [], "edits": {item["key"]: {"description": "Edited before write all."}}})
        self.assertIn("Edited before write all.", self.descriptions())
        self.assertEqual(self.kinds("ask").__len__(), 1)                               # and it asked only once

    def test_stop_discards_edits_and_writes_nothing(self):
        ask = self.open_review()
        self.call("/api/answer", {"answer": "n", "edits": {ask["items"][0]["key"]: {"short": "Nope"}}})
        self.pump(lambda ev, r: not r["running"])
        self.assertEqual(self.jpgs(), [f"IMG_000{i}.jpg" for i in range(1, 6)])
        self.assertFalse(Path(FakeDrive.store).exists() and self.descriptions())

    def test_previews_are_removed_when_the_run_is_over(self):
        self.finish_run = self.open_review()
        self.finish({"answer": "y", "reject": []})
        self.assertEqual(list(self.root.glob("work/**/review")), [])

    def test_the_live_file_name_uses_the_same_rule_as_the_write_step(self):
        code, res = self.call("/api/name_preview", {"original": "Board/IMG_0001.JPG", "short": "Building a sandcastle, Board meeting"})
        self.assertEqual((code, res["name"]), (200, "building-sandcastle-board-meeting.JPG"))
        _, res = self.call("/api/name_preview", {"original": "x.jpg", "short": "  ", "description": "Two children building a sandcastle. More."})
        self.assertEqual(res["name"], "two-children-building-sandcastle.jpg")          # no title: the description's first sentence
        _, res = self.call("/api/name_preview", {"original": "x.jpg", "short": "", "description": "!!!"})
        self.assertEqual(res["name"], "")
        self.assertEqual(self.call("/api/name_preview", {"short": "x"}, token="bad")[0], 403)


if __name__ == "__main__":
    unittest.main()
