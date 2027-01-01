"""OpenAI-compatible AI client with a local-first, ZDR-required remote guard.

Local endpoints are recommended. Remote endpoints are allowed only when the
server operator has not disabled them and the user has explicitly confirmed the
remote-API/ZDR warning for that session. OpenRouter requests always force
request-level ZDR routing and deny data collection; generic remote endpoints
cannot be verified by this app.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

import pymupdf as mu

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
OPENROUTER_ENDPOINT = "https://openrouter.ai/api/v1"
OPENROUTER_POLICY_GROUPS = ("anthropic", "google", "openai", "other", "xai")
# These identifiers are handled locally and must never be requested from or
# accepted from an AI model.
AI_EXCLUDED_FIELDS = frozenset({"Social Security number", "Other SSN 1", "Other SSN 2"})
BLOCKED_METADATA = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
}


class AIError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class AIConfig:
    allow_remote: bool = True
    default_endpoint: str = "http://127.0.0.1:1234/v1"
    preset_host: str = "127.0.0.1"
    timeout: int = 180

    @classmethod
    def from_env(cls) -> "AIConfig":
        remote = os.environ.get("ALLOW_REMOTE_AI", "1").strip().lower()
        host = os.environ.get("AI_PRESET_HOST", "127.0.0.1").strip() or "127.0.0.1"
        endpoint = (
            os.environ.get("AI_DEFAULT_ENDPOINT", "").strip()
            or f"http://{host}:1234/v1"
        )
        try:
            timeout = max(15, min(900, int(os.environ.get("AI_TIMEOUT_SECONDS", "180"))))
        except ValueError:
            timeout = 180
        return cls(
            allow_remote=remote not in {"0", "false", "no", "off"},
            default_endpoint=endpoint,
            preset_host=host,
            timeout=timeout,
        )

    def public(self) -> dict:
        host = self.preset_host
        presets = [
            {"id": "lmstudio", "name": "LM Studio", "endpoint": f"http://{host}:1234/v1", "kind": "local"},
            {"id": "unsloth", "name": "Unsloth Studio", "endpoint": f"http://{host}:8888/v1", "kind": "local"},
        ]
        if self.allow_remote:
            presets.append(
                {
                    "id": "openrouter",
                    "name": "OpenRouter (ZDR)",
                    "endpoint": OPENROUTER_ENDPOINT,
                    "kind": "remote",
                    "zdr": True,
                }
            )
        return {
            "default_endpoint": self.default_endpoint,
            "presets": presets,
            "allow_remote": self.allow_remote,
            "preset_host": host,
            "openrouter_endpoint": OPENROUTER_ENDPOINT,
        }


def normalize_endpoint(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        raise AIError("Enter an endpoint URL.", 400)
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError as exc:
        raise AIError("That endpoint URL is not valid.", 400) from exc
    if parts.scheme not in ("http", "https"):
        raise AIError("The endpoint must start with http:// or https://.", 400)
    if parts.username or parts.password:
        raise AIError("Do not put credentials in the endpoint URL; use the API key field.", 400)
    if not parts.hostname:
        raise AIError("The endpoint URL needs a host name.", 400)
    if parts.query or parts.fragment:
        raise AIError("The endpoint URL should not contain a query or fragment.", 400)
    try:
        port = parts.port
    except ValueError as exc:
        raise AIError("The endpoint port is not valid.", 400) from exc
    path = parts.path.rstrip("/")
    for suffix in ("/chat/completions", "/models", "/responses"):
        if path.endswith(suffix):
            path = path[: -len(suffix)].rstrip("/")
            break
    if path in ("", "/"):
        path = "/v1"
    netloc = parts.hostname
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if port:
        netloc += f":{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, "", ""))


def resolve_host(host: str, resolver=socket.getaddrinfo) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    host = host.strip().rstrip(".").lower()
    try:
        literal = ipaddress.ip_address(host.split("%")[0])
        return [literal]
    except ValueError:
        pass
    try:
        infos = resolver(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise AIError(f"Could not resolve the endpoint host “{host}”.", 400) from exc
    addresses = []
    for info in infos:
        address = info[4][0].split("%")[0]
        try:
            addresses.append(ipaddress.ip_address(address))
        except ValueError:
            continue
    if not addresses:
        raise AIError(f"Could not resolve the endpoint host “{host}”.", 400)
    return addresses


def is_openrouter(endpoint: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(normalize_endpoint(endpoint)).hostname or "").lower()
    except AIError:
        return False
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def classify_endpoint(endpoint: str, resolver=socket.getaddrinfo) -> tuple[str, bool]:
    """Return (normalized endpoint, is_remote). Metadata addresses always raise."""
    normalized = normalize_endpoint(endpoint)
    parts = urllib.parse.urlsplit(normalized)
    host = (parts.hostname or "").lower()
    try:
        addresses = resolve_host(host, resolver)
    except AIError:
        if host == "host-gateway":
            return normalized, False
        raise
    remote = False
    for address in addresses:
        if address in BLOCKED_METADATA:
            raise AIError("That endpoint points at a cloud metadata address, which is blocked.", 400)
        if not (address.is_loopback or address.is_private or address.is_link_local):
            remote = True
    return normalized, remote


def endpoint_guard(
    endpoint: str,
    config: AIConfig,
    zdr_ack: bool = False,
    resolver=socket.getaddrinfo,
) -> str:
    """Return a normalized endpoint or raise AIError if it is disallowed."""
    normalized, remote = classify_endpoint(endpoint, resolver)
    if not remote:
        return normalized
    if not config.allow_remote:
        raise AIError(
            "Remote AI endpoints are disabled by the server operator "
            "(ALLOW_REMOTE_AI=0). Use a local endpoint or ask the operator to enable remote APIs.",
            400,
        )
    if zdr_ack is not True:
        raise AIError(
            "Remote APIs are not recommended for this form. Confirm the remote-API and "
            "Zero Data Retention (ZDR) warning before using a remote endpoint.",
            400,
        )
    return normalized


def _no_redirect():
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise urllib.error.HTTPError(req.full_url, code, "Redirects are not allowed", headers, fp)

    return NoRedirect()


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        detail = exc.read(8192).decode("utf-8", "replace")
    except Exception:
        detail = ""
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                detail = err.get("message") or detail
            elif isinstance(err, str):
                detail = err
            detail = parsed.get("detail") or parsed.get("message") or detail
    except Exception:
        pass
    detail = re.sub(r"\s+", " ", str(detail)).strip()
    if len(detail) > 260:
        detail = detail[:257] + "…"
    return f"HTTP {exc.code}" + (f": {detail}" if detail else "")


def _request_json(url: str, api_key: str, payload: dict | None, timeout: int):
    headers = {"Accept": "application/json", "User-Agent": "claim-review/1.0"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload else "GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _no_redirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise AIError(f"The AI server answered {_error_text(exc)}.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise AIError(f"Could not reach the AI server at {url}: {reason}") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AIError("The AI server returned a response that was too large.")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AIError("The AI server did not return valid JSON. Is the endpoint OpenAI-compatible?") from exc


def _settings_ack(settings: dict) -> bool:
    return settings.get("zdr_ack") is True


def list_models(settings: dict, config: AIConfig, resolver=socket.getaddrinfo) -> list[str]:
    base = endpoint_guard(settings["endpoint"], config, zdr_ack=_settings_ack(settings), resolver=resolver)
    data = _request_json(f"{base}/models", settings.get("api_key", ""), None, min(config.timeout, 30))
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        items = data.get("models") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise AIError("The AI server's /models response did not include a model list.")
    models = []
    for item in items:
        model_id = item.get("id") if isinstance(item, dict) else item
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        # When a server publishes input modalities (e.g. OpenRouter), keep only vision models.
        if isinstance(item, dict) and isinstance(item.get("architecture"), dict):
            modalities = item["architecture"].get("input_modalities")
            if isinstance(modalities, list) and modalities:
                if "image" not in {str(value).lower() for value in modalities}:
                    continue
        models.append(model_id.strip())
    return sorted(dict.fromkeys(models))


def openrouter_key_policy(
    settings: dict,
    config: AIConfig,
    resolver=socket.getaddrinfo,
) -> dict | None:
    """Inspect an OpenRouter key's ZDR/data policy; never returns the key."""
    base = endpoint_guard(settings["endpoint"], config, zdr_ack=_settings_ack(settings), resolver=resolver)
    if not is_openrouter(base):
        return None
    api_key = settings.get("api_key", "")
    if not api_key:
        return {
            "verified": False,
            "error": "Add an OpenRouter API key to inspect its ZDR policy.",
            "zdr_required": {},
            "all_groups_required": False,
            "training_disabled": False,
        }
    try:
        data = _request_json(f"{base}/key", api_key, None, min(config.timeout, 30))
    except AIError as exc:
        return {
            "verified": False,
            "error": exc.message,
            "zdr_required": {},
            "all_groups_required": False,
            "training_disabled": False,
        }
    payload = data.get("data") if isinstance(data, dict) else None
    policy = payload.get("data_policy") if isinstance(payload, dict) else None
    if not isinstance(policy, dict):
        return {
            "verified": False,
            "error": "OpenRouter did not return the key's data policy.",
            "zdr_required": {},
            "all_groups_required": False,
            "training_disabled": False,
        }
    raw_zdr = policy.get("zdr_required")
    zdr_required = raw_zdr if isinstance(raw_zdr, dict) else {}
    all_groups = all(bool(zdr_required.get(group)) for group in OPENROUTER_POLICY_GROUPS)
    return {
        "verified": True,
        "error": "",
        "zdr_required": {group: bool(zdr_required.get(group)) for group in OPENROUTER_POLICY_GROUPS},
        "all_groups_required": all_groups,
        "training_disabled": bool(policy.get("paid_model_training_disabled"))
        and bool(policy.get("free_model_training_disabled")),
    }


