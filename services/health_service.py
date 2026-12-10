"""Health and connectivity checks — the first service, used to prove the stack."""
from fastapi import APIRouter

from config import settings
from utilities import db

router = APIRouter(tags=["health"])


@router.get("/health")
def health():
    """Liveness check — does not touch the database."""
    return {"success": True, "status": "ok", "env": settings.APP_ENV}


@router.get("/db/ping")
def db_ping():
    """Readiness check — confirms the app can reach RDS and sees the schema."""
    version = db.query_one("SELECT VERSION() AS version")["version"]
    table_count = db.query_one(
        "SELECT COUNT(*) AS c FROM information_schema.tables WHERE table_schema = %s",
        (settings.DB_NAME,),
    )["c"]
    return {
        "success": True,
        "mysql_version": version,
        "schema": settings.DB_NAME,
        "table_count": table_count,
    }
