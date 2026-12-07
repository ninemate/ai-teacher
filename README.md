# ai-teacher

Self-hosted Hungarian teacher-agent MVP for a private document library.

This repository is self-contained: it has its own Compose files, Ansible playbooks, service names, data directories, documentation, and deployment assumptions.

## What This Repo Implements

- Mounted network-share based document library access
- Incremental document ingestion for PDF, EPUB, TXT, Markdown, DOCX, and DRM-free MOBI/AZW/AZW3, limited to configured watched folders
- Scheduled indexing (interval or cron) inside the ingestion service, plus manual reindex
- OCR (Tesseract, `hun+eng`) for scanned PDF pages, cached locally and resumed across runs
- Local metadata state in SQLite
- Local vector search in Qdrant
- Local LLM runtime via Ollama
- Hungarian-first RAG chat API and mobile-friendly web UI behind a built-in login (argon2 users, sessions, CSRF)
- Stored quizzes and flashcard decks generated from the library, with source references, spaced-repetition review for cards and quiz attempt history (`/study/...`)
- Language tutor for Hungarian and English: learner profile with CEFR level and goal, text or hands-free voice conversation, role-play, listening and written correction with Hungarian explanations, practice from library documents and flashcard decks, progress by error type and level (`/tutor/...`, see `docs/language-tutor.md`)
- Document Intelligence: whole-document summary, structured extraction (CSV/Markdown export), comparison and gap analysis, task list with proposals, and hu-en/en-hu translation as background jobs with progress, cancel, resume and per-person results, each item with its source file and page or chapter (`/docintel/...`, see `docs/document-intelligence.md`)
- Photo text (Média): photos from the phone camera or image files read with local Tesseract OCR (EXIF rotation, contrast, deskew), uncertain words marked, HU↔EN translation and explanation by the local model, chosen phrases saved as a flashcard deck on request; photos are private to each person (`/media/...`, see `docs/photo-text.md`)
- Ansible-driven deployment to a dedicated host or VM
- Optional offline Hungarian voice: dictation with faster-whisper and read-aloud with Piper, both on the CPU by default (`make dev-up-voice`, see `docs/voice-hungarian.md`)
- Meetingek: uploaded meeting audio or video becomes a timestamped, searchable transcript plus a summary, decisions, open questions and action items that point back to the transcript, with Markdown/TXT/SRT export (`/meetings/...`, needs the voice service; see `docs/voice-hungarian.md`)
- Optional NVIDIA overlay

## Chosen MVP Stack

- UI and API: custom `FastAPI` service
- RAG storage: `Qdrant`
- Metadata and ingestion state: `SQLite`
- Local inference runtime: `Ollama`
- Embeddings: `sentence-transformers` with `intfloat/multilingual-e5-base`
- Ingestion glue: custom lightweight service reading from the mounted share
- Remote access: prefer `WireGuard` or `Tailscale`; optional reverse proxy

Why this stack:

- It stays small enough for a single consumer NVIDIA GPU and a modest amount of RAM (see [docs/model-selection.md](docs/model-selection.md))
- It avoids a heavy all-in-one AI platform
- It keeps custom code limited to ingestion and RAG glue
- It is easy to migrate to another host later

## Resource Expectations

- Do not assume the full library fits on local SSD.
- Source documents remain on the mounted share.
- Indexed chunk text, vectors, SQLite metadata, model cache, and logs are stored locally.
- Size the chat model to the VRAM you actually have free: model weights plus context (KV cache) plus anything else sharing the GPU (voice on the GPU, other workloads) must fit. A quantized 7B to 8B model is a common starting point; see [docs/model-selection.md](docs/model-selection.md).
- Voice is optional and uses no VRAM by default; the voice container needs about 2-2.5 GB of RAM at peak (Whisper turbo plus Piper voices).

## Quick Start

This is the local development path. To install on a real host (NVIDIA GPUs, NAS share, Ansible), follow [docs/first-install.md](docs/first-install.md).

