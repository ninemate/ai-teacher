import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Smallest explicit Document Intelligence window: the numbered line around a chunk's text costs up to a few hundred.
MIN_DOCINTEL_WINDOW = 800


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_role: str = Field(default="api", alias="APP_ROLE")
    library_path: str = Field(default="/library", alias="LIBRARY_PATH")
    metadata_db_url: str = Field(
        default="sqlite:////data/metadata/teacher.db",
        alias="METADATA_DB_URL",
    )
    qdrant_url: str = Field(default="http://qdrant:6333", alias="QDRANT_URL")
    qdrant_collection: str = Field(
        default="teacher_documents",
        alias="QDRANT_COLLECTION",
    )
    embedding_model: str = Field(
        default="intfloat/multilingual-e5-base",
        alias="EMBEDDING_MODEL",
    )
    embedding_device: str = Field(default="cpu", alias="EMBEDDING_DEVICE")
    ollama_base_url: str = Field(
        default="http://ollama:11434",
        alias="OLLAMA_BASE_URL",
    )
    ollama_model: str = Field(
        default="qwen2.5:7b-instruct-q4_K_M",
        alias="OLLAMA_MODEL",
    )
    # Longest reply in tokens, so a model that loops ends instead of running into the request timeout. -1 = no limit.
    ollama_num_predict: int = Field(default=-1, alias="OLLAMA_NUM_PREDICT")
    teacher_prompt_path: str = Field(
        default="/app/config/prompts/teacher_hu.md",
        alias="TEACHER_PROMPT_PATH",
    )
    retrieval_top_k: int = Field(default=6, alias="RETRIEVAL_TOP_K")
    # Measured with multilingual-e5-base on the Hungarian trial fixtures: unrelated top hits maxed at 0.716.
    # Keep this below retrieval_weak_score so borderline hits remain visible with a weak-match warning.
    retrieval_min_score: float = Field(default=0.74, ge=0, le=1, alias="RETRIEVAL_MIN_SCORE")
    # Below this cosine score a retrieved chunk is flagged as a weak match (tuned for multilingual-e5).
    retrieval_weak_score: float = Field(default=0.8, alias="RETRIEVAL_WEAK_SCORE")
    # Below this mean Tesseract word confidence (0-100) OCR'd text is flagged as uncertain.
    ocr_low_confidence: float = Field(default=70.0, alias="OCR_LOW_CONFIDENCE")
    max_context_chars: int = Field(default=18000, alias="MAX_CONTEXT_CHARS")
    study_top_k: int = Field(default=10, alias="STUDY_TOP_K")
    study_max_attempts: int = Field(default=2, alias="STUDY_MAX_ATTEMPTS")
    # Document Intelligence (whole-document jobs). 0 for the window sizes = derive from MAX_CONTEXT_CHARS. A set value
    # must leave room for the numbered source line around the text, so a window can always be kept within it.
    docintel_window_chars: int = Field(default=0, alias="DOCINTEL_WINDOW_CHARS")
    docintel_translate_chars: int = Field(default=0, alias="DOCINTEL_TRANSLATE_CHARS")
    # Tries per model call; 2 = one retry with feedback, then the step counts as failed.
    docintel_max_attempts: int = Field(default=2, ge=1, le=5, alias="DOCINTEL_MAX_ATTEMPTS")
    docintel_max_queued_jobs: int = Field(default=10, ge=1, alias="DOCINTEL_MAX_QUEUED_JOBS")
    # One model call of a job may take this long (a small model on the CPU is slow); chat keeps its own limit.
    docintel_llm_timeout_seconds: float = Field(default=1800, gt=0, alias="DOCINTEL_LLM_TIMEOUT_SECONDS")
    ingest_schedule_seconds: int = Field(default=0, alias="INGEST_SCHEDULE_SECONDS")
    ingest_config_path: str = Field(
        default="/app/config/ingestion/ingestion.yml",
        alias="INGEST_CONFIG_PATH",
    )
    ingest_remove_missing: bool = Field(default=True, alias="INGEST_REMOVE_MISSING")
    # A file that must exist inside the library (e.g. ".teacher-library") for it to count as mounted.
    # Empty disables the check; the watched folders must exist either way.
    library_sentinel: str = Field(default="", alias="LIBRARY_SENTINEL")
    # A run holding back more than this share of the live documents (and at least 5) needs confirmation.
    ingest_max_removal_fraction: float = Field(default=0.5, ge=0, le=1, alias="INGEST_MAX_REMOVAL_FRACTION")
    ingest_scan_extensions: str = Field(
        default=".pdf,.epub,.txt,.md,.docx,.mobi,.azw,.azw3",
        alias="INGEST_SCAN_EXTENSIONS",
    )
    ingest_chunk_size: int = Field(default=1200, alias="INGEST_CHUNK_SIZE")
    ingest_chunk_overlap: int = Field(default=200, alias="INGEST_CHUNK_OVERLAP")
    teacher_auth_users: str = Field(default="", alias="TEACHER_AUTH_USERS")
    teacher_auth_users_file: str = Field(default="", alias="TEACHER_AUTH_USERS_FILE")
    teacher_auth_admins: str = Field(default="", alias="TEACHER_AUTH_ADMINS")
    teacher_auth_disabled: bool = Field(default=False, alias="TEACHER_AUTH_DISABLED")
    audit_retention_days: int = Field(default=365, ge=0, alias="AUDIT_RETENTION_DAYS")
    teacher_session_ttl_hours: int = Field(default=720, ge=1, alias="TEACHER_SESSION_TTL_HOURS")
    teacher_cookie_secure: Literal["auto", "true", "false"] = Field(default="auto", alias="TEACHER_COOKIE_SECURE")
    teacher_login_max_attempts: int = Field(default=10, ge=1, alias="TEACHER_LOGIN_MAX_ATTEMPTS")
    teacher_login_window_seconds: int = Field(default=900, ge=1, alias="TEACHER_LOGIN_WINDOW_SECONDS")
    # Peers whose X-Forwarded-For names the client (host names, addresses or networks). Compose: the proxy.
    teacher_trusted_proxies: str = Field(default="", alias="TEACHER_TRUSTED_PROXIES")
    teacher_ingest_token: str = Field(default="", alias="TEACHER_INGEST_TOKEN")
    ingestion_base_url: str = Field(
        default="http://ingestion:8081",
        alias="INGESTION_BASE_URL",
    )
    voice_base_url: str = Field(default="http://voice:8090", alias="VOICE_BASE_URL")
    voice_max_upload_mb: float = Field(default=15, gt=0, alias="VOICE_MAX_UPLOAD_MB")
    voice_timeout_seconds: float = Field(default=300, gt=0, alias="VOICE_TIMEOUT_SECONDS")
    # Listening: synthesized segments are cached here (never in the read-only library) up to this many MB.
    listen_cache_dir: str = Field(default="/data/metadata/listen_cache", alias="LISTEN_CACHE_DIR")
    listen_cache_max_mb: float = Field(default=500, ge=1, alias="LISTEN_CACHE_MAX_MB")
    listen_segment_chars: int = Field(default=300, ge=80, le=2000, alias="LISTEN_SEGMENT_CHARS")
    # Tolmács (live interpreter): per-mode models and options, and the latency log (one JSON line per utterance).
    interpreter_config_path: str = Field(
        default="/app/config/models/interpreter.json", alias="INTERPRETER_CONFIG_PATH"
    )
    interpreter_latency_log: str = Field(
        default="/data/metadata/interpreter_latency.jsonl", alias="INTERPRETER_LATENCY_LOG"
    )
    # Speaking practice (Smart Talk, Elevator Speech): recorded takes are kept per user here, the newest N each.
    speech_audio_dir: str = Field(default="/data/metadata/speech_audio", alias="SPEECH_AUDIO_DIR")
    speech_audio_keep: int = Field(default=50, ge=0, alias="SPEECH_AUDIO_KEEP")
    # Meetingek: uploaded recordings wait here (private, deleted once processed) until the background worker reads them.
    meetings_upload_dir: str = Field(default="/data/metadata/meeting_uploads", alias="MEETINGS_UPLOAD_DIR")
    ocr_enabled: bool = Field(default=True, alias="OCR_ENABLED")
    ocr_dpi: int = Field(default=300, alias="OCR_DPI")
    ocr_language: str = Field(default="hun+eng", alias="OCR_LANGUAGE")
    ocr_min_chars: int = Field(default=50, alias="OCR_MIN_CHARS")
    ocr_timeout_seconds: int = Field(default=900, alias="OCR_TIMEOUT_SECONDS")
    ocr_max_pages: int = Field(default=0, alias="OCR_MAX_PAGES")
    ocr_cache_dir: str = Field(default="/data/metadata/ocr_cache", alias="OCR_CACHE_DIR")
    # Média (photo text): Tesseract is the default. Set a local vision model served by Ollama (e.g. a llava or
    # qwen-vl tag) to read photos with it instead; Tesseract stays the fallback when it fails.
    media_vision_model: str = Field(default="", alias="MEDIA_VISION_MODEL")
    media_ocr_timeout_seconds: int = Field(default=60, ge=5, alias="MEDIA_OCR_TIMEOUT_SECONDS")
    media_max_items_per_user: int = Field(default=200, ge=1, alias="MEDIA_MAX_ITEMS_PER_USER")

    @field_validator("docintel_window_chars", "docintel_translate_chars")
    @classmethod
    def _window_is_unset_or_usable(cls, value: int) -> int:
        if value != 0 and value < MIN_DOCINTEL_WINDOW:
            raise ValueError(f"must be 0 (derive it) or at least {MIN_DOCINTEL_WINDOW} characters")
        return value

    @property
    def docintel_window(self) -> int:
        """Characters of document text per model call: half the chat context, the rest is prompt and answer."""
        return self.docintel_window_chars or max(2000, self.max_context_chars // 2)

    @property
    def docintel_translate_window(self) -> int:
        """Translation output is as long as its input, so its windows are smaller."""
        return self.docintel_translate_chars or max(1200, self.docintel_window // 3)

    @property
    def scan_extensions(self) -> list[str]:
        return [item.strip().lower() for item in self.ingest_scan_extensions.split(",") if item.strip()]

    @property
    def auth_enabled(self) -> bool:
        return not self.teacher_auth_disabled

    def auth_users(self) -> dict[str, str]:
        """Return username -> password hash from TEACHER_AUTH_USERS and TEACHER_AUTH_USERS_FILE.

        Entries are `username:hash`, separated by newlines or `;`. Lines starting with `#` are ignored.
        """
        raw = self.teacher_auth_users
        if self.teacher_auth_users_file:
            raw += "\n" + Path(self.teacher_auth_users_file).read_text(encoding="utf-8")
        users: dict[str, str] = {}
        for entry in re.split(r"[;\n]", raw):
            entry = entry.strip()
            if not entry or entry.startswith("#"):
                continue
            username, sep, password_hash = entry.partition(":")
            username, password_hash = username.strip(), password_hash.strip()
            if not sep or not USERNAME_PATTERN.fullmatch(username) or not password_hash.startswith("$argon2"):
                raise ValueError(f"Invalid TEACHER_AUTH_USERS entry for user {username!r}: expected username:$argon2id$...")
            users[username] = password_hash
        return users

    def auth_admins(self) -> set[str]:
        """Configured accounts with system-wide access; every other account has the user role."""
        admins = {name.strip() for name in re.split(r"[,;\n]", self.teacher_auth_admins) if name.strip()}
        unknown = admins - self.auth_users().keys()
        if unknown:
            raise ValueError(f"TEACHER_AUTH_ADMINS names unknown users: {', '.join(sorted(unknown))}")
        return admins


USERNAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

