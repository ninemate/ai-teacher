import base64
import logging
import math
import secrets
import uuid
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import audit
import auth
import httpx
import ui_strings
from admin_routes import build_router as build_admin_router
from docintel_routes import build_router as build_docintel_router
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from interpreter_routes import build_router as build_interpreter_router
from listen_routes import build_router as build_listen_router
from listen_routes import start_periodic_sweep, sweep_orphans
from media_routes import build_router as build_media_router
from meeting_routes import build_router as build_meeting_router
from modes import assets as mode_assets
from modes import visible_modes
from pydantic import BaseModel, Field
from speech_routes import build_router as build_speech_router
from sqlalchemy import select
from study_routes import build_router as build_study_router
from teacher_common import citations, docintel_store, interpreter, listen_store, study_store
from teacher_common.audio_cache import AudioCache
from teacher_common.config import get_settings
from teacher_common.db import init_db, session_scope
from teacher_common.docintel_worker import ChatPriority, Worker
from teacher_common.embeddings import embed_query, warmup_embeddings
from teacher_common.meeting_worker import MeetingWorker, voice_failure
from teacher_common.models import DocumentRecord, ExcludedDocument, IngestRun, OcrRecord, Workspace, WorkspaceShare
from teacher_common.qdrant_store import ensure_collection, scroll_document, search
from teacher_common.workspaces import accessible_workspace_ids, ensure_personal_workspace
from tutor_routes import build_router as build_tutor_router

APP_DIR = Path(__file__).resolve().parent
PUBLIC_PATHS = {"/health", "/login"}
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
    "connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)

settings = get_settings()
auth_users = settings.auth_users()
auth_admins = settings.auth_admins()
login_limiter = auth.LoginRateLimiter(settings.teacher_login_max_attempts, settings.teacher_login_window_seconds)
app = FastAPI(title="teacher-agent-api", version="0.1.0")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.globals["t"] = ui_strings.t
listen_cache = AudioCache(settings.listen_cache_dir, int(settings.listen_cache_max_mb * 1024 * 1024))


# Upper bounds keep one request from asking for an unbounded vector search or a prompt of any size.
MAX_QUESTION_CHARS = 4000
MAX_TOP_K = 50


class ChatRequest(BaseModel):
    question: str = Field(min_length=3, max_length=MAX_QUESTION_CHARS)
    level: Literal["beginner", "intermediate", "advanced"] = "beginner"
    top_k: int | None = Field(default=None, ge=1, le=MAX_TOP_K)


class TaskRequest(BaseModel):
    topic: str = Field(min_length=3, max_length=MAX_QUESTION_CHARS)
    level: Literal["beginner", "intermediate", "advanced"] = "beginner"


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    voice: str | None = Field(default=None, max_length=100)


class ReindexRequest(BaseModel):
    full_reindex: bool = False
    remove_missing: bool = True
    confirm_removal: bool = False


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class WorkspaceShareRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    permission: Literal["read", "write"] = "read"


def _route_path(request: Request) -> str:
    # The path the router matches on. `request.url.path` is rebuilt from the Host header and can be spoofed.
    return request.scope["path"]


def _is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/static/")


def _identity(request: Request) -> tuple[str, str]:
    session = request.state.session
    return (session.username, session.role) if session else ("local", "user")


def _workspace_ids(request: Request, db, *, write: bool = False) -> set[str]:
    username, role = _identity(request)
    return accessible_workspace_ids(db, username, admin=role == "admin", write=write)


def _audit_workspace(session, request: Request, event: str, workspace_id: str, target: str) -> None:
    """Record a workspace event; an admin acting where only the admin role grants access also gets an admin.* entry."""
    username, role = _identity(request)
    ip = audit.client_ip(request)
    audit.record(session, event, username, target, ip)
    if role == "admin" and workspace_id not in accessible_workspace_ids(session, username, admin=False, write=True):
        audit.record(session, "admin.workspace_override", username, f"{event} {target}", ip)


def _require_admin(request: Request) -> None:
    username, role = _identity(request)
    if role != "admin":
        with session_scope() as db:
            audit.record(db, "admin.denied", username, _route_path(request), audit.client_ip(request))
        raise HTTPException(status_code=403, detail="Rendszergazdai jogosultság szükséges.")