1. Copy `.env.example` to `.env` and adjust paths and credentials. Set `TEACHER_AUTH_USERS` (`make hash-password`) and `TEACHER_INGEST_TOKEN` (`openssl rand -hex 32`).
2. Ensure your network share is mounted at `TEACHER_MOUNT_POINT`.
3. Copy `config/ingestion/ingestion.example.yml` to `config/ingestion/ingestion.yml` and list the folders to index under `watch.folders` (paths relative to the share; `.` is the whole share). Without it nothing is indexed. The same file turns on scheduled indexing.
4. Start the local dev stack:

```bash
make dev-up
```

5. Pull a chat model — the private services have no egress, so model updates are an explicit step through a temporary edge-network connection:

```bash
make model-update   # pulls OLLAMA_MODEL from .env (see docs/security.md)
```

6. If you need LAN or phone access during testing, set `TEACHER_PROXY_HOST` and `TEACHER_PROXY_BIND=0.0.0.0` in `.env`; the HTTPS proxy and certificate trust are described in [docs/https.md](docs/https.md).

7. Trigger indexing (or wait for the schedule):

```bash
make ingest-now           # starts a run of the watched folders, from inside the private network
make test-ingest          # status and counts of the last run
```

8. Open the UI and log in:

```text
https://localhost:8443
```

The certificate is from Caddy's local CA; see [docs/https.md](docs/https.md) to trust it. The private services publish no host ports; only the proxy is exposed, and `make test-egress` proves they cannot reach the internet (see docs/security.md).

## Tests

```bash
pip install pytest sqlalchemy pydantic-settings fastapi httpx \
  argon2-cffi python-multipart jinja2 pyyaml croniter tzdata \
  PyMuPDF Pillow pytesseract beautifulsoup4 ebooklib mobi lingua-language-detector python-docx
python -m pytest
```

