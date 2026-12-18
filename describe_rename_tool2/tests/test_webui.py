"""The browser page's server: who may talk to it, saving settings safely, people photos, and a whole run
(start -> approve with one photo unticked -> done) against the fake rclone and fake Drive."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

from describe_lib import webui
from tests.test_guided_flow import FAKE_RCLONE, FOLDER, FakeDrive

TOKEN = "test-token"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.cfg = self.root / "settings.toml"
        self.server, self.app = webui.make_server(self.cfg, 0, TOKEN)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.app.session.stop)

    def call(self, path, body=None, token=TOKEN, host=None, raw=None, method=None):
        headers = {"X-Token": token} if token is not None else {}
        if host:
            headers["Host"] = host
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if (r.headers["Content-Type"] or "").startswith("application/json") else payload)
        except urllib.error.HTTPError as exc:
            raw_body = exc.read()
            try:
                return exc.code, json.loads(raw_body or b"{}")
            except ValueError:
                return exc.code, raw_body


class Access(Base):
    def test_a_token_is_required(self):
        self.assertEqual(self.call("/api/state", token=None)[0], 403)
        self.assertEqual(self.call("/api/state", token="wrong")[0], 403)
        self.assertEqual(self.call("/api/state")[0], 200)

    def test_other_host_names_are_refused(self):                     # DNS rebinding
        self.assertEqual(self.call("/api/state", host="evil.example.com")[0], 403)

    def test_the_page_opens_with_the_token_in_the_address(self):
        code, page = self.call(f"/?t={TOKEN}", token=None)
        self.assertEqual(code, 200)
        self.assertIn(b"Photo describer", page)
        self.assertEqual(self.call("/?t=nope", token=None)[0], 403)

    def test_favicon_needs_no_token_and_a_stale_link_gets_a_readable_page(self):
        self.assertEqual(self.call("/favicon.ico", token=None)[0], 204)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)
        self.assertIn(b"expired", cm.exception.read())


class Settings(Base):
    FORM = {"settings": {"target": "both", "batch_size": 5, "short_style": "slim", "temperature": 0.2, "model": "",
                         "api_url": "http://localhost:8080/v1", "drive_remote": "Ddrive", "recursive": False},
            "folders": [{"id": "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz012345?usp=sharing",
                         "name": "Board", "event": "Board meeting", "note": "", "extra_context": "", "remote": ""}]}

    def test_save_writes_a_valid_file_that_a_real_run_reads(self):
        code, _ = self.call("/api/save", self.FORM)
        self.assertEqual(code, 200)
        from describe_lib.folders import load_config
        cfg = load_config(self.cfg)
        self.assertEqual(cfg.folders[0].id, "1AbCdEfGhIjKlMnOpQrStUvWxYz012345")      # the pasted link became the ID
        self.assertEqual(cfg.folders[0].event, "Board meeting")
        self.assertEqual((cfg.settings["target"], cfg.settings["drive_remote"]), ("both", "Ddrive"))
        self.assertNotIn("api_url", cfg.settings)                                      # a default is not written

    def test_keys_the_page_does_not_know_are_kept_and_the_old_file_is_backed_up(self):
        self.cfg.write_text('faces = "faces"\navoid_words = "mood"\ntarget = "name"\n[[folders]]\nid = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"\n')
        self.call("/api/save", self.FORM)
        self.assertEqual(self.call("/api/save", self.FORM)[0], 200)
        text = self.cfg.read_text()
        self.assertIn('faces = "faces"', text)
        self.assertIn('avoid_words = "mood"', text)
        self.assertIn('target = "both"', text)
        self.assertTrue(self.cfg.with_name("settings.toml.bak").is_file())

    def test_a_bad_folder_is_refused_and_the_file_is_untouched(self):
        self.cfg.write_text('target = "name"\n')
        bad = {**self.FORM, "folders": [{"id": "not an id", "name": "x"}]}
        code, body = self.call("/api/save", bad)
        self.assertEqual(code, 400)
        self.assertIn("error", body)
        self.assertEqual(self.cfg.read_text(), 'target = "name"\n')

    def test_text_editor_validates_settings_but_not_notes(self):
        (self.root / "context.md").write_text("old")
        self.cfg.write_text('target = "name"\n')
        self.assertEqual(self.call("/api/file", {"name": "settings.toml", "text": "target = = ="})[0], 400)
        self.assertEqual(self.cfg.read_text(), 'target = "name"\n')
        self.assertEqual(self.call("/api/file", {"name": "context.md", "text": "new facts"})[0], 200)
        self.assertEqual((self.root / "context.md").read_text(), "new facts")
        self.assertEqual(self.call("/api/file", {"name": "../secret.txt", "text": "x"})[0], 400)
        self.assertEqual(self.call("/api/file?name=..%2Fsecret.txt")[0], 400)


class People(Base):
    def test_add_upload_list_view_delete(self):
        self.assertEqual(self.call("/api/faces/person", {"name": "Leena"})[0], 200)
        self.assertEqual(self.call("/api/faces/upload?person=Leena&file=a.jpg", raw=b"\xff\xd8jpegbytes", method="POST")[0], 200)
        self.assertEqual(self.call("/api/faces/upload?person=Leena&file=a.jpg", raw=b"\xff\xd8more", method="POST")[0], 200)  # same name: kept both
        code, data = self.call("/api/faces")
        self.assertEqual([(p["name"], p["count"]) for p in data["people"]], [("Leena", 2)])
        code, img = self.call(f"/api/faces/img?person=Leena&file=a.jpg&t={TOKEN}", token=None)
        self.assertEqual((code, img), (200, b"\xff\xd8jpegbytes"))
        self.assertEqual(self.call("/api/faces/delete", {"person": "Leena", "file": "a.jpg"})[0], 200)
        self.assertEqual(self.call("/api/faces")[1]["people"][0]["count"], 1)
        self.assertEqual(self.call("/api/faces/delete", {"person": "Leena"})[0], 200)
        self.assertEqual(self.call("/api/faces")[1]["people"], [])

    def test_bad_names_and_files_are_refused(self):
        self.assertEqual(self.call("/api/faces/person", {"name": "../evil"})[0], 400)
        self.assertEqual(self.call("/api/faces/upload?person=..&file=a.jpg", raw=b"x", method="POST")[0], 400)
        self.call("/api/faces/person", {"name": "Leena"})
        self.assertEqual(self.call("/api/faces/upload?person=Leena&file=run.exe", raw=b"x", method="POST")[0], 400)
        self.assertEqual(self.call(f"/api/faces/img?person=Leena&file=..%2F..%2Fsettings.toml&t={TOKEN}", token=None)[0], 404)


@unittest.skipIf(os.name == "nt", "the fake rclone is a POSIX script")
class RunBase(Base):
    """Five photos in a fake Drive folder, a mock model, and helpers to follow a run through the page's API."""

    def setUp(self):
        super().setUp()
        (self.root / FOLDER).mkdir()
        for i in range(1, 6):
            (self.root / FOLDER / f"IMG_{i:04d}.jpg").write_text(f"image {i}")
        FakeDrive.store = str(self.root / ".desc.json")
        self.api = HTTPServer(("127.0.0.1", 0), FakeDrive)
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        os.chmod(FAKE_RCLONE, 0o755)
        self.cfg.write_text(f'describer = "mock"\nbatch_size = 5\nworkdir = "work"\nrclone = "{FAKE_RCLONE}"\ntarget = "both"\n'
                            f'[[folders]]\nid = "{FOLDER}"\nname = "Board"\nevent = "Board meeting"\n')
        patcher = mock.patch.dict(os.environ, {"FAKE_ROOT": str(self.root),
                                               "DESCRIBE_DRIVE_API_URL": f"http://127.0.0.1:{self.api.server_port}"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cursor, self.run_id, self.events = 0, 0, []

    def pump(self, until, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            _, r = self.call(f"/api/events?since={self.cursor}&run={self.run_id}")
            if r["run"] != self.run_id:
                self.run_id, self.cursor, self.events = r["run"], 0, []
            self.events += r["events"]
            self.cursor = r["next"]
            hit = until(self.events, r)
            if hit:
                return hit
            time.sleep(0.2)
        self.fail("timed out; events so far: " + json.dumps(self.events[-6:]))

    def kinds(self, kind):
        return [e for e in self.events if e["kind"] == kind]

    def jpgs(self):
        return sorted(p.name for p in (self.root / FOLDER).iterdir())


class WholeRun(RunBase):
    def test_review_untick_one_then_write_the_rest(self):
        self.assertEqual(self.call("/api/run", {"mode": "review"})[0], 200)
        ask = self.pump(lambda ev, r: next((e for e in ev if e["kind"] == "ask"), None))
        self.assertEqual(ask["count"], 5)
        names = [i["new_name"] for i in ask["items"]]
        self.assertTrue(all("board-meeting" in n for n in names), names)             # the event is in every proposed name
        self.assertEqual(self.jpgs()[0], "IMG_0001.jpg")                             # nothing written before approval
        skip = ask["items"][0]["key"]
        self.call("/api/answer", {"answer": "y", "reject": [skip]})
        self.pump(lambda ev, r: not r["running"])
        done = self.kinds("summary")[-1]
        self.assertEqual(done["errors"], 0)
        left = self.jpgs()
        self.assertIn("IMG_0001.jpg", left)                                          # the unticked one is untouched
        self.assertEqual(len([n for n in left if "board-meeting" in n]), 4)
        self.assertEqual(len(json.loads(Path(FakeDrive.store).read_text())), 4)      # 4 descriptions written
        # asking again must not offer the unticked photo again
        self.assertEqual(self.call("/api/run", {"mode": "review"})[0], 200)
        self.pump(lambda ev, r: not r["running"])
        self.assertEqual(self.kinds("ask"), [])
        self.assertIn("IMG_0001.jpg", self.jpgs())

    def test_stop_while_waiting_writes_nothing(self):
        self.call("/api/run", {"mode": "review"})
        self.pump(lambda ev, r: next((e for e in ev if e["kind"] == "ask"), None))
        self.call("/api/stop", {})
        self.pump(lambda ev, r: not r["running"])
        self.assertFalse([n for n in self.jpgs() if "board-meeting" in n])

    def test_only_one_run_at_a_time(self):
        self.call("/api/run", {"mode": "review"})
        self.pump(lambda ev, r: next((e for e in ev if e["kind"] == "ask"), None))
        self.assertEqual(self.call("/api/run", {"mode": "review"})[0], 400)

    def test_practice_run_changes_nothing(self):
        self.call("/api/run", {"mode": "preview"})
        self.pump(lambda ev, r: not r["running"])
        self.assertEqual(self.kinds("ask"), [])
        self.assertEqual(self.kinds("item")[0]["status"], "proposed")
        self.assertEqual(self.jpgs(), [f"IMG_000{i}.jpg" for i in range(1, 6)])


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(os.name == "nt", "the fake rclone is a POSIX script")
class DeadGoogleLogin(WholeRun):
    """Google stops accepting the saved login: the run must stop at once, keep everything for the next time, say what to
    do, and the page must be able to test the login and reconnect it."""

    def test_login_dies_in_the_middle_of_a_batch(self):
        with mock.patch.dict(os.environ, {"FAKE_AUTH_AFTER_MOVES": "2"}):
            self.assertEqual(self.call("/api/run", {"mode": "auto"})[0], 200)
            self.pump(lambda ev, r: not r["running"])
        expired = self.kinds("auth_expired")
        self.assertEqual(len(expired), 1)
        self.assertIn("rclone config reconnect", expired[0]["message"])
        summary = self.kinds("summary")[-1]
        self.assertIn("login expired", summary["stopped"])
        self.assertEqual(summary["errors"], 0)                          # not 3 more failed images: it stopped
        done = [n for n in self.jpgs() if "board-meeting" in n]
        self.assertEqual(len(done), 2)
        self.assertEqual(self.exit_code(), 4)
        # after reconnecting, the rest is picked up where it stopped
        (self.root / ".auth_fail").unlink(missing_ok=True)
        (self.root / ".moves").unlink(missing_ok=True)
        with mock.patch.dict(os.environ, {"FAKE_AUTH_AFTER_MOVES": ""}):
            self.call("/api/run", {"mode": "auto"})
            self.pump(lambda ev, r: not r["running"])
        self.assertEqual(len([n for n in self.jpgs() if "board-meeting" in n]), 5)

    def test_login_already_dead_at_the_start(self):
        (self.root / ".auth_fail").write_text("x")
        self.call("/api/run", {"mode": "auto"})
        self.pump(lambda ev, r: not r["running"])
        self.assertEqual(len(self.kinds("auth_expired")), 1)
        self.assertEqual(self.exit_code(), 4)
        self.assertEqual(self.jpgs(), [f"IMG_000{i}.jpg" for i in range(1, 6)])

    def exit_code(self):
        return self.kinds("exit")[-1]["code"]

    def test_the_page_can_test_and_reconnect_the_login(self):
        self.cfg.write_text(self.cfg.read_text().replace('target = "both"', 'target = "both"\ndrive_remote = "gdrive"'))
        self.assertEqual(self.call("/api/login_test")[1]["ok"], True)
        (self.root / ".auth_fail").write_text("x")
        res = self.call("/api/login_test")[1]
        self.assertEqual((res["ok"], res["expired"]), (False, True))
        self.assertEqual(self.call("/api/reconnect", {})[0], 200)
        end = time.time() + 20
        while time.time() < end:
            st = self.call("/api/reconnect_status")[1]
            if not st["running"]:
                break
            time.sleep(0.2)
        self.assertEqual(st["code"], 0)
        self.assertTrue(any("http://127.0.0.1:53682" in l for l in st["lines"]))     # the page shows the link
        self.assertTrue(self.call("/api/login_test")[1]["ok"])


class AuthWording(unittest.TestCase):
    def test_only_real_login_failures_count(self):
        from describe_lib.smart import is_auth_error
        self.assertTrue(is_auth_error('oauth2: cannot fetch token: 400 Bad Request {"error": "invalid_grant"}'))
        self.assertTrue(is_auth_error("Token has been expired or revoked."))
        self.assertFalse(is_auth_error("Failed to copyto: reconnect-party.jpg: object not found"))
        self.assertFalse(is_auth_error("googleapi: Error 404: File not found"))
        self.assertFalse(is_auth_error("dial tcp: connection refused"))
