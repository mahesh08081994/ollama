"""Shared request dependencies.

Single-user by default: the configured owner id is used for every request.
Multi-user is a config flip plus an identity header from Azure Container
Apps' built-in auth (Entra ID), which injects the signed-in principal — so
nothing here has to verify a token itself.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Header, HTTPException, status

from .. import db
from ..config import get_settings

log = logging.getLogger(__name__)


async def current_user(
    x_ms_client_principal: Annotated[str | None, Header()] = None,
    x_ms_client_principal_name: Annotated[str | None, Header()] = None,
) -> str:
    """Resolve the acting user id.

    With REQUIRE_AUTH off (the default, single-user), this is the configured
    owner. With it on, the principal comes from Container Apps' auth headers;
    a request without one is rejected rather than silently treated as the
    owner.
    """
    settings = get_settings()

    if not settings.require_auth:
        return settings.single_user_id

    email = (x_ms_client_principal_name or "").strip().lower()
    if not email and x_ms_client_principal:
        email = _email_from_principal(x_ms_client_principal)
    if not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No signed-in principal on the request.",
        )

    user_id = await db.fetchval("SELECT id FROM users WHERE email = $1", email)
    if user_id is None:
        user_id = await db.fetchval(
            """
            INSERT INTO users (email, display_name) VALUES ($1, $1)
            ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email
            RETURNING id
            """,
            email,
        )
        await db.execute(
            "INSERT INTO profiles (user_id) VALUES ($1) ON CONFLICT DO NOTHING",
            user_id,
        )
    return str(user_id)


def _email_from_principal(encoded: str) -> str:
    """Container Apps sends the principal as base64 JSON with a claims array."""
    try:
        decoded = base64.b64decode(encoded)
        principal = json.loads(decoded)
    except (binascii.Error, ValueError, json.JSONDecodeError):
        return ""
    claims = principal.get("claims") or []
    wanted = {
        "preferred_username",
        "emails",
        "email",
        "upn",
        "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    }
    for claim in claims:
        if isinstance(claim, dict) and claim.get("typ") in wanted:
            value = str(claim.get("val") or "").strip().lower()
            if value:
                return value
    return ""


UserId = Annotated[str, Depends(current_user)]


async def owned_row(
    table: str, row_id: str, user_id: str, columns: str = "*"
) -> dict[str, Any]:
    """Fetch a row the caller owns, or 404.

    `table` and `columns` are only ever literals from this codebase; the ids
    stay parameterised.
    """
    row = await db.fetchrow(
        f"SELECT {columns} FROM {table} WHERE id = $1 AND user_id = $2",  # noqa: S608
        row_id,
        user_id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail=f"{table[:-1]} not found")
    return dict(row)


def stringify(row: dict[str, Any]) -> dict[str, Any]:
    """Make a database row JSON-safe.

    UUIDs and datetimes become strings. Decimals become floats: a NUMERIC
    column (salary, score) arrives as Decimal, and FastAPI serialises that as
    a *string* — "4.20E+6" rather than 4200000 — which no client can use
    without parsing scientific notation back out. Salaries do not need
    arbitrary precision, so a float is both correct and usable.
    """
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, Decimal):
            out[key] = float(value)
        elif hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        elif isinstance(value, UUID):
            out[key] = str(value)
        elif isinstance(value, list):
            out[key] = [
                float(item) if isinstance(item, Decimal) else item for item in value
            ]
        else:
            out[key] = value
    return out
