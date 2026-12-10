# CARE Cruise — Backend API

Python (FastAPI) API for the CARE Cruise booking system, packaged as a single
router AWS Lambda container (FastAPI + Mangum), fronted by API Gateway, over an
Amazon RDS for MySQL database. See `../persistent_memory/progress/architecture.md`
for the full design.

## Layout

```
main.py              Entry point: builds the app, mounts service routers, exposes the Lambda handler.
config.py            Typed config from environment / .env.
services/            One router per domain (health, auth, admin, trips, bookings, portal, ...).
utilities/           Shared helpers: db (parameterized queries), security (bcrypt + JWT), responses.
Dockerfile           Lambda container image (deploy only).
requirements.txt     Runtime deps (+ uvicorn for local dev).
```

## Run locally

Requires Python 3.12 and a populated `.env` (copy from `.env.example`).

```bash
cd care_backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_local.py          # serves on http://127.0.0.1:8000
```

> **Do not use `uvicorn --reload` while the repo is under iCloud-synced ~/Documents** —
> iCloud touches files constantly and the reloader restart-loops. `run_local.py`
> runs without reload for this reason. Moved the repo out of iCloud? Then
> `RELOAD=1 python run_local.py` gives hot-reload.

Then:
- http://127.0.0.1:8000/health — liveness (no DB)
- http://127.0.0.1:8000/db/ping — confirms the RDS connection and schema
- http://127.0.0.1:8000/docs — interactive OpenAPI docs

## Security notes

- All SQL uses parameterized statements (`utilities/db.py`) — never string-formatted.
- Passwords are bcrypt-hashed; auth uses stateless JWTs (`utilities/security.py`).
- Secrets live in `.env` locally (gitignored) and in SSM / Lambda env vars in the cloud.
  `.env` is excluded from the Docker image via `.dockerignore`.
