from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jwt

from resolveai.config import EnvironmentSettings


class TokenError(Exception):
    pass


def create_access_token(
    *,
    user_id: str,
    email: str,
    organization_id: str | None,
    role_name: str,
    is_super_admin: bool,
    settings: EnvironmentSettings,
) -> tuple[str, str, int]:
    now = datetime.now(timezone.utc)
    expires_delta = timedelta(minutes=settings.access_token_expire_minutes)
    exp = now + expires_delta
    jti = str(uuid.uuid4())
    payload: dict[str, Any] = {
        "sub": user_id,
        "email": email,
        "org_id": organization_id,
        "role": role_name,
        "is_super_admin": is_super_admin,
        "jti": jti,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
    return token, jti, int(exp.timestamp())


def decode_access_token(token: str, settings: EnvironmentSettings) -> dict[str, Any]:
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key,
            algorithms=[settings.jwt_algorithm],
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("Access token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise TokenError("Invalid access token") from exc

    if payload.get("type") != "access" or not payload.get("sub"):
        raise TokenError("Invalid token payload")
    return payload
