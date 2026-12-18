"""The whole one-command flow, against a fake rclone and a fake Drive API (no Google, no model).
POSIX only: the fake rclone is a script."""
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from describe_lib import runner
from describe_lib.cli import parse_args

FAKE_RCLONE = Path(__file__).resolve().parent / "fakes" / "rclone"
FOLDER = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"


class FakeDrive(BaseHTTPRequestHandler):
    store = None   # path of the descriptions json, shared with the fake rclone

    def log_message(self, *a):
        pass

    def _fid(self):
        return re.search(r"/files/([^?]+)", self.path).group(1)

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _load(self):
        return json.loads(Path(self.store).read_text()) if Path(self.store).exists() else {}

    def do_GET(self):
        self._send({"description": self._load().get(self._fid(), "")})

    def do_PATCH(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        data = self._load()
        data[self._fid()] = body.get("description", "")
        Path(self.store).write_text(json.dumps(data))
        self._send({"id": self._fid()})


@unittest.skipIf(os.name == "nt", "the fake rclone is a POSIX script")
class GuidedFlow(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        (self.root / FOLDER).mkdir()
        for i in range(1, 6):                                   # five images
            (self.root / FOLDER / f"IMG_{i:04d}.jpg").write_text(f"image {i}")
        (self.root / FOLDER / "notes.txt").write_text("not an image")
        FakeDrive.store = str(self.root / ".desc.json")
        self.api = HTTPServer(("127.0.0.1", 0), FakeDrive)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        os.chmod(FAKE_RCLONE, 0o755)
        self.settings = self.root / "settings.toml"
        self.settings.write_text(f'describer = "mock"\nbatch_size = 2\nworkdir = "work"\nrclone = "{FAKE_RCLONE}"\n'
                                 f'[[folders]]\nid = "{FOLDER}"\nname = "Test photos"\n')
        patcher = mock.patch.dict(os.environ, {"FAKE_ROOT": str(self.root)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def go(self, *argv, answers=(), tty=True):
        """Run the tool like a user would; returns (exit code, how many times it asked)."""
        args = parse_args(["--config", str(self.settings), "--drive-api-url", f"http://127.0.0.1:{self.api.server_port}",
                           "-q", *argv])
        asked = []

        def fake_input(prompt=""):
            asked.append(prompt)
            return next(answer_iter)

        answer_iter = iter(answers)
        with mock.patch.object(runner, "interactive", return_value=tty), \
                mock.patch("builtins.input", fake_input), \
                mock.patch("sys.stdin.isatty", return_value=tty):
            code = runner.run(args)
        return code, len(asked)

    def written(self):
        path = self.root / ".desc.json"
        return len(json.loads(path.read_text())) if path.exists() else 0

    def test_asks_per_batch_and_stop_leaves_the_rest_unwritten(self):
        code, asked = self.go(answers=["y", "n"])
        self.assertEqual((code, asked), (0, 2))
        self.assertEqual(self.written(), 2)            # batch 1 approved; batch 2 was shown but declined

    def test_run_again_just_continues(self):
        self.go(answers=["y", "n"])
        code, asked = self.go(answers=["a"])           # 'a' = yes to all the rest
        self.assertEqual((code, asked), (0, 1))
        self.assertEqual(self.written(), 5)
        code, asked = self.go(answers=[])              # nothing left: no questions at all
        self.assertEqual((code, asked), (0, 0))
        self.assertEqual(self.written(), 5)

    def test_yes_flag_asks_nothing_and_finishes_the_folder(self):
        code, asked = self.go("--yes", tty=False)
        self.assertEqual((code, asked), (0, 0))
        self.assertEqual(self.written(), 5)

    def test_dry_run_and_non_terminal_never_write(self):
        self.go("--dry-run")
        self.assertEqual(self.written(), 0)
        self.go(tty=False)                             # no terminal, no --yes: preview only
        self.assertEqual(self.written(), 0)

    def test_existing_human_descriptions_are_never_overwritten(self):
        listing = subprocess.run([str(FAKE_RCLONE), "lsjson", "--files-only", f"gdrive,root_folder_id={FOLDER}:"],
                                 capture_output=True, text=True, check=True).stdout
        first = json.loads(listing)[0]
        Path(FakeDrive.store).write_text(json.dumps({first["ID"]: "written by a human"}))
        self.go("--yes", tty=False)
        data = json.loads(Path(FakeDrive.store).read_text())
        self.assertEqual(data[first["ID"]], "written by a human")
        self.assertEqual(len(data), 5)                 # the other four were written

    def test_rename_target_end_to_end(self):
        code, _ = self.go("--yes", "--target", "name", tty=False)
        self.assertEqual(code, 0)
        left = sorted(p.name for p in (self.root / FOLDER).iterdir())
        self.assertNotIn("IMG_0001.jpg", left)         # renamed after their (mock) descriptions
        self.assertIn("notes.txt", left)               # not an image: untouched
        self.assertEqual(len(left), 6)

    def test_both_target_end_to_end_writes_descriptions_and_renames(self):
        code, _ = self.go("--yes", "--target", "both", tty=False)
        self.assertEqual(code, 0)
        self.assertEqual(self.written(), 5)            # every image got its description ...
        left = sorted(p.name for p in (self.root / FOLDER).iterdir())
        self.assertFalse([n for n in left if n.startswith("IMG_")])    # ... and a new name
        self.assertIn("notes.txt", left)
        self.assertEqual(len(left), 6)
        code, asked = self.go("--yes", "--target", "both", tty=False)  # run again: nothing left to do
        self.assertEqual((code, asked), (0, 0))

    def test_folder_event_reaches_the_description_and_the_file_name(self):
        self.settings.write_text(self.settings.read_text() + 'event = "Australia family trip"\n')
        code, _ = self.go("--yes", "--target", "both", tty=False)
        self.assertEqual(code, 0)
        left = sorted(p.name for p in (self.root / FOLDER).iterdir() if p.suffix == ".jpg")
        self.assertEqual(len(left), 5)
        self.assertTrue(all("australia-family-trip" in n for n in left), left)   # ... in every new file name
        texts = list(json.loads((self.root / ".desc.json").read_text()).values())
        self.assertTrue(all("Australia family trip" in t for t in texts), texts)  # ... and in every description

    def test_event_from_the_command_line(self):
        code, _ = self.go("--yes", "--target", "both", "--event", "Disneyland trip", tty=False)
        self.assertEqual(code, 0)
        self.assertTrue(all("disneyland-trip" in p.name for p in (self.root / FOLDER).iterdir() if p.suffix == ".jpg"))


if __name__ == "__main__":
    unittest.main()