def _redact_pixmap(pix, redactions: list[dict] | None):
    """Paint normalized rectangles black on a pixmap in original-image coordinates."""
    if not redactions:
        return pix
    width, height, channels, stride = pix.width, pix.height, pix.n, pix.stride
    buf = bytearray(pix.samples)
    if channels == 4:
        fill = b"\x00\x00\x00\xff" if pix.alpha else b"\x00\x00\x00\x00"
    else:
        fill = b"\x00" * channels
    for redaction in redactions:
        try:
            x = float(redaction["x"])
            y = float(redaction["y"])
            w = float(redaction["w"])
            h = float(redaction["h"])
        except (KeyError, TypeError, ValueError):
            continue
        x0 = max(0, min(width, int(x * width)))
        y0 = max(0, min(height, int(y * height)))
        x1 = max(0, min(width, int((x + w) * width + 0.999)))
        y1 = max(0, min(height, int((y + h) * height + 0.999)))
        if x1 <= x0 or y1 <= y0:
            continue
        row = fill * (x1 - x0)
        for row_y in range(y0, y1):
            start = row_y * stride + x0 * channels
            buf[start : start + len(row)] = row
    return mu.Pixmap(pix.colorspace, width, height, bytes(buf), pix.alpha)


def _prepare_image(image_bytes: bytes, rotation: int = 0, redactions: list[dict] | None = None) -> bytes:
    try:
        try:
            pix = mu.Pixmap(image_bytes)
        except Exception:
            doc = mu.open(stream=image_bytes, filetype="jpg")
            pix = doc[0].get_pixmap(alpha=False)
        # Redactions use original-image coordinates, so apply them before rotating.
        pix = _redact_pixmap(pix, redactions)
        mode = {
            90: mu.Pixmap.ROTATE_90,
            180: mu.Pixmap.ROTATE_180,
            270: mu.Pixmap.ROTATE_270,
        }.get(rotation % 360)
        if mode is not None:
            pix = pix.flip_rotate(mode)
        shrink = 0
        while max(pix.width, pix.height) / (2 ** (shrink + 1)) >= 1200:
            shrink += 1
        if shrink and max(pix.width, pix.height) > 2048:
            pix = pix.shrink(shrink)
        return pix.tobytes("jpeg", jpg_quality=86)
    except Exception as exc:
        raise AIError("That photo could not be read for AI transcription.", 400) from exc


