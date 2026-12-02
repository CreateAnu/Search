"""Shared JSON-body parsing helper for routes/*.py.

Mirrors Flask's `request.get_json(silent=True) or {}` — an empty or
non-JSON body is treated as `{}` rather than raising, since several
routes are called with no body at all (nothing to override the active
dataset with, etc.).
"""
from __future__ import annotations

from starlette.requests import Request


async def json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}
