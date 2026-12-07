"""Run the web UI without Qdrant or Ollama, to look at it or take screenshots (from the repo root):

    python scripts/ui_demo_server.py [port] [--role open|admin|user]

``open`` (default): no login. ``admin`` / ``user``: login is on with the accounts ``admin`` and ``user``, password
``demo``, so both roles can be walked through.
"""
import os, sys, tempfile, types
def _parse(argv):
    port, role, rest = 8765, "open", list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--role" or arg.startswith("--role="):
            role = arg.partition("=")[2] if "=" in arg else (rest.pop(0) if rest else "")
        elif arg.isdigit():
            port = int(arg)
        else:
            sys.exit(f"unknown argument {arg!r}; usage: ui_demo_server.py [port] [--role open|admin|user]")
    if role not in ("open", "admin", "user"):
        sys.exit(f"--role must be open, admin or user, not {role!r}")
    return port, role
PORT, ROLE = _parse(sys.argv[1:])
d = tempfile.mkdtemp(prefix="ui-demo-")
os.environ.update({"METADATA_DB_URL": f"sqlite:///{d}/t.db", "INGEST_CONFIG_PATH": f"{d}/n.yml", "TEACHER_AUTH_DISABLED": "true" if ROLE == "open" else "false",
  "TEACHER_AUTH_USERS": "", "TEACHER_AUTH_USERS_FILE": "", "TEACHER_INGEST_TOKEN": "x",
  "TEACHER_PROMPT_PATH": os.path.abspath("config/prompts/teacher_hu.md"),
  "INTERPRETER_CONFIG_PATH": os.environ.get("INTERPRETER_CONFIG_PATH") or os.path.abspath("config/models/interpreter.json"),  # Tolmács modes; speech and translation stay unavailable
  "LISTEN_CACHE_DIR": f"{d}/listen", "VOICE_BASE_URL": ""})
sys.path[:0] = [os.path.abspath("services/common"), os.path.abspath("services/api/app")]
def stub(n, **a):
    m = types.ModuleType(n); m.__dict__.update(a); sys.modules[n] = m
nop = lambda *a, **k: None
stub("teacher_common.embeddings", embed_query=lambda t: [0.0], embed_passages=lambda t: [], warmup_embeddings=nop, embedding_dimension=lambda: 1)
stub("teacher_common.qdrant_store", ensure_collection=nop, search=lambda *a, **k: [], build_points=nop, delete_points_for_source=nop,
     delete_points_for_workspace=nop, recreate_collection=nop, upsert_points=nop, scroll_document=lambda *a, **k: [])
stub("teacher_common.documents", chunk_segments=nop, hash_file=nop, iter_library_files=lambda *a: [], parse_document=nop)
if ROLE != "open":
    from argon2 import PasswordHasher
    _h = PasswordHasher().hash("demo")
    os.environ.update({"TEACHER_AUTH_USERS": f"admin:{_h}\nuser:{_h}", "TEACHER_AUTH_ADMINS": "admin"})
from teacher_common.db import init_db
init_db()
import uvicorn, main
uvicorn.run(main.app, host="127.0.0.1", port=PORT)
