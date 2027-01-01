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

import pymupdf as mu
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai  # noqa: E402
import form  # noqa: E402
from server import AppConfig, make_server  # noqa: E402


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
            return self.reply({"object": "list", "data": [{"id": m} for m in self.server.models]})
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

    def test_local_only_guard(self):
        config = ai.AIConfig()
        self.assertEqual(ai.endpoint_guard("http://localhost:1234/v1", config), "http://localhost:1234/v1")
        self.assertEqual(ai.endpoint_guard("http://127.0.0.1:1234/v1", config), "http://127.0.0.1:1234/v1")

        def public(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]

        def private(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.12", 1234))]

        self.assertEqual(ai.endpoint_guard("http://ai.local:1234/v1", config, resolver=private), "http://ai.local:1234/v1")
        with self.assertRaises(ai.AIError):
            ai.endpoint_guard("http://public.example:1234/v1", config, resolver=public)
        with self.assertRaises(ai.AIError):
            ai.endpoint_guard("http://169.254.169.254/latest", config, resolver=public)
        with self.assertRaises(ai.AIError):
            ai.endpoint_guard("http://8.8.8.8/v1", config)
        self.assertEqual(
            ai.endpoint_guard("http://public.example:1234/v1", ai.AIConfig(allow_remote=True), resolver=public),
            "http://public.example:1234/v1",
        )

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
        self.assertEqual(data["Social Security number"]["old"], "123456789")
        self.assertEqual(len(result["applied"]), 3)
        self.assertEqual(len(result["skipped"]), 2)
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
        # Valid save, stale revision.
        status, saved, _ = a.json("POST", "/save", {"rev": 0, "data": {"Text5": {"now": "Sample"}}})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["rev"], 1)
        self.assertEqual(saved["errors"], {})
        status, _, _ = a.json("POST", "/save", {"rev": 0, "data": {"Text5": {"now": "Stale"}}})
        self.assertEqual(status, 409)
        # Page render.
        status, png, _ = a.request("GET", "/page/1?rev=1")
        self.assertEqual(status, 200)
        self.assertTrue(png.startswith(b"\x89PNG"))
        # Export and fax.
        status, pdf_bytes, res = a.request("POST", "/export", {"rev": 1})
        self.assertEqual(status, 200)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))
        self.assertEqual(len(PdfReader(io.BytesIO(pdf_bytes)).pages), 12)
        with mu.open(stream=pdf_bytes, filetype="pdf") as doc:
            self.assertIn("Sample", doc[0].get_text())
        status, fax_bytes, res = a.request("POST", "/fax", {"rev": 1})
        self.assertEqual(status, 200)
        self.assertEqual(len(PdfReader(io.BytesIO(fax_bytes)).pages), 11)
        self.assertIn("fax-draft.pdf", res.getheader("Content-Disposition"))
        # B's workspace is untouched.
        status, state_b, _ = b.json("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(state_b["data"], {})
        status, _, _ = b.request("POST", "/export", {"rev": 0})
        self.assertEqual(status, 200)
        # No session -> POST rejected.
        anon = Client(self.port)
        status, _, _ = anon.json("POST", "/save", {"rev": 0, "data": {}})
        self.assertEqual(status, 403)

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
        # AI settings: key never returned, remote blocked.
        self.assertEqual(state["ai"]["settings"]["endpoint"], self.mock_url)
        data = self.configure_ai(client, api_key="secret-test-key")
        self.assertTrue(data["settings"]["has_api_key"])
        self.assertNotIn("secret-test-key", json.dumps(data))
        raw_ai = Path(self.tmp.name, "data", "sessions", client.cookie, "ai.json").read_text()
        self.assertIn("secret-test-key", raw_ai)
        status, blocked, _ = client.json("POST", "/api/ai/settings", {"endpoint": "http://8.8.8.8/v1", "model": "x"})
        self.assertEqual(status, 400)
        self.assertIn("Blocked non-local", blocked["error"])
        self.assertEqual(self.mock.requests, [])
        # Models endpoint uses the stored key.
        status, models, _ = client.json("GET", "/api/ai/models")
        self.assertEqual(status, 200, models)
        self.assertEqual(models["models"], ["other-model", "vision-test"])
        self.assertEqual(self.mock.requests[-1]["auth"], "Bearer secret-test-key")
        # Extraction: one text answer, one choice, one note-only, one invalid extra.
        self.mock.extraction = {
            "Text45": {"value": "Example Co", "note": "read from image"},
            "19.1.e Check Box": {"value": "Part-time"},
            "Text46": {"note": "partly illegible"},
            "Text 179.1": {"value": "wrong page"},
            "bogus": {"value": "x"},
        }
        status, extracted, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 0, "photo": photo["id"], "page": 3}
        )
        self.assertEqual(status, 200, extracted)
        self.assertEqual(extracted["rev"], 1)
        self.assertEqual(extracted["data"]["Text45"]["old"], "Example Co")
        self.assertEqual(extracted["data"]["19.1.e Check Box"]["old"], "Part-time")
        self.assertEqual(extracted["data"]["Text46"]["note"], "partly illegible")
        self.assertNotIn("now", extracted["data"]["Text45"])
        self.assertEqual(len(extracted["applied"]), 3)
        self.assertEqual({x["id"] for x in extracted["skipped"]}, {"Text 179.1", "bogus"})
        # Request shape and prompt contents.
        req = [r for r in self.mock.requests if r.get("path") == "/v1/chat/completions"][-1]
        self.assertEqual(req["auth"], "Bearer secret-test-key")
        self.assertEqual(req["body"]["model"], "vision-test")
        self.assertEqual(req["body"]["temperature"], 0)
        content = req["body"]["messages"][1]["content"]
        self.assertIn('"id": "Text45"', content[0]["text"])
        self.assertNotIn('"id": "Text5"', content[0]["text"])
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        # Without overwrite, existing last-year answers are skipped and rev stays.
        status, again, _ = client.json("POST", "/api/ai/extract", {"rev": 1, "photo": photo["id"], "page": 3})
        self.assertEqual(status, 200, again)
        self.assertEqual(again["rev"], 1)
        self.assertEqual(again["applied"], [])
        reasons = {x["id"]: x["reason"] for x in again["skipped"]}
        self.assertEqual(reasons["Text45"], "Already has a last-year answer")
        # Rotate metadata and overwrite, proving the server sends rotated image data.
        status, updated, _ = client.json("POST", "/photos/update", {"id": photo["id"], "page": 3, "rotate": 90})
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["photos"][0]["rotate"], 90)
        status, rotated_extract, _ = client.json(
            "POST", "/api/ai/extract", {"rev": 1, "photo": photo["id"], "page": 3, "overwrite": True}
        )
        self.assertEqual(status, 200, rotated_extract)
        self.assertEqual(rotated_extract["rev"], 2)
        req = [r for r in self.mock.requests if r.get("path") == "/v1/chat/completions"][-1]
        data_url = req["body"]["messages"][1]["content"][1]["image_url"]["url"]
        pix = mu.Pixmap(base64.b64decode(data_url.split(",", 1)[1]))
        self.assertLess(pix.width, pix.height)
        # Dangling linked photo is rejected; valid link accepted then cleared by delete.
        status, _, _ = client.json("POST", "/save", {"rev": 2, "data": {"Text45": {"old": "Example Co", "photo": "deadbeef" * 3}}})
        self.assertEqual(status, 400)
        status, saved, _ = client.json("POST", "/save", {"rev": 2, "data": {"Text45": {"now": "Example Co", "photo": photo["id"]}}})
        self.assertEqual(status, 200, saved)
        self.assertEqual(saved["rev"], 3)
        # Export allowed; then delete photo clears link and bumps revision.
        status, deleted, _ = client.json("POST", "/photos/delete", {"id": photo["id"]})
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["photos"], [])
        self.assertNotIn("photo", deleted["data"]["Text45"])
        self.assertEqual(deleted["rev"], 4)
        status, _, _ = client.request("GET", f"/photos/{photo['id']}.jpg")
        self.assertEqual(status, 404)
        # Reset clears draft + photos, keeps AI settings.
        status, reset, _ = client.json("POST", "/api/reset", {"confirm": "no"})
        self.assertEqual(status, 400)
        status, reset, _ = client.json("POST", "/api/reset", {"confirm": "clear"})
        self.assertEqual(status, 200, reset)
        self.assertEqual(reset["data"], {})
        self.assertEqual(reset["photos"], [])
        self.assertTrue(reset["ai"]["settings"]["saved"])
        self.assertEqual(reset["ai"]["settings"]["model"], "vision-test")


if __name__ == "__main__":
    unittest.main()
