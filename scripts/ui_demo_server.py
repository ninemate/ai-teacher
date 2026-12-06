"""Run the web UI without Qdrant or Ollama, to look at it or take screenshots (from the repo root):

    python scripts/ui_demo_server.py [port] [--role open|admin|user]

``open`` (default): no login. ``admin`` / ``user``: login is on with the accounts ``admin`` and ``user``, password
``demo``, so both roles can be walked through.
"""
import os, sys, tempfile, types
args = [a for a in sys.argv[1:] if not a.startswith("--")]
PORT = int(args[0]) if args else 8765
ROLE = sys.argv[sys.argv.index("--role") + 1] if "--role" in sys.argv else "open"
d = tempfile.mkdtemp(prefix="ui-demo-")
os.environ.update({"METADATA_DB_URL": f"sqlite:///{d}/t.db", "INGEST_CONFIG_PATH": f"{d}/n.yml", "TEACHER_AUTH_DISABLED": "true" if ROLE == "open" else "false",
  "TEACHER_AUTH_USERS": "", "TEACHER_AUTH_USERS_FILE": "", "TEACHER_INGEST_TOKEN": "x",
  "TEACHER_PROMPT_PATH": os.path.abspath("config/prompts/teacher_hu.md"),
  "INTERPRETER_CONFIG_PATH": os.path.abspath("config/models/interpreter.json"),  # Tolmács modes; speech and translation stay unavailable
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
