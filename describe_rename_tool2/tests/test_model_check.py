"""The page's "is the AI model ready?" light must work for a hosted API that wants a key (OpenAI and the like)."""
import json
import os
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from describe_lib.webui import App


class Fake(BaseHTTPRequestHandler):
    def do_GET(self):
        code, body = 200, {"data": [{"id": "gpt-4o-mini"}]}
        if self.server.want_key and self.headers.get("Authorization") != f"Bearer {self.server.want_key}":
            code, body = 401, {"error": "no key"}
        if self.path != "/v1/models":
            code, body = 404, {}
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class ModelCheck(unittest.TestCase):
    def serve(self, want_key):
        srv = HTTPServer(("127.0.0.1", 0), Fake)
        srv.want_key = want_key
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def check(self, **cfg):
        base = {"describer": "openai", "api_url": "", "api_key": "", "ollama_url": "http://127.0.0.1:9"}
        base.update(cfg)
        return App.check_model(lambda k: base[k])

    def test_the_key_is_sent_so_a_hosted_api_counts_as_ready(self):
        url = self.serve("sk-secret")
        out = self.check(api_url=url, api_key="sk-secret")
        self.assertTrue(out["ok"])
        self.assertEqual(out["models"], ["gpt-4o-mini"])

    def test_a_wrong_or_missing_key_says_so_instead_of_not_running(self):
        url = self.serve("sk-secret")
        for key in ("sk-wrong", ""):
            out = self.check(api_url=url, api_key=key)
            self.assertFalse(out["ok"])
            self.assertIn("rejected the API key", out["text"])

    def test_a_server_without_models_listing_still_counts_as_up(self):
        url = self.serve("").replace("/v1", "/other")             # 404 on /models: the server is there
        self.assertTrue(self.check(api_url=url)["ok"])

    def test_nothing_listening_is_still_not_running(self):
        out = self.check(api_url="http://127.0.0.1:9/v1")
        self.assertFalse(out["ok"])
        self.assertIn("no model server answered", out["text"])


class BehindAProxy(ModelCheck):
    """A proxy in HTTP_PROXY / Windows settings cannot reach 127.0.0.1; calls to this computer must skip it."""

    def setUp(self):
        env = {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9",
               "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ("NO_PROXY", "no_proxy"):
            os.environ.pop(k, None)

    def test_the_local_server_is_reached_straight_even_with_a_proxy_set(self):
        out = self.check(api_url=self.serve(""))
        self.assertTrue(out["ok"], out)

    def test_the_real_describer_also_skips_the_proxy(self):
        from describe_lib.describers import OpenAIDescriber
        d = OpenAIDescriber(self.serve(""), "", "p", 5, 512)
        d.preflight()
        self.assertEqual(d.model, "gpt-4o-mini")

    def test_auto_detection_skips_the_proxy(self):
        from types import SimpleNamespace
        from describe_lib.detect import detect_describer
        args = SimpleNamespace(api_url=self.serve(""), ollama_url="http://127.0.0.1:9")
        self.assertEqual(detect_describer(args), "openai")

    def test_the_page_says_why_when_nothing_answers(self):
        out = self.check(api_url="http://127.0.0.1:9/v1")
        self.assertIn("127.0.0.1:9/v1", out["text"])
        self.assertIn("nothing is listening", out["text"])

    def test_only_this_computer_is_exempt(self):
        from describe_lib.localnet import is_local
        for u in ("http://127.0.0.1:9931/v1", "http://localhost:8080/v1", "http://192.168.1.20:8080/v1"):
            self.assertTrue(is_local(u), u)
        for u in ("https://api.openai.com/v1", "https://www.googleapis.com/drive/v3"):
            self.assertFalse(is_local(u), u)


class StrictOpenAI(BaseHTTPRequestHandler):
    """Behaves like api.openai.com: needs the key, answers 400 to fields it does not know."""
    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer sk-test":
            return self._send(401, {"error": {"message": "Incorrect API key provided"}})
        self._send(200, {"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-5-mini"}]})

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer sk-test":
            return self._send(401, {"error": {"message": "Incorrect API key provided"}})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(body)
        for bad in ("chat_template_kwargs",):
            if bad in body:
                return self._send(400, {"error": {"message": f"Unrecognized request argument supplied: {bad}"}})
        if self.server.new_model and "max_tokens" in body:
            return self._send(400, {"error": {"message": "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead."}})
        if self.server.new_model and body.get("temperature") not in (None, 1):
            return self._send(400, {"error": {"message": "Unsupported value: 'temperature' does not support 0.2 with this model."}})
        self._send(200, {"choices": [{"message": {"content": "Two people stand by a table."}, "finish_reason": "stop"}]})

    def log_message(self, *a):
        pass


class HostedStyleApi(unittest.TestCase):
    def serve(self, new_model=False):
        srv = HTTPServer(("127.0.0.1", 0), StrictOpenAI)
        srv.seen, srv.new_model = [], new_model
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.srv = srv
        return f"http://127.0.0.1:{srv.server_address[1]}/v1"

    def describer(self, url, key="sk-test", model="gpt-4o-mini"):
        from describe_lib.describers import OpenAIDescriber
        d = OpenAIDescriber(url, model, "p", 10, 512, key, retries=0)
        d.context = ""
        return d

    def test_a_strict_server_that_refuses_unknown_fields_still_works(self):
        d = self.describer(self.serve())
        d.preflight()
        self.assertEqual(d.rewrite("hello"), "Two people stand by a table.")
        self.assertEqual(len(self.srv.seen), 2)                  # the 400 was answered by fixing the request, once

    def test_newer_models_that_want_max_completion_tokens_and_no_temperature(self):
        d = self.describer(self.serve(new_model=True), model="gpt-5-mini")
        d.preflight()
        self.assertEqual(d.rewrite("hello"), "Two people stand by a table.")

    def test_wrong_key_is_named_as_such_not_as_a_missing_server(self):
        from describe_lib.errors import DescribeError
        d = self.describer(self.serve(), key="sk-wrong")
        with self.assertRaises(DescribeError) as cm:
            d.preflight()
        self.assertIn("rejected the API key", str(cm.exception))

    def test_unreachable_messages_name_the_real_cause(self):
        from describe_lib.describers import unreachable
        import ssl, urllib.error
        out = unreachable("https://api.openai.com/v1", urllib.error.URLError(ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")))
        self.assertIn("secure connection", out)
        self.assertNotIn("llama-server", out)
        self.assertIn("llama-server", unreachable("http://127.0.0.1:9931/v1", urllib.error.URLError(ConnectionRefusedError("refused"))))


if __name__ == "__main__":
    unittest.main()
