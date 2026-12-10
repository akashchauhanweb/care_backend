# CARE Cruise — Backend API

FastAPI service for the **CARE (Cruise Anytime Recreation Excellence)** booking
system. One FastAPI app, mounted as service routers, packaged as an AWS Lambda
container (FastAPI + Mangum) behind API Gateway, over an Amazon RDS for MySQL
database (`AK_CARE`). Every query is parameterized; a bcrypt + JWT layer guards
every data route by role. Local dev and the deployed Lambda share the same RDS.

See `../persistent_memory/progress/architecture.md` for the full design and
`../persistent_memory/progress/INDEX.md` for the project's working memory.

## Layout

```
main.py              Builds the FastAPI app, mounts the service routers, exposes the Mangum Lambda handler.
config.py            Typed settings from env vars, then .env; on Lambda, loads SSM Parameter Store secrets.
run_local.py         Local launcher (uvicorn on 127.0.0.1:8000; reload OFF by default — see below).
Dockerfile           Lambda container image (deploy only).
template.yaml        AWS SAM template (API Gateway + Lambda + permissions).
samconfig.toml       SAM deploy config.
requirements.txt     Runtime deps (+ uvicorn for local dev).
aws/cloudfront.yaml  CloudFront distribution for the media CDN (care-cdn).
.github/workflows/   deploy.yml — build + deploy the container on push to main.
services/            One APIRouter per domain. See "Services" below.
utilities/           Shared helpers (db, security, rbac, audit, errors, slug, responses).
scripts/             One-off migrations, seeders, demos and tests, run by hand. See "Scripts" below.
```

## Run locally

Requires Python 3.12 and a populated `.env` (copy `.env.example`, fill the RDS
host, user, password and the JWT secret).

```bash
cd care_backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_local.py          # serves http://127.0.0.1:8000
```

The web app points at this with `VITE_API_BASE=http://localhost:8000` (its `.env`).

> **Do not use `uvicorn --reload` while the repo is under iCloud-synced ~/Documents** —
> iCloud touches files constantly and the reloader restart-loops, so `run_local.py`
> keeps reload OFF. Moved the repo off iCloud? `RELOAD=1 python run_local.py` gives
> hot-reload. Without reload, restart the process to pick up code changes.

Smoke-test endpoints: `/health` (liveness, no DB), `/db/ping` (confirms the RDS
connection), `/docs` (interactive OpenAPI).

## Services (routers)

Every data route is guarded by `Depends(require_*)` for its role; `auth` and
`health` are public by design. Reads for the staff app are served in one shot by
`/snapshot`; the passenger portal uses self-scoped `/me/*` routes.

| Router | Prefix | Role | What it does |
|---|---|---|---|
| `health_service` | `/` | public | `/health` liveness, `/db/ping` DB check. |
| `auth_service` | `/auth` | public / self | Login (bcrypt + JWT), change password, forgotten-password via security question. |
| `snapshot_service` | `/snapshot` | any staff | One read of the whole staff dataset (every `AK_` table) the in-memory UI store loads. |
| `admin_service` | `/admin` | ADMIN | Staff accounts, passenger logins, the four catalogs (ports, stateroom types, entertainment, packages), and the **audit log** (filterable, paged). |
| `ship_service` | `/admin/ships` | ADMIN | Ships and their structure (cabins, entertainment units, restaurants); default-layout clone; **lock / unlock** a ship's layout (U8). Structure is read-only once locked. |
| `trip_service` | `/trips` | TRIPS | Trips, itinerary (port calls, in order, no ship overlap), delete. Trips can only be scheduled on a **locked** ship. |
| `booking_service` | `/` | BOOKINGS | The booking lifecycle: passenger search/find-or-create, guest groups (system-assigned unique names — see B4), cabin bookings with atomic occupancy (`AK_SP_BOOK_CABIN`), packages, entertainment reservations, payments/refunds, check-in, group statement. |
| `insights_service` | `/insights` | any staff | Operating picture: revenue, occupancy, fleet overview (reads SQL views). |
| `portal_service` | `/me` | passenger | The signed-in guest's voyage, cabin, packages, entertainment, statement, profile. |
| `wallet_service` | `/me/wallet`, `/groups/.../payments` | passenger / staff | CARE Wallet: balance, top-ups, staff-raised payment requests the guest approves/declines, notifications. Money endpoints use deadlock-retry + explicit pre-checks. |

