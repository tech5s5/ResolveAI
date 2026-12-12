from __future__ import annotations

from sqlalchemy.orm import Session

from resolveai.db.models import Permission, Role, RolePermission

ROLE_PERMISSIONS: dict[str, tuple[str, list[str]]] = {
    "super_admin": (
        "Platform administrator with global organization and system access",
        [
            "platform:admin",
            "org:manage",
            "team:manage",
            "agent:configure",
            "integration:manage",
            "analytics:read",
            "conversation:read",
            "conversation:write",
            "conversation:assign",
            "approval:decide",
            "ticket:escalate",
            "kb:manage",
            "eval:manage",
            "customer:read",
            "customer:write",
            "observability:read",
        ],
    ),
    "org_admin": (
        "Organization administrator managing settings, team, agents, integrations, and analytics",
        [
            "org:manage",
            "team:manage",
            "agent:configure",
            "integration:manage",
            "analytics:read",
            "conversation:read",
            "conversation:write",
            "conversation:assign",
            "approval:decide",
            "ticket:escalate",
            "kb:manage",
            "eval:manage",
            "customer:read",
            "customer:write",
            "observability:read",
        ],
    ),
    "supervisor": (
        "Support supervisor monitoring conversations, approving sensitive actions, assigning tickets, and reviewing AI",
        [
            "analytics:read",
            "conversation:read",
            "conversation:write",
            "conversation:assign",
            "approval:decide",
            "ticket:escalate",
            "kb:manage",
            "eval:manage",
            "customer:read",
            "customer:write",
            "observability:read",
        ],
    ),
    "support_agent": (
        "Frontline support agent handling assigned conversations, responding to customers, and escalating cases",
        [
            "conversation:read",
            "conversation:write",
            "ticket:escalate",
            "customer:read",
        ],
    ),
}


def ensure_rbac_seeded(session: Session) -> dict[str, Role]:
    existing_perms = {p.code: p for p in session.query(Permission).all()}
    for _role_name, (_desc, perm_codes) in ROLE_PERMISSIONS.items():
        for code in perm_codes:
            if code not in existing_perms:
                perm = Permission(code=code, description=f"Permission: {code}")
                session.add(perm)
                existing_perms[code] = perm
    session.flush()

    existing_roles = {r.name: r for r in session.query(Role).all()}
    for role_name, (desc, perm_codes) in ROLE_PERMISSIONS.items():
        role = existing_roles.get(role_name)
        if role is None:
            role = Role(name=role_name, description=desc)
            session.add(role)
            session.flush()
            existing_roles[role_name] = role

        current_links = {
            rp.permission_id
            for rp in session.query(RolePermission).filter_by(role_id=role.id).all()
        }
        for code in perm_codes:
            perm = existing_perms[code]
            if perm.id not in current_links:
                session.add(RolePermission(role_id=role.id, permission_id=perm.id))

    session.commit()
    return existing_roles


def role_has_permission(role_name: str, permission_code: str) -> bool:
    entry = ROLE_PERMISSIONS.get(role_name)
    if not entry:
        return False
    return permission_code in entry[1]
