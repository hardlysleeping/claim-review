# Claim Review · California DE 1101ID

A local-first web app for reviewing a California Unemployment Insurance Application (DE 1101ID) before faxing. Upload photos of last year's application, let a **local vision model** transcribe answers into the "Last year" column, compare them with this year's answers, and export a filled 12-page PDF or an 11-page fax draft.

- **Local AI recommended** — talks to an OpenAI-compatible server such as LM Studio or Unsloth Studio. No cloud service is required.
- **Remote API opt-in with ZDR** — using a remote API such as OpenRouter for this form is **not recommended**, because photos and answers can include SSN, driver's license, address, and employment history. If you use one anyway, use a provider with **Zero Data Retention (ZDR)**. The app requires an explicit acknowledgment, forces OpenRouter request-level ZDR, and can be locked to local-only with `ALLOW_REMOTE_AI=0`.
- **Docker-ready** — one container, one data volume, no external assets or telemetry.
- **Per-browser workspaces** — each session gets an HttpOnly, SameSite=Strict cookie and its own folder on the server, so one browser's draft and photos are not visible to another.

## Quick start with Docker

```sh
docker compose up -d --build
```

Open <http://localhost:8080>. The compose file maps `host.docker.internal` to the host gateway, so the container can reach LM Studio or Unsloth running on your machine. The default endpoint inside Docker is `http://host.docker.internal:1234/v1` (LM Studio).

Without Compose:

```sh
docker build -t claim-review .
docker run -d --name claim-review -p 8080:8080 \
  --add-host=host.docker.internal:host-gateway \
  -v claim-review-data:/data \
  -e AI_DEFAULT_ENDPOINT=http://host.docker.internal:1234/v1 \
  -e AI_PRESET_HOST=host.docker.internal \
  claim-review
```

The volume `/data` holds `sessions/<id>/draft.json`, `photos/`, `photos.json`, and `ai.json`. If you bind-mount a host directory instead of a named volume, make it writable by UID `10001`.

## Run without Docker

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./start.sh
```

Open <http://127.0.0.1:8080>. Data stays under `./data`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` | `127.0.0.1` (`0.0.0.0` in Docker) | Listen address |
| `PORT` | `8080` | Listen port |
| `DATA_DIR` | `./data` | Workspace storage directory |
| `AI_DEFAULT_ENDPOINT` | `http://127.0.0.1:1234/v1` | Default OpenAI-compatible base URL |
| `AI_PRESET_HOST` | `127.0.0.1` | Host used for the LM Studio and Unsloth presets |
| `AI_TIMEOUT_SECONDS` | `180` | Timeout for one vision request |
| `ALLOW_REMOTE_AI` | `1` | Set to `0` to disable all remote API endpoints and allow local/private endpoints only |

## Connect a local AI server

Open **Local AI** in the header. The dialog has presets for **LM Studio** (`:1234`) and **Unsloth Studio** (`:8888`), an endpoint field, a model picker, and an optional API key.

