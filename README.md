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

## Services and endpoints

Every data route is guarded by `Depends(require_*)` for its role; `auth` and
`health` are public by design. Roles nest: **ADMIN ⊃ TRIPS ⊃ BOOKINGS**; the
passenger role is separate. Reads for the staff app are served in one shot by
`/snapshot`; the passenger portal uses self-scoped `/me/*` routes. Full interactive
reference at `/docs` when running locally.

### `health_service` — public

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness, no DB. |
| GET | `/db/ping` | Confirms the RDS connection and schema. |

### `auth_service` — public / self (`/auth`)

| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/login` | Verify username + password (bcrypt), return a JWT. |
| GET | `/auth/me` | The current token's user. |
| POST | `/auth/change-password` | Change own password (also clears the must-change flag on first sign-in). |
| POST | `/auth/recovery/question` | Fetch the security question for a username (forgotten password). |
| POST | `/auth/recovery/reset` | Verify the security answer and set a new password. |

### `snapshot_service` — any staff

| Method | Path | Purpose |
|---|---|---|
| GET | `/snapshot` | The whole staff dataset (every `AK_` table) the in-memory UI store loads in one read. |

### `admin_service` — ADMIN (`/admin`)

Catalogs — each has list / create / update / delete; delete returns a clean 409 if referenced:

| Method | Path | Purpose |
|---|---|---|
| GET·POST·PUT·DELETE | `/admin/ports[/{port_id}]` | Ports catalog. |
| GET·POST·PUT·DELETE | `/admin/stateroom-types[/{type_id}]` | Stateroom types. |
| GET·POST·PUT·DELETE | `/admin/entertainment[/{ent_id}]` | Entertainment catalog. |
| GET·POST·PUT·DELETE | `/admin/packages[/{package_id}]` | Packages catalog. |

Accounts and audit:

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/staff` | List staff accounts. |
| POST | `/admin/staff` | Create a staff account. |
| PUT | `/admin/staff/{account_id}` | Update name / username / permission / active (can't lock yourself out). |
| POST | `/admin/staff/{account_id}/reset-password` | Reset a staff password. |
| POST | `/admin/passenger-logins` | Provision a portal login for a passenger. |
| POST | `/admin/passenger-logins/{account_id}/reset` | Reset a passenger login to the birth date. |
| PUT | `/admin/passenger-logins/{account_id}` | Enable / disable a passenger login. |
| GET | `/admin/audit` | Filterable, paged audit trail (source, action, actor, target, date range). |

### `ship_service` — ADMIN (`/admin`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/ships` | List ships with lock state and cabin/trip counts. |
| POST | `/admin/ships` | Create a ship. |
| GET | `/admin/ships/{ship_id}` | One ship. |
| POST | `/admin/ships/{ship_id}/lock` | Lock the layout (needs ≥1 cabin) — read-only, and now eligible for trips (U8). |
| POST | `/admin/ships/{ship_id}/unlock` | Unlock (refused if the ship has trips). |
| DELETE | `/admin/ships/{ship_id}` | Delete a ship + its structure (refused if it has trips). |
| POST | `/admin/ships/{ship_id}/default-layout` | Clone a locked ship's layout into this empty ship. |
| GET·POST | `/admin/ships/{ship_id}/cabins` | List / add cabins (add blocked once locked). |
| PUT·DELETE | `/admin/cabins/{cabin_id}` | Edit / remove a cabin. |
| GET·POST | `/admin/ships/{ship_id}/entertainment-units` | List / place entertainment units. |
| PUT·DELETE | `/admin/ships/{ship_id}/entertainment-units/{entertainment_id}/{unit_seq}` | Move floor / remove a unit. |
| GET·POST | `/admin/ships/{ship_id}/restaurants` | List / add restaurants. |
| PUT·DELETE | `/admin/restaurants/{restaurant_id}` | Edit / remove a restaurant. |

### `trip_service` — TRIPS (`/trips`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/trips` | List trips. |
| POST | `/trips` | Create a trip — refused unless the ship is **locked** (U8). |
| GET·PUT·DELETE | `/trips/{trip_id}` | Read / rename / delete (delete refused if it has bookings). |
| GET | `/trips/{trip_id}/segments` | Itinerary port calls. |
| PUT | `/trips/{trip_id}/segments` | Replace the itinerary (ordered, time-checked, no ship overlap; `FOR UPDATE`). |
| GET | `/trips/{trip_id}/pricing` | Priced cabins for the trip. |
| PUT·DELETE | `/trips/{trip_id}/pricing/{stateroom_id}` | Set / remove a cabin's price + per-guest extra. |

### `booking_service` — BOOKINGS

Passengers:

| Method | Path | Purpose |
|---|---|---|
| GET | `/passengers` | Search the master directory (email / phone / name). |
| GET·PUT | `/passengers/{passenger_id}` | One passenger / edit. |
| POST | `/passengers` | Find-or-create by email OR phone (never duplicates), auto-provisioning a login. |

Groups (names are system-assigned unique slugs — B4):

| Method | Path | Purpose |
|---|---|---|
| GET·POST | `/trips/{trip_id}/groups` | Groups on a trip / create one + initial members (one lead). |
| GET·DELETE | `/groups/{group_id}` | Group detail + members / delete an unused group. |
| POST·DELETE | `/groups/{group_id}/members[/{passenger_id}]` | Add / remove a member (one group per passenger per trip). |
| PUT | `/groups/{group_id}/lead` | Reassign the single lead. |

Cabin bookings and occupancy:

| Method | Path | Purpose |
|---|---|---|
| GET·POST | `/trips/{trip_id}/bookings` | Group's booked cabins / book a cabin. |
| POST | `/trips/{trip_id}/bookings/with-occupants` | Book a cabin and seat its guests in one atomic call (`AK_SP_BOOK_CABIN`). |
| GET·DELETE | `/trips/{trip_id}/bookings/{stateroom_id}` | One booking / release the cabin. |
| POST·DELETE | `/trips/{trip_id}/bookings/{stateroom_id}/occupants[/{passenger_id}]` | Seat / unseat a guest (bed-count checked). |

Packages, entertainment, payments, statement:

| Method | Path | Purpose |
|---|---|---|
| GET·POST | `/trips/{trip_id}/packages` | Group's packages / add a package to passengers. |
| DELETE | `/trips/{trip_id}/packages/{passenger_id}/{package_id}` | Remove a package. |
| GET·POST | `/groups/{group_id}/reservations` | Entertainment reservations / create one. |
| GET·DELETE | `/reservations/{res_id}` | One reservation / cancel. |
| POST·DELETE | `/reservations/{res_id}/guests[/{passenger_id}]` | Add / remove a reservation guest (age-eligibility checked). |
| POST·DELETE | `/reservations/{res_id}/guests/{passenger_id}/check-in` | Check a guest in / undo. |
| GET·POST | `/groups/{group_id}/payments` | Group's payments / record a payment or refund. |
| DELETE | `/payments/{payment_id}` | Void a payment. |
| GET | `/groups/{group_id}/statement` | The group statement (`compute_group_statement`). |

### `insights_service` — any staff (`/insights`)

| Method | Path | Purpose |
|---|---|---|
| GET | `/insights/overview` | Headline revenue / occupancy / fleet numbers. |
| GET | `/insights/analytics` | The set of available analytics. |
| GET | `/insights/analytics/{key}` | One analytic series (reads SQL views). |

### `portal_service` — passenger (`/me`)

| Method | Path | Purpose |
|---|---|---|
| GET·PUT | `/me/profile` | Contact details (name / DOB / email are read-only). |
| GET | `/me/trips` | The guest's voyages. |
| GET | `/me/trips/{trip_id}` | One voyage: itinerary, cabin, packages, entertainment, statement. |

### `wallet_service` — passenger / staff

Staff-facing (raise and manage charges):

| Method | Path | Purpose |
|---|---|---|
| GET | `/wallets/{passenger_id}` | A passenger's wallet (staff view). |
| POST | `/wallets/{passenger_id}/topup` | Staff top-up. |
| POST | `/groups/{group_id}/wallet-charge` | Raise a payment request the guest must approve. |
| POST | `/groups/{group_id}/wallet-refund` | Refund to a wallet. |
| GET·POST | `/payment-requests/{request_id}[/cancel]` | One request / cancel it. |

Passenger-facing (`/me/wallet`, `/me/payment-requests`, `/me/notifications`):

| Method | Path | Purpose |
|---|---|---|
| GET·POST | `/me/wallet[/topup]` | Own balance + ledger / add funds. |
| GET | `/me/payment-requests` | Requests awaiting approval. |
| POST | `/me/payment-requests/{request_id}/approve` | Approve (charges the wallet). |
| POST | `/me/payment-requests/{request_id}/decline` | Decline. |
| GET | `/me/notifications` | Own notifications (polled by the bell). |
| POST | `/me/notifications/{notification_id}/read`, `/me/notifications/read-all` | Mark read. |

Money endpoints use `@retry_on_deadlock` + `transaction()` + explicit 400/403/404/409 pre-checks.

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
