from __future__ import annotations

import json
import re

from fastapi import APIRouter, Depends, HTTPException, Request

from resolveai.api.schemas import (
    AcceptInvitationRequest,
    CreateOrganizationRequest,
    InviteMemberRequest,
    UpdateMemberRoleRequest,
    UpdateOrganizationSettingsRequest,
)
from resolveai.auth.dependencies import AuthContext, get_current_auth, require_permission, require_tenant
from resolveai.auth.service import AuthError
from resolveai.db.models import (
    AIAgent,
    AuditLog,
    KnowledgeBase,
    Organization,
    OrganizationMembership,
    UsageRecord,
    User,
)
from resolveai.db.seed_rbac import ensure_rbac_seeded
from resolveai.db.session import set_tenant_context

router = APIRouter(prefix="/api/v1/organizations", tags=["organizations"])


@router.get("")
def list_organizations(request: Request, auth: AuthContext = Depends(get_current_auth)) -> list[dict]:
    container = request.app.state.container
    with container.session_factory() as session:
        if auth.is_super_admin:
            orgs = session.query(Organization).filter(Organization.deleted_at.is_(None)).all()
            return [
                {
                    "id": o.id,
                    "name": o.name,
                    "slug": o.slug,
                    "plan": o.plan,
                    "status": o.status,
                    "role": "super_admin",
                    "created_at": o.created_at.isoformat(),
                }
                for o in orgs
            ]
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin, user_id=auth.user_id)
        memberships = session.query(OrganizationMembership).filter_by(user_id=auth.user_id).all()
        items = []
        for m in memberships:
            o = session.get(Organization, m.organization_id)
            if o and o.deleted_at is None:
                items.append(
                    {
                        "id": o.id,
                        "name": o.name,
                        "slug": o.slug,
                        "plan": o.plan,
                        "status": o.status,
                        "role": m.role_name,
                        "created_at": o.created_at.isoformat(),
                    }
                )
        return items


@router.post("", status_code=201)
def create_organization(
    payload: CreateOrganizationRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("platform:admin")),
) -> dict:
    from resolveai.auth.service import DEFAULT_AGENTS

    container = request.app.state.container
    slug = re.sub(r"[^a-z0-9]+", "-", (payload.slug or payload.name).lower()).strip("-") or "org"
    with container.session_factory() as session:
        base_slug = slug
        suffix = 1
        while session.query(Organization).filter_by(slug=slug).first() is not None:
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        org = Organization(name=payload.name.strip(), slug=slug, plan=payload.plan)
        session.add(org)
        session.flush()
        set_tenant_context(session, org.id, is_super_admin=True)
        session.add(KnowledgeBase(organization_id=org.id, name=f"{org.name} Knowledge Base", is_default=True))
        for agent_name, role_type, desc in DEFAULT_AGENTS:
            session.add(AIAgent(organization_id=org.id, name=agent_name, role_type=role_type, description=desc))
        session.add(
            AuditLog(
                organization_id=org.id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action="organization.created",
                resource_type="organization",
                resource_id=org.id,
            )
        )
        session.commit()
        return {"id": org.id, "name": org.name, "slug": org.slug, "plan": org.plan}


@router.get("/current")
def get_current_organization(request: Request, auth: AuthContext = Depends(require_tenant)) -> dict:
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        org = session.get(Organization, auth.organization_id)
        if org is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        usage_rows = session.query(UsageRecord).filter_by(organization_id=org.id).all()
        usage_summary: dict[str, float] = {}
        total_cost = 0.0
        for row in usage_rows:
            usage_summary[row.metric_type] = usage_summary.get(row.metric_type, 0.0) + row.quantity
            total_cost += row.estimated_cost_usd
        return {
            "id": org.id,
            "name": org.name,
            "slug": org.slug,
            "plan": org.plan,
            "status": org.status,
            "retention_days": org.retention_days,
            "refund_approval_cap": org.refund_approval_cap,
            "monthly_token_limit": org.monthly_token_limit,
            "monthly_conversation_limit": org.monthly_conversation_limit,
            "settings": json.loads(org.settings_json or "{}"),
            "usage": usage_summary,
            "estimated_cost_usd": round(total_cost, 4),
        }