@app.middleware("http")
async def require_session(request: Request, call_next):
    """Default deny: every route except health, login and static files needs a session."""
    request.state.session = None
    if request.method in UNSAFE_METHODS and not auth.origin_allowed(request):
        return JSONResponse({"detail": "A kérés másik oldalról érkezett."}, status_code=403)
    if settings.auth_enabled and not _is_public(_route_path(request)):
        token = request.cookies.get(auth.SESSION_COOKIE)
        session = await run_in_threadpool(auth.load_session, token, auth_users, auth_admins,
                                          lambda: audit.client_ip(request))
        if session is None:
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                target = _route_path(request) + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
            return JSONResponse({"detail": "Bejelentkezés szükséges."}, status_code=401)
        if request.method in UNSAFE_METHODS and not auth.csrf_valid(request, session):
            return JSONResponse({"detail": "Hiányzó vagy érvénytelen CSRF token."}, status_code=403)
        request.state.session = session
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    path = _route_path(request)
    if not path.startswith(("/docs", "/redoc")):
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
    if not path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.on_event("startup")
def startup_event() -> None:
    if not settings.auth_enabled:
        logging.getLogger("uvicorn").warning("TEACHER_AUTH_DISABLED is set: the UI and API are open to anyone.")
    elif not auth_users:
        logging.getLogger("uvicorn").warning("TEACHER_AUTH_USERS is empty: nobody can log in.")
    init_db()
    with session_scope() as db:
        audit.prune(db)
    _ensure_account_workspaces()
    _claim_legacy_workspace()
    docintel_worker.start()
    meeting_worker.start()
    ensure_collection()
    warmup_embeddings()
    _check_ollama_model()
    sweep_orphans(listen_cache)
    start_periodic_sweep(listen_cache)


def _ensure_account_workspaces() -> None:
    """Every configured account has its workspace from the start, so a watched folder can index into it before
    the account's first login."""
    with session_scope() as session:
        for username in auth_users:
            ensure_personal_workspace(session, username)


def _claim_legacy_workspace() -> None:
    """Keep a single-account installation working while multi-account legacy data stays admin-only."""
    admins = auth_admins
    owner = next(iter(admins)) if len(admins) == 1 else (next(iter(auth_users)) if len(auth_users) == 1 else None)
    if owner is None:
        return
    with session_scope() as session:
        workspace = session.get(Workspace, "legacy")
        if workspace is not None and workspace.owner_username == "legacy":
            workspace.owner_username = owner


def _check_ollama_model() -> None:
    """Warn when the configured chat model is not installed.

    Installing models is the explicit offline-update step (`make model-update`,
    scripts/model-update.sh), not a runtime download: the private services have no
    egress to the internet (docs/security.md), so a missing model could never be
    fetched here and a pull request would only stall startup.
    """
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(f"{settings.ollama_base_url}/api/tags")
            resp.raise_for_status()
        installed = {model["name"] for model in resp.json().get("models", [])}
    except (httpx.HTTPError, ValueError) as exc:
        logging.getLogger("uvicorn").warning("Could not check the installed Ollama models: %s", exc)
        return
    model = settings.ollama_model
    short_name = model.split(":", 1)[0]
    if model not in installed and short_name not in installed:
        logging.getLogger("uvicorn").warning(
            "Ollama model %r is not installed; requests to it will fail. "
            "Install it with the offline-update step: make model-update.",
            model,
        )


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    session = request.state.session
    role = _identity(request)[1]
    modes = visible_modes(role, signed_in=session is not None)
    css_files, js_files = mode_assets(modes)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "auth_enabled": settings.auth_enabled,
            "role": role,
            "modes": modes,
            "css_files": css_files,
            "js_files": js_files,
            "shell_strings": ui_strings.shell_strings(),
            "username": session.username if session else None,
            "csrf_token": session.csrf_token if session else "",
            "default_level": "beginner",
        },
    )


def _render_login(request: Request, next_path: str, error: str | None = None, status_code: int = 200) -> Response:
    login_csrf = secrets.token_urlsafe(32)
    response = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"csrf_token": login_csrf, "next": next_path, "error": error},
        status_code=status_code,
    )
    auth.set_cookie(response, request, settings, auth.LOGIN_CSRF_COOKIE, login_csrf, max_age=3600)
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/"):
    next_path = auth.safe_next(next)
    if not settings.auth_enabled or auth.load_session(request.cookies.get(auth.SESSION_COOKIE), auth_users, auth_admins):
        return RedirectResponse(next_path, status_code=303)
    return _render_login(request, next_path)


