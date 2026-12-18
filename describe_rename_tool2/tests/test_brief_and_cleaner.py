"""The short description (names + event) next to the full one, and the cleaner after every batch."""
import csv
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from describe_lib.brief import (weave_event, clean_phrase, grounded, compose, fallback_phrase, file_hint, make_short, names_part,
                                phrase_prompt)
from describe_lib.cleaner import clean_after_batch, prune_face_cache
from describe_lib.config import DESCRIBED, PROPOSED, RENAMED, SKIPPED
from describe_lib.processor import Run, describe_entry, process_entry
from describe_lib.state import CSV_FIELDS, StateStore


class ShortLine(unittest.TestCase):
    def test_names_come_from_the_code_and_the_event_from_the_model(self):
        out = make_short("Two men sit at a birthday party.", ["Chandler", "Joey"], "x.jpg", 12, lambda p: '"Birthday party"\n')
        self.assertEqual(out, "Chandler and Joey: birthday party")

    def test_the_model_cannot_add_names(self):
        out = make_short("A birthday party with Ross.", ["Joey"], "x.jpg", 12, lambda p: "Joey's birthday party with Ross")
        self.assertEqual(out, "Joey: birthday party with Ross")        # only the recognised names are removed
        self.assertEqual(clean_phrase("Joey and Phoebe jam session", ["Joey", "Phoebe"], 6), "jam session")

    def test_word_limit(self):
        out = make_short("a very long rambling answer about nothing in particular", ["Joey"], "x.jpg", 6,
                         lambda p: "a very long rambling answer about nothing in particular")
        self.assertLessEqual(len(out.split()), 6)
        self.assertEqual(make_short("one two three four five six", [], "x.jpg", 4, lambda p: "one two three four five six"),
                         "One two three four")

    def test_a_crowd_does_not_eat_the_line(self):
        names = ["Chandler", "Monica", "Joey", "Phoebe", "Ross", "Rachel"]
        self.assertEqual(names_part(names, 12), "Chandler, Monica, Joey, Phoebe, Ross and Rachel")
        out = make_short("A group photo.", names, "x.jpg", 8, lambda p: "group photo")
        self.assertEqual(out, "Chandler, Monica, Joey +3 more: group photo")
        self.assertLessEqual(len(out.replace(":", "").split()), 8)

    def test_an_invented_event_is_not_used(self):
        # your log: "Monica: birthday party" for a plain portrait, "Joey: sunshine beach day", "photo of with styled hair"
        full = "Monica in a red top smiles broadly, looking slightly to her right."
        self.assertEqual(make_short(full, ["Monica"], "fc5c09d0_monica (7).jpg", 12, lambda p: "birthday party"), "Monica: smiles broadly")
        self.assertEqual(make_short(full, ["Monica"], "x.jpg", 12, lambda p: "none"), "Monica: smiles broadly")
        self.assertEqual(make_short(full, ["Monica"], "x.jpg", 12, lambda p: "photo of with styled hair"), "Monica: smiles broadly")
        self.assertFalse(grounded("sunshine beach day", "Joey smiles. Behind him is a sunny beach scene.", ""))
        self.assertTrue(grounded("foosball game", "Joey and Chandler look at a foosball table.", ""))
        self.assertTrue(grounded("smiling at camera", "Joey smiles at the camera.", ""))

    def test_no_man_or_woman_in_a_line_that_has_names(self):
        out = make_short("Joey in a superhero costume stands with his hands on his hips.", ["Joey"], "x.jpg", 12,
                         lambda p: "man in superhero costume stands with hands on hips")
        self.assertEqual(out, "Joey: superhero costume stands with hands on hips")

    def test_without_the_model_the_first_sentence_is_used(self):
        self.assertEqual(make_short("Joey in a green sweater is holding a white bird on a blue towel.", ["Joey"], "x.jpg", 12, None),
                         "Joey: holding a white bird")
        self.assertEqual(make_short("Rachel is seated on a sofa, smiling at the camera.", ["Rachel"], "x.jpg", 12, None),
                         "Rachel: smiling")
        self.assertEqual(fallback_phrase("Three people are on the floor, bent over a pile of powder.", [], 12), "Three people")

    def test_a_failing_model_call_does_not_fail_the_image(self):
        seen = []

        def broken(prompt):
            raise RuntimeError("server down")

        out = make_short("Joey is holding a bird.", ["Joey"], "x.jpg", 12, broken, log=seen.append)
        self.assertEqual(out, "Joey: holding a bird")
        self.assertTrue(any("model call failed" in m for m in seen))

    def test_nothing_to_say_gives_an_empty_line(self):
        self.assertEqual(make_short("", [], "x.jpg", 12, None), "")

    def test_the_file_name_is_a_hint_only_when_it_says_something(self):
        self.assertEqual(file_hint("f27a9de3_8c121b8382d75843b253dd5a37f3c23b.jpg"), "")
        self.assertEqual(file_hint("66ed48f1_25 Moments When Joey And Chandler Won.jpg"), "25 Moments When Joey And Chandler Won")
        self.assertEqual(file_hint("joey (24).jpg"), "joey")
        self.assertIn("birthday-party", phrase_prompt("A cake.", 5, "birthday-party"))
        self.assertNotIn("File name", phrase_prompt("A cake.", 5, ""))

    def test_layouts_and_the_character_limit(self):
        full = "Joey holds a bird. " * 40
        self.assertEqual(compose("Joey: bird", "Full text.", "top", 500), "Joey: bird\n\nFull text.")
        self.assertEqual(compose("Joey: bird", "Full text.", "bottom", 500), "Full text.\n\nJoey: bird")
        self.assertEqual(compose("Joey: bird", "Full text.", "short", 500), "Joey: bird")
        self.assertEqual(compose("Joey: bird", "Full text.", "full", 500), "Full text.")
        self.assertEqual(compose("", "Full text.", "top", 500), "Full text.")              # no short line: just the text
        out = compose("Joey: bird", full, "top", 200)
        self.assertLessEqual(len(out), 200)
        self.assertTrue(out.startswith("Joey: bird\n\n"))                                   # the short line is never cut
        self.assertEqual(compose("S" * 30, "Full text.", "top", 50), "S" * 30)              # no room for both: the short one wins


