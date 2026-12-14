"""Run from the project folder:   python -m unittest discover -s tests -t . -v"""
import hashlib
import tempfile
import unittest
from pathlib import Path

from describe_lib.cli import parse_args
from describe_lib.folders import ConfigError, extract_folder_id, load_config, resolve_targets as _resolve
from describe_lib.naming import pick_name
from describe_lib.smart import classify_error
from describe_lib.state import run_dir_for

A = "1AbCdEfGhIjKlMnOpQrStUvWxYz012345"
B = "1ZyXwVuTsRqPoNmLkJiHgFeDcBa987654"


def resolve_targets(args, script_dir):
    """The real function, with 'which Drive remote?' answered without running rclone."""
    return _resolve(args, script_dir, detect=lambda a: "gdrive")


def write_config(text: str) -> str:
    fh = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8")
    fh.write(text)
    fh.close()
    return fh.name


class FolderIds(unittest.TestCase):
    def test_bare_id_and_links(self):
        self.assertEqual(extract_folder_id(A), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/drive/folders/{A}?usp=sharing"), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/drive/u/1/folders/{A}"), A)
        self.assertEqual(extract_folder_id(f"https://drive.google.com/open?id={A}"), A)
        self.assertEqual(extract_folder_id("root"), "root")

    def test_rejects_non_ids(self):
        for bad in ("gdrive:Photos", "short", "has space in it 12345", ""):
            with self.assertRaises(ConfigError):
                extract_folder_id(bad)


class ConfigFile(unittest.TestCase):
    def test_valid(self):
        path = write_config(f'drive_remote="mydrive"\n[[folders]]\nid="{A}"\nname="Photos"\nrecursive=true\n'
                            f'[[folders]]\nid="https://drive.google.com/drive/folders/{B}"\nremote="other"\n')
        cfg = load_config(Path(path))
        remote, folders = cfg.settings["drive_remote"], cfg.folders
        self.assertEqual(remote, "mydrive")
        self.assertEqual([f.id for f in folders], [A, B])
        self.assertTrue(folders[0].recursive)
        self.assertEqual(folders[1].remote, "other")

    def test_errors_are_one_clear_message(self):
        cases = {
            "unknown key": f'[[folders]]\nid="{A}"\nnmae="x"\n',
            "no id": '[[folders]]\nname="x"\n',
            "duplicate": f'[[folders]]\nid="{A}"\n[[folders]]\nid="{A}"\n',
            "bad remote": f'drive_remote="gdrive:"\n[[folders]]\nid="{A}"\n',
            "recursive type": f'[[folders]]\nid="{A}"\nrecursive="yes"\n',
            "unknown top-level": 'folderz = []\n',
            "broken toml": "[[folders]\n",
        }
        for label, text in cases.items():
            with self.subTest(label), self.assertRaises(ConfigError):
                load_config(Path(write_config(text)))


class Targets(unittest.TestCase):
    def targets(self, argv):
        return resolve_targets(parse_args(argv), Path(tempfile.gettempdir()))

    def test_config_folders_all_run_by_default(self):
        cfg = write_config(f'[[folders]]\nid="{A}"\nname="Photos"\nrecursive=true\n[[folders]]\nid="{B}"\n')
        t = self.targets(["--config", cfg])
        self.assertEqual([x.remote for x in t], [f"gdrive,root_folder_id={A}:", f"gdrive,root_folder_id={B}:"])
        self.assertEqual([x.recursive for x in t], [True, False])
        self.assertEqual(t[0].label, "Photos")

    def test_flag_is_a_one_off_but_reuses_config_name(self):
        cfg = write_config(f'[[folders]]\nid="{A}"\nname="Photos"\n[[folders]]\nid="{B}"\n')
        t = self.targets(["--config", cfg, "--folder-id", A])
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0].label, "Photos")

    def test_flag_works_without_any_config(self):
        t = self.targets(["--folder-id", A, "--folder-id", A, "--drive-remote", "work", "-R"])
        self.assertEqual([x.remote for x in t], [f"work,root_folder_id={A}:"])   # duplicate collapsed
        self.assertTrue(t[0].recursive)

    def test_plain_rclone_path_unchanged(self):
        t = self.targets(["gdrive:Photos"])
        self.assertEqual((t[0].remote, t[0].folder_id), ("gdrive:Photos", ""))

    def test_empty_config_is_an_error(self):
        with self.assertRaises(ConfigError):
            self.targets(["--config", write_config('drive_remote="gdrive"\n')])