Route counts: admin 24, booking 33, ship 19, wallet 14, trips 10, auth 5, portal 4, insights 3, health 2, snapshot 1.

## Utilities

| File | Purpose |
|---|---|
| `db.py` | PyMySQL access. A connection is cached **per thread** and reused across warm invocations (no RDS Proxy, to stay free); `query`/`execute`/`insert`, a `transaction()` context manager, and `retry_on_deadlock` for RMW money/booking writes. All SQL parameterized. |
| `security.py` | bcrypt password hashing/verify; JWT issue/verify. |
| `rbac.py` | `CurrentUser` dependency + `require_permission` (ADMIN ⊃ TRIPS_AND_BOOKINGS ⊃ BOOKINGS_ONLY; passenger separate). |
| `audit.py` | App-level audit logging + `set_actor` so `AK_AUDIT_LOG` AFTER-triggers attribute the change. |
| `db_errors.py` | Maps MySQL errors / trigger `SIGNAL`s to clean HTTP statuses. |
| `slug.py` | Group-name slugs: `{lastname}-party-{voyage}` with a collision counter (B4). Shared by the live API and the rename migration. |
| `responses.py` | Shared response helpers. |

## Scripts

Run by hand from `care_backend/` with the venv Python, e.g.
`PYTHONPATH=. .venv/bin/python scripts/<name>.py`. They are the schema history and
the data-rebuild tooling — not imported by the app.

**Migrations** (idempotent, additive — the record of every DDL applied):
- `migrate_audit.py` — `AK_AUDIT_LOG` + AFTER-triggers on payments/accounts.
- `migrate_triggers.py` / `migrate_views.py` — business-rule triggers and reporting views.
- `migrate_age_fn.py` — age-on-date SQL function (pricing eligibility).
- `migrate_book_cabin_proc.py` — `AK_SP_BOOK_CABIN` (atomic booking + occupancy).
- `migrate_wallet.py` — wallet tables (balance, ledger, payment requests, notifications).
- `migrate_security_question.py` — forgotten-password security question columns.
- `migrate_3d_checkin_refund.py` — check-in time + applied-fee + refund columns.
- `migrate_ship_lock.py` — **`AK_SHIP.IS_LOCKED`** + backfill (U8).
- `migrate_group_name_unique.py` — rename all groups to unique slugs + **`UNIQUE(GROUP_NAME)`** (B4).

**Seeders / data:**
- `seed_demo_v2.py` — the main demo dataset (ships, cabins, trips, pricing, groups, bookings, occupancy, packages, reservations, payments); finalizes by running the ship-lock and group-name migrations so the data matches the schema.
- `seed_demo_accounts.py` — the demo logins used on the sign-in page.
- `seed_admin.py` / `seed_data.py` — earlier/standalone seeders.
- `gen_landing_data.py` — static JSON for the public landing page.
- `ssm_put_params.py` — push secrets to SSM Parameter Store for the Lambda.

**Demos / tests** (verify bonus DB features):
- `demo_for_update.py`, `demo_deadlock.py` — pessimistic-locking / deadlock-retry demos.
- `test_age_fn.py`, `test_audit.py`, `test_book_cabin_proc.py`, `test_deadlock_retry.py`, `test_security_question.py`.

## Deploy

Push to `main` runs `.github/workflows/deploy.yml`, which builds the container and
deploys via SAM to API Gateway → Lambda → RDS. The web app and this API both
auto-deploy on push. Because dev and prod share one RDS, a DDL migration applies
to production the moment it runs — coordinate schema migrations with the code push
that depends on them.
