import os
import tempfile
import unittest
from pathlib import Path

from describe_lib.envfile import candidate_files, load_env, parse_env


class ParseEnv(unittest.TestCase):
    def test_the_usual_shapes(self):
        text = '\ufeff# key\nDESCRIBE_API_KEY=sk-abc\nexport A="x y"\nB=\'q\'\nC=1 # note\n\nbad line\n=x\n'
        self.assertEqual(parse_env(text), {"DESCRIBE_API_KEY": "sk-abc", "A": "x y", "B": "q", "C": "1"})


class LoadEnv(unittest.TestCase):
    def test_sets_missing_but_never_overrides_the_real_environment(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / ".env"
            f.write_text("DESCRIBE_API_KEY=from-file\nOTHER=file\n", encoding="utf-8")
            env = {"OTHER": "real"}
            used = load_env([f, Path(d) / "missing.env"], env)
            self.assertEqual(env, {"OTHER": "real", "DESCRIBE_API_KEY": "from-file"})
            self.assertEqual(used, [str(f)])

    def test_the_first_file_wins_over_later_ones(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.env", Path(d) / "b.env"
            a.write_text("K=first", encoding="utf-8")
            b.write_text("K=second", encoding="utf-8")
            env = {}
            load_env([a, b], env)
            self.assertEqual(env["K"], "first")

    def test_search_places_never_include_the_venv(self):
        with tempfile.TemporaryDirectory() as d:
            files = candidate_files(Path(d) / "proj", Path(d) / "elsewhere")
            self.assertEqual([f.parent.name for f in files], ["proj", "elsewhere", Path(d).resolve().name])
            self.assertFalse(any(".venv" in str(f) for f in files))


if __name__ == "__main__":
    unittest.main()