`make test-e2e` tries the whole stack with a small model and Hungarian fixtures; see [docs/local-dev.md](docs/local-dev.md#testing-the-whole-stack).

CI runs Ruff, mypy, pytest with Hungarian and English OCR, the three image builds, and the container trial
with live egress checks on GitHub-hosted runners. The self-hosted deploy job runs only when
started by hand on `main` with `deploy` enabled.
See [CI coverage](docs/local-dev.md#ci-coverage).

The study tests use a mocked LLM and retriever; no Ollama or Qdrant is needed. The voice tests mock Whisper and Piper;
a real Piper-to-Whisper round trip runs when `VOICE_TEST_PIPER_DIR` points to downloaded voices (see `docs/voice-hungarian.md`). The OCR tests mock Tesseract;
a smoke test with the real engine runs only when `tesseract` with the `hun` and `eng` language packs is installed.
The OCR-through-ingestion tests also need `qdrant-client` (or the full `services/ingestion/requirements.txt`)
and are skipped without it; the embedding model is stubbed.

The compose-level egress rule ("private services cannot reach the internet") is proven separately, runnable
locally without CI: `make test-egress` (`scripts/test-egress-block.sh` + `scripts/egress_check.py`). Its config
audit needs only Docker and the compose config; the live probe needs running containers. See docs/security.md.

## Architecture

```mermaid
flowchart TD
  Phone[Phone] -->|VPN or HTTPS| UI[FastAPI Web UI]
  UI --> API[Teacher API]
  API --> OLLAMA[Ollama Runtime]
  API --> QDRANT[(Qdrant)]
  API --> SQLITE[(SQLite Metadata)]
  API -->|reindex, schedule status| INGEST
  Share[Mounted Network Share] -->|watched folders| INGEST[Ingestion Service + scheduler + OCR]
  INGEST --> QDRANT
  INGEST --> SQLITE
```

The deployment view and the planned architecture (per-user isolation, page-level citations, egress blocking) are in [docs/architecture.md](docs/architecture.md).

## Security Warnings

- Do not expose the UI publicly. Use a VPN, with HTTPS in front; the app login is a further layer, not a replacement.
- Do not commit network-share credentials or `.env`.
- Prefer `WireGuard` or `Tailscale` for phone access.
- The UI and API require a login (`TEACHER_AUTH_USERS`, argon2 hashes); see `docs/security.md`.
- The ingestion `/ingest` endpoints require `TEACHER_INGEST_TOKEN`.
- Indexed chunk text is stored locally. Treat the local SSD as sensitive data.

## Repo Layout

The repo is structured for deployment first:

- `compose/` for runtime definitions
- `ansible/` for deployment and share mounting
- `services/` for the thin custom glue services
- `config/` for prompts and operator-facing examples
- `docs/` for architecture, ops, security, and staged voice decisions

## Current Status

Implemented now:

- Separate deployable stack (Compose, Ansible, CI deploy to a self-hosted host)
- Text-first RAG chat with sources, Hungarian prompts
- Ingestion of watched folders only, incremental (size + mtime, then hash), with safe handling of an unmounted share
- Scheduled indexing (interval or cron, `run_on_startup`), sharing one lock with manual reindex; status at `GET /ingest/schedule`
- OCR for scanned PDF pages: per-page cache, per-file time and page limits, time-limited files resumed by later runs, interrupted runs recorded and picked up again
- App login for the UI and every API route (argon2 users from config, server-side sessions, CSRF, login rate limits); ingestion endpoints behind a bearer token
- Stored quizzes and flashcard decks with source references, SM-2 card review and quiz attempt history
- Document Intelligence jobs (summary, extract, compare, tasks, translate) on the local model, one at a time with chat first, stored per person; translations are kept apart from the index. Quality on a small CPU model is poor; opt-in indexing of results and links to open a source at its page are not built yet
- Photo text recognition and HU↔EN translation from the phone, with per-person storage and delete; an optional local vision model behind `MEDIA_VISION_MODEL`
- Mobile-friendly web UI
- HTTPS in front of the UI via an optional Caddy overlay (`compose/docker-compose.proxy.yml`, see [docs/https.md](docs/https.md))
- MOBI/AZW/AZW3 ingestion (pure-Python unpack to EPUB/HTML; DRM-protected books are skipped with a logged reason)
- Optional offline Hungarian voice service: Piper TTS (three Hungarian voices) and faster-whisper STT, wired into the API and UI
- Tolmács: push-to-talk Hungarian ↔ English interpreter with Fast and Professional modes, saved sessions and measured per-stage latency (see `docs/interpreter.md`)
- Listening to library documents (PDF, DOCX, EPUB, MOBI, OCR text) with sections, speed, bookmarks and resume across devices; audio is made per segment on demand and cached with a size bound (see `docs/voice-hungarian.md`)
- Speaking practice: Smart Talk (conversation skills with virtual partners, in Hungarian or English) and Elevator Speech (timed 30/60/90 s pitches with a scoring sheet, follow-up questions and replay). Shared speech metrics include pace, pauses, filler words and question ratio; attempts and recordings are stored per user (see `docs/architecture.md`)

Not implemented yet:

- Listening speed and playback checked on the target host and on real phones (measured so far on a desktop CPU only, in a desktop browser)
- Voice latency and GPU use measured on the target host (the numbers in `docs/voice-hungarian.md` are from a desktop CPU)
- OCR for image-only EPUB/DOCX
- SSO or an identity provider (users are configured in `.env`)

## Next Docs

- [Architecture](docs/architecture.md)
- [First install, from a bare host to a working app](docs/first-install.md)
- [Ansible Deploy](docs/ansible-deploy.md)
- [Network Share](docs/network-share.md)
- [Document Ingestion](docs/document-ingestion.md)
- [Document Intelligence](docs/document-intelligence.md)
- [Photo Text](docs/photo-text.md)
- [Model Selection](docs/model-selection.md)
- [Mobile Access](docs/mobile-access.md)
- [Voice Hungarian](docs/voice-hungarian.md)
- [Tolmács interpreter](docs/interpreter.md)
- [Security](docs/security.md)
- [HTTPS Reverse Proxy](docs/https.md)
- [Operations](docs/operations.md)
- [Open Questions](docs/open-questions.md)