@router.patch("/current")
def update_current_organization(
    payload: UpdateOrganizationSettingsRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("org:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        org = session.get(Organization, auth.organization_id)
        if org is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        if payload.name is not None:
            org.name = payload.name.strip()
        if payload.retention_days is not None:
            org.retention_days = payload.retention_days
        if payload.refund_approval_cap is not None:
            org.refund_approval_cap = payload.refund_approval_cap
        if payload.monthly_token_limit is not None:
            org.monthly_token_limit = payload.monthly_token_limit
        if payload.monthly_conversation_limit is not None:
            org.monthly_conversation_limit = payload.monthly_conversation_limit
        if payload.settings is not None:
            current = json.loads(org.settings_json or "{}")
            current.update(payload.settings)
            org.settings_json = json.dumps(current)
        session.add(
            AuditLog(
                organization_id=org.id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action="organization.updated",
                resource_type="organization",
                resource_id=org.id,
            )
        )
        session.commit()
        return {"status": "updated", "organization_id": org.id, "refund_approval_cap": org.refund_approval_cap}


@router.get("/current/members")
def list_members(request: Request, auth: AuthContext = Depends(require_permission("conversation:read"))) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        memberships = session.query(OrganizationMembership).filter_by(organization_id=auth.organization_id).all()
        items = []
        for m in memberships:
            user = session.get(User, m.user_id)
            if user and user.deleted_at is None:
                items.append(
                    {
                        "user_id": user.id,
                        "email": user.email,
                        "full_name": user.full_name,
                        "role": m.role_name,
                        "is_active": user.is_active,
                        "joined_at": m.joined_at.isoformat(),
                    }
                )
        return items


@router.post("/current/invitations", status_code=201)
def invite_member(
    payload: InviteMemberRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("team:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        return container.auth_service.invite_member(
            organization_id=auth.organization_id,
            inviter_user_id=auth.user_id,
            inviter_email=auth.email,
            email=payload.email,
            role_name=payload.role_name,
            inviter_is_super_admin=auth.is_super_admin,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.post("/invitations/accept")
def accept_invitation(payload: AcceptInvitationRequest, request: Request) -> dict:
    ip = request.client.host if request.client else ""
    container = request.app.state.container
    try:
        return container.auth_service.accept_invitation(
            token=payload.token,
            full_name=payload.full_name,
            password=payload.password,
            user_agent=request.headers.get("User-Agent", ""),
            ip_address=ip,
        )
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


@router.patch("/current/members/{target_user_id}")
def update_member_role(
    target_user_id: str,
    payload: UpdateMemberRoleRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("team:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    if payload.role_name not in ("org_admin", "supervisor", "support_agent"):
        if not (payload.role_name == "super_admin" and auth.is_super_admin):
            raise HTTPException(status_code=403, detail="Unauthorized role assignment")

    container = request.app.state.container
    with container.session_factory() as session:
        roles = ensure_rbac_seeded(session)
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        membership = (
            session.query(OrganizationMembership)
            .filter_by(organization_id=auth.organization_id, user_id=target_user_id)
            .first()
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Member not found in organization")
        membership.role_name = payload.role_name
        if payload.role_name in roles:
            membership.role_id = roles[payload.role_name].id
        session.add(
            AuditLog(
                organization_id=auth.organization_id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action="team.role_updated",
                resource_type="organization_membership",
                resource_id=target_user_id,
                details_json=json.dumps({"new_role": payload.role_name}),
            )
        )
        session.commit()
        return {"user_id": target_user_id, "role": membership.role_name}


@router.delete("/current/members/{target_user_id}")
def remove_member(
    target_user_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("team:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    if target_user_id == auth.user_id:
        raise HTTPException(status_code=400, detail="Cannot remove yourself from the organization")

    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        membership = (
            session.query(OrganizationMembership)
            .filter_by(organization_id=auth.organization_id, user_id=target_user_id)
            .first()
        )
        if membership is None:
            raise HTTPException(status_code=404, detail="Member not found in organization")
        session.delete(membership)
        session.add(
            AuditLog(
                organization_id=auth.organization_id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action="team.member_removed",
                resource_type="organization_membership",
                resource_id=target_user_id,
            )
        )
        session.commit()
        return {"status": "removed", "user_id": target_user_id}


@router.get("/current/audit-logs")
def list_audit_logs(
    request: Request,
    limit: int = 100,
    auth: AuthContext = Depends(require_permission("observability:read")),
) -> list[dict]:
    if not auth.organization_id and not auth.is_super_admin:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        q = session.query(AuditLog)
        if auth.organization_id:
            q = q.filter(AuditLog.organization_id == auth.organization_id)
        logs = q.order_by(AuditLog.created_at.desc()).limit(min(limit, 500)).all()
        return [
            {
                "id": log_entry.id,
                "actor_email": log_entry.actor_email,
                "action": log_entry.action,
                "resource_type": log_entry.resource_type,
                "resource_id": log_entry.resource_id,
                "details": json.loads(log_entry.details_json or "{}"),
                "ip_address": log_entry.ip_address,
                "created_at": log_entry.created_at.isoformat(),
            }
            for log_entry in logs
        ]