class Fixes(unittest.TestCase):
    def test_file_does_not_collide_with_its_own_name(self):
        taken = {("p", "golden.jpg"): "<existing>"}
        self.assertEqual(pick_name("p", "golden", ".jpg", taken, owner="k", own_name="golden.jpg"), "golden.jpg")
        # ...but another file holding that name still forces a suffix
        self.assertEqual(pick_name("p", "golden", ".jpg", taken, owner="k", own_name="other.jpg"), "golden-2.jpg")

    def test_plain_path_work_folder_name_is_unchanged(self):   # existing saved progress must keep being found
        base = "gdrive:Photos"
        self.assertEqual(run_dir_for(Path("w"), base).name, f"gdrive_Photos-{hashlib.sha1(base.encode()).hexdigest()[:8]}")

    def test_id_work_folder_name_is_readable(self):
        self.assertTrue(run_dir_for(Path("w"), f"gdrive,root_folder_id={A}:").name.startswith(f"gdrive_id_{A[:12]}-"))

    def test_permission_errors_show_googles_own_reason(self):
        raw = ("Failed to create file system: googleapi: Error 403: Request had insufficient authentication scopes., "
               "insufficientPermissions")
        msg, net = classify_error(raw, "x")
        self.assertIn("insufficient authentication scopes", msg)
        self.assertFalse(net)

    def test_bad_folder_id_message_but_network_errors_stay_network(self):
        msg, net = classify_error("couldn't find root directory ID: googleapi: Error 404: File not found: x., notFound", "x")
        self.assertIn("folder ID not found", msg)
        msg, net = classify_error(f'Failed to create file system for "gdrive,root_folder_id={A}:": dial tcp: lookup x: no such host', "x")
        self.assertTrue(net)
        self.assertNotIn("folder ID", msg)

    def test_only_proposed_requires_apply(self):
        with self.assertRaises(SystemExit):
            parse_args(["gdrive:P", "--only-proposed"])


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# --describer openai (llama.cpp llama-server & co), against a throwaway local server
# ---------------------------------------------------------------------------
import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from describe_lib.describers import OllamaDescriber, OpenAIDescriber, sniff_mime
from describe_lib.errors import DescribeError


class _Server(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200 if self.path == "/v1/models" else 404, {"data": []})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Server.seen.append((self.path, self.headers.get("Authorization"), payload))
        self._send(200, {"choices": [{"message": {"reasoning_content": "thinking...", "content": ' "A red kite over a beach." '}}]})


class OpenAIDescriberTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _Server)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_port}/v1"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_sends_prompt_and_image_and_reads_the_answer(self):
        from PIL import Image
        img = Path(tempfile.mkdtemp()) / "pic.png"
        Image.new("RGB", (40, 30), (255, 0, 0)).save(img)
        d = OpenAIDescriber(self.url, "", "Describe it.", 10, 1024, api_key="secret")
        d.preflight()
        self.assertEqual(d.describe(img), "A red kite over a beach.")   # quotes/space cleaned, reasoning ignored
        path, auth, payload = _Server.seen[-1]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer secret"))
        parts = payload["messages"][0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "Describe it."})
        url = parts[1]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))      # Pillow re-encodes as JPEG
        self.assertEqual(base64.b64decode(url.split(",", 1)[1])[:3], b"\xff\xd8\xff")

    def test_server_down_is_one_clear_error(self):
        with self.assertRaises(DescribeError) as ctx:
            OpenAIDescriber("http://127.0.0.1:9/v1", "", "p", 5, 1024).preflight()
        self.assertIn("llama-server", str(ctx.exception))

    def test_mime_sniffing(self):
        self.assertEqual(sniff_mime(b"\x89PNG\r\n\x1a\n...."), "image/png")
        self.assertEqual(sniff_mime(b"RIFF\0\0\0\0WEBPVP8 "), "image/webp")
        self.assertEqual(sniff_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")


class _StrictServer(BaseHTTPRequestHandler):
    """Like a server that rejects model names it does not know (what the user's llama-server did)."""
    models = ["gemma-4-E2B-it-Q4_K_M.gguf"]
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(200, {"data": [{"id": m} for m in self.models]})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _StrictServer.seen.append(payload["model"])
        if payload["model"] not in self.models:
            self._send(400, {"error": {"message": f"model '{payload['model']}' not found"}})
        else:
            self._send(200, {"choices": [{"message": {"content": "A red square."}}]})


class ServerModelName(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _StrictServer)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_port}/v1"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _img(self):
        from PIL import Image
        img = Path(tempfile.mkdtemp()) / "p.png"
        Image.new("RGB", (20, 20), (255, 0, 0)).save(img)
        return img

    def test_unset_model_uses_the_name_the_server_offers(self):
        d = OpenAIDescriber(self.url, "", "Describe it.", 10, 1024)
        d.preflight()
        self.assertEqual(d.model, "gemma-4-E2B-it-Q4_K_M.gguf")
        self.assertEqual(d.describe(self._img()), "A red square.")

    def test_wrong_model_name_is_caught_once_and_lists_the_real_one(self):
        d = OpenAIDescriber(self.url, "typo-model", "p", 10, 1024)
        with self.assertRaises(DescribeError) as ctx:
            d.preflight()
        self.assertIn("gemma-4-E2B-it-Q4_K_M.gguf", str(ctx.exception))


