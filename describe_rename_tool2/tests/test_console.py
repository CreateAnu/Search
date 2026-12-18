"""The terminal view: one live status line, results printed above it, nothing left behind."""
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace

from describe_lib.config import PROPOSED, SKIPPED
from describe_lib.logger import L, Progress
from describe_lib.runner import result_line


class StatusLine(unittest.TestCase):
    def setUp(self):
        self.old = L.verbosity
        L.verbosity = 1
        self.addCleanup(setattr, L, "verbosity", self.old)

    def test_disabled_prints_nothing(self):
        buf = io.StringIO()
        with redirect_stdout(buf), Progress(3, enabled=False) as bar:
            bar.text("working")
            bar()
        self.assertEqual(buf.getvalue(), "")

    def test_status_line_is_wiped_when_a_result_is_printed_and_at_the_end(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with Progress(2, enabled=True) as bar:
                bar.text("a.jpg  ·  describing")
                L.console("✓ 1/2  a.jpg")
                bar()
            end = buf.getvalue()
        self.assertIn("0/2  a.jpg  ·  describing", end)
        self.assertIn("✓ 1/2  a.jpg\n", end)
        self.assertIsNone(L._live)                                    # unhooked again
        self.assertTrue(end.endswith("\r"))                          # the last thing written wiped the line

    def test_pause_hides_the_line_for_a_prompt(self):
        buf = io.StringIO()
        with redirect_stdout(buf), Progress(1, enabled=True) as bar:
            bar.text("x")
            with bar.pause():
                mark = len(buf.getvalue())
                bar.text("while paused")                              # no drawing while paused
                self.assertEqual(buf.getvalue()[mark:], "")
        self.assertIn("while paused", buf.getvalue())                 # ... but it is shown once the prompt is over


class ResultLines(unittest.TestCase):
    def rec(self, **kw):
        base = dict(status=PROPOSED, new_name="", description="", short="", reason="", original_path="IMG_1.jpg")
        return SimpleNamespace(**{**base, **kw})

    def test_rename_shows_old_then_new_name(self):
        lines = result_line(2, 10, self.rec(new_name="joey-pune-founders-day.jpg"))
        self.assertEqual(lines, ["○ 2/10  IMG_1.jpg", "        → joey-pune-founders-day.jpg"])

    def test_description_only_shows_the_short_line_not_the_long_text(self):
        lines = result_line(1, 1, self.rec(description="A very long description " * 20, short="Joey: foosball"))
        self.assertEqual(lines[1].strip(), "Joey: foosball")

    def test_long_original_names_are_cut_and_reasons_are_shown(self):
        lines = result_line(1, 1, self.rec(status=SKIPPED, original_path="x" * 100 + ".jpg", reason="already described"))
        self.assertLessEqual(len(lines[0]), 70)
        self.assertEqual(lines[1].strip(), "already described")


if __name__ == "__main__":
    unittest.main()
