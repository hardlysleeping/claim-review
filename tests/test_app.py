import base64
import http.client
import io
import json
import re
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pymupdf as mu
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai  # noqa: E402
import form  # noqa: E402
from server import AppConfig, make_server  # noqa: E402


def ssn_by_page(pdf_bytes):
    pages = []
    with mu.open(stream=pdf_bytes, filetype="pdf") as doc:
        for page in doc:
            digits = [
                w.field_value
                for w in page.widgets()
                if isinstance(w.field_value, str) and len(w.field_value) == 1 and w.field_value.isdigit()
            ]
            pages.append("".join(digits))
    return pages


def sample_jpeg(width=200, height=100):
    doc = mu.open()
    page = doc.new_page(width=width, height=height)
    page.draw_rect(mu.Rect(0, 0, width / 2, height / 2), color=(1, 0, 0), fill=(1, 0, 0))
    page.draw_rect(mu.Rect(width / 2, height / 2, width, height), color=(0, 0, 1), fill=(0, 0, 1))
    return page.get_pixmap(alpha=False).tobytes("jpeg", jpg_quality=90)


class MockAI(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr):
        super().__init__(addr, MockHandler)
        self.requests = []
        self.models = ["vision-test", "other-model"]
        self.extraction = {}
        self.key_policy = {
            "free_model_training_disabled": True,
            "paid_model_training_disabled": True,
            "zdr_required": {"anthropic": True, "google": True, "openai": True, "other": True, "xai": True},
        }


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, payload, code=200):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.server.requests.append(
            {"method": "GET", "path": self.path, "auth": self.headers.get("Authorization")}
        )
        if self.path == "/v1/models":
            items = [m if isinstance(m, dict) else {"id": m} for m in self.server.models]
            return self.reply({"object": "list", "data": items})
        if self.path == "/v1/key":
            if not self.headers.get("Authorization"):
                return self.reply({"error": {"message": "missing key"}}, 401)
            return self.reply({"data": {"data_policy": self.server.key_policy}})
        self.reply({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(size)
        body = json.loads(raw.decode("utf-8"))
        self.server.requests.append(
            {
                "method": "POST",
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "body": body,
            }
        )
        if self.path == "/v1/chat/completions":
            content = "```json\n" + json.dumps(self.server.extraction) + "\n```"
            return self.reply({"choices": [{"message": {"role": "assistant", "content": content}}]})
        self.reply({"error": {"message": "not found"}}, 404)


class Client:
    def __init__(self, port):
        self.port = port
        self.cookie = None

    def request(self, method, path, payload=None, headers=None, raw=None):
        hdrs = dict(headers or {})
        body = raw
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        if method == "POST":
            hdrs.setdefault("X-Review", "1")
        if self.cookie:
            hdrs.setdefault("Cookie", f"claim_sid={self.cookie}")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        conn.request(method, path, body=body, headers=hdrs)
        res = conn.getresponse()
        data = res.read()
        cookie = res.getheader("Set-Cookie")
        if cookie:
            match = re.search(r"claim_sid=([a-f0-9]{32})", cookie)
            if match:
                self.cookie = match.group(1)
        conn.close()
        return res.status, data, res

    def json(self, method, path, payload=None, headers=None, raw=None):
        status, data, res = self.request(method, path, payload, headers, raw)
        try:
            parsed = json.loads(data.decode("utf-8"))
        except Exception:
            parsed = data
        return status, parsed, res


class AITests(unittest.TestCase):
    def test_normalize_endpoint(self):
        self.assertEqual(ai.normalize_endpoint("http://localhost:1234"), "http://localhost:1234/v1")
        self.assertEqual(ai.normalize_endpoint("http://localhost:1234/v1/"), "http://localhost:1234/v1")
        self.assertEqual(
            ai.normalize_endpoint("http://localhost:1234/v1/chat/completions"),
            "http://localhost:1234/v1",
        )
        self.assertEqual(ai.normalize_endpoint("http://[::1]:8888/v1"), "http://[::1]:8888/v1")
        for bad in ("ftp://localhost/v1", "http://user:pass@localhost:1234/v1", "http://localhost:99999/v1"):
            with self.assertRaises(ai.AIError):
                ai.normalize_endpoint(bad)

    def test_remote_guard_requires_zdr_ack(self):
        config = ai.AIConfig()
        self.assertEqual(ai.endpoint_guard("http://localhost:1234/v1", config), "http://localhost:1234/v1")
        self.assertEqual(ai.endpoint_guard("http://127.0.0.1:1234/v1", config), "http://127.0.0.1:1234/v1")

        def public(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

        def private(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", 1234))]

        local = ai.AIConfig()
        self.assertEqual(ai.endpoint_guard("http://ai.local:1234/v1", local, resolver=private), "http://ai.local:1234/v1")
        # Public endpoints require the explicit ZDR acknowledgment even when remote is permitted.
        with self.assertRaises(ai.AIError) as ctx:
            ai.endpoint_guard("http://public.example:1234/v1", local, resolver=public)
        self.assertIn("Zero Data Retention", ctx.exception.message)
        self.assertEqual(
            ai.endpoint_guard("http://public.example:1234/v1", local, zdr_ack=True, resolver=public),
            "http://public.example:1234/v1",
        )
        # Cloud metadata is always blocked.
        with self.assertRaises(ai.AIError) as ctx:
            ai.endpoint_guard("http://169.254.169.254/latest", local, zdr_ack=True, resolver=public)
        self.assertIn("metadata", ctx.exception.message)
        # An operator can disable remote endpoints entirely.
        locked = ai.AIConfig(allow_remote=False)
        with self.assertRaises(ai.AIError) as ctx:
            ai.endpoint_guard("http://public.example:1234/v1", locked, zdr_ack=True, resolver=public)
        self.assertIn("ALLOW_REMOTE_AI=0", ctx.exception.message)
        with mock.patch.dict("os.environ", {"ALLOW_REMOTE_AI": "0"}):
            self.assertFalse(ai.AIConfig.from_env().allow_remote)
        with mock.patch.dict("os.environ", {"ALLOW_REMOTE_AI": "1"}):
            self.assertTrue(ai.AIConfig.from_env().allow_remote)
        self.assertEqual(
            [p["id"] for p in ai.AIConfig().public()["presets"]],
            ["lmstudio", "unsloth", "openrouter"],
        )
        self.assertEqual(
            [p["id"] for p in ai.AIConfig(allow_remote=False).public()["presets"]],
            ["lmstudio", "unsloth"],
        )

    def test_openrouter_enforces_zdr_and_checks_key_policy(self):
        def public(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.2.1", 443))]

        settings = {
            "endpoint": ai.OPENROUTER_ENDPOINT,
            "model": "vision/openrouter-test",
            "api_key": "sk-or-test",
            "zdr_ack": True,
        }
        response = {"choices": [{"message": {"content": '{"Text45":{"value":"Example Co"}}'}}]}
        with mock.patch.object(ai, "_request_json", return_value=response) as request:
            raw, _ = ai.analyze_page(
                settings, 3, sample_jpeg(), 0, form.fields, form.PAGE_KEYS[3],
                ai.AIConfig(), resolver=public,
            )
            self.assertEqual(raw, {"Text45": {"value": "Example Co"}})
            url = request.call_args.args[0]
            payload = request.call_args.args[2]
            self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
            self.assertEqual(payload["provider"], {"zdr": True, "data_collection": "deny"})
            self.assertEqual(request.call_args.args[1], "sk-or-test")
            self.assertNotIn('"id": "Social Security number"', payload["messages"][1]["content"][0]["text"])
        # Without the ZDR acknowledgment, no request is made.
        with mock.patch.object(ai, "_request_json") as request:
            with self.assertRaises(ai.AIError):
                ai.analyze_page(
                    {**settings, "zdr_ack": False}, 3, sample_jpeg(), 0, form.fields,
                    form.PAGE_KEYS[3], ai.AIConfig(), resolver=public,
                )
            request.assert_not_called()
        # Key policy inspection reports whether every model group requires ZDR.
        with mock.patch.object(ai, "_request_json", return_value={"data": {"data_policy": {
            "free_model_training_disabled": True, "paid_model_training_disabled": True,
            "zdr_required": {"anthropic": True, "google": True, "openai": True, "other": True, "xai": True},
        }}}):
            policy = ai.openrouter_key_policy(settings, ai.AIConfig(), resolver=public)
            self.assertTrue(policy["verified"])
            self.assertTrue(policy["all_groups_required"])
            self.assertTrue(policy["training_disabled"])
        with mock.patch.object(ai, "_request_json", return_value={"data": {"data_policy": {
            "free_model_training_disabled": False, "paid_model_training_disabled": False,
            "zdr_required": {"anthropic": False, "google": True, "openai": True, "other": True, "xai": True},
        }}}):
            policy = ai.openrouter_key_policy(settings, ai.AIConfig(), resolver=public)
            self.assertTrue(policy["verified"])
            self.assertFalse(policy["all_groups_required"])
            self.assertFalse(policy["training_disabled"])
        with mock.patch.object(ai, "_request_json"):
            policy = ai.openrouter_key_policy({**settings, "api_key": ""}, ai.AIConfig(), resolver=public)
            self.assertFalse(policy["verified"])
            self.assertIn("API key", policy["error"])
        # Model detection keeps vision-capable models when modalities are published.
        models_payload = {"data": [
            {"id": "vision-a", "architecture": {"input_modalities": ["text", "image"]}},
            {"id": "text-b", "architecture": {"input_modalities": ["text"]}},
            {"id": "plain-c"},
        ]}
        with mock.patch.object(ai, "_request_json", return_value=models_payload):
            models = ai.list_models({"endpoint": "http://127.0.0.1:1234/v1"}, ai.AIConfig())
            self.assertEqual(models, ["plain-c", "vision-a"])

    def test_parse_extraction(self):
        self.assertEqual(ai.parse_extraction('```json\n{"Text45":{"value":"Example"}}\n```'), {"Text45": {"value": "Example"}})
        self.assertEqual(ai.parse_extraction('Here: {"fields":{"Text45":{"value":"Example"}}} done'), {"Text45": {"value": "Example"}})
        with self.assertRaises(ai.AIError):
            ai.parse_extraction("not json")

    def test_apply_extraction_only_touches_old(self):
        data = {"Text45": {"now": "Current Co", "verified": True}}
        result = ai.apply_extraction(
            form.fields,
            data,
            form.PAGE_KEYS[3],
            {
                "Text45": {"value": "Example Co", "note": "handwritten"},
                "19.1.e Check Box": {"value": "Part-time"},
                "Social Security number": {"value": "123-45-6789"},
                "Text 179.1": {"value": "ignored page 7 field"},
                "not-a-field": "x",
            },
        )
        self.assertEqual(data["Text45"]["old"], "Example Co")
        self.assertEqual(data["Text45"]["now"], "Current Co")
        self.assertEqual(data["Text45"]["note"], "handwritten")
        self.assertIs(data["Text45"]["verified"], False)
        self.assertEqual(data["19.1.e Check Box"]["old"], "Part-time")
        self.assertNotIn("Social Security number", data)
        self.assertEqual(len(result["applied"]), 2)
        self.assertEqual(len(result["skipped"]), 3)
        reasons = {item["id"]: item["reason"] for item in result["skipped"]}
        self.assertEqual(reasons["Social Security number"], "Handled locally; never sent to AI")
        # Existing old answers stay unless overwrite is requested.
        data["Text45"]["old"] = "Earlier Co"
        result = ai.apply_extraction(form.fields, data, form.PAGE_KEYS[3], {"Text45": {"value": "Example Co"}})
        self.assertEqual(data["Text45"]["old"], "Earlier Co")
        self.assertEqual(result["applied"], [])
        self.assertEqual(result["skipped"][0]["reason"], "Already has a last-year answer")
        ai.apply_extraction(form.fields, data, form.PAGE_KEYS[3], {"Text45": {"value": "Example Co"}}, overwrite=True)
        self.assertEqual(data["Text45"]["old"], "Example Co")

    def test_prepare_image_rotates_clockwise(self):
        original = sample_jpeg()
        rotated = ai._prepare_image(original, 90)
        pix = mu.Pixmap(rotated)
        self.assertEqual((pix.width, pix.height), (100, 200))
        def pixel(x, y):
            idx = (y * pix.width + x) * pix.n
            return tuple(pix.samples[idx : idx + 3])
        red = pixel(85, 40)
        blue = pixel(15, 150)
        self.assertGreater(red[0], 200)
        self.assertGreater(blue[2], 200)

    def test_redactions_are_black_before_rotation(self):
        original = sample_jpeg()
        rect = [{"x": 0, "y": 0, "w": 0.5, "h": 0.5}]
        plain = mu.Pixmap(ai._prepare_image(original, 0, rect))
        def pixel(pix, x, y):
            idx = (y * pix.width + x) * pix.n
            return tuple(pix.samples[idx : idx + 3])
        self.assertEqual((plain.width, plain.height), (200, 100))
        self.assertLess(sum(pixel(plain, 30, 20)), 40)       # redacted red quadrant -> black
        self.assertGreater(sum(pixel(plain, 150, 20)), 650)  # white untouched
        rotated = mu.Pixmap(ai._prepare_image(original, 90, rect))
        self.assertEqual((rotated.width, rotated.height), (100, 200))
        self.assertLess(sum(pixel(rotated, 80, 40)), 40)     # redacted region moved to top-right
        self.assertGreater(sum(pixel(rotated, 20, 40)), 650) # white top-left
        self.assertGreater(pixel(rotated, 20, 160)[2], 200)  # blue bottom-left
        self.assertGreater(sum(pixel(rotated, 80, 160)), 650)  # white bottom-right

    def test_ai_prompt_excludes_ssn_fields(self):
        spec = ai.page_field_spec(form.fields, form.PAGE_KEYS[1])
        ids = [item["id"] for item in spec]
        self.assertNotIn("Social Security number", ids)
        self.assertNotIn("Other SSN 1", ids)
        self.assertNotIn("Other SSN 2", ids)
        prompt = ai.build_prompt(1, spec)
        self.assertNotIn('"id": "Social Security number"', prompt)


class PDFTests(unittest.TestCase):
    def test_pdf_fields_export_and_verify(self):
        self.assertEqual(len(form.fields), 340)
        self.assertEqual(len(form.order), 45)
        data = {
            "Text5": {"now": "Example"},
            "Text45": {"now": "Example Co"},
            "9. Check Box": {"now": "No"},
            "19.1.e Check Box": {"now": "Part-time"},
            "Social Security number": {"now": "123456789"},
        }
        blob, vals = form.pdf(data)
        form.verify(blob, vals)
        reader = PdfReader(io.BytesIO(blob))
        self.assertEqual(len(reader.pages), 12)
        self.assertEqual(reader.get_fields()["Text5"]["/V"], "Example")
        fax, fax_vals = form.pdf(data, fax=True)
        form.verify(fax, fax_vals)
        self.assertEqual(len(PdfReader(io.BytesIO(fax)).pages), 11)
        with mu.open(stream=blob, filetype="pdf") as doc:
            self.assertIn("Example", doc[0].get_text())
            self.assertIn("Example Co", doc[2].get_text())
        with mu.open(stream=fax, filetype="pdf") as doc:
            self.assertEqual(len(doc), 11)
            self.assertIn("Example", doc[0].get_text())


class AppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.mock = MockAI(("127.0.0.1", 0))
        cls.mock_thread = threading.Thread(target=cls.mock.serve_forever, daemon=True)
        cls.mock_thread.start()
        cls.mock_url = f"http://127.0.0.1:{cls.mock.server_address[1]}/v1"
        config = AppConfig(
            data_dir=Path(cls.tmp.name) / "data",
            ai=ai.AIConfig(default_endpoint=cls.mock_url, preset_host="127.0.0.1", timeout=10),
        )
        cls.server = make_server("127.0.0.1", 0, config)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.mock.shutdown()
        cls.mock.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        self.mock.requests.clear()
        self.mock.extraction = {}
        self.mock.models = ["vision-test", "other-model"]
        self.mock.key_policy = {
            "free_model_training_disabled": True,
            "paid_model_training_disabled": True,
            "zdr_required": {"anthropic": True, "google": True, "openai": True, "other": True, "xai": True},
        }

    def new_client(self):
        client = Client(self.port)
        status, state, res = client.json("GET", "/state")
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", res.getheader("Set-Cookie"))
        self.assertIn("SameSite=Strict", res.getheader("Set-Cookie"))
        self.assertTrue(client.cookie)
        return client, state

    def configure_ai(self, client, endpoint=None, model="vision-test", api_key=None):
        payload = {"endpoint": endpoint or self.mock_url, "model": model}
        if api_key is not None:
            payload["api_key"] = api_key
        status, data, _ = client.json("POST", "/api/ai/settings", payload)
        self.assertEqual(status, 200, data)
        return data

    def test_static_and_security_headers(self):
        status, body, res = Client(self.port).request("GET", "/")
        self.assertEqual(status, 200)
        csp = res.getheader("Content-Security-Policy")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("connect-src 'self'", csp)
        self.assertEqual(res.getheader("X-Frame-Options"), "DENY")
        self.assertIn(b"Local AI", body)
        self.assertIn(b"Zero Data Retention", body)
        status, js, _ = Client(self.port).request("GET", "/app.js")
        self.assertEqual(status, 200)
        self.assertNotIn(b"http://", js.replace(b"http://127.0.0.1", b""))
        status, fields, _ = Client(self.port).request("GET", "/fields.json")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(fields)), 340)

    def test_session_isolation_save_export_and_csrf(self):
        a, state_a = self.new_client()
        b, state_b = self.new_client()
        self.assertNotEqual(a.cookie, b.cookie)
        self.assertEqual(state_a["data"], {})
        self.assertEqual(state_b["data"], {})
        self.assertEqual(state_a["ssn"], "")
        self.assertIn("Enter your 9-digit", state_a["ssn_error"])
        # Missing CSRF header.
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {}}, headers={"X-Review": ""})
        self.assertEqual(status, 403)
        # Wrong origin.
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {}}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        # Unknown field and bad shape are refused.
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {"nope": {"now": "x"}}})
        self.assertEqual(status, 400)
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {"Text5": "not an object"}})
        self.assertEqual(status, 400)
        # SSN cannot be saved inside generic draft data; it lives in its local-only slot.
        status, _, _ = a.json(
            "POST", "/save",
            {"rev": 0, "data": {"Social Security number": {"now": "123456789"}}, "ssn": "123456789"},
        )
        self.assertEqual(status, 400)
        # Valid save with local SSN, stale revision.
        status, saved, _ = a.json(
            "POST", "/save", {"rev": 0, "data": {"Text5": {"now": "Sample"}}, "ssn": "123456789"}
        )
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["rev"], 1)
        self.assertEqual(saved["errors"], {})
        self.assertEqual(saved["ssn"], "123456789")
        self.assertEqual(saved["ssn_error"], "")
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {"Text5": {"now": "Stale"}}, "ssn": "123456789"})
        self.assertEqual(status, 409)
        # Page render.
        status, png, _ = a.request("GET", "/page/1?rev=1")
        self.assertEqual(status, 200)
        self.assertTrue(png.startswith(b"\x89PNG"))
        # Export and fax.
        status, pdf_bytes, res = a.request("POST", "/export", {"rev": 1})
        self.assertEqual(status, 200)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        pdf_reader = PdfReader(io.BytesIO(pdf_bytes))
        self.assertEqual(len(pdf_reader.pages), 12)
        self.assertEqual(ssn_by_page(pdf_bytes), ["123456789"] * 12)
        with mu.open(stream=pdf_bytes, filetype="pdf") as doc:
            self.assertIn("Sample", doc[0].get_text())
        status, fax_bytes, res = a.request("POST", "/fax", {"rev": 1})
        self.assertEqual(status, 200)
        self.assertEqual(len(PdfReader(io.BytesIO(fax_bytes)).pages), 11)
        self.assertEqual(ssn_by_page(fax_bytes), ["123456789"] * 11)
        self.assertIn("fax-draft.pdf", res.getheader("Content-Disposition"))
        # B's workspace is untouched and cannot export without its own SSN.
        status, state_b, _ = b.json("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(state_b["data"], {})
        self.assertEqual(state_b["ssn"], "")
        status, err, _ = b.json("POST", "/export", {"rev": 0})
        self.assertEqual(status, 400)
        self.assertIn("Social Security number", err["error"])
        # No session -> POST rejected.
        anon = Client(self.port)
        status, _, _ = anon.json("POST", "/save", {"rev": 0, "data": {}})
        self.assertEqual(status, 403)

    def test_ssn_gate_export_and_v02_migration(self):
        client, state = self.new_client()
        self.assertEqual(state["ssn"], "")
        # A draft can be saved without SSN, but export is blocked until 9 digits are entered.
        status, saved, _ = client.json("POST", "/save", {"rev": 0, "data": {"Text5": {"now": "Sample"}}})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["ssn"], "")
        self.assertIn("Enter your 9-digit", saved["ssn_error"])
        status, err, _ = client.json("POST", "/export", {"rev": 1})
        self.assertEqual(status, 400)
        self.assertIn("Social Security number", err["error"])
        # Invalid characters are refused; a formatted 9-digit SSN is stored as digits.
        status, err, _ = client.json("POST", "/save", {"rev": 1, "data": {"Text5": {"now": "Sample"}}, "ssn": "12345abc"})
        self.assertEqual(status, 400)
        status, saved, _ = client.json("POST", "/save", {"rev": 1, "data": {"Text5": {"now": "Sample"}}, "ssn": "123-45-6789"})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["ssn"], "123456789")
        self.assertEqual(saved["ssn_error"], "")
        status, state, _ = client.json("GET", "/state")
        self.assertEqual(state["ssn"], "123456789")
        self.assertNotIn("Social Security number", state["data"])
        status, pdf_bytes, _ = client.request("POST", "/export", {"rev": 2})
        self.assertEqual(status, 200)
        self.assertEqual(ssn_by_page(pdf_bytes), ["123456789"] * 12)
        # Partial SSN is saved but blocks export.
        status, saved, _ = client.json("POST", "/save", {"rev": 2, "data": {"Text5": {"now": "Sample"}}, "ssn": "123"})
        self.assertEqual(status, 200, saved)
        self.assertIn("9 digits", saved["ssn_error"])
        status, _, _ = client.request("POST", "/export", {"rev": 3})
        self.assertEqual(status, 400)
        # v0.2 drafts carrying SSN in draft data migrate into the local-only slot.
        old, _ = self.new_client()
        draft = Path(self.tmp.name, "data", "sessions", old.cookie, "draft.json")
        draft.write_text(json.dumps({
            "rev": 7,
            "data": {
                "Text5": {"now": "Sample"},
                "Social Security number": {"old": "111111111", "now": "987654321"},
            },
        }))
        status, state, _ = old.json("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["ssn"], "987654321")
        self.assertNotIn("Social Security number", state["data"])
        self.assertEqual(state["data"]["Text5"]["now"], "Sample")

    def test_no_ssn_photo_flag_allows_ai_without_redaction(self):
        client, _ = self.new_client()
        status, uploaded, _ = client.json(
            "POST", "/upload?name=page-01.jpg", raw=sample_jpeg(),
            headers={"Content-Type": "image/jpeg"},
        )
        self.assertEqual(status, 200, uploaded)
        photo_id = uploaded["photo"]["id"]
        status, saved, _ = client.json("POST", "/save", {"rev": 0, "data": {}, "ssn": "123456789"})
        self.assertEqual(status, 200, saved)
        self.configure_ai(client)
        status, err, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 1, "photo": photo_id, "page": 1}
        )
        self.assertEqual(status, 400)
        self.assertIn("Black out the SSN", err["error"])
        status, updated, _ = client.json(
            "POST", "/photos/update", {"id": photo_id, "no_ssn": True}
        )
        self.assertEqual(status, 200, updated)
        self.assertTrue(updated["photos"][0]["no_ssn"])
        self.mock.extraction = {"Text5": {"value": "Example"}}
        status, extracted, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 1, "photo": photo_id, "page": 1}
        )
        self.assertEqual(status, 200, extracted)
        self.assertEqual(extracted["rev"], 2)
        self.assertEqual(extracted["data"]["Text5"]["old"], "Example")

    def test_openrouter_settings_and_models_response_include_zdr(self):
        import server as server_module

        client, _ = self.new_client()
        endpoint = ai.OPENROUTER_ENDPOINT

        def fake_guard(value, config, zdr_ack=False, resolver=None):
            if not zdr_ack:
                raise ai.AIError("Confirm the remote-API and Zero Data Retention (ZDR) warning.", 400)
            return value

        policy = {
            "verified": True,
            "error": "",
            "zdr_required": {"anthropic": True, "google": True, "openai": True, "other": True, "xai": True},
            "all_groups_required": True,
            "training_disabled": True,
        }
        with mock.patch.object(server_module, "classify_endpoint", return_value=(endpoint, True)), \
                mock.patch.object(server_module, "endpoint_guard", side_effect=fake_guard), \
                mock.patch.object(server_module, "is_openrouter", return_value=True), \
                mock.patch.object(server_module, "list_models", return_value=["vision/model"]), \
                mock.patch.object(server_module, "openrouter_key_policy", return_value=policy):
            status, blocked, _ = client.json(
                "POST", "/api/ai/settings", {"endpoint": endpoint, "model": "vision/model", "api_key": "sk-or-test"}
            )
            self.assertEqual(status, 400)
            self.assertIn("Zero Data Retention", blocked["error"])
            status, saved, _ = client.json(
                "POST", "/api/ai/settings",
                {"endpoint": endpoint, "model": "vision/model", "api_key": "sk-or-test", "zdr_ack": True},
            )
            self.assertEqual(status, 200, saved)
            self.assertTrue(saved["settings"]["remote"])
            self.assertTrue(saved["settings"]["zdr_ack"])
            self.assertEqual(saved["settings"]["provider"], "openrouter")
            self.assertNotIn("sk-or-test", json.dumps(saved))
            status, models, _ = client.json("GET", "/api/ai/models")
            self.assertEqual(status, 200, models)
            self.assertEqual(models["models"], ["vision/model"])
            self.assertEqual(models["provider"], "openrouter")
            self.assertTrue(models["zdr"]["verified"])
            self.assertTrue(models["zdr"]["all_groups_required"])

    def test_upload_ai_settings_models_extract_and_reset(self):
        client, state = self.new_client()
        jpeg = sample_jpeg()
        status, uploaded, _ = client.json("POST", "/upload?name=page-03.jpg", raw=jpeg, headers={"Content-Type": "image/jpeg"})
        self.assertEqual(status, 200, uploaded)
        photo = uploaded["photo"]
        self.assertEqual(photo["page"], 3)
        self.assertEqual(uploaded["photos"][0]["id"], photo["id"])
        status, served, _ = client.request("GET", f"/photos/{photo['id']}.jpg")
        self.assertEqual(status, 200)
        self.assertEqual(served, jpeg)
        # Reject non-JPEG upload.
        status, _, _ = client.json("POST", "/upload?name=x.jpg", raw=b"not an image", headers={"Content-Type": "image/jpeg"})
        self.assertEqual(status, 400)
        # AI settings: key never returned; local endpoint needs no ZDR acknowledgment.
        self.assertEqual(state["ai"]["settings"]["endpoint"], self.mock_url)
        self.assertFalse(state["ai"]["settings"]["remote"])
        data = self.configure_ai(client, api_key="secret-test-key")
        self.assertTrue(data["settings"]["has_api_key"])
        self.assertNotIn("secret-test-key", json.dumps(data))
        raw_ai = Path(self.tmp.name, "data", "sessions", client.cookie, "ai.json").read_text()
        self.assertIn("secret-test-key", raw_ai)
        # A public endpoint is refused without the ZDR confirmation, accepted with it.
        status, blocked, _ = client.json("POST", "/api/ai/settings", {"endpoint": "http://8.8.8.8/v1", "model": "x"})
        self.assertEqual(status, 400)
        self.assertIn("Zero Data Retention", blocked["error"])
        self.assertEqual(self.mock.requests, [])
        status, remote_saved, _ = client.json(
            "POST", "/api/ai/settings", {"endpoint": "http://8.8.8.8/v1", "model": "x", "zdr_ack": True}
        )
        self.assertEqual(status, 200, remote_saved)
        self.assertTrue(remote_saved["settings"]["remote"])
        self.assertTrue(remote_saved["settings"]["zdr_ack"])
        self.assertEqual(remote_saved["settings"]["provider"], "remote")
        # Restore the local endpoint before talking to the mock server again.
        data = self.configure_ai(client, api_key=None)
        self.assertFalse(data["settings"]["remote"])
        self.assertTrue(data["settings"]["has_api_key"])
        # Models endpoint uses the stored key.
        status, models, _ = client.json("GET", "/api/ai/models")
        self.assertEqual(status, 200, models)
        self.assertEqual(models["models"], ["other-model", "vision-test"])
        self.assertEqual(models["provider"], "local")
        self.assertIsNone(models["zdr"])
        self.assertEqual(self.mock.requests[-1]["auth"], "Bearer secret-test-key")
        # AI transcription requires the local SSN before any inference request.
        status, err, _ = client.json("POST", "/api/ai/extract", {"rev": 0, "photo": photo["id"], "page": 3})
        self.assertEqual(status, 400)
        self.assertIn("Social Security number", err["error"])
        status, saved, _ = client.json("POST", "/save", {"rev": 0, "data": {}, "ssn": "123456789"})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["rev"], 1)
        # Photos also need an SSN blackout (or an explicit no-SSN mark) before AI.
        status, err, _ = client.json("POST", "/api/ai/extract", {"rev": 1, "photo": photo["id"], "page": 3})
        self.assertEqual(status, 400)
        self.assertIn("Black out the SSN", err["error"])
        self.assertEqual([r["path"] for r in self.mock.requests if r["path"] == "/v1/chat/completions"], [])
        redaction = {"x": 0, "y": 0, "w": 0.5, "h": 0.5}
        status, updated, _ = client.json(
            "POST", "/photos/update", {"id": photo["id"], "redactions": [redaction]}
        )
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["photos"][0]["redactions"], [redaction])
        self.assertFalse(updated["photos"][0]["no_ssn"])
        # Extraction: one text answer, one choice, one note-only, plus rejected SSN/invalid extras.
        self.mock.extraction = {
            "Text45": {"value": "Example Co", "note": "read from image"},
            "19.1.e Check Box": {"value": "Part-time"},
            "Text46": {"note": "partly illegible"},
            "Social Security number": {"value": "999-99-9999"},
            "Text 179.1": {"value": "wrong page"},
            "bogus": {"value": "x"},
        }
        status, extracted, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 1, "photo": photo["id"], "page": 3}
        )
        self.assertEqual(status, 200, extracted)
        self.assertEqual(extracted["rev"], 2)
        self.assertEqual(extracted["data"]["Text45"]["old"], "Example Co")
        self.assertEqual(extracted["data"]["19.1.e Check Box"]["old"], "Part-time")
        self.assertEqual(extracted["data"]["Text46"]["note"], "partly illegible")
        self.assertNotIn("now", extracted["data"]["Text45"])
        self.assertNotIn("Social Security number", extracted["data"])
        self.assertEqual(len(extracted["applied"]), 3)
        self.assertEqual(
            {x["id"] for x in extracted["skipped"]},
            {"Social Security number", "Text 179.1", "bogus"},
        )
        # Request shape: no SSN field in prompt, no typed SSN, and image redaction baked in.
        req = [r for r in self.mock.requests if r.get("path") == "/v1/chat/completions"][-1]
        self.assertEqual(req["auth"], "Bearer secret-test-key")
        self.assertEqual(req["body"]["model"], "vision-test")
        self.assertEqual(req["body"]["temperature"], 0)
        content = req["body"]["messages"][1]["content"]
        prompt = content[0]["text"]
        self.assertIn('"id": "Text45"', prompt)
        self.assertNotIn('"id": "Text5"', prompt)
        self.assertNotIn('"id": "Social Security number"', prompt)
        self.assertNotIn("123456789", prompt)
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        def pixel(pix, x, y):
            idx = (y * pix.width + x) * pix.n
            return tuple(pix.samples[idx : idx + 3])

        image = mu.Pixmap(base64.b64decode(content[1]["image_url"]["url"].split(",", 1)[1]))
        self.assertEqual((image.width, image.height), (200, 100))
        self.assertLess(sum(pixel(image, 30, 20)), 40)       # red top-left quadrant blacked out
        self.assertGreater(sum(pixel(image, 150, 20)), 650)  # white region untouched
        # Without overwrite, existing last-year answers are skipped and rev stays 2.
        status, again, _ = client.json("POST", "/api/ai/extract", {"rev": 2, "photo": photo["id"], "page": 3})
        self.assertEqual(status, 200, again)
        self.assertEqual(again["rev"], 2)
        self.assertEqual(again["applied"], [])
        reasons = {x["id"]: x["reason"] for x in again["skipped"]}
        self.assertEqual(reasons["Text45"], "Already has a last-year answer")
        # Rotate metadata and overwrite: redaction coordinates move with the image.
        status, updated, _ = client.json("POST", "/photos/update", {"id": photo["id"], "page": 3, "rotate": 90})
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["photos"][0]["rotate"], 90)
        self.assertEqual(updated["photos"][0]["redactions"], [redaction])
        status, rotated_extract, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 2, "photo": photo["id"], "page": 3, "overwrite": True}
        )
        self.assertEqual(status, 200, rotated_extract)
        self.assertEqual(rotated_extract["rev"], 3)
        req = [r for r in self.mock.requests if r.get("path") == "/v1/chat/completions"][-1]
        data_url = req["body"]["messages"][1]["content"][1]["image_url"]["url"]
        pix = mu.Pixmap(base64.b64decode(data_url.split(",", 1)[1]))
        self.assertEqual((pix.width, pix.height), (100, 200))
        self.assertLess(sum(pixel(pix, 80, 40)), 40)         # blackout moved to top-right
        self.assertGreater(pixel(pix, 20, 160)[2], 200)      # blue bottom-left intact
        # Dangling linked photo is rejected; valid link accepted then cleared by delete.
        status, _, _ = client.json("POST", "/save", {"rev": 3, "data": {"Text45": {"old": "Example Co", "photo": "deadbeef" * 3}}})
        self.assertEqual(status, 400)
        status, saved, _ = client.json("POST", "/save", {"rev": 3, "data": {"Text45": {"now": "Example Co", "photo": photo["id"]}}})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["rev"], 4)
        # Delete photo clears link and bumps revision.
        status, deleted, _ = client.json("POST", "/photos/delete", {"id": photo["id"]})
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["photos"], [])
        self.assertNotIn("photo", deleted["data"]["Text45"])
        self.assertEqual(deleted["rev"], 5)
        status, _, _ = client.request("GET", f"/photos/{photo['id']}.jpg")
        self.assertEqual(status, 404)
        # Reset clears draft + photos + SSN, keeps AI settings.
        status, reset, _ = client.json("POST", "/api/reset", {"confirm": "no"})
        self.assertEqual(status, 400)
        status, reset, _ = client.json("POST", "/api/reset", {"confirm": "clear"})
        self.assertEqual(status, 200, reset)
        self.assertEqual(reset["data"], {})
        self.assertEqual(reset["photos"], [])
        self.assertEqual(reset["ssn"], "")
        self.assertIn("Social Security number", reset["ssn_error"])
        self.assertTrue(reset["ai"]["settings"]["saved"])
        self.assertEqual(reset["ai"]["settings"]["model"], "vision-test")


if __name__ == "__main__":
    unittest.main()
