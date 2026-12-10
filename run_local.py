"""Local dev launcher.

Runs the API on http://127.0.0.1:8000.

    python run_local.py

NOTE: this project currently lives under iCloud-synced ~/Documents, where iCloud
constantly touches files. Uvicorn's `--reload` watcher treats that as endless
changes and restart-loops, so reload is OFF by default here. If you move the repo
to a non-iCloud path (e.g. ~/dev/care_pds), you can set RELOAD=1 for hot-reload:

    RELOAD=1 python run_local.py
"""
import os

os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import uvicorn

RELOAD = os.getenv("RELOAD", "0") == "1"
PORT = int(os.getenv("PORT", "8000"))

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=PORT,
        reload=RELOAD,
        reload_includes=["*.py"] if RELOAD else None,
        reload_excludes=[".venv/*", "**/__pycache__/*", "*.pyc"] if RELOAD else None,
    )