@app.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    next: str = Form("/"),
):
    next_path = auth.safe_next(next)
    if not settings.auth_enabled:
        return RedirectResponse(next_path, status_code=303)

    cookie_csrf = request.cookies.get(auth.LOGIN_CSRF_COOKIE, "")
    if not auth.same_secret(cookie_csrf, csrf_token):
        return _render_login(request, next_path, "Az űrlap lejárt. Kérlek, próbáld újra.", status_code=400)

    username = username.strip()
    client_key = f"ip:{audit.client_ip(request) or 'unknown'}"
    limit_keys = [client_key] + ([f"user:{username}"] if username in auth_users else [])
    retry_after = login_limiter.acquire(limit_keys)
    if retry_after:
        # Refused attempts are logged once a minute per address, so the log is no unauthenticated write path.
        if audit.first_in_window(client_key):
            with session_scope() as db:
                audit.record(db, "login.throttled", username if username in auth_users else None,
                             ip=audit.client_ip(request))
        minutes = math.ceil(retry_after / 60)
        response = _render_login(
            request,
            next_path,
            f"Túl sok sikertelen próbálkozás. Próbáld újra {minutes} perc múlva.",
            status_code=429,
        )
        response.headers["Retry-After"] = str(retry_after)
        return response

    if len(password) > 1024 or not auth.verify_credentials(auth_users, username, password):
        with session_scope() as db:
            audit.record(db, "login.failure", username if username in auth_users else None, ip=audit.client_ip(request))
        return _render_login(request, next_path, "Hibás felhasználónév vagy jelszó.", status_code=401)

    login_limiter.release(limit_keys)
    login_limiter.reset(f"user:{username}")
    ttl_seconds = settings.teacher_session_ttl_hours * 3600
    role = "admin" if username in auth_admins else "user"
    token, _ = auth.create_session(username, auth_users[username], ttl_seconds, role=role)
    with session_scope() as db:
        audit.record(db, "login.success", username, ip=audit.client_ip(request))
    response = RedirectResponse(next_path, status_code=303)
    auth.set_cookie(response, request, settings, auth.SESSION_COOKIE, token, max_age=ttl_seconds)
    response.delete_cookie(auth.LOGIN_CSRF_COOKIE, path="/")
    return response


@app.post("/logout")
def logout(request: Request):
    with session_scope() as db:
        audit.record(db, "logout", _identity(request)[0], ip=audit.client_ip(request))
    auth.delete_session(request.cookies.get(auth.SESSION_COOKIE))
    response = JSONResponse({"status": "logged_out"})
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return response


