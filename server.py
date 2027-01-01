"""Local-first California DE 1101ID claim review web app."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import secrets
import sys
import time
import traceback
import urllib.parse
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ai import (
    AIConfig,
    AIError,
    analyze_page,
    apply_extraction,
    classify_endpoint,
    endpoint_guard,
    is_openrouter,
    list_models,
    openrouter_key_policy,
)
from form import GROUPS, PAGE_KEYS, check, fields, pdf, verify

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
FIELDS_JSON = json.dumps(fields, ensure_ascii=False).encode("utf-8")

SID_RE = re.compile(r"^[a-f0-9]{32}$")
PHOTO_ID_RE = re.compile(r"^[a-f0-9]{24}$")
MAX_UPLOAD = 20 * 1024 * 1024
MAX_JSON = 2 * 1024 * 1024
ALLOWED_ROW_KEYS = {"old", "now", "note", "photo", "verified"}
MAX_PHOTOS = 40
SSN_FIELD = "Social Security number"
MAX_REDACTIONS = 30


@dataclass(frozen=True)
class AppConfig:
    data_dir: Path
    ai: AIConfig


class ClientError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def issues(data: dict) -> dict:
    errors = {k: check(k, row.get("now", "")) for k, row in data.items() if k in fields}

    def val(k):
        return data.get(k, {}).get("now", "").lower()

    if val("1. Check Box") == "no" and any(
        val(k) for k in ["1. States", "1. Canada", "Text0000.0", "Text0000.1"]
    ):
        errors["1. Check Box"] = "Conflicts with the state or Canada details"
    client_no = val("EDD Client Number")
    if client_no and not client_no.startswith(("999", "990")):
        errors["EDD Client Number"] = "Check the 999 or 990 prefix"
    ids = [k for k in fields if k.endswith(".ID") and val(k)]
    if len(ids) > 1:
        errors.update({k: "Select one document in 41A–H" for k in ids})
    for k, row in data.items():
        if k not in fields:
            continue
        if (
            val(k)
            and "zip code" in fields[k]["label"].lower()
            and fields[k]["limit"] == 5
            and not re.fullmatch("[0-9]{5}", val(k))
        ):
            errors[k] = "Enter a five-digit ZIP"
    return {k: v for k, v in errors.items() if v}


def ssn_error(ssn: str) -> str:
    if not ssn:
        return "Enter your 9-digit Social Security number before exporting."
    if not isinstance(ssn, str) or not re.fullmatch(r"\d{9}", ssn):
        return "Social Security number must be exactly 9 digits."
    return ""


def effective_data(data: dict, ssn: str) -> dict:
    """Merge the local SSN into a PDF-only copy; SSN never lives in draft data."""
    merged = {
        k: dict(v)
        for k, v in data.items()
        if k in fields and k != SSN_FIELD and isinstance(v, dict)
    }
    if isinstance(ssn, str) and re.fullmatch(r"\d{9}", ssn):
        merged[SSN_FIELD] = {"now": ssn}
    return merged


def clean_redactions(raw, strict: bool = True) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        if strict:
            raise ClientError("Redactions must be a list.")
        return []
    if len(raw) > MAX_REDACTIONS:
        if strict:
            raise ClientError(f"No more than {MAX_REDACTIONS} blacked-out areas per photo.")
        return []
    out = []
    for item in raw:
        if not isinstance(item, dict):
            if strict:
                raise ClientError("Each blackout area must be an object.")
            continue
        try:
            x, y, w, h = (float(item[k]) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            if strict:
                raise ClientError("Each blackout area needs numeric x, y, w, h.")
            continue
        if (
            not all(math.isfinite(v) for v in (x, y, w, h))
            or x < 0
            or y < 0
            or w <= 0
            or h <= 0
            or x + w > 1.00001
            or y + h > 1.00001
        ):
            if strict:
                raise ClientError("Blackout areas must stay inside the photo.")
            continue
        out.append(
            {
                "x": round(x, 5),
                "y": round(y, 5),
                "w": round(w, 5),
                "h": round(h, 5),
            }
        )
    return out


def _atomic_write(path: Path, payload) -> None:
    if not isinstance(payload, (str, bytes)):
        payload = json.dumps(payload, indent=2, ensure_ascii=False)
    tmp = path.with_name(path.name + "." + secrets.token_hex(4) + ".tmp")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    with open(tmp, "wb") as fh:
        os.chmod(tmp, 0o600)
        fh.write(payload)
    os.replace(tmp, path)


class App:
    def __init__(self, config: AppConfig):
        self.config = config
        self.data_dir = Path(config.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass

    def session_dir(self, sid: str) -> Path:
        if not SID_RE.fullmatch(sid):
            raise ClientError("Invalid session.", 400)
        path = self.data_dir / "sessions" / sid
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir / "sessions", 0o700)
            os.chmod(path, 0o700)
        except OSError:
            pass
        return path

    @staticmethod
    def _lock(sdir: Path):
        return open(sdir / "draft.lock", "a")

    @staticmethod
    def read_draft(sdir: Path) -> dict:
        state = sdir / "draft.json"
        if state.exists():
            try:
                loaded = json.loads(state.read_text("utf-8"))
                data = loaded.get("data", {}) if isinstance(loaded, dict) else {}
                rev = loaded.get("rev", 0) if isinstance(loaded, dict) else 0
                ssn = loaded.get("ssn", "") if isinstance(loaded, dict) else ""
                if not isinstance(ssn, str) or not re.fullmatch(r"\d{0,9}", ssn):
                    ssn = ""
                if not isinstance(data, dict):
                    data = {}
                # Migrate v0.2 drafts: SSN moves out of draft data into its local-only slot.
                if SSN_FIELD in data:
                    legacy = data.pop(SSN_FIELD)
                    if not ssn and isinstance(legacy, dict):
                        digits = re.sub(r"\D", "", str(legacy.get("now", "")))
                        if len(digits) == 9:
                            ssn = digits
                if isinstance(rev, int):
                    return {"rev": rev, "data": data, "ssn": ssn}
            except (OSError, json.JSONDecodeError):
                pass
        return {"rev": 0, "data": {}, "ssn": ""}

    @staticmethod
    def read_photos(sdir: Path) -> list[dict]:
        path = sdir / "photos.json"
        if not path.exists():
            return []
        try:
            items = json.loads(path.read_text("utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        clean = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            pid = item.get("id", "")
            if not isinstance(pid, str) or not PHOTO_ID_RE.fullmatch(pid):
                continue
            clean.append(
                {
                    "id": pid,
                    "page": item.get("page") if item.get("page") in range(1, 12) else 1,
                    "rotate": item.get("rotate") if item.get("rotate") in (0, 90, 180, 270) else 0,
                    "name": str(item.get("name", ""))[:160],
                    "created": item.get("created", 0),
                    "redactions": clean_redactions(item.get("redactions"), strict=False),
                    "no_ssn": bool(item.get("no_ssn")),
                }
            )
        return clean

    @staticmethod
    def read_ai(sdir: Path) -> dict:
        path = sdir / "ai.json"
        if not path.exists():
            return {}
        try:
            loaded = json.loads(path.read_text("utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def ai_public(self, sdir: Path) -> dict:
        stored = self.read_ai(sdir)
        public = self.config.ai.public()
        endpoint = stored.get("endpoint") or self.config.ai.default_endpoint
        if stored and "remote" in stored:
            remote = bool(stored.get("remote"))
        elif stored:
            try:
                _, remote = classify_endpoint(endpoint)
            except AIError:
                remote = False
        else:
            remote = False
        provider = stored.get("provider") or (
            "openrouter" if is_openrouter(endpoint) else ("remote" if remote else "local")
        )
        settings = {
            "endpoint": endpoint,
            "model": stored.get("model", ""),
            "has_api_key": bool(stored.get("api_key")),
            "saved": bool(stored),
            "remote": remote,
            "provider": provider,
            "zdr_ack": bool(stored.get("zdr_ack")) and remote,
        }
        return {"settings": settings, "config": public}

    def save_ai(self, sdir: Path, old: dict, body: dict) -> dict:
        raw_endpoint = str(body.get("endpoint", ""))
        normalized, remote = classify_endpoint(raw_endpoint)
        zdr_ack = body.get("zdr_ack") is True
        endpoint = endpoint_guard(normalized, self.config.ai, zdr_ack=zdr_ack)
        provider = "openrouter" if is_openrouter(endpoint) else ("remote" if remote else "local")
        model = body.get("model", "")
        if not isinstance(model, str):
            raise ClientError("Model must be text.")
        model = model.strip()[:300]
        api_key = old.get("api_key", "")
        if body.get("clear_api_key"):
            api_key = ""
        elif "api_key" in body and body.get("api_key") is not None:
            provided = body.get("api_key")
            if not isinstance(provided, str):
                raise ClientError("API key must be text.")
            if provided.strip():
                api_key = provided.strip()[:1000]
        saved = {
            "endpoint": endpoint,
            "model": model,
            "api_key": api_key,
            "remote": remote,
            "provider": provider,
            "zdr_ack": bool(remote and zdr_ack),
        }
        _atomic_write(sdir / "ai.json", saved)
        return saved

    def clean_data(self, raw, photos: list[dict]) -> dict:
        if not isinstance(raw, dict):
            raise ClientError("Draft data must be an object.")
        if len(raw) > len(fields):
            raise ClientError("Too many fields in the draft.")
        photo_ids = {p["id"] for p in photos}
        clean = {}
        for key, row in raw.items():
            if key == SSN_FIELD:
                raise ClientError("Social Security number is handled by the local-only SSN field.")
            if key not in fields:
                raise ClientError("Unknown field in draft.")
            if not isinstance(row, dict):
                raise ClientError("Each answer must be an object.")
            if not set(row) <= ALLOWED_ROW_KEYS:
                raise ClientError("Unknown property on an answer.")
            out = {}
            for prop in ("old", "now", "note"):
                if prop in row:
                    value = row[prop]
                    if not isinstance(value, str):
                        raise ClientError(f"{prop} must be text.")
                    if len(value) > 2000:
                        raise ClientError(f"{prop} is too long.")
                    out[prop] = value
            if "photo" in row and row["photo"]:
                if not isinstance(row["photo"], str) or row["photo"] not in photo_ids:
                    raise ClientError("Linked photo was not found in this workspace.")
                out["photo"] = row["photo"]
            if "verified" in row:
                if not isinstance(row["verified"], bool):
                    raise ClientError("verified must be true or false.")
                if row["verified"]:
                    out["verified"] = True
            if out:
                clean[key] = out
        return clean

    def state_payload(self, sdir: Path) -> dict:
        state = self.read_draft(sdir)
        data = state["data"]
        ssn = state.get("ssn", "")
        photos = self.read_photos(sdir)
        return {
            "rev": state["rev"],
            "data": data,
            "errors": issues(data),
            "ssn": ssn,
            "ssn_error": ssn_error(ssn),
            "photos": photos,
            "ai": self.ai_public(sdir),
        }


def _guess_page(name: str, photos: list[dict]) -> int:
    used = {p["page"] for p in photos}
    match = re.search(r"(?:page|pg|p|img|photo)[-_ ]*0*(\d{1,2})\b", name, flags=re.I)
    if match:
        page = int(match.group(1))
        if 1 <= page <= 11:
            return page
    match = re.search(r"\b0*(\d{1,2})\b", name)
    if match:
        page = int(match.group(1))
        if 1 <= page <= 11 and page not in used:
            return page
    for page in range(1, 12):
        if page not in used:
            return page
    return 1


def make_handler():
    class Handler(BaseHTTPRequestHandler):
        server_version = "ClaimReview/1.0"
        protocol_version = "HTTP/1.0"

        @property
        def app(self) -> App:
            return self.server.app

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

        def _cookie_sid(self) -> str | None:
            try:
                jar = SimpleCookie(self.headers.get("Cookie", ""))
            except Exception:
                return None
            morsel = jar.get("claim_sid")
            if not morsel or not SID_RE.fullmatch(morsel.value):
                return None
            if not (self.app.data_dir / "sessions" / morsel.value).is_dir():
                return None
            return morsel.value

        def _session(self, create: bool = False) -> tuple[str, Path]:
            sid = self._cookie_sid()
            if sid:
                return sid, self.app.session_dir(sid)
            if not create:
                raise ClientError("Your session expired. Reload the page.", 403)
            sid = secrets.token_hex(16)
            sdir = self.app.session_dir(sid)
            attrs = f"claim_sid={sid}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
            if self.headers.get("X-Forwarded-Proto", "").lower() == "https":
                attrs += "; Secure"
            self._pending_cookie = attrs
            return sid, sdir

        def _guard_get(self):
            if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
                raise ClientError("Cross-site requests are not allowed.", 403)

        def _guard_post(self):
            if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
                raise ClientError("Cross-site requests are not allowed.", 403)
            if self.headers.get("X-Review") != "1":
                raise ClientError("Missing request header.", 403)
            origin = self.headers.get("Origin")
            if origin:
                parsed = urllib.parse.urlsplit(origin)
                hosts = {self.headers.get("Host", ""), self.headers.get("X-Forwarded-Host", "")}
                if not parsed.netloc or parsed.netloc not in hosts:
                    raise ClientError("Origin does not match this site.", 403)

        def _read_body(self, limit: int) -> bytes:
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError as exc:
                raise ClientError("Invalid Content-Length.", 400) from exc
            if size < 0:
                raise ClientError("Invalid Content-Length.", 400)
            if size > limit:
                raise ClientError("Request is too large.", 413)
            return self.rfile.read(size) if size else b""

        def _json_body(self) -> dict:
            raw = self._read_body(MAX_JSON)
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ClientError("Invalid JSON body.", 400) from exc
            if not isinstance(body, dict):
                raise ClientError("JSON body must be an object.", 400)
            return body

        def reply(self, body, content_type="application/json", code=200, extra_headers=None):
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'",
            )
            if getattr(self, "_pending_cookie", None):
                self.send_header("Set-Cookie", self._pending_cookie)
                self._pending_cookie = None
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def error_json(self, message: str, status: int):
            self.reply({"error": message}, code=status)

        def do_GET(self):
            self._pending_cookie = None
            try:
                self._guard_get()
                self.get()
            except ClientError as exc:
                self.error_json(exc.message, exc.status)
            except AIError as exc:
                self.error_json(exc.message, exc.status)
            except Exception:
                traceback.print_exc()
                self.error_json("Unexpected server error.", 500)

        def do_POST(self):
            self._pending_cookie = None
            try:
                self._guard_post()
                self.post()
            except ClientError as exc:
                self.error_json(exc.message, exc.status)
            except AIError as exc:
                self.error_json(exc.message, exc.status)
            except Exception:
                traceback.print_exc()
                self.error_json("Unexpected server error.", 500)

        def get(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/":
                return self.reply(
                    (STATIC_DIR / "index.html").read_bytes(),
                    "text/html; charset=utf-8",
                )
            if path == "/app.js":
                return self.reply((STATIC_DIR / "app.js").read_bytes(), "text/javascript; charset=utf-8")
            if path == "/styles.css":
                return self.reply((STATIC_DIR / "styles.css").read_bytes(), "text/css; charset=utf-8")
            if path == "/fields.json":
                return self.reply(FIELDS_JSON)
            if path == "/favicon.ico":
                return self.reply(b"", "image/x-icon", 204)
            if path == "/state":
                _, sdir = self._session(create=True)
                return self.reply(self.app.state_payload(sdir))
            if path == "/api/ai/settings":
                _, sdir = self._session(create=True)
                return self.reply(self.app.ai_public(sdir))
            if path == "/api/ai/models":
                _, sdir = self._session(create=False)
                stored = self.app.read_ai(sdir)
                settings = (
                    stored
                    if stored.get("endpoint")
                    else {"endpoint": self.app.config.ai.default_endpoint, "api_key": "", "zdr_ack": False}
                )
                endpoint = settings["endpoint"]
                models = list_models(settings, self.app.config.ai)
                payload = {"models": models, "endpoint": endpoint, "provider": "local", "zdr": None}
                if is_openrouter(endpoint):
                    payload["provider"] = "openrouter"
                    payload["zdr"] = openrouter_key_policy(settings, self.app.config.ai)
                elif settings.get("remote"):
                    payload["provider"] = "remote"
                return self.reply(payload)
            match = re.fullmatch(r"/photos/([a-f0-9]{24})\.jpg", path)
            if match:
                _, sdir = self._session(create=False)
                pid = match.group(1)
                photo = next((p for p in self.app.read_photos(sdir) if p["id"] == pid), None)
                file = sdir / "photos" / f"{pid}.jpg"
                if not photo or not file.is_file():
                    raise ClientError("Photo not found.", 404)
                return self.reply(file.read_bytes(), "image/jpeg")
            match = re.fullmatch(r"/page/([1-9]|1[0-2])", path)
            if match:
                _, sdir = self._session(create=False)
                state = self.app.read_draft(sdir)
                blob, _ = pdf(effective_data(state["data"], state.get("ssn", "")))
                import pymupdf as mu

                with mu.open(stream=blob, filetype="pdf") as doc:
                    png = doc[int(match.group(1)) - 1].get_pixmap(matrix=mu.Matrix(2.5, 2.5)).tobytes("png")
                return self.reply(png, "image/png")
            raise ClientError("Not found.", 404)

        def post(self):
            path = urllib.parse.urlsplit(self.path).path
            _, sdir = self._session(create=False)
            if path == "/upload":
                return self.upload(sdir)
            body = self._json_body()
            if path == "/save":
                return self.save(sdir, body)
            if path in ("/export", "/fax"):
                return self.export(sdir, fax=path == "/fax")
            if path == "/api/ai/settings":
                return self.ai_save(sdir, body)
            if path == "/api/ai/extract":
                return self.ai_extract(sdir, body)
            if path == "/photos/update":
                return self.photo_update(sdir, body)
            if path == "/photos/delete":
                return self.photo_delete(sdir, body)
            if path == "/api/reset":
                return self.reset(sdir, body)
            raise ClientError("Not found.", 404)

        def upload(self, sdir: Path):
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = str((query.get("name") or [""])[0])[:160]
            raw = self._read_body(MAX_UPLOAD)
            if not raw.startswith(b"\xff\xd8\xff"):
                raise ClientError("Only JPEG photos are accepted.", 400)
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                photos = self.app.read_photos(sdir)
                if len(photos) >= MAX_PHOTOS:
                    raise ClientError("Photo limit reached. Remove a photo before adding more.", 400)
                pid = secrets.token_hex(12)
                folder = sdir / "photos"
                folder.mkdir(exist_ok=True)
                target = folder / f"{pid}.jpg"
                with open(target, "wb") as fh:
                    os.chmod(target, 0o600)
                    fh.write(raw)
                item = {
                    "id": pid,
                    "page": _guess_page(name, photos),
                    "rotate": 0,
                    "name": name,
                    "created": time.time(),
                    "redactions": [],
                    "no_ssn": False,
                }
                photos.append(item)
                _atomic_write(sdir / "photos.json", photos)
            return self.reply({"photo": item, "photos": photos})

        def save(self, sdir: Path, body: dict):
            rev = body.get("rev")
            if not isinstance(rev, int):
                raise ClientError("Missing draft revision.", 400)
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = self.app.read_draft(sdir)
                if state["rev"] != rev:
                    raise ClientError("Draft changed elsewhere. Reload before continuing.", 409)
                photos = self.app.read_photos(sdir)
                data = self.app.clean_data(body.get("data"), photos)
                if "ssn" in body:
                    raw_ssn = body.get("ssn")
                    if not isinstance(raw_ssn, str):
                        raise ClientError("Social Security number must be text.", 400)
                    if re.search(r"[^0-9\s-]", raw_ssn):
                        raise ClientError("Social Security number must contain only digits.", 400)
                    ssn = re.sub(r"\D", "", raw_ssn)
                    if len(ssn) > 9:
                        raise ClientError("Social Security number must be at most 9 digits.", 400)
                else:
                    ssn = state.get("ssn", "")
                errors = issues(data)
                new_rev = state["rev"] + 1
                _atomic_write(sdir / "draft.json", {"rev": new_rev, "data": data, "ssn": ssn})
            return self.reply(
                {
                    "rev": new_rev,
                    "errors": errors,
                    "ssn": ssn,
                    "ssn_error": ssn_error(ssn),
                }
            )

        def export(self, sdir: Path, fax: bool):
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = self.app.read_draft(sdir)
                if issues(state["data"]):
                    raise ClientError("Resolve flagged entries first.", 400)
                problem = ssn_error(state.get("ssn", ""))
                if problem:
                    raise ClientError(problem, 400)
                blob, vals = pdf(effective_data(state["data"], state.get("ssn", "")), fax=fax)
                verify(blob, vals)
            filename = "DE1101ID-fax-draft.pdf" if fax else "DE1101ID-editable.pdf"
            return self.reply(
                blob,
                "application/pdf",
                extra_headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        def ai_save(self, sdir: Path, body: dict):
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                old = self.app.read_ai(sdir)
                self.app.save_ai(sdir, old, body)
            return self.reply(self.app.ai_public(sdir))

        def ai_extract(self, sdir: Path, body: dict):
            rev = body.get("rev")
            photo_id = body.get("photo")
            if not isinstance(rev, int):
                raise ClientError("Missing draft revision.", 400)
            if not isinstance(photo_id, str) or not PHOTO_ID_RE.fullmatch(photo_id):
                raise ClientError("Choose a photo to transcribe.", 400)
            overwrite = body.get("overwrite") is True
            page = body.get("page")
            if page is not None and (
                not isinstance(page, int) or isinstance(page, bool) or page not in range(1, 12)
            ):
                raise ClientError("Page must be between 1 and 11.", 400)
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = self.app.read_draft(sdir)
                if state["rev"] != rev:
                    raise ClientError("Draft changed elsewhere. Reload before continuing.", 409)
                if ssn_error(state.get("ssn", "")):
                    raise ClientError(
                        "Enter your 9-digit Social Security number before using AI transcription. "
                        "It stays local and is never sent to AI.",
                        400,
                    )
                photos = self.app.read_photos(sdir)
                photo = next((p for p in photos if p["id"] == photo_id), None)
                if not photo:
                    raise ClientError("Photo not found in this workspace.", 404)
                file = sdir / "photos" / f"{photo_id}.jpg"
                if not file.is_file():
                    raise ClientError("Photo file is missing.", 404)
                image_bytes = file.read_bytes()
                chosen_page = page if page is not None else photo["page"]
                rotation = photo["rotate"]
                redactions = photo.get("redactions", [])
                if not redactions and not photo.get("no_ssn"):
                    raise ClientError(
                        "Black out the SSN on this photo (or mark that no SSN is visible) "
                        "before sending it to AI.",
                        400,
                    )
                settings = self.app.read_ai(sdir)
                if not settings.get("endpoint"):
                    settings = {**settings, "endpoint": self.app.config.ai.default_endpoint}
            raw, _ = analyze_page(
                settings,
                chosen_page,
                image_bytes,
                rotation,
                fields,
                PAGE_KEYS[chosen_page],
                self.app.config.ai,
                redactions=redactions,
            )
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                state = self.app.read_draft(sdir)
                if state["rev"] != rev:
                    raise ClientError("Draft changed while the AI was reading the photo. Try again.", 409)
                data = json.loads(json.dumps(state["data"]))
                result = apply_extraction(fields, data, PAGE_KEYS[chosen_page], raw, overwrite=overwrite)
                new_rev = rev
                if result["applied"]:
                    data = self.app.clean_data(data, self.app.read_photos(sdir))
                    new_rev = rev + 1
                    _atomic_write(
                        sdir / "draft.json",
                        {"rev": new_rev, "data": data, "ssn": state.get("ssn", "")},
                    )
                payload = self.app.state_payload(sdir)
                payload.update(
                    {
                        "photo": photo_id,
                        "page": chosen_page,
                        "applied": result["applied"],
                        "skipped": result["skipped"],
                    }
                )
            return self.reply(payload)

        def photo_update(self, sdir: Path, body: dict):
            pid = body.get("id")
            if not isinstance(pid, str) or not PHOTO_ID_RE.fullmatch(pid):
                raise ClientError("Photo not found.", 404)
            page = body.get("page")
            rotate = body.get("rotate")
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                photos = self.app.read_photos(sdir)
                target = next((p for p in photos if p["id"] == pid), None)
                if not target:
                    raise ClientError("Photo not found.", 404)
                if page is not None:
                    if not isinstance(page, int) or isinstance(page, bool) or page not in range(1, 12):
                        raise ClientError("Page must be between 1 and 11.", 400)
                    target["page"] = page
                if rotate is not None:
                    if not isinstance(rotate, int) or isinstance(rotate, bool) or rotate not in (0, 90, 180, 270):
                        raise ClientError("Rotation must be 0, 90, 180 or 270.", 400)
                    target["rotate"] = rotate
                if "redactions" in body:
                    target["redactions"] = clean_redactions(body.get("redactions"), strict=True)
                    if target["redactions"]:
                        target["no_ssn"] = False
                if "no_ssn" in body:
                    if not isinstance(body["no_ssn"], bool):
                        raise ClientError("no_ssn must be true or false.", 400)
                    target["no_ssn"] = body["no_ssn"]
                _atomic_write(sdir / "photos.json", photos)
            return self.reply({"photos": photos})

        def photo_delete(self, sdir: Path, body: dict):
            pid = body.get("id")
            if not isinstance(pid, str) or not PHOTO_ID_RE.fullmatch(pid):
                raise ClientError("Photo not found.", 404)
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                photos = self.app.read_photos(sdir)
                if not any(p["id"] == pid for p in photos):
                    raise ClientError("Photo not found.", 404)
                photos = [p for p in photos if p["id"] != pid]
                file = sdir / "photos" / f"{pid}.jpg"
                try:
                    file.unlink()
                except FileNotFoundError:
                    pass
                _atomic_write(sdir / "photos.json", photos)
                state = self.app.read_draft(sdir)
                data = state["data"]
                changed = False
                for row in data.values():
                    if isinstance(row, dict) and row.get("photo") == pid:
                        row.pop("photo", None)
                        changed = True
                if changed:
                    _atomic_write(
                        sdir / "draft.json",
                        {"rev": state["rev"] + 1, "data": data, "ssn": state.get("ssn", "")},
                    )
                payload = self.app.state_payload(sdir)
            return self.reply(payload)

        def reset(self, sdir: Path, body: dict):
            if body.get("confirm") != "clear":
                raise ClientError("Confirmation is required.", 400)
            with self.app._lock(sdir) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                for path in (sdir / "draft.json", sdir / "photos.json", sdir / "photos"):
                    if path.is_dir():
                        for child in path.iterdir():
                            if child.is_file():
                                child.unlink()
                        path.rmdir()
                    elif path.exists():
                        path.unlink()
            return self.reply(self.app.state_payload(sdir))

    return Handler


def make_server(host: str, port: int, config: AppConfig) -> ThreadingHTTPServer:
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    server = Server((host, port), make_handler())
    server.app = App(config)
    return server


def main():
    os.umask(0o077)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "127.0.0.1")
    data_dir = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
    config = AppConfig(data_dir=data_dir, ai=AIConfig.from_env())
    server = make_server(host, port, config)
    print(f"Claim review running at http://{host}:{port} (data: {data_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
