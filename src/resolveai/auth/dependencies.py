from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from resolveai.auth.jwt import TokenError, decode_access_token
from resolveai.db.models import OrganizationMembership, User
from resolveai.db.redis_store import RedisUnavailableError
from resolveai.db.seed_rbac import ROLE_PERMISSIONS, role_has_permission
from resolveai.db.session import set_tenant_context


@dataclass
class AuthContext:
    user_id: str
    email: str
    full_name: str
    organization_id: str | None
    role_name: str
    is_super_admin: bool
    permissions: list[str]
    jti: str
    exp: int
    ip_address: str = ""

    def has_permission(self, permission_code: str) -> bool:
        if self.is_super_admin:
            return True
        return permission_code in self.permissions


def _extract_bearer_token(request: Request) -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    token_q = request.query_params.get("token")
    if token_q:
        return token_q.strip()
    raise HTTPException(status_code=401, detail="Missing bearer authentication token")


def get_current_auth(request: Request) -> AuthContext:
    container = request.app.state.container
    token = _extract_bearer_token(request)

    try:
        payload = decode_access_token(token, container.settings)
    except TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    jti = str(payload.get("jti", ""))
    user_id = str(payload["sub"])
    org_id = payload.get("org_id")
    ip_addr = request.client.host if request.client else ""

    try:
        if jti and container.redis_store.is_jti_revoked(jti):
            raise HTTPException(status_code=401, detail="Session has been revoked")

        # Enforce per-user rate limit via Redis
        limit = container.config.security.rate_limit_per_minute
        allowed, _remaining = container.redis_store.check_rate_limit(f"api:{user_id}", limit=limit, window_seconds=60)
        if not allowed:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
    except RedisUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    with container.session_factory() as session:
        user = session.get(User, user_id)
        if user is None or not user.is_active or user.deleted_at is not None:
            raise HTTPException(status_code=401, detail="User account is inactive or not found")

        set_tenant_context(session, org_id, is_super_admin=user.is_super_admin, user_id=user.id)

        role_name = "super_admin" if user.is_super_admin else str(payload.get("role", "support_agent"))
        if org_id:
            membership = (
                session.query(OrganizationMembership)
                .filter_by(user_id=user.id, organization_id=org_id)
                .first()
            )
            if membership is None and not user.is_super_admin:
                raise HTTPException(status_code=403, detail="No active membership for this organization")
            if membership is not None and not user.is_super_admin:
                # Always resolve current role from DB to prevent stale-token privilege escalation
                role_name = membership.role_name

        perms = ROLE_PERMISSIONS.get(role_name, ("", []))[1]
        return AuthContext(
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            organization_id=org_id,
            role_name=role_name,
            is_super_admin=user.is_super_admin,
            permissions=list(perms),
            jti=jti,
            exp=int(payload.get("exp", 0)),
            ip_address=ip_addr,
        )


def require_permission(permission_code: str):
    def _dep(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        if not auth.is_super_admin and not role_has_permission(auth.role_name, permission_code):
            raise HTTPException(status_code=403, detail=f"Missing required permission: {permission_code}")
        return auth

    return _dep


def require_roles(*roles: str):
    def _dep(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        if auth.is_super_admin:
            return auth
        if auth.role_name not in roles:
            raise HTTPException(status_code=403, detail=f"Role '{auth.role_name}' is not permitted for this action")
        return auth

    return _dep


def require_tenant(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="An active organization context is required")
    return auth