@app.get("/session")
def current_session(request: Request):
    session = request.state.session
    return {
        "auth_enabled": settings.auth_enabled,
        "username": session.username if session else None,
        "role": session.role if session else None,
        "csrf_token": session.csrf_token if session else None,
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/sources")
def list_sources(request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session)
        if not workspace_ids:
            return []
        rows = session.execute(
            select(DocumentRecord)
            .where(DocumentRecord.workspace_id.in_(workspace_ids), DocumentRecord.deleted.is_(False))
            .order_by(DocumentRecord.last_indexed_at.desc())
        ).scalars()
        return [
            {
                "id": row.id,
                "workspace_id": row.workspace_id,
                "source_path": row.source_path,
                "title": row.title,
                "author": row.author,
                "language": row.language,
                "file_type": row.file_type,
                "chunk_count": row.chunk_count,
                "last_indexed_at": row.last_indexed_at.isoformat() if row.last_indexed_at else None,
            }
            for row in rows
        ]


@app.get("/sources/excluded")
def list_excluded_sources(request: Request):
    with session_scope() as session:
        # Only show exclusions this user can restore (owned workspaces or write shares).
        workspace_ids = _workspace_ids(request, session, write=True)
        if not workspace_ids:
            return []
        rows = session.execute(
            select(ExcludedDocument)
            .where(ExcludedDocument.workspace_id.in_(workspace_ids))
            .order_by(ExcludedDocument.excluded_at.desc(), ExcludedDocument.id.desc())
        ).scalars()
        return [
            {
                "id": row.id,
                "workspace_id": row.workspace_id,
                "source_path": row.source_path,
                "file_name": Path(row.source_path).name,
                "excluded_at": row.excluded_at.isoformat() if row.excluded_at else None,
            }
            for row in rows
        ]


@app.post("/sources/excluded/{excluded_id}/restore", status_code=204)
def restore_excluded_source(excluded_id: int, request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session, write=True)
        row = session.execute(
            select(ExcludedDocument).where(
                ExcludedDocument.id == excluded_id,
                ExcludedDocument.workspace_id.in_(workspace_ids),
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="A kizárt dokumentum nem található.")
        _audit_workspace(session, request, "document.restore", row.workspace_id, f"{row.workspace_id}:excl:{row.id}")
        session.delete(row)
    return Response(status_code=204)


@app.delete("/sources/{document_id}", status_code=204)
def delete_source(document_id: int, request: Request):
    from teacher_common.qdrant_store import delete_points_for_source

    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session, write=True)
        row = session.execute(
            select(DocumentRecord).where(
                DocumentRecord.id == document_id,
                DocumentRecord.workspace_id.in_(workspace_ids),
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="A dokumentum nem található.")
        excluded = session.execute(
            select(ExcludedDocument).where(
                ExcludedDocument.workspace_id == row.workspace_id,
                ExcludedDocument.source_path == row.source_path,
            )
        ).scalar_one_or_none()
        if excluded is None:
            excluded = ExcludedDocument(workspace_id=row.workspace_id, source_path=row.source_path)
            session.add(excluded)
            session.flush()
            _audit_workspace(session, request, "document.exclude", row.workspace_id,
                             f"{row.workspace_id}:excl:{excluded.id}")
        delete_points_for_source(row.source_path, workspace_id=row.workspace_id)
        study_store.delete_derived_items_for_source(session, row.source_path, row.workspace_id)
        # Document Intelligence results are kept but marked stale (the person deletes them); unfinished jobs stop.
        docintel_store.mark_stale_for_source(session, row.source_path)
        session.query(OcrRecord).filter(
            OcrRecord.source_path == row.source_path,
            OcrRecord.workspace_id == row.workspace_id,
        ).delete()
        listen_store.delete_for_document(session, row.id)
        listen_cache.remove_document(row.id)
        _audit_workspace(session, request, "document.delete", row.workspace_id, f"{row.workspace_id}:doc:{document_id}")
        session.delete(row)
    return Response(status_code=204)


@app.get("/workspaces")
def list_workspaces(request: Request):
    with session_scope() as session:
        username, role = _identity(request)
        workspace_ids = _workspace_ids(request, session)
        if not workspace_ids:
            return []
        rows = session.execute(select(Workspace).where(Workspace.id.in_(workspace_ids)).order_by(Workspace.name)).scalars()
        result = []
        for row in rows:
            share = session.execute(
                select(WorkspaceShare).where(
                    WorkspaceShare.workspace_id == row.id,
                    WorkspaceShare.username == username,
                )
            ).scalar_one_or_none()
            result.append({
                "id": row.id,
                "name": row.name,
                "owner": row.owner_username,
                "permission": "admin" if role == "admin" else ("owner" if row.owner_username == username else share.permission),
            })
        return result


@app.post("/workspaces", status_code=201)
def create_workspace(payload: WorkspaceCreate, request: Request):
    username, _ = _identity(request)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="A tudástár neve nem lehet üres.")
    with session_scope() as session:
        ensure_personal_workspace(session, username)
        workspace = Workspace(id=f"kb:{uuid.uuid4().hex}", name=name, owner_username=username)
        session.add(workspace)
        session.flush()
        audit.record(session, "workspace.create", username, workspace.id, audit.client_ip(request))
        return {"id": workspace.id, "name": workspace.name, "owner": username, "permission": "owner"}


@app.post("/workspaces/{workspace_id}/shares", status_code=201)
def share_workspace(workspace_id: str, payload: WorkspaceShareRequest, request: Request):
    username, role = _identity(request)
    if payload.username not in auth_users:
        raise HTTPException(status_code=422, detail="A megosztott felhasználó nem létezik.")
    with session_scope() as session:
        workspace = session.get(Workspace, workspace_id)
        if workspace is None or (workspace.owner_username != username and role != "admin"):
            raise HTTPException(status_code=404, detail="A tudástár nem található.")
        if payload.username == workspace.owner_username:
            raise HTTPException(status_code=422, detail="A tulajdonos már hozzáfér a tudástárhoz.")
        share = session.execute(
            select(WorkspaceShare).where(
                WorkspaceShare.workspace_id == workspace_id,
                WorkspaceShare.username == payload.username,
            )
        ).scalar_one_or_none()
        if share is None:
            share = WorkspaceShare(workspace_id=workspace_id, username=payload.username)
            session.add(share)
        share.permission = payload.permission
        _audit_workspace(session, request, "workspace.share", workspace_id,
                         f"{workspace_id}:{payload.username}:{share.permission}")
        return {"workspace_id": workspace_id, "username": payload.username, "permission": share.permission}


@app.delete("/workspaces/{workspace_id}/shares/{share_username}", status_code=204)
def unshare_workspace(workspace_id: str, share_username: str, request: Request):
    username, role = _identity(request)
    with session_scope() as session:
        workspace = session.get(Workspace, workspace_id)
        if workspace is None or (workspace.owner_username != username and role != "admin"):
            raise HTTPException(status_code=404, detail="A tudástár nem található.")
        share = session.execute(
            select(WorkspaceShare).where(
                WorkspaceShare.workspace_id == workspace_id,
                WorkspaceShare.username == share_username,
            )
        ).scalar_one_or_none()
        if share is None:
            raise HTTPException(status_code=404, detail="A megosztás nem található.")
        _audit_workspace(session, request, "workspace.unshare", workspace_id, f"{workspace_id}:{share_username}")
        session.delete(share)
    return Response(status_code=204)


@app.get("/ingest/status")
def ingest_status(request: Request):
    _require_admin(request)
    with session_scope() as session:
        row = session.execute(select(IngestRun).order_by(IngestRun.started_at.desc())).scalars().first()
        if row is None:
            return {"status": "idle"}
        return {
            "status": row.status,
            "message": row.message,
            "scanned": row.scanned,
            "indexed": row.indexed,
            "skipped": row.skipped,
            "failed": row.failed,
            "deleted": row.deleted,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        }


def _ingestion_request(method: str, path: str, json: dict | None = None):
    """Call the ingestion service with the ingest token; pass its refusals (409 while a run is going) through."""
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.request(
                method,
                f"{settings.ingestion_base_url}{path}",
                json=json,
                headers={"Authorization": f"Bearer {settings.teacher_ingest_token}"},
            )
    except httpx.HTTPError as exc:
        logging.getLogger("uvicorn").warning("Ingestion service unreachable: %s", exc)
        raise HTTPException(status_code=502, detail="Az indexelő szolgáltatás nem érhető el.") from exc
    if response.status_code == 409:
        raise HTTPException(status_code=409, detail="Az indexelés már fut.")
    if response.status_code >= 400:
        # 401/503 here mean the token is missing or differs between the services: a server problem.
        logging.getLogger("uvicorn").warning("Ingestion service answered %s for %s", response.status_code, path)
        raise HTTPException(status_code=502, detail="Az indexelő szolgáltatás hibát jelzett.")
    return response.json()


@app.post("/ingest/reindex")
def trigger_reindex(payload: ReindexRequest, request: Request):
    _require_admin(request)
    result = _ingestion_request("POST", "/ingest/reindex", json=payload.model_dump())
    with session_scope() as db:
        audit.record(db, "admin.reindex", _identity(request)[0], ip=audit.client_ip(request))
    return result


@app.get("/ingest/schedule")
def ingest_schedule(request: Request):
    _require_admin(request)
    return _ingestion_request("GET", "/ingest/schedule")


@app.post("/chat")
def chat(payload: ChatRequest, request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session)
    return generate_teaching_response(
        task="answer",
        prompt_input=payload.question,
        level=payload.level,
        top_k=payload.top_k or settings.retrieval_top_k,
        workspace_ids=workspace_ids,
    )


@app.post("/quiz")
def quiz(payload: TaskRequest, request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session)
    return generate_teaching_response(
        task="quiz",
        prompt_input=payload.topic,
        level=payload.level,
        top_k=settings.retrieval_top_k,
        workspace_ids=workspace_ids,
    )


@app.post("/summary")
def summary(payload: TaskRequest, request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session)
    return generate_teaching_response(
        task="summary",
        prompt_input=payload.topic,
        level=payload.level,
        top_k=settings.retrieval_top_k,
        workspace_ids=workspace_ids,
    )


@app.post("/flashcards")
def flashcards(payload: TaskRequest, request: Request):
    with session_scope() as session:
        workspace_ids = _workspace_ids(request, session)
    return generate_teaching_response(
        task="flashcards",
        prompt_input=payload.topic,
        level=payload.level,
        top_k=settings.retrieval_top_k,
        workspace_ids=workspace_ids,
    )


VOICE_UNAVAILABLE = "A hangszolgáltatás nem érhető el."


def _voice_request(method: str, path: str, timeout: float, quiet: bool = False, **kwargs) -> httpx.Response:
    """Call the internal voice service; connection problems become 503, its errors keep status and detail."""
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.request(method, f"{settings.voice_base_url}{path}", **kwargs)
    except httpx.HTTPError as exc:
        if not quiet:
            logging.getLogger("uvicorn").warning("Voice service call %s failed: %s", path, exc)
        raise HTTPException(status_code=503, detail=VOICE_UNAVAILABLE) from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise HTTPException(
            status_code=response.status_code,
            detail=detail if isinstance(detail, str) else "A hangszolgáltatás hibát jelzett.",
        )
    return response


@app.get("/voice/status")
def voice_status():
    """What the UI may offer: the voice overlay is optional, so its absence is a normal answer, not an error."""
    unavailable = {"available": False, "stt": False, "tts": False, "voices": [], "default_voice": None}
    if not settings.voice_base_url:
        return unavailable
    try:
        # Quiet: without the voice overlay this fails on every page load, which is expected.
        health = _voice_request("GET", "/health", timeout=3.0, quiet=True).json()
    except HTTPException:
        return unavailable
    stt, tts = health.get("stt") or {}, health.get("tts") or {}
    return {
        "available": True,
        "stt": bool(stt.get("enabled")),
        "tts": bool(tts.get("enabled")),
        "voices": tts.get("voices") or [],
        "default_voice": tts.get("default_voice"),
        "max_seconds": stt.get("max_seconds"),
        "max_chars": tts.get("max_chars"),
    }


@app.post("/voice/transcribe")
def voice_transcribe(
    audio: UploadFile = File(...), language: Literal["hu", "en"] = Form("hu"), measure: bool = Form(False)
):
    limit = int(settings.voice_max_upload_mb * 1024 * 1024)
    content = audio.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(status_code=413, detail="A hangfelvétel túl nagy.")
    if not content:
        raise HTTPException(status_code=422, detail="Üres hangfelvétel.")
    # Only the extension is passed on, as a hint for the decoder.
    suffix = Path(audio.filename or "").suffix[:8]
    response = _voice_request(
        "POST",
        "/voice/transcribe",
        timeout=settings.voice_timeout_seconds,
        files={"audio": (f"audio{suffix}", content, audio.content_type or "application/octet-stream")},
        data={"language": language, "measure": str(measure).lower()},
    )
    return response.json()


@app.post("/voice/speak")
def voice_speak(payload: SpeakRequest):
    response = _voice_request(
        "POST",
        "/voice/speak",
        timeout=settings.voice_timeout_seconds,
        json={"text": payload.text, "voice": payload.voice, "format": "mp3"},
    )
    return Response(response.content, media_type=response.headers.get("content-type", "audio/mpeg"))


def generate_teaching_response(task: str, prompt_input: str, level: str, top_k: int, workspace_ids: set[str]):
    hits = retrieve_sources(prompt_input, top_k=top_k, workspace_ids=workspace_ids)
    if task in {"answer", "summary"}:
        hits = [
            hit for hit in hits
            if hit.get("score") is not None and hit["score"] >= settings.retrieval_min_score
        ]
    if not hits:
        answer = "A megadott könyvtárban nem találtam elég releváns információt a kérdés megbízható megválaszolásához."
        return {"answer": answer, "sources": [], "citations": [], "grounding": citations.assess(answer, [])}

    limits = citations.Limits(weak_score=settings.retrieval_weak_score, ocr_min_confidence=settings.ocr_low_confidence)
    built = citations.build_citations(hits, limits)
    context, used = citations.build_context(built, hits, settings.max_context_chars)
    base_prompt = Path(settings.teacher_prompt_path).read_text(encoding="utf-8").strip()
    task_instruction = {
        "answer": "Válaszold meg a kérdést tanári stílusban.",
        "quiz": "Készíts rövid, ellenőrző mini kvízt a témáról.",
        "summary": "Készíts tömör összefoglalót a témáról.",
        "flashcards": "Készíts kérdés-válasz alapú villámkártyákat a témáról.",
    }[task]
    prompt = (
        f"{base_prompt}\n\n"
        f"Feladat: {task_instruction}\n"
        f"Nehézségi szint: {level}\n\n"
        f"{citations.CITATION_RULES}\n\n"
        f"Forrásrészletek:\n{context}\n\n"
        f"Felhasználói kérés: {prompt_input}\n\n"
        "Válasz:"
    )
    try:
        answer = call_ollama(prompt)
    except httpx.HTTPError as exc:
        logging.getLogger("uvicorn").warning("Chat model call failed: %r", exc)
        raise HTTPException(status_code=502, detail="A nyelvi modell nem érhető el vagy nem válaszolt időben.") from exc
    grounding = citations.assess(answer, used)
    return {"answer": answer, "sources": hits[: len(used)], "citations": used, "grounding": grounding}


def retrieve_sources(
    question: str,
    top_k: int,
    source_paths: list[str] | None = None,
    workspace_ids: set[str] | None = None,
):
    if not workspace_ids:
        return []
    query_vector = embed_query(question)
    results = search(query_vector, limit=top_k, workspace_ids=workspace_ids, source_paths=source_paths)
    return [
        {
            "chunk_id": item.payload.get("chunk_id"),
            "file_id": item.payload.get("file_id"),
            "file_name": item.payload.get("file_name"),
            "source_path": item.payload.get("source_path"),
            "title": item.payload.get("title"),
            "author": item.payload.get("author"),
            "language": item.payload.get("language"),
            "locator": item.payload.get("locator"),
            "page": item.payload.get("page"),
            "chapter": item.payload.get("chapter"),
            "ocr": item.payload.get("ocr", False),
            "ocr_confidence": item.payload.get("ocr_confidence"),
            "preview": item.payload.get("preview"),
            "text": item.payload.get("text"),
            "score": item.score,
        }
        for item in results
    ]


# Chat and study requests go to the model before background jobs (Document Intelligence waits for them).
chat_priority = ChatPriority()


def call_ollama(
    prompt: str,
    json_mode: bool = False,
    *,
    background: bool = False,
    model: str = "",
    options: dict | None = None,
    timeout: float | None = None,
    meta: dict | None = None,
) -> str:
    """One model call. ``background`` is for Document Intelligence jobs: they yield to chat and may take longer.

    ``model`` and ``options`` override the configured chat model and generation options for one call (Tolmács)."""
    payload: dict = {
        "model": model or settings.ollama_model,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": 0.2,
            "num_ctx": 8192,
            "num_predict": settings.ollama_num_predict,
            **(options or {}),
        },
    }
    if json_mode:
        payload["format"] = "json"
    timeout = timeout or (settings.docintel_llm_timeout_seconds if background else 180.0)
    with chat_priority.background() if background else chat_priority.interactive():
        with httpx.Client(timeout=timeout) as client:
            response = client.post(f"{settings.ollama_base_url}/api/generate", json=payload)
            response.raise_for_status()
    data = response.json()
    if meta is not None:
        meta["done_reason"] = data.get("done_reason")
    return data.get("response", "").strip()


