"""Standard JSON response shapes so every service answers consistently.

Success: {"success": true, "data": ...}
Error:   {"success": false, "error": {"message": ..., "code": ...}}
"""
from typing import Any

from fastapi.responses import JSONResponse


def ok(data: Any = None, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"success": True, "data": data})


def error(message: str, status_code: int = 400, code: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"success": False, "error": {"message": message, "code": code}},
    )