def page_field_spec(fields: dict, page_keys: list[str]) -> list[dict]:
    spec = []
    for key in page_keys:
        if key in AI_EXCLUDED_FIELDS:
            continue
        item = fields[key]
        entry = {"id": key, "label": item["label"]}
        if item["options"]:
            entry["type"] = "choice"
            entry["options"] = {
                opt: (label if label and label != opt else opt)
                for opt, label in item["options"].items()
            }
        else:
            entry["type"] = "text"
            if item.get("limit"):
                entry["maxLength"] = item["limit"]
        spec.append(entry)
    return spec


SYSTEM_PROMPT = (
    "You transcribe photographed handwritten forms into JSON. Read only what is visibly "
    "written or marked on the supplied page. Never invent, infer, normalize, or copy an "
    "answer from memory or from another page. Output JSON only."
)


def build_prompt(page: int, spec: list[dict]) -> str:
    return f"""This image is page {page} of a completed California EDD form DE 1101ID.

Transcribe the answers that are visibly filled in on THIS page into the fields below.

Rules:
- Use only the field ids listed. Omit any field that is blank on the image.
- Return one JSON object: {{"<field id>": {{"value": "<answer>", "note": "<optional>"}}}}.
- For "choice" fields, "value" must be one of the exact option keys listed.
- For Social Security number or EDD Client Number fields, write all 9 digits as one string.
- Copy dates, names, numbers and amounts as written; do not convert date formats.
- If a reading is uncertain, add a short "note" and leave "value" out rather than guessing.
- Do not include markdown or any text outside the JSON object.

Fields on page {page}:
{json.dumps(spec, ensure_ascii=False)}
"""


def _extract_content(response: dict) -> str:
    try:
        message = response["choices"][0]["message"]
        content = message.get("content", "")
    except (KeyError, IndexError, TypeError) as exc:
        raise AIError("The AI server's reply did not contain a message.") from exc
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        content = "\n".join(parts)
    if not isinstance(content, str):
        raise AIError("The AI model returned an unsupported message format.")
    return content