# Stored quizzes and flashcard decks (/study/...). Defined at the bottom so the
# helpers above exist; the session and CSRF middleware protects them like every other route.
app.include_router(
    build_study_router(
        retrieve=lambda query, top_k, source_paths, workspace_ids: retrieve_sources(
            query, top_k, source_paths, workspace_ids
        ),
        llm=lambda prompt, json_mode: call_ollama(prompt, json_mode=json_mode),
    ),
)


app.include_router(build_tutor_router(
    retrieve=lambda query, top_k, sources, allowed: retrieve_sources(query, top_k, sources, allowed),
    llm=lambda prompt, json_mode: call_ollama(prompt, json_mode=json_mode),
))


# Whole-document jobs (/docintel/...): a single background worker, so one model job runs at a time.
docintel_worker = Worker(
    settings=settings,
    llm=lambda prompt, json_mode: call_ollama(prompt, json_mode, background=True),
    scroll=lambda source_path, workspace_ids: scroll_document(source_path, workspace_ids),
    workspace_ids_for=lambda username: _workspace_ids_for_user(username),
    prompt_dir=Path(settings.teacher_prompt_path).parent,
)
app.include_router(build_docintel_router(docintel_worker))


def read_photo_with_vision_model(jpeg: bytes) -> str:
    """Optional Média recogniser: a local vision model on Ollama (MEDIA_VISION_MODEL). Tesseract is the default."""
    payload = {
        "model": settings.media_vision_model,
        "prompt": "Transcribe all text in this image exactly, line by line, in its original language. "
        "Output only the text, nothing else.",
        "images": [base64.b64encode(jpeg).decode("ascii")],
        "stream": False,
        "options": {"temperature": 0},
    }
    with chat_priority.interactive(), httpx.Client(timeout=180.0) as client:
        response = client.post(f"{settings.ollama_base_url}/api/generate", json=payload)
        response.raise_for_status()
    return response.json().get("response", "").strip()


