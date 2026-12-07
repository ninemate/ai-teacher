# Security

This system handles private library content and private user questions. Treat it as sensitive.

## Required Baseline

- no secrets in git
- `.env.example` only
- Vault or external secret handling for real passwords
- read-only network-share mount by default
- private access path for the UI
- private services with no egress to the internet (see [Network Egress](#network-egress))

## Access Model

Three layers, each useful on its own:

1. **VPN** (WireGuard or Tailscale) is the network path from the phone to the host. See [mobile-access.md](mobile-access.md).
2. **HTTPS** in front of the app: the Caddy container in the compose stack (internal-CA certificate by default, real certs optional; see [https.md](https.md)), or the VPN's own TLS, e.g. Tailscale Serve. This is the baseline, not an option.
3. **App login** built into the API: every page and API route needs a session, except the ones listed below.

### Routes Without Login

| Route | Why |
|---|---|
| `GET /health` | container and Ansible health checks |
| `GET /login`, `POST /login` | the login page itself |
| `/static/*` | CSS and JS for the login page; no private data |

Everything else answers `401` without a session (a browser asking for a page is redirected to `/login`): `/`, `/chat`, `/quiz`, `/summary`, `/flashcards`, `/sources`, `/workspaces`, `/study/*`, `/docintel/*`, `/listen/*`, `/tutor/*`, `/media/*`, `/meetings/*`, `/speech/*`, `/interpreter/*`, `/voice/*`, `/account/*`, `/admin/*`, `/ingest/*`, `/session`, `/logout`, `/docs` and `/openapi.json`. The check is a default-deny middleware, so a new route is protected without any extra code. `tests/test_api_auth.py` walks every registered route to keep it that way.

### Admin-only routes

`/admin/*` (accounts, sessions, workspaces, indexing runs, exclusions, inventory, audit log and its CSV export), `/ingest/status`, `/ingest/schedule`, `/ingest/reindex` and `/interpreter/latency?scope=all` need the `admin` role. The `/admin` routes share one router-level guard, so a new admin route cannot forget the check; a refused call is recorded as `admin.denied` in the audit log.

## App Login

### Users

Users come from configuration, not from a database. Each user is `username:argon2-hash`; several are separated by `;`:

```bash
# .env — single quotes, because the hash contains `$`
TEACHER_AUTH_USERS='alice:$argon2id$v=19$m=65536,t=3,p=4$...;bob:$argon2id$v=19$...'
```

Alternatively, point `TEACHER_AUTH_USERS_FILE` at a file inside the api container (for example a mounted Docker secret) with one `username:hash` per line; `#` starts a comment. Both sources are merged.

Usernames may contain letters, digits, `.`, `_` and `-`. A malformed entry, or a plaintext password in place of a hash, stops the API from starting.

### Roles and workspace isolation

Every configured account has the `user` role unless its username is listed in `TEACHER_AUTH_ADMINS` (comma-separated); those accounts have the `admin` role. Unknown admin names stop the API from starting. Roles are configuration, not client-supplied fields. Administrators can access all workspaces and indexing status; regular users can access only workspaces they own or that have been shared with them.

Each account gets a private workspace (`user:<username>`). Users may create additional knowledge bases with `POST /workspaces` and share one with another configured account using `POST /workspaces/{id}/shares` with `{"username":"anya","permission":"read"}` or `"write"`. The owner can revoke access with `DELETE /workspaces/{id}/shares/{username}`. Read shares permit retrieval and citations; write shares also permit modifying and deleting content. The API derives workspace access from the authenticated session and applies it to source listings, retrieval, study items, attempts, flashcard reviews and document deletion. Supplying another workspace ID or source path does not grant access. Unshared IDs are returned as not found.

Document Intelligence jobs and results (`/docintel/*`) are scoped the same way, to the workspace of the person who started them; see [document-intelligence.md](document-intelligence.md) for the stale-result rule when a source is deleted. Documents and chunks store their workspace in SQLite and in each Qdrant payload. Every vector search requires a server-generated workspace filter. Stored quizzes and flashcard decks are scoped to their owner workspace; attempts and cards inherit access through their parent. Chat prompts and retrieved snippets are not persisted as chat history.

Some data belongs to one account only and is never shared through a workspace share, and administrators do not see it either: photos and their text (`/media`), meeting recordings and transcripts (`/meetings`), tutor history and profile (`/tutor`), Smart Talk and Elevator Speech attempts and recordings (`/speech`), saved interpreter sessions (`/interpreter/sessions`), and listening lists, positions and bookmarks (`/listen`). Every lookup filters by the signed-in account, so another account's ID answers `404`, like an ID that does not exist. Listening also re-checks that the document is still in one of the account's workspaces before it returns text or audio.

Deleting a source with `DELETE /sources/{document_id}` removes its Qdrant points, SQLite chunks, OCR marker, listening lists, bookmarks and cached audio, and quizzes or decks in that same workspace that cite or are scoped to the source. Derived items belonging to another workspace remain private, even if they cite a shared source. A user cannot delete an unshared source, even if they know its numeric ID. The ingestion status, schedule and reindex endpoints on the API are admin-only. Scheduled indexing uses the `workspace` configured on each watched folder; create the workspace first and put its ID in `config/ingestion/ingestion.yml`:

```yaml
watch:
  folders:
    - path: Books/Physics
      workspace: user:apa
```

For compatibility, a watched folder without `workspace` is assigned to the restricted `legacy` workspace. On API startup, that workspace is claimed by the single configured admin, or by the only configured account when there is one. With multiple accounts and no single admin, the legacy workspace remains inaccessible to regular users until an administrator assigns or shares it. Existing vectors without a workspace payload are excluded from search; run a full reindex after upgrading so indexed points receive workspace payloads.

Make a hash:

```bash
make hash-password            # runs `python auth.py` in the api image, asks for the password twice
```

or, with `argon2-cffi` installed locally:

```bash
python -c "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass()))"
```

To change a password, replace the hash and restart the api container. Sessions created with the old password stop working. Removing a user ends their sessions too.

If `TEACHER_AUTH_USERS` is empty the app stays closed: nobody can log in, and the API logs a warning at startup. `TEACHER_AUTH_DISABLED=true` turns the login off entirely; use it only for a throwaway local experiment, never on a host reachable from another device.

### Sessions

- After login the browser gets a random `teacher_session` cookie. Only its SHA-256 is stored, in the `auth_sessions` table of the SQLite metadata database, so a copy of the database does not hand out live sessions.
- The cookie is `HttpOnly`, `SameSite=Lax` and `Path=/`. It lasts `TEACHER_SESSION_TTL_HOURS` (default 720, 30 days, so the phone does not ask every day). The lifetime is absolute, counted from login; there is no separate idle timeout. Lower the setting if accounts are used on shared devices.
- Each account can list its own active sessions and recent sign-in events, and end every other session (`/account/sessions`, the "Fiók" view); an administrator can end any session from the admin panel.
- `Secure`: with `TEACHER_COOKIE_SECURE=auto` (default) the cookie is marked Secure when the request came over HTTPS, either directly or through a proxy that sets `X-Forwarded-Proto: https` (the compose proxy does, and replaces any value a client sent). Set `TEACHER_COOKIE_SECURE=true` once the app is only reached through HTTPS; `prod` does.
- Logout (`POST /logout`, the "Kijelentkezés" button) deletes the session on the server, not only in the browser.
- Sessions survive an API restart. To log everyone out, delete the rows from `auth_sessions` or change the passwords.

### CSRF

- Each session has its own CSRF token. The UI reads it from the page (`<meta name="csrf-token">`) or from `GET /session`, and sends it as `X-CSRF-Token` on every `POST`, `PUT`, `PATCH` and `DELETE`. Requests without a matching token get `403`.
- The login form uses a double-submit token: a short-lived `teacher_login_csrf` cookie that must match the hidden form field.
- Any state-changing request whose `Origin` header names a different host than the request's `Host` is rejected with `403`.
- `SameSite=Lax` keeps the session cookie off cross-site `POST`s as a further layer.

### Login Rate Limiting

Failed logins are counted per client address and per (existing) username in a sliding window: `TEACHER_LOGIN_MAX_ATTEMPTS` (default 10) within `TEACHER_LOGIN_WINDOW_SECONDS` (default 900). Once either limit is hit, the login page answers `429` with `Retry-After` and a Hungarian message, even for the right password, until the window passes. A successful login clears that user's counter.

An attempt is counted before its password is checked, in the same step as the limit check, so a burst of parallel guesses gets exactly `TEACHER_LOGIN_MAX_ATTEMPTS` password checks, not one per request. The limits must be at least 1; `0` stops the API from starting.

Notes:

- The counter lives in the API process's memory. The API runs as a single process; a restart clears the counters.
- The limit and the audit log use the client's own address, not the proxy's, so one person's typos do not lock out everyone behind the proxy. See [Client Addresses](#client-addresses) for which hops are trusted to say who the client is.
- An attacker who can reach the login page can lock a user out for a window. The VPN keeps that population small.
- Unknown usernames cost the same password-hash check as wrong passwords, so response time does not reveal which usernames exist.

### Client Addresses

Each hop believes `X-Forwarded-For` only from the hop directly in front of it, and only when it is configured to:

```mermaid
flowchart LR
    B[Browser] -->|any X-Forwarded-For is dropped| H["Host proxy (optional, Ansible)"]
    H -->|X-Forwarded-For: client| P[Compose proxy]
    B -->|any X-Forwarded-For is dropped| P
    P -->|"X-Forwarded-For: client (exactly one)"| A[API]
    O[Other services on the private network] -.->|header ignored, own address used| A
```

- **API:** reads `X-Forwarded-For` only from peers in `TEACHER_TRUSTED_PROXIES` (host names, addresses or networks). Compose sets it to `proxy`, and the API looks that name up again every time a request comes from its address, so when the proxy is recreated and its old address goes to another service, that service is not believed even for a moment. A request from any other peer, such as the ingestion or voice service, is taken at that peer's own address whatever header it sends. Unset, the API trusts no one.
- **Compose proxy:** believes an incoming `X-Forwarded-For` only from `TEACHER_PROXY_TRUSTED_UPSTREAMS` (default: only itself, which means no one in front), reads it from the right (`trusted_proxies_strict`), and sends the API exactly one address, the client it worked out.
- **Host proxy:** the optional host-level Caddy from the Ansible deploy (`teacher_enable_reverse_proxy`) trusts nobody in front of it, so it replaces whatever a client sent. The deploy sets `TEACHER_PROXY_TRUSTED_UPSTREAMS` to the one address the host proxy reaches the compose proxy from, the edge network's gateway, and recreates the compose proxy when that changes. In that setup `teacher_proxy_host` must equal `teacher_caddy_domain`; the deploy checks it.

If you put another proxy in front of the compose proxy, add its address to `TEACHER_PROXY_TRUSTED_UPSTREAMS` and make sure it overwrites `X-Forwarded-For` rather than passing a client's value on.

### Response Headers

Every response carries `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: same-origin` and a `Content-Security-Policy` that allows only same-origin scripts, styles and connections (`/docs` and `/redoc` are exempt from the CSP because Swagger loads from a CDN; they still need login). Everything except static files is `Cache-Control: no-store`, so answers, photos and recordings do not linger in the phone's browser cache.

## Uploads and Model Output

### Uploads

| Upload | Limits and checks |
|---|---|
| Photos (`/media/items`) | 10 MB; the real format (JPEG, PNG or WebP) and pixel count (24 MP) are read from the header before decoding, so a decompression bomb is refused without allocating it; EXIF (location included) is dropped and only a re-encoded preview is kept; OCR has a time limit (`MEDIA_OCR_TIMEOUT_SECONDS`); photos per account are capped (`MEDIA_MAX_ITEMS_PER_USER`). |
| Meeting recordings (`/meetings/jobs`) | streamed to a private file (mode 600, server-chosen name) with a 512 MB cap enforced while reading; the client's file name is stripped to a display name and only its extension is checked; decoding runs with `ffmpeg` restricted to local file protocols and known containers, a memory cap, a per-chunk deadline and a 4-hour limit; three active jobs per account; the upload is deleted when the job finishes, is cancelled or deleted. |
| Voice, interpreter and speech recordings | `VOICE_MAX_UPLOAD_MB` in the API and again in the voice service, `VOICE_STT_MAX_SECONDS` per recording; only the extension is passed on as a decoder hint; the voice service decodes into a temporary directory that is removed afterwards. Elevator Speech keeps the newest `SPEECH_AUDIO_KEEP` recordings per account in a folder named by a hash, with server-chosen file names. |
| Library documents | come from the read-only library share, not from browsers; only the watched folders are indexed. |

The compose proxy caps request bodies at 100 MB (512 MB for meeting uploads) before they reach the API.

### Model output and document text

The UI builds every page element with `textContent` and DOM nodes, never `innerHTML`, so model answers, document text, file names and user names are shown as text, not markup; the CSP forbids inline scripts as a second layer. Exports (Markdown, plain text, SRT, CSV, JSON) are sent as downloads (`Content-Disposition: attachment`); CSV cells that a spreadsheet would treat as a formula get a leading apostrophe.

Document text and photo text go into model prompts, so a document can contain instructions aimed at the model (prompt injection). The model has no tools: its output is only shown, stored as the user's own result or turned into flashcards when the user saves them. It cannot read other users' data, call services or change settings. Treat answers from untrusted documents as untrusted text.

## Containers

Every compose service runs with `no-new-privileges` and `cap_drop: [ALL]`. The services that write data folders keep only `CHOWN`, `DAC_OVERRIDE` and `FOWNER`, because those folders may belong to another host account; the proxy keeps `NET_BIND_SERVICE` for ports 80/443 and `DAC_OVERRIDE` for certificate files. `tests/test_compose_hardening.py` checks every compose file, and the container e2e job in CI starts the api, ingestion, Qdrant, Ollama and proxy containers with these settings on every pull request. Not covered by that job, so check them before you rely on them: the voice overlay (run the CI workflow by hand with the voice round trip, or `bash scripts/e2e.sh --voice`), and the NVIDIA overlays, including the second Ollama instance, which need a GPU host (start them and run one transcription or chat there). The processes still run as root inside their containers; moving them to an unprivileged user needs the existing data folders re-owned on each host, so it is a separate, planned step. HSTS belongs on the HTTPS terminator; the compose proxy sends it (off by default until real certs are used, see [https.md](https.md)) and so does the Ansible Caddy template.

## Ingestion Service

The ingestion service lives on the internal compose network and publishes no host port. It is reached inside the stack (the API calls `http://ingestion:8081`) or from the stack host with `docker compose exec` / `make test-ingest`. Its `/ingest/status`, `/ingest/schedule` and `/ingest/reindex` endpoints require `Authorization: Bearer ${TEACHER_INGEST_TOKEN}`; `/health` stays open for health checks.

- Administrators reach `GET /ingest/schedule`, `GET /ingest/status` and `POST /ingest/reindex` through the API, which adds the token, so users never handle it. The API's status response reads the aggregate run from the shared SQLite file. A reindex during a running (for example scheduled) run answers `409`; an unreachable ingestion service answers `502`.
- If `TEACHER_INGEST_TOKEN` is empty the endpoints refuse every call (`503`). Generate one with `openssl rand -hex 32`.
- The Ansible deploy keeps the token already in the host's `.env`, or generates one on first deploy, unless `teacher_ingest_token` is set. `reindex.yml` and `make test-ingest` read it from `.env`.

```bash
# from the stack host; reads the token the deploy put in the stack's .env
make test-ingest
```

## Voice Service

The optional `voice` container has no published port and no authentication of its own, like Qdrant and Ollama: only containers on the Compose network reach it. Browsers reach it only through the API's `/voice/status`, `/voice/transcribe` and `/voice/speak`, which need a session, and the POSTs also need the CSRF token.

- Uploads are capped at `VOICE_MAX_UPLOAD_MB` in both the API and the voice service, and recordings at `VOICE_STT_MAX_SECONDS`. Text to read is capped at `VOICE_TTS_MAX_CHARS`.
- The client's file name is never used as a path: only its extension is passed on, as a decoder hint, and uploads go to a private temporary directory that is deleted after transcription.
- A voice can only be chosen from `VOICE_TTS_VOICES`, so a request cannot point the loader at another file.
- Recordings and transcripts are not stored or logged; the log has only durations and timings.
- The UI plays the generated audio from `blob:` URLs, which the CSP allows with `media-src 'self' blob:`.

## Network Egress

Requirement "Private AI v1.1" (acceptance test 11): private AI services must not send library content or user questions to an external AI cloud, and the block must be a technical rule, not a promise. There is no deployment layer above compose, so the rule lives in `compose/docker-compose.yml`:

- `api`, `ingestion`, `voice`, `qdrant` and `ollama` all attach to one network named `${COMPOSE_PROJECT_NAME}_private` with **`internal: true`** — the Docker equivalent of `docker network create --internal`. Containers on it get no route to the internet: outbound packets cannot leave the host, and (verified, Docker 29) published ports on the network do not bind, so an internal service is also un-reachable even by accident.
- Only the Caddy reverse proxy (`compose/docker-compose.proxy.yml`) is additionally on the routable edge network (`default`) and the only service that pins host ports (HTTPS + the plain-HTTP redirect). Remote access is VPN-only; no port forwarding of private services exists, and none is needed: everything the browser needs goes through the proxy.
- The API and the ingestion service publish **no host ports at all**. The UI/API is reached through the proxy; the ingestion service only from inside the network (the API, or `docker compose exec`).

### Model updating is offline work

Downloads are not a runtime activity on the private network:

- The embedding model is baked into the `api` and `ingestion` images at build time (`services/*/Dockerfile`); switching it means a rebuild with the new `EMBEDDING_MODEL`, which is an explicit build step on a machine with internet.
- Ollama models are pulled with `make model-update` (`scripts/model-update.sh`): it attaches the running `ollama` container to the edge network, pulls the asked models, then disconnects it again. The disconnect is part of the run: the update fails, with recovery steps printed, if the container cannot be un-attached, so the egress exception never stays on silently. It also stocks the egress probe's image (`busybox:1.36`), which never pulls on its own. Since the Dockerfiles haven't changed, the pull is the only channel that touches the internet; everything else — queries, OCR, embedding, HTTPS — runs entirely locally. The API startup only *checks* that the configured chat model is installed and warns otherwise (pointing at `make model-update`); it never asks Ollama to download anything.

The egress rule is re-provable at any time with `make test-egress` (`scripts/test-egress-block.sh`), which runs in three layers:

1. **config** — audits the merged compose config (networks, exclusivity and ports of every service, `internal: true` on the private one) without touching the stack;
2. **containers** — audited against the same rule with `docker inspect` (`egress_check.py`), catching accidental host-port publishing or stray network attachment;
3. **probe** — a disposable container joins the private network and must fail to reach public IPs (TCP 53/443 to assorted resolvers) plus a DNS answer; the audit also checks the containers in part 2 above, and a DNS query attempt is included, so a quiet DNS leak (used by several telemetry paths) trips it too. The probe image never pulls from a registry (`pull_policy: never`), so the test runs network-free; stock `busybox:1.36` on the host once while online (`docker pull busybox:1.36`, or `make model-update` does it).

Run `make test-egress` after any change to the compose network configuration. CI runs the config audit on every build and the full three-part audit on the deployed host.

### Layers under the egress rule

An internal network has no route to the internet by itself, but the ways around it exist and are checked for: a `docker network connect`, a second network on a service or a different resolver outside Docker (which the audit and the probe catch, both locally and in the playbook/CI). Host-level firewall (nftables/ufw) rules on the Docker bridge interfaces would add defence in depth for paths outside Docker; they are not automated for now — the repo has one deployment layer, compose, and the rule lives where the stack runs.

## Exposure Rules

- Keep Qdrant, Ollama, the voice service, the ingestion service and the API on the `private` network only (`internal: true`, no host ports).
- Keep the API internal: it is reached through the compose proxy's HTTPS (or VPN TLS), never through a forwarded host port.
- Only the compose proxy pins host ports; set `TEACHER_PROXY_BIND=127.0.0.1` unless the VPN needs otherwise.
- Prefer VPN for remote access, with HTTPS and app login on top.
- Run `make test-egress` after any change to the compose network configuration; run it again after `make model-update`.
- Never run with `TEACHER_AUTH_DISABLED=true` on a reachable host.

## Secrets

| Secret | Where |
|---|---|
| `TEACHER_AUTH_USERS` (argon2 hashes) | `.env` on the host; Ansible var `teacher_auth_users` from Vault; GitHub secret `TEACHER_AUTH_USERS` for the self-hosted deploy |
| `TEACHER_AUTH_ADMINS` (account names) | `.env` on the host; Ansible var `teacher_auth_admins` |
| `TEACHER_INGEST_TOKEN` | `.env` on the host, generated by the deploy |
| network-share credentials | Ansible Vault |

Hashes are not passwords, but treat them as secrets anyway: an offline guess against a weak password is cheap.

## Logging

- User prompts and retrieved snippets may be sensitive.
- Avoid shipping logs to third-party services without explicit consent.
- Rotate logs and keep retention short unless needed.
- Passwords, session tokens and the ingest token are never logged by the app. The audit log holds event names, account names, opaque IDs and source addresses, never document text, titles or file contents. Model-service errors are logged on the server; the browser gets a plain message without internal addresses.

## Local Storage Privacy

The local SSD stores:

- embeddings
- chunk text payloads
- SQLite metadata, including session hashes
- model cache
- logs

That means the host itself becomes part of the trust boundary.

## Audit and session administration

Authenticated administrators can inspect the audit log and revoke sessions in the admin panel. Ordinary users can inspect their own recent session activity and revoke their other sessions. Administrative endpoints enforce the role on the server and unsafe requests require the existing CSRF protection. Account names and roles come from `TEACHER_AUTH_USERS`, `TEACHER_AUTH_USERS_FILE` and `TEACHER_AUTH_ADMINS`; edit the server configuration and restart the API to change them.

Recorded events: `login.success`, `login.failure` (the username only when it is a configured account, since a mistyped username can be a password), `login.throttled` (attempts refused by the login rate limit, recorded at most once a minute per address so unauthenticated clients cannot grow the log), `logout`, `session.expired`, `session.revoked`, `workspace.create`, `workspace.share`, `workspace.unshare`, `document.delete`, `document.exclude`, `document.restore`, and administrative actions under `admin.` (`admin.session_revoke`, `admin.exclusion_restore`, `admin.reindex`, `admin.audit_export`, `admin.denied` for a refused admin request, and `admin.workspace_override` when an administrator changes a workspace they can reach only through the admin role). Targets are opaque identifiers: `<workspace>:<grantee>:<permission>` for shares, `<workspace>:excl:<id>` for exclusions and their restores (so a restore matches the exclusion it undoes), `<workspace>:doc:<id>` for deleted documents. Backup and restore run as host scripts, outside the API, so they are not in this log.

Security events record the actor, event, opaque target identifier, time and the client's address: the directly connected peer, or, when that peer is the compose proxy, the client address it forwarded (see [Client Addresses](#client-addresses)). Passwords, session cookies, CSRF tokens and document contents are not recorded. Audit data can still reveal account activity and should receive the same access and backup protection as the metadata database. The log is append-only through the application except for retention pruning; a database administrator can alter it, so it is not tamper-proof.