def parse_extraction(content: str) -> dict:
    text = content.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise AIError("The AI model did not return a JSON object.")
        text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AIError("The AI model's JSON could not be parsed.") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("fields"), dict):
        parsed = parsed["fields"]
    if not isinstance(parsed, dict):
        raise AIError("The AI model did not return a JSON object.")
    return parsed


def analyze_page(
    settings: dict,
    page: int,
    image_bytes: bytes,
    rotation: int,
    fields: dict,
    page_keys: list[str],
    config: AIConfig,
    resolver=socket.getaddrinfo,
    redactions: list[dict] | None = None,
) -> tuple[dict, bytes]:
    endpoint = endpoint_guard(
        settings["endpoint"], config, zdr_ack=_settings_ack(settings), resolver=resolver
    )
    model = (settings.get("model") or "").strip()
    if not model:
        raise AIError("Choose an AI model in Local AI settings first.", 400)
    jpeg = _prepare_image(image_bytes, rotation, redactions)
    spec = page_field_spec(fields, page_keys)
    prompt = build_prompt(page, spec)
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")},
                    },
                ],
            },
        ],
        "temperature": 0,
        "max_tokens": 2048,
        "stream": False,
    }
    if is_openrouter(endpoint):
        # Per-request ZDR enforcement. Safety Retention endpoints can still be
        # eligible unless the account/guardrail is set to "ZDR only".
        payload["provider"] = {"zdr": True, "data_collection": "deny"}
    response = _request_json(
        f"{endpoint}/chat/completions",
        settings.get("api_key", ""),
        payload,
        config.timeout,
    )
    if not isinstance(response, dict):
        raise AIError("The AI server returned an unexpected response.")
    return parse_extraction(_extract_content(response)), jpeg


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return " ".join(_as_text(v) for v in value).strip()
    return str(value).strip()


def _match_option(fields_item: dict, value: str) -> str | None:
    options = fields_item["options"]
    if value in options:
        return value
    folded = value.strip().casefold()
    for key, label in options.items():
        if folded == key.casefold() or folded == str(label).casefold():
            return key
    return None


def apply_extraction(
    fields: dict,
    data: dict,
    page_keys: list[str],
    raw: dict,
    overwrite: bool = False,
) -> dict:
    from form import GROUPS, check

    page_set = set(page_keys)
    applied, skipped = [], []
    for key, entry in raw.items():
        if key in AI_EXCLUDED_FIELDS:
            skipped.append({"id": key, "reason": "Handled locally; never sent to AI"})
            continue
        if key not in page_set:
            skipped.append({"id": key, "reason": "Field is not on this page"})
            continue
        if isinstance(entry, dict):
            value = _as_text(entry.get("value", entry.get("old", "")))
            note = _as_text(entry.get("note", ""))
        else:
            value = _as_text(entry)
            note = ""
        value = re.sub(r"\s+", " ", value).strip()
        note = re.sub(r"\s+", " ", note).strip()[:500]
        if not value and not note:
            continue
        if key in GROUPS and value:
            digits = re.sub(r"\D", "", value)
            if len(digits) == 9:
                value = digits
        if value and fields[key]["options"]:
            matched = _match_option(fields[key], value)
            if matched is None:
                skipped.append({"id": key, "reason": "Not a listed option"})
                continue
            value = matched
        if value and key not in GROUPS:
            problem = check(key, value)
            if problem:
                skipped.append({"id": key, "reason": problem})
                continue
        row = data.get(key)
        if not value:
            row = data.setdefault(key, {})
            existing = row.get("note", "").strip()
            if note and note not in existing:
                row["note"] = (existing + ("; " if existing else "") + note)[:1000]
                row["verified"] = False
                applied.append({"id": key, "value": "", "note": note, "note_only": True})
            else:
                skipped.append({"id": key, "reason": "Note already present"})
            continue
        if row and row.get("old") and not overwrite:
            skipped.append({"id": key, "reason": "Already has a last-year answer"})
            continue
        previous = dict(row or {})
        existing = previous.get("note", "").strip()
        new_note = existing
        if note and note not in existing:
            new_note = (existing + ("; " if existing else "") + note)[:1000]
        if previous.get("old") == value and previous.get("note", "") == new_note and previous.get("verified") is False:
            skipped.append({"id": key, "reason": "Answer already matches"})
            continue
        updated = {**previous, "old": value, "verified": False}
        if new_note:
            updated["note"] = new_note
        data[key] = updated
        applied.append({"id": key, "value": value, "note": note})
    return {"applied": applied, "skipped": skipped}