# Photo text recognition and translation (/media/...): per-user photos, local OCR, optional vision model.
app.include_router(
    build_media_router(
        llm=lambda prompt, json_mode: call_ollama(prompt, json_mode=json_mode),
        vision=read_photo_with_vision_model if settings.media_vision_model else None,
    )
)


# Meetingek (/meetings/...): uploaded recordings transcribed in short chunks, then summarised, in the background.
def _transcribe_chunk(wav: bytes) -> dict:
    try:
        return _voice_request(
            "POST", "/voice/transcribe", timeout=settings.voice_timeout_seconds,
            files={"audio": ("chunk.wav", wav, "audio/wav")},
        ).json()
    except HTTPException as exc:
        raise voice_failure(exc.detail) from exc


meeting_worker = MeetingWorker(
    settings,
    voice_status=lambda: voice_status(),
    transcribe=_transcribe_chunk,
    llm=lambda prompt, json_mode: call_ollama(prompt, json_mode, background=True),
)
app.include_router(build_meeting_router(meeting_worker))


def _workspace_ids_for_user(username: str) -> set[str]:
    with session_scope() as session:
        return accessible_workspace_ids(session, username, admin=username in auth_admins)


# Listening to library documents (/listen/...): text rebuilt from the stored chunks, audio made per segment on demand.
app.include_router(
    build_listen_router(
        fetch_chunks=lambda source_path, workspace_id: scroll_document(source_path, {workspace_id}),
        speak=lambda text, voice: _voice_request(
            "POST",
            "/voice/speak",
            timeout=settings.voice_timeout_seconds,
            json={"text": text, "voice": voice, "format": "mp3"},
        ).content,
        cache=listen_cache,
    ),
)

