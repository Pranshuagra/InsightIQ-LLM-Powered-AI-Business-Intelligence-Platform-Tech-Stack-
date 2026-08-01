"""
config.py
---------
All tunables in one place. Override anything with an environment variable.
"""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# Load a .env file sitting next to this file, if python-dotenv is installed.
try:
    from dotenv import load_dotenv
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass

UPLOAD_DIR = BASE_DIR / "uploads"
DATA_DIR = BASE_DIR / "data"
LOG_DIR = BASE_DIR / "logs"

for _d in (UPLOAD_DIR, DATA_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---- upload limits ----
ALLOWED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".tsv", ".json"}
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "0")) or None
MAX_FILES_PER_SESSION = 10

# ---- profiling ----
PROFILE_SAMPLE_ROWS = 50_000      # rows sampled for stats on huge files
TOP_VALUES_COUNT = 8
CATEGORICAL_MAX_UNIQUE = 50
CATEGORICAL_MAX_RATIO = 0.5       # unique/rows below this stays categorical

# ---- sql execution ----
SQL_MAX_ROWS = int(os.getenv("SQL_MAX_ROWS", "10000"))
SQL_TIMEOUT_S = float(os.getenv("SQL_TIMEOUT_S", "10"))

# ---- llm ----
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "llama-3.3-70b-versatile")
LLM_TIMEOUT_S = 45
PLANNER_MAX_RETRIES = 2

# ---- flask ----
# Render, Railway, Fly and Heroku all set PORT. Anything else falls back to 5000.
PORT = int(os.getenv("PORT", "5000"))

# Treat anything that is not explicitly development as production.
ENV = os.getenv("APP_ENV", "development").lower()
IS_PRODUCTION = ENV in ("production", "prod")

DEBUG = os.getenv("FLASK_DEBUG", "0" if IS_PRODUCTION else "1") == "1"

SECRET_KEY = os.getenv("SECRET_KEY", "" if IS_PRODUCTION else "dev-only-change-me")
if IS_PRODUCTION and not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY must be set in production. Without it Flask signs session "
        "cookies with a predictable key and anyone can forge a session."
    )

# A 512 MB container cannot hold a 100 MB CSV once pandas expands it in memory,
# so the ceiling drops automatically unless MAX_UPLOAD_MB says otherwise.
if MAX_UPLOAD_MB is None:
    MAX_UPLOAD_MB = 25 if IS_PRODUCTION else 100

# ---- housekeeping ----
# Uploaded files and their databases are temporary. Anything older than this
# is deleted, which keeps a small server from filling up its disk.
SESSION_TTL_HOURS = int(os.getenv("SESSION_TTL_HOURS", "6"))


def session_db_path(session_id: str) -> Path:
    return DATA_DIR / f"{session_id}.db"