1. Load a **vision-capable** model in LM Studio or Unsloth Studio.
2. Start its local OpenAI-compatible server.
   - LM Studio: default base URL `http://127.0.0.1:1234/v1` (inside this app's Docker container: `http://host.docker.internal:1234/v1`).
   - Unsloth Studio: default base URL `http://127.0.0.1:8888/v1` (check the port shown in Studio; inside Docker use `http://host.docker.internal:8888/v1`).
3. In **Local AI**, press the matching preset, then **Save & detect models**.
4. Choose the vision model from the detected list and press **Save**.

The browser talks only to this app. The app's server calls the configured endpoint's `/models` and `/chat/completions` routes, so the AI server does not need CORS enabled. The API key, if any, is stored server-side and never returned to the browser.

## Remote APIs (not recommended)

**Do not send this form to a remote API unless you accept the risk and use a provider with Zero Data Retention (ZDR).** DE 1101ID contains SSN, driver's license, address, and employment details. Remote providers receive the photos and transcribed answers off your machine.

If you still choose a remote API:

- The endpoint box shows a warning and requires you to tick **“I understand and will use a provider with Zero Data Retention (ZDR).”** before a remote endpoint can be saved.
- **OpenRouter** has a dedicated **OpenRouter (ZDR)** preset (`https://openrouter.ai/api/v1`). Every OpenRouter `/chat/completions` request from this app includes:
  ```json
  "provider": {"zdr": true, "data_collection": "deny"}
  ```
  This forces ZDR routing per request and denies data-collection/training endpoints. After **Save & detect models**, the app also checks the key's OpenRouter `data_policy` via `/api/v1/key` and reports whether ZDR is required for every model group. For the strictest rule, set **ZDR only** in OpenRouter's **Settings → Privacy** or a guardrail; depending on account settings, OpenRouter may otherwise still route to Safety Retention endpoints even when `zdr: true`.
- **Generic remote endpoints** (any other public OpenAI-compatible base URL) can be entered manually. The app cannot enforce or verify ZDR on them; it only records your explicit confirmation.
- Model detection filters to vision-capable models when the server publishes input modalities, such as OpenRouter.
- Set `ALLOW_REMOTE_AI=0` on the server to remove the remote option entirely and keep the app local/private-network only.

OpenRouter steps:

1. In OpenRouter, open **Settings → Privacy** (or your workspace guardrail) and enforce ZDR for the model groups you plan to use; choose **ZDR only** if you want to exclude Safety Retention endpoints.
2. Create an API key and paste it into the **API key** field in **Local AI**.
3. Press **OpenRouter (ZDR)**, tick the ZDR confirmation, then **Save & detect models**.
4. Pick a vision-capable model from the detected list and press **Save**.

Remote API usage may cost money and is subject to the provider's terms. This project is not affiliated with OpenRouter or any other provider.

## Workflow

1. **Add photos** of the previous year's application (or scans). The app resizes and stores JPEG copies in this workspace. Assign each photo to a form page in the **Transcribe photos** dialog; the page is guessed from filenames or upload order and can be changed there or with **Rotate** controls.
2. Open **AI transcribe**. Each checked photo is sent to your configured model with only that page's field list. The model returns filled fields as JSON. Only **Last year** answers and review notes are written; **This year** is never changed, and existing last-year answers are kept unless you tick **Replace existing last-year answers**.
3. Review the suggested answers in the **Review** filter. Uncertain readings come back as notes with no value rather than guesses. Fill or correct anything missing, link reference photos, and press **Mark reviewed**.
4. Fill **This year** manually or with **Use last year →** where the answer is the same. The PDF preview updates live and flags format conflicts.
5. **Export PDF**:
   - **All 12 pages** — fillable PDF including EDD instructions.
   - **Fax draft · 1–11** — pages 1–11 only, matching EDD's fax instructions.

The fax draft follows the EDD instruction that page 12 should not be mailed or faxed. Always check the current official [EDD DE 1101ID instructions](https://edd.ca.gov/) for the current fax number and filing requirements. This project is not affiliated with EDD and does not submit anything.

## Privacy and data handling

- No analytics, CDNs, remote fonts, or third-party scripts. The UI loads only local assets.
- Photos and answers are stored unencrypted in the workspace folder under `DATA_DIR`. Encrypt the volume or host disk if you need at-rest protection.
- **Clear workspace** in the Local AI dialog deletes the session's draft answers, photos, and links. AI settings are kept.
- Local endpoints (loopback, private network, link-local except cloud metadata) work without confirmation. Remote endpoints require `ALLOW_REMOTE_AI=1` (the default) **and** an explicit ZDR acknowledgment stored with that workspace's settings; without the acknowledgment the server refuses the endpoint too. Cloud metadata addresses are always blocked. AI requests bypass environment proxies and HTTP redirects.
- For OpenRouter, `provider.zdr=true` restricts inference routing to ZDR endpoints (plus Safety Retention endpoints if your OpenRouter account/guardrail allows them). `data_collection="deny"` excludes training/retention endpoints. OpenRouter may still retain request metadata and screen for CSAM as described in its ZDR policy. Generic remote endpoints are not verified by this app.
- This is a single-user/local-network tool. It has session isolation but no login screen; if you expose it beyond localhost, put it behind HTTPS and authentication you trust.

## Development and tests

```sh
.venv/bin/python -m unittest discover -s tests -v
node --check static/app.js
```

`template.pdf` is the blank official California EDD form DE 1101ID (Rev. 6, 6-22). No filled application data is included in this repository.

## License

No license has been selected for this project yet.