app.include_router(build_admin_router(settings, auth_users, lambda: auth_admins, _require_admin))

# Tolmács (/interpreter/...): push-to-talk HU<->EN as speech-to-text, translation and speech, one utterance per call.
def _interpreter_transcribe(content: bytes, filename: str, content_type: str, language: str, beam_size: int) -> dict:
    return _voice_request(
        "POST",
        "/voice/transcribe",
        timeout=settings.voice_timeout_seconds,
        files={"audio": (filename, content, content_type)},
        data={"language": language, "beam_size": str(beam_size)},
    ).json()


def _interpreter_voices() -> list[str]:
    try:
        return _voice_request("GET", "/health", timeout=3.0, quiet=True).json().get("tts", {}).get("voices") or []
    except HTTPException:
        return []


def _interpreter_translate(prompt: str, model: str, options: dict) -> str:
    """A translation cut off by the reply limit would be spoken as if complete: refuse it instead."""
    meta: dict = {}
    text = call_ollama(prompt, model=model, options=options, timeout=120.0, meta=meta)
    if meta.get("done_reason") == "length":
        raise interpreter.InterpreterError("A mondat túl hosszú a fordításhoz. Mondd rövidebben, több részletben.")
    return text


interpreter_engine = interpreter.Interpreter(
    config=interpreter.load_config(settings.interpreter_config_path),
    prompt_dir=Path(settings.teacher_prompt_path).parent,
    transcribe=_interpreter_transcribe,
    translate=lambda prompt, model, options: _interpreter_translate(prompt, model, options),
    speak=lambda text, voice: _voice_request(
        "POST",
        "/voice/speak",
        timeout=settings.voice_timeout_seconds,
        json={"text": text, "voice": voice, "format": "mp3"},
    ).content,
    available_voices=_interpreter_voices,
)
interpreter_log = interpreter.LatencyLog(settings.interpreter_latency_log)
app.include_router(build_interpreter_router(interpreter_engine, interpreter_log, auth_admins))

app.include_router(build_speech_router(
    llm=lambda prompt, structured: call_ollama(prompt, json_mode=structured),
    transcribe=lambda content, mime, language: _voice_request(
        "POST", "/voice/transcribe", timeout=settings.voice_timeout_seconds,
        files={"audio": ("recording", content, mime)}, data={"language": language, "words": "true"},
    ).json(),
))
