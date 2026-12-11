"""CARE Cruise API — entry point.

This is the single router: it builds the FastAPI app, mounts each service's
router, and exposes the Lambda handler. New domains are added by creating a
module in services/ and including its router here.
"""
import pymysql
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mangum import Mangum

from config import settings
from utilities.db_errors import signal_http
from services import (
    admin_service,
    auth_service,
    booking_service,
    catalog_service,
    health_service,
    insights_service,
    portal_service,
    self_booking_service,
    ship_service,
    snapshot_service,
    trip_service,
    wallet_service,
)

_is_dev = settings.APP_ENV == "development"
app = FastAPI(
    title="CARE Cruise API",
    version="0.1.0",
    # Outside development, hide the interactive API explorer and its schema so the full
    # route list isn't published in production (set APP_ENV=development to re-enable locally).
    docs_url="/docs" if _is_dev else None,
    redoc_url="/redoc" if _is_dev else None,
    openapi_url="/openapi.json" if _is_dev else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount services (one router per domain).
app.include_router(health_service.router)
app.include_router(auth_service.router)
app.include_router(catalog_service.router)
app.include_router(admin_service.router)
app.include_router(ship_service.router)
app.include_router(trip_service.router)
app.include_router(booking_service.router)
app.include_router(portal_service.router)
app.include_router(self_booking_service.router)
app.include_router(snapshot_service.router)
app.include_router(wallet_service.router)
app.include_router(insights_service.router)

@app.exception_handler(pymysql.err.OperationalError)
async def _operational_error_handler(request: Request, exc: pymysql.err.OperationalError):
    """Safety net: a §7 trigger's SIGNAL raised from an endpoint that doesn't catch it
    locally still returns the carried clean 4xx (not a 500). Any other operational error
    (e.g. the DB is unreachable) stays a 500."""
    http = signal_http(exc)
    if http:
        return JSONResponse(status_code=http.status_code, content={"detail": http.detail})
    return JSONResponse(status_code=500, content={"detail": "Database error"})


# AWS Lambda entry point (API Gateway event -> ASGI -> FastAPI).
handler = Mangum(app)
