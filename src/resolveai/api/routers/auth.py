from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from resolveai.api.schemas import (
    LoginRequest,
    LogoutRequest,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    RefreshTokenRequest,
    RegisterOrganizationRequest,
    SwitchOrganizationRequest,
    VerifyEmailRequest,
)
from resolveai.auth.dependencies import AuthContext, get_current_auth
from resolveai.auth.service import AuthError

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


def _auth_rate_limit(request: Request, key: str) -> None:
    container = request.app.state.container
    limit = container.config.security.auth_rate_limit_per_minute
    allowed, _ = container.redis_store.check_rate_limit(f"auth:{key}", limit=limit, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many authentication attempts. Please try again later.")


@router.post("/register", status_code=201)
def register(payload: RegisterOrganizationRequest, request: Request) -> dict:
    ip = request.client.host if request.client else ""
    _auth_rate_limit(request, ip or "unknown")
    container = request.app.state.container
    try:
        return container.auth_service.register_organization(
            org_name=payload.organization_name,
            org_slug=payload.organization_slug,
            admin_email=payload.email,
            admin_password=payload.password,
            admin_full_name=payload.full_name,
            user_agent=request.headers.get("User-Agent", ""),
            ip_address=ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/login")
def login(payload: LoginRequest, request: Request) -> dict:
    ip = request.client.host if request.client else ""
    _auth_rate_limit(request, f"{ip}:{payload.email}")
    container = request.app.state.container
    try:
        return container.auth_service.login(
            email=payload.email,
            password=payload.password,
            organization_id=payload.organization_id,
            user_agent=request.headers.get("User-Agent", ""),
            ip_address=ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/refresh")
def refresh(payload: RefreshTokenRequest, request: Request) -> dict:
    ip = request.client.host if request.client else ""
    container = request.app.state.container
    try:
        return container.auth_service.refresh_session(
            refresh_token=payload.refresh_token,
            user_agent=request.headers.get("User-Agent", ""),
            ip_address=ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/logout")
def logout(payload: LogoutRequest, request: Request, auth: AuthContext = Depends(get_current_auth)) -> dict:
    container = request.app.state.container
    container.auth_service.logout(
        jti=auth.jti,
        exp_ts=auth.exp,
        user_id=auth.user_id,
        organization_id=auth.organization_id,
        email=auth.email,
        refresh_token=payload.refresh_token,
        revoke_all=payload.revoke_all,
        ip_address=auth.ip_address,
    )
    return {"status": "logged_out"}


@router.post("/switch-organization")
def switch_organization(
    payload: SwitchOrganizationRequest,
    request: Request,
    auth: AuthContext = Depends(get_current_auth),
) -> dict:
    container = request.app.state.container
    try:
        return container.auth_service.switch_organization(
            user_id=auth.user_id,
            target_organization_id=payload.organization_id,
            old_jti=auth.jti,
            old_exp_ts=auth.exp,
            user_agent=request.headers.get("User-Agent", ""),
            ip_address=auth.ip_address,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/verify-email")
def verify_email(payload: VerifyEmailRequest, request: Request) -> dict:
    container = request.app.state.container
    try:
        return container.auth_service.verify_email(payload.token)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/password-reset/request")
def request_password_reset(payload: PasswordResetRequest, request: Request) -> dict:
    ip = request.client.host if request.client else ""
    _auth_rate_limit(request, f"reset:{ip}")
    container = request.app.state.container
    token = container.auth_service.request_password_reset(payload.email)
    # In production, dispatch token via email provider. In dev/test, return token only when not production.
    resp: dict = {"status": "if_account_exists_reset_sent"}
    if container.settings.resolveai_env != "production" and token:
        resp["dev_reset_token"] = token
    return resp


@router.post("/password-reset/confirm")
def confirm_password_reset(payload: PasswordResetConfirmRequest, request: Request) -> dict:
    container = request.app.state.container
    try:
        return container.auth_service.confirm_password_reset(payload.token, payload.new_password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.get("/me")
def get_me(request: Request, auth: AuthContext = Depends(get_current_auth)) -> dict:
    from resolveai.db.models import Organization, OrganizationMembership
    from resolveai.db.session import set_tenant_context

    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(
            session,
            auth.organization_id,
            is_super_admin=auth.is_super_admin,
            user_id=auth.user_id,
        )
        memberships = session.query(OrganizationMembership).filter_by(user_id=auth.user_id).all()
        orgs = []
        for m in memberships:
            o = session.get(Organization, m.organization_id)
            if o and o.deleted_at is None:
                orgs.append({"id": o.id, "name": o.name, "slug": o.slug, "role": m.role_name})

    return {
        "user_id": auth.user_id,
        "email": auth.email,
        "full_name": auth.full_name,
        "organization_id": auth.organization_id,
        "role": auth.role_name,
        "is_super_admin": auth.is_super_admin,
        "permissions": auth.permissions,
        "organizations": orgs,
    }