class _ThinkingServer(BaseHTTPRequestHandler):
    seen = []
    reply = {}

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = b'{"data": []}'
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        _ThinkingServer.seen.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        body = json.dumps(_ThinkingServer.reply).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)


class ThinkingAndTemperature(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _ThinkingServer)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_port}/v1"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _img(self):
        from PIL import Image
        img = Path(tempfile.mkdtemp()) / "p.png"
        Image.new("RGB", (20, 20)).save(img)
        return img

    def test_thinking_is_off_and_temperature_is_sent_by_default(self):
        _ThinkingServer.reply = {"choices": [{"message": {"content": "Two men sit on a sofa."}}]}
        OpenAIDescriber(self.url, "m", "p", 10, 1024, temperature=0.2).describe(self._img())
        payload = _ThinkingServer.seen[-1]
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(payload["temperature"], 0.2)

    def test_thinking_can_be_switched_on_and_temperature_changed(self):
        _ThinkingServer.reply = {"choices": [{"message": {"content": "A bottle."}}]}
        OpenAIDescriber(self.url, "m", "p", 10, 1024, temperature=0.7, thinking=True).describe(self._img())
        payload = _ThinkingServer.seen[-1]
        self.assertNotIn("chat_template_kwargs", payload)
        self.assertEqual(payload["temperature"], 0.7)

    def test_inline_thoughts_never_reach_the_description(self):
        from describe_lib.describers import clean_description
        self.assertEqual(clean_description("<think>hmm, a man?</think> Two men sit.\n"), "Two men sit.")
        self.assertEqual(clean_description("Two men sit. <think>and then I wonder"), "Two men sit.")

    def test_a_model_that_only_thinks_gets_a_clear_message(self):
        _ThinkingServer.reply = {"choices": [{"message": {"content": "", "reasoning_content": "Let me look..."},
                                              "finish_reason": "length"}]}
        with self.assertRaises(DescribeError) as ctx:
            OpenAIDescriber(self.url, "m", "p", 10, 1024, retries=0).describe(self._img())
        self.assertIn("reasoning-budget", str(ctx.exception))

    def test_ollama_gets_think_false(self):
        sent = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                sent.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = b'{"response": "A bottle."}'
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            OllamaDescriber(f"http://127.0.0.1:{httpd.server_port}", "m", "p", 10, 1024, temperature=0.1).describe(self._img())
        finally:
            httpd.shutdown(); httpd.server_close()
        self.assertIs(sent["think"], False)
        self.assertEqual(sent["options"]["temperature"], 0.1)


# ---------------------------------------------------------------------------
# --context-file: your own requirements/terms reach the model
# ---------------------------------------------------------------------------
import sys

from describe_lib.describers import CommandDescriber, compose_prompt
from describe_lib.folders import build_context, read_context


class ContextFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = HTTPServer(("127.0.0.1", 0), _Server)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_port}/v1"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_compose_puts_context_before_the_task(self):
        out = compose_prompt('"nani\'s house" = the grey house', "Describe it.")
        self.assertLess(out.index("nani"), out.index("Describe it."))
        self.assertEqual(compose_prompt("", "Describe it."), "Describe it.")

    def test_reaches_openai_servers(self):
        from PIL import Image
        img = Path(tempfile.mkdtemp()) / "p.jpg"
        Image.new("RGB", (20, 20)).save(img)
        _Server.seen.clear()
        d = OpenAIDescriber(self.url, "", "Describe it.", 10, 1024)
        d.context = "Say 'rangoli' for floor patterns."
        d.describe(img)
        text = _Server.seen[-1][2]["messages"][0]["content"][0]["text"]
        self.assertIn("rangoli", text)
        self.assertTrue(text.endswith("Describe it."))

    def test_reaches_ollama(self):
        sent = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                sent.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                body = b'{"response": "ok"}'
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

        httpd = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            from PIL import Image
            img = Path(tempfile.mkdtemp()) / "p.jpg"
            Image.new("RGB", (20, 20)).save(img)
            d = OllamaDescriber(f"http://127.0.0.1:{httpd.server_port}", "m", "Describe it.", 10, 1024)
            d.context = "pooja room = prayer corner"
            d.describe(img)
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertIn("pooja room", sent["prompt"])

    def test_reaches_command_describers_through_the_environment(self):
        script = Path(tempfile.mkdtemp()) / "echo_ctx.py"
        script.write_text("import os,sys; print('ctx=' + os.environ['DESCRIBE_CONTEXT'])")
        d = CommandDescriber(f"{sys.executable} {script} {{image}}", 20)
        d.context = "hello terms"
        self.assertEqual(d.describe(Path("x.jpg")), "ctx=hello terms")

    def test_missing_or_empty_file_is_an_error_not_silent(self):
        with self.assertRaises(ConfigError):
            read_context("/no/such/file.md")
        with self.assertRaises(ConfigError):
            read_context(write_config("   \n"))
        self.assertEqual(read_context(""), "")
        self.assertEqual(read_context(write_config("<!-- a note to myself -->\nUse 'rangoli'.\n<!-- another\nspanning lines -->")),
                         "Use 'rangoli'.")
        with self.assertRaises(ConfigError):   # a file that is only comments counts as empty
            read_context(write_config("<!-- nothing here -->"))

    def test_two_layers_base_always_then_extras_added_on_top(self):
        d = Path(tempfile.mkdtemp())
        (d / "rules.md").write_text("Use the word rangoli.")
        (d / "jaipur.md").write_text("Photos are from a Jaipur wedding.")
        cfg = d / "folders.toml"
        cfg.write_text(f'context_file="rules.md"\n[[folders]]\nid="{A}"\nextra_context="jaipur.md"\nnote="Bride is in red."\n'
                       f'[[folders]]\nid="{B}"\n')
        t = resolve_targets(parse_args(["--config", str(cfg), "--note", "Taken in February."]), d)
        text, parts = build_context(t[0])
        self.assertEqual(parts, ["rules.md", "jaipur.md", "2 notes"])
        for piece in ("GENERAL RULES", "rangoli", "EXTRA INFORMATION", "Jaipur wedding", "Bride is in red.", "February"):
            self.assertIn(piece, text)
        self.assertLess(text.index("rangoli"), text.index("Jaipur wedding"))   # layer 1 first
        self.assertLess(text.index("Bride"), text.index("February"))            # folder note before command-line note
        text2, parts2 = build_context(t[1])                                     # folder without extras: base + the --note
        self.assertNotIn("Jaipur", text2)
        self.assertEqual(parts2, ["rules.md", "1 note"])

    def test_command_line_base_replaces_config_base_but_extras_still_add(self):
        d = Path(tempfile.mkdtemp())
        (d / "config-rules.md").write_text("config rules")
        (d / "cli-rules.md").write_text("cli rules")
        cfg = d / "folders.toml"
        cfg.write_text(f'context_file="config-rules.md"\n[[folders]]\nid="{A}"\nnote="folder fact"\n')
        t = resolve_targets(parse_args(["--config", str(cfg), "--context-file", str(d / "cli-rules.md")]), d)
        text, _ = build_context(t[0])
        self.assertIn("cli rules", text)
        self.assertNotIn("config rules", text)
        self.assertIn("folder fact", text)

    def test_extras_alone_and_nothing_at_all(self):
        t = resolve_targets(parse_args(["gdrive:P", "--note", "Beach day."]), Path(tempfile.gettempdir()))
        text, parts = build_context(t[0])
        self.assertIn("INFORMATION ABOUT THESE PHOTOS", text)
        self.assertNotIn("GENERAL RULES", text)
        self.assertEqual(build_context(resolve_targets(parse_args(["gdrive:P"]), Path("."))[0]), ("", []))

    def test_old_per_folder_context_file_key_now_says_what_is_allowed(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(Path(write_config(f'[[folders]]\nid="{A}"\ncontext_file="x.md"\n')))
        self.assertIn("extra_context", str(ctx.exception))