class _Drive:
    def __init__(self):
        self.written = {}

    def get_description(self, file_id):
        return ""

    def set_description(self, file_id, text, modtime=""):
        self.written[file_id] = text


def _args(**kw):
    base = dict(apply=True, remote="gdrive,root_folder_id=X:", target="description", confirm=False, overwrite_description=True,
                desc_max_chars=500, short_description=True, short_max_words=12, short_layout="top", short_style="full", face_step=None,
                avoid_words="", soften_words="", skip_places="")
    base.update(kw)
    return SimpleNamespace(**base)


class _Describer:
    name = "fake"
    context = ""

    def describe(self, image, hint=""):
        return "Joey is holding a white bird on a blue towel."

    def rewrite(self, prompt):
        return "white bird on a towel"


class Pipeline(unittest.TestCase):
    ENTRY = {"Path": "a.jpg", "Name": "a.jpg", "Size": 5, "ModTime": "t", "ID": "FILE1"}

    def make_run(self, **kw):
        tmp = Path(tempfile.mkdtemp())
        from PIL import Image
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        run = Run(_args(**kw), None, _Describer(), StateStore(tmp / "state.jsonl"), {}, tmp)
        run.prefetched = {"a.jpg": img}
        run.drive = _Drive()
        return run, tmp

    def test_both_descriptions_are_made_and_written_to_drive(self):
        run, tmp = self.make_run()
        full = describe_entry(run, self.ENTRY, 1)
        self.assertEqual(full, "Joey is holding a white bird on a blue towel.")           # the full description is unchanged
        rec = process_entry(run, self.ENTRY, "process", None, _Done(full))
        self.assertEqual(rec.status, DESCRIBED)
        self.assertEqual(rec.short, "White bird on a towel")
        self.assertEqual(rec.description, full)
        self.assertEqual(run.drive.written["FILE1"], "White bird on a towel\n\nJoey is holding a white bird on a blue towel.")

    def test_dry_run_records_the_short_line_and_the_apply_step_reuses_it(self):
        run, tmp = self.make_run(apply=False)
        full = describe_entry(run, self.ENTRY, 1)
        rec = process_entry(run, self.ENTRY, "process", None, _Done(full))
        self.assertEqual((rec.status, rec.short), (PROPOSED, "White bird on a towel"))
        applying, _ = self.make_run()
        applying.describer.rewrite = lambda p: 1 / 0                                           # no model call may happen now
        done = process_entry(applying, self.ENTRY, "apply-proposal", rec, None)
        self.assertEqual(applying.drive.written["FILE1"], "White bird on a towel\n\n" + full)
        self.assertEqual(done.short, "White bird on a towel")

    def test_switched_off_it_is_exactly_as_before(self):
        run, tmp = self.make_run(short_description=False)
        full = describe_entry(run, self.ENTRY, 1)
        rec = process_entry(run, self.ENTRY, "process", None, _Done(full))
        self.assertEqual(rec.short, "")
        self.assertEqual(run.drive.written["FILE1"], full)

    def test_layout_setting_is_used(self):
        run, tmp = self.make_run(short_layout="bottom")
        full = describe_entry(run, self.ENTRY, 1)
        process_entry(run, self.ENTRY, "process", None, _Done(full))
        self.assertEqual(run.drive.written["FILE1"], full + "\n\nWhite bird on a towel")

    def test_manifest_has_both_columns_and_old_state_files_still_load(self):
        run, tmp = self.make_run(apply=False)
        full = describe_entry(run, self.ENTRY, 1)
        rec = process_entry(run, self.ENTRY, "process", None, _Done(full))
        run.state.put(rec)
        run.state.export(tmp / "m.json", tmp / "m.csv")
        with (tmp / "m.csv").open(encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        self.assertIn("short", CSV_FIELDS)
        self.assertEqual((rows[0]["short"], rows[0]["description"]), ("White bird on a towel", full))
        old = tmp / "old.jsonl"
        old.write_text(json.dumps({"base": "b", "original_path": "p", "original_name": "n", "size": 1, "modtime": "t",
                                   "status": "described", "description": "old text"}) + "\n", encoding="utf-8")
        self.assertEqual(StateStore(old).records["p|1|t"].short, "")


class _FakeRclone:
    def __init__(self, existing=()):
        self.existing, self.moves = set(existing), []

    def exists(self, remote_path):
        return remote_path in self.existing

    def move(self, src, dst):
        self.moves.append((src, dst))


class BothMode(unittest.TestCase):
    """target = "both": the full description goes into Drive's Description, the file gets the short line as its name."""
    ENTRY = {"Path": "folder/a.jpg", "Name": "a.jpg", "Size": 5, "ModTime": "t", "ID": "FILE1"}

    def make_run(self, apply=True, existing=(), taken=None, **kw):
        tmp = Path(tempfile.mkdtemp())
        from PIL import Image
        img = tmp / "a.jpg"
        Image.new("RGB", (8, 8)).save(img)
        args = _args(apply=apply, target="both", max_words=8, max_chars=80, **kw)
        run = Run(args, _FakeRclone(existing), _Describer(), StateStore(tmp / "state.jsonl"),
                  taken if taken is not None else {("folder", "a.jpg"): "existing"}, tmp)
        run.prefetched = {"folder/a.jpg": img}
        run.drive = _Drive()
        return run

    def go(self, run, action="process", prior=None):
        full = describe_entry(run, self.ENTRY, 1)
        return process_entry(run, self.ENTRY, action, prior, _Done(full)), full

    def test_description_and_name_are_both_written(self):
        run = self.make_run()
        rec, full = self.go(run)
        self.assertEqual(rec.status, RENAMED)
        self.assertEqual(run.drive.written["FILE1"], full)                       # the full text only: the short line is the name
        self.assertEqual(rec.new_name, "white-bird-on-towel.jpg")
        self.assertEqual(run.rclone.moves, [("gdrive,root_folder_id=X:folder/a.jpg", "gdrive,root_folder_id=X:folder/white-bird-on-towel.jpg")])
        self.assertEqual((rec.description, rec.short), (full, "White bird on a towel"))

    def test_the_name_is_limited_by_max_words(self):
        run = self.make_run()
        run.args.max_words = 2
        rec, _ = self.go(run)
        self.assertEqual(rec.new_name, "white-bird.jpg")

    def test_dry_run_proposes_both_and_writes_nothing(self):
        run = self.make_run(apply=False)
        rec, _ = self.go(run)
        self.assertEqual((rec.status, rec.new_name), (PROPOSED, "white-bird-on-towel.jpg"))
        self.assertIn("rename", rec.reason)
        self.assertEqual((run.drive.written, run.rclone.moves), ({}, []))
        applying = self.make_run()
        applying.describer.rewrite = lambda p: 1 / 0
        done, _ = self.go(applying, "apply-proposal", rec)
        self.assertEqual((done.status, done.new_name), (RENAMED, "white-bird-on-towel.jpg"))
        self.assertEqual(len(applying.drive.written), 1)

    def test_a_name_that_is_taken_gets_a_number(self):
        run = self.make_run(taken={("folder", "a.jpg"): "existing", ("folder", "white-bird-on-towel.jpg"): "existing"})
        rec, _ = self.go(run)
        self.assertEqual(rec.new_name, "white-bird-on-towel-2.jpg")

    def test_when_the_rename_is_not_possible_the_description_stays(self):
        run = self.make_run()
        run.shorts.clear()
        rec = None
        full = describe_entry(run, self.ENTRY, 1)
        run.shorts["folder/a.jpg"] = "?!"                                         # nothing usable for a name
        rec = process_entry(run, self.ENTRY, "process", None, _Done(full))
        self.assertEqual(rec.status, DESCRIBED)
        self.assertIn("file not renamed", rec.reason)
        self.assertEqual(run.rclone.moves, [])
        self.assertEqual(len(run.drive.written), 1)

    def test_a_description_that_is_not_written_means_no_rename(self):
        run = self.make_run(confirm=False, overwrite_description=False)
        run.drive.get_description = lambda fid: "somebody wrote this"
        rec, _ = self.go(run)
        self.assertEqual(rec.status, SKIPPED)
        self.assertEqual(run.rclone.moves, [])

    def test_name_target_uses_the_short_line_too(self):
        run = self.make_run()
        run.args.target = "name"
        rec, _ = self.go(run)
        self.assertEqual((rec.status, rec.new_name), (RENAMED, "white-bird-on-towel.jpg"))
        self.assertEqual(run.drive.written, {})


class _Done:
    def __init__(self, value):
        self.value = value

    def result(self):
        return self.value


class Cleaner(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.run_dir = self.root / "run"
        self.batch = self.run_dir / "batch"
        self.tmpdir = self.run_dir / "tmp"
        self.cache = self.root / "face_cache"
        for d in (self.batch / "sub", self.tmpdir, self.cache):
            d.mkdir(parents=True)
        self.run = SimpleNamespace(tmpdir=self.tmpdir, prefetched={"a": 1}, shorts={"a": "x"})

    def put(self, path, size=1000, age_days=0):
        path.write_bytes(b"x" * size)
        t = time.time() - age_days * 86400
        os.utime(path, (t, t))
        return path

    def test_downloads_and_leftovers_go_and_the_rest_stays(self):
        self.put(self.batch / "sub" / "a.jpg")
        self.put(self.tmpdir / "img_1.jpg")
        self.put(self.run_dir / "x.partial", age_days=1)
        self.put(self.run_dir / "fresh.partial")                      # written a moment ago: maybe still in use
        keep = [self.put(self.run_dir / "manifest.csv"), self.put(self.root / "settings.toml"),
                self.put(self.root / "faces" / "Joey" / "1.jpg") if (self.root / "faces" / "Joey").mkdir(parents=True) is None else None,
                self.put(self.run_dir / "state.jsonl")]
        note = clean_after_batch(self.run, self.run_dir, self.batch, self.root)
        self.assertFalse(self.batch.exists())
        self.assertEqual(list(self.tmpdir.iterdir()), [])
        self.assertFalse((self.run_dir / "x.partial").exists())
        self.assertTrue((self.run_dir / "fresh.partial").exists())
        for f in keep:
            self.assertTrue(f.exists(), f)
        self.assertEqual((self.run.prefetched, self.run.shorts), ({}, {}))
        self.assertIn("cleanup:", note)

    def test_old_face_cache_entries_go_recent_ones_stay(self):
        old = self.put(self.cache / "old.npz", age_days=40)
        new = self.put(self.cache / "new.npz", age_days=2)
        removed, freed, left = prune_face_cache(self.cache, days=30, max_mb=0)
        self.assertEqual((removed, freed, left), (1, 1000, 1000))
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_size_cap_removes_the_oldest_first(self):
        a = self.put(self.cache / "a.npz", 600_000, age_days=3)
        b = self.put(self.cache / "b.npz", 600_000, age_days=2)
        c = self.put(self.cache / "c.npz", 600_000, age_days=1)
        prune_face_cache(self.cache, days=0, max_mb=1)
        self.assertEqual([p.exists() for p in (a, b, c)], [False, False, True])
        prune_face_cache(self.cache, days=0, max_mb=0)                 # 0 = no limit
        self.assertTrue(c.exists())

    def test_never_stops_a_run(self):
        broken = SimpleNamespace(tmpdir=None, prefetched={}, shorts={})
        self.assertIn("cleanup skipped", clean_after_batch(broken, self.run_dir, self.batch, self.root))

    def test_a_cache_hit_counts_as_use(self):
        import numpy as np
        from describe_lib.faces import EMB, Face, _Cache
        cache = _Cache(self.cache, "t")
        cache.put("img", [Face((0.0, 0.0, 10.0, 10.0), 0.9, np.zeros(EMB, np.float32))])
        f = next(self.cache.glob("*.npz"))
        t = time.time() - 40 * 86400
        os.utime(f, (t, t))
        self.assertEqual(len(cache.get("img")), 1)
        self.assertLess(time.time() - f.stat().st_mtime, 60)           # refreshed by the hit
        self.assertEqual(prune_face_cache(self.cache, 30, 0)[0], 0)


if __name__ == "__main__":
    unittest.main()


class EventHint(unittest.TestCase):
    """The folder's `event` line ("Australia family trip") is the owner's own fact: it goes into the short line,
    the description and the prompt, while what the people are doing still has to come from the picture."""
    FULL = "Leena and Prashant walk along a path between tall trees in a forest. Pictured: Leena, Prashant."

    def test_short_line_has_names_activity_and_event(self):
        got = make_short(self.FULL, ["Leena", "Prashant"], "IMG_1.jpg", 12,
                         rewrite=lambda p: "walking in a forest", event="Australia family trip")
        self.assertEqual(got, "Leena and Prashant: walking in a forest, Australia family trip")

    def test_model_repeating_the_event_does_not_double_it(self):
        full = "Leena sits on a ride at Disneyland, smiling."
        got = make_short(full, ["Leena"], "IMG_2.jpg", 12, rewrite=lambda p: "enjoying a Disneyland ride",
                         event="Disneyland Australia trip")
        self.assertEqual(got.count("Disneyland"), 1)
        self.assertTrue(got.startswith("Leena: enjoying a ride"))
        self.assertTrue(got.endswith("Disneyland Australia trip"))

    def test_invented_activity_is_still_rejected(self):
        got = make_short("Leena looks to her right.", ["Leena"], "IMG_3.jpg", 12,
                         rewrite=lambda p: "riding a rollercoaster", event="Australia trip")
        self.assertNotIn("roller", got)
        self.assertTrue(got.endswith("Australia trip"))

    def test_no_model_uses_the_fallback_activity(self):
        got = make_short("Leena is smiling broadly at the camera.", ["Leena"], "x.jpg", 12, event="Australia family trip")
        self.assertEqual(got, "Leena: smiling broadly, Australia family trip")

    def test_nothing_visible_gives_names_and_event(self):
        got = make_short("", ["Leena"], "x.jpg", 12, event="Australia family trip")
        self.assertEqual(got, "Leena: Australia family trip")

    def test_never_longer_than_the_limit_and_the_event_survives(self):
        got = make_short(self.FULL, ["Leena", "Prashant", "Anu", "Ravi"], "x.jpg", 8,
                         rewrite=lambda p: "walking in a forest", event="Australia family trip")
        self.assertLessEqual(len(got.split()), 8)
        self.assertIn("Australia", got)

    def test_prompt_tells_the_model_not_to_repeat_the_event(self):
        self.assertIn("Australia family trip", phrase_prompt("x", 5, "", "Australia family trip"))
        self.assertNotIn("Place / occasion", phrase_prompt("x", 5, ""))

    # ---- slim style: just who + event, for a very short file name
    def test_names_style_is_names_and_event_only_and_asks_no_model(self):
        calls = []
        got = make_short(self.FULL, ["Leena", "Prashant"], "x.jpg", 12, rewrite=lambda p: calls.append(p) or "walking",
                         event="Founders day celebration in Pune", style="names")
        self.assertEqual(got, "Leena and Prashant: Founders day celebration in Pune")
        self.assertEqual(calls, [])

    def test_names_style_without_event_or_names_still_uses_the_activity(self):
        self.assertEqual(make_short("Leena is smiling broadly at the camera.", ["Leena"], "x.jpg", 12, style="names"),
                         "Leena: smiling broadly")
        got = make_short("A woman is walking in a forest.", [], "x.jpg", 12, event="Environment day", style="names")
        self.assertIn("Environment day", got)
        self.assertEqual(got, "Walking in a forest, Environment day")

    def test_slim_asks_the_model_and_keeps_the_key_point_to_four_words(self):
        asked = []
        got = make_short(self.FULL, ["Leena", "Prashant"], "x.jpg", 12, rewrite=lambda p: asked.append(p) or "walking along a forest path today",
                         event="Founders day in Pune", style="slim")
        self.assertEqual(len(asked), 1)                               # the model IS asked for the key point
        key = got.split(": ", 1)[1].rsplit(", ", 1)[0]
        self.assertLessEqual(len(key.split()), 4)
        self.assertIn("walking", key)
        self.assertTrue(got.endswith("Founders day in Pune"))
        self.assertIn("at most 4 words", asked[0])

    def test_full_gives_the_longer_key_point(self):
        got = make_short(self.FULL, ["Leena", "Prashant"], "x.jpg", 14, rewrite=lambda p: "walking along a forest path",
                         event="Founders day", style="full")
        self.assertIn("walking along a forest path", got)


class WeaveEvent(unittest.TestCase):
    TEXT = "Leena and Prashant stand on a path in a forest, smiling at the camera."

    def test_a_clean_edit_is_used(self):
        edited = "At Environment day, Leena and Prashant stand on a path in a forest, smiling at the camera."
        self.assertEqual(weave_event(self.TEXT, "Environment day", lambda p: edited, ["Leena", "Prashant"]), edited)

    def test_the_picture_model_cannot_embroider_around_the_event(self):
        said = []
        edited = ("At Environment day, Leena and Prashant plant a tree sapling in a forest, holding a banner and a shovel, "
                  "smiling at the camera.")
        got = weave_event(self.TEXT, "Environment day", lambda p: edited, ["Leena", "Prashant"], log=said.append)
        self.assertEqual(got, self.TEXT)                              # rejected: new things (plant, sapling, banner ...)
        self.assertTrue(any("added new things" in m for m in said))

    def test_edit_that_drops_the_event_or_a_name_is_rejected(self):
        self.assertEqual(weave_event(self.TEXT, "Environment day", lambda p: self.TEXT, ["Leena"]), self.TEXT)
        lost = "At Environment day, Leena stands on a path in a forest, smiling at the camera."
        self.assertEqual(weave_event(self.TEXT, "Environment day", lambda p: lost, ["Leena", "Prashant"]), self.TEXT)

    def test_no_model_or_model_error_gives_the_text_back(self):
        self.assertEqual(weave_event(self.TEXT, "Environment day", None), self.TEXT)

        def boom(p):
            raise RuntimeError("server down")
        self.assertEqual(weave_event(self.TEXT, "Environment day", boom), self.TEXT)

    def test_text_that_already_says_the_event_is_left_alone(self):
        text = "A banner reads Environment day behind Leena."
        self.assertEqual(weave_event(text, "Environment day", lambda p: "x"), text)

    def test_the_prompt_forbids_adding_things(self):
        seen = []
        weave_event(self.TEXT, "Founders day in Pune", lambda p: seen.append(p) or "", [])
        self.assertIn("Founders day in Pune", seen[0])
        self.assertIn("Do not add any person, object, action", seen[0])
