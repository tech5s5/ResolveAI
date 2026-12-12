from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session, sessionmaker

from resolveai.auth.jwt import create_access_token
from resolveai.config import EnvironmentSettings
from resolveai.db.models import (
    AIAgent,
    AuditLog,
    KnowledgeBase,
    Organization,
    OrganizationInvitation,
    OrganizationMembership,
    User,
    UserSession,
)
from resolveai.db.redis_store import RedisStore
from resolveai.db.seed_rbac import ensure_rbac_seeded
from resolveai.db.session import set_tenant_context
from resolveai.utils.crypto import generate_secure_token, hash_password, hash_token, verify_password


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


DEFAULT_AGENTS = [
    ("Supervisor Agent", "supervisor", "Classifies intent, coordinates specialized agents, and tracks execution."),
    ("Knowledge Agent", "knowledge", "Runs tenant-isolated hybrid RAG retrieval, reranking, and grounded citations."),
    ("Customer Context Agent", "customer_context", "Retrieves persistent customer memory, history, and recurring issues."),
    ("Resolution Agent", "resolution", "Executes approved OMS & MCP tools with idempotency and approval gates."),
    ("Escalation Agent", "escalation", "Detects unresolved/sensitive issues and creates escalation records."),
    ("Quality Evaluation Agent", "quality_evaluation", "Audits groundedness, policy compliance, and citation quality."),
]


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "organization"


@dataclass
class AuthService:
    session_factory: sessionmaker[Session]
    redis_store: RedisStore
    settings: EnvironmentSettings

    def _audit(
        self,
        session: Session,
        *,
        organization_id: str | None,
        actor_user_id: str | None,
        actor_email: str,
        action: str,
        resource_type: str,
        resource_id: str = "",
        details: dict | None = None,
        ip_address: str = "",
    ) -> None:
        session.add(
            AuditLog(
                organization_id=organization_id,
                actor_user_id=actor_user_id,
                actor_email=actor_email,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                details_json=json.dumps(details or {}),
                ip_address=ip_address,
            )
        )

    def _issue_session_tokens(
        self,
        session: Session,
        user: User,
        organization_id: str | None,
        role_name: str,
        *,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        access_token, jti, exp_ts = create_access_token(
            user_id=user.id,
            email=user.email,
            organization_id=organization_id,
            role_name=role_name,
            is_super_admin=user.is_super_admin,
            settings=self.settings,
        )
        raw_refresh = generate_secure_token(32)
        user_session = UserSession(
            user_id=user.id,
            organization_id=organization_id,
            refresh_token_hash=hash_token(raw_refresh),
            user_agent=user_agent[:300],
            ip_address=ip_address[:64],
            expires_at=datetime.now(timezone.utc) + timedelta(days=self.settings.refresh_token_expire_days),
        )
        session.add(user_session)
        return {
            "access_token": access_token,
            "refresh_token": raw_refresh,
            "token_type": "bearer",
            "expires_at": exp_ts,
            "jti": jti,
            "session_id": user_session.id,
        }

    def register_organization(
        self,
        *,
        org_name: str,
        admin_email: str,
        admin_password: str,
        admin_full_name: str,
        org_slug: str | None = None,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        normalized_email = admin_email.strip().lower()
        slug = _slugify(org_slug or org_name)

        with self.session_factory() as session:
            roles = ensure_rbac_seeded(session)
            if session.query(User).filter_by(email=normalized_email).first() is not None:
                raise AuthError("An account with this email already exists", status_code=409)

            base_slug = slug
            suffix = 1
            while session.query(Organization).filter_by(slug=slug).first() is not None:
                slug = f"{base_slug}-{suffix}"
                suffix += 1

            org = Organization(name=org_name.strip(), slug=slug)
            session.add(org)
            session.flush()
            set_tenant_context(session, org.id)

            verif_token = generate_secure_token(24)
            user = User(
                email=normalized_email,
                password_hash=hash_password(admin_password),
                full_name=admin_full_name.strip(),
                is_active=True,
                is_email_verified=False,
                email_verification_token_hash=hash_token(verif_token),
                email_verification_expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
                last_login_at=datetime.now(timezone.utc),
            )
            session.add(user)
            session.flush()

            membership = OrganizationMembership(
                organization_id=org.id,
                user_id=user.id,
                role_id=roles["org_admin"].id,
                role_name="org_admin",
                is_default=True,
            )
            session.add(membership)

            # Seed default KnowledgeBase and specialized AI agents for this tenant
            kb = KnowledgeBase(
                organization_id=org.id,
                name=f"{org.name} Knowledge Base",
                description="Primary tenant-isolated support knowledge base",
                is_default=True,
            )
            session.add(kb)

            for agent_name, role_type, desc in DEFAULT_AGENTS:
                session.add(
                    AIAgent(
                        organization_id=org.id,
                        name=agent_name,
                        role_type=role_type,
                        description=desc,
                        enabled=True,
                    )
                )

            tokens = self._issue_session_tokens(
                session,
                user,
                org.id,
                "org_admin",
                user_agent=user_agent,
                ip_address=ip_address,
            )
            self._audit(
                session,
                organization_id=org.id,
                actor_user_id=user.id,
                actor_email=user.email,
                action="organization.registered",
                resource_type="organization",
                resource_id=org.id,
                details={"slug": org.slug},
                ip_address=ip_address,
            )
            session.commit()

            return {
                **tokens,
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "full_name": user.full_name,
                    "is_email_verified": user.is_email_verified,
                    "is_super_admin": user.is_super_admin,
                },
                "organization": {"id": org.id, "name": org.name, "slug": org.slug},
                "role": "org_admin",
                "verification_token": verif_token,
            }

    def login(
        self,
        *,
        email: str,
        password: str,
        organization_id: str | None = None,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        normalized_email = email.strip().lower()
        with self.session_factory() as session:
            user = session.query(User).filter_by(email=normalized_email).first()
            if user is None or user.deleted_at is not None or not verify_password(password, user.password_hash):
                raise AuthError("Invalid email or password", status_code=401)
            if not user.is_active:
                raise AuthError("User account is disabled", status_code=403)

            set_tenant_context(session, organization_id, is_super_admin=user.is_super_admin, user_id=user.id)
            memberships = (
                session.query(OrganizationMembership)
                .filter_by(user_id=user.id)
                .all()
            )
            selected_membership: OrganizationMembership | None = None
            if organization_id:
                selected_membership = next((m for m in memberships if m.organization_id == organization_id), None)
                if selected_membership is None and not user.is_super_admin:
                    raise AuthError("User does not belong to requested organization", status_code=403)
            elif memberships:
                selected_membership = next((m for m in memberships if m.is_default), memberships[0])

            active_org_id = selected_membership.organization_id if selected_membership else organization_id
            set_tenant_context(session, active_org_id, is_super_admin=user.is_super_admin, user_id=user.id)
            role_name = (
                "super_admin"
                if user.is_super_admin and selected_membership is None
                else (selected_membership.role_name if selected_membership else "support_agent")
            )

            org = session.get(Organization, active_org_id) if active_org_id else None
            if org is not None and org.deleted_at is not None:
                raise AuthError("Organization is inactive", status_code=403)

            user.last_login_at = datetime.now(timezone.utc)
            tokens = self._issue_session_tokens(
                session,
                user,
                active_org_id,
                role_name,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            self._audit(
                session,
                organization_id=active_org_id,
                actor_user_id=user.id,
                actor_email=user.email,
                action="auth.login",
                resource_type="user",
                resource_id=user.id,
                ip_address=ip_address,
            )
            session.commit()

            orgs_payload = []
            for m in memberships:
                m_org = session.get(Organization, m.organization_id)
                if m_org and m_org.deleted_at is None:
                    orgs_payload.append(
                        {"id": m_org.id, "name": m_org.name, "slug": m_org.slug, "role": m.role_name}
                    )

            return {
                **tokens,
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "full_name": user.full_name,
                    "is_email_verified": user.is_email_verified,
                    "is_super_admin": user.is_super_admin,
                },
                "organization": {"id": org.id, "name": org.name, "slug": org.slug} if org else None,
                "role": role_name,
                "organizations": orgs_payload,
            }

    def refresh_session(
        self,
        *,
        refresh_token: str,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        token_hash = hash_token(refresh_token)
        now = datetime.now(timezone.utc)

        with self.session_factory() as session:
            existing = session.query(UserSession).filter_by(refresh_token_hash=token_hash).first()
            if existing is None:
                raise AuthError("Invalid refresh token", status_code=401)

            if existing.revoked_at is not None:
                # Replay detection: revoke all sessions for this user
                session.query(UserSession).filter(
                    UserSession.user_id == existing.user_id,
                    UserSession.revoked_at.is_(None),
                ).update({"revoked_at": now})
                session.commit()
                raise AuthError("Refresh token has been revoked; all sessions terminated", status_code=401)

            expires_at = existing.expires_at
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at < now:
                raise AuthError("Refresh token has expired", status_code=401)

            user = session.get(User, existing.user_id)
            if user is None or not user.is_active or user.deleted_at is not None:
                raise AuthError("User account is inactive", status_code=401)

            set_tenant_context(
                session,
                existing.organization_id,
                is_super_admin=user.is_super_admin,
                user_id=user.id,
            )

            membership = (
                session.query(OrganizationMembership)
                .filter_by(user_id=user.id, organization_id=existing.organization_id)
                .first()
                if existing.organization_id
                else None
            )
            role_name = (
                "super_admin"
                if user.is_super_admin and membership is None
                else (membership.role_name if membership else "support_agent")
            )

            # Rotate: revoke old session and create new one
            existing.revoked_at = now
            tokens = self._issue_session_tokens(
                session,
                user,
                existing.organization_id,
                role_name,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            session.commit()
            return {
                **tokens,
                "user": {
                    "id": user.id,
                    "email": user.email,
                    "full_name": user.full_name,
                    "is_super_admin": user.is_super_admin,
                },
                "organization_id": existing.organization_id,
                "role": role_name,
            }

    def logout(
        self,
        *,
        jti: str,
        exp_ts: int,
        user_id: str,
        organization_id: str | None,
        email: str,
        refresh_token: str | None = None,
        revoke_all: bool = False,
        ip_address: str = "",
    ) -> None:
        ttl = max(1, exp_ts - int(datetime.now(timezone.utc).timestamp()))
        self.redis_store.revoke_jti(jti, ttl)
        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            user = session.get(User, user_id)
            set_tenant_context(
                session,
                organization_id,
                is_super_admin=bool(user and user.is_super_admin),
                user_id=user_id,
            )
            if revoke_all:
                session.query(UserSession).filter(
                    UserSession.user_id == user_id,
                    UserSession.revoked_at.is_(None),
                ).update({"revoked_at": now})
            elif refresh_token:
                session.query(UserSession).filter(
                    UserSession.refresh_token_hash == hash_token(refresh_token),
                    UserSession.user_id == user_id,
                ).update({"revoked_at": now})
            self._audit(
                session,
                organization_id=organization_id,
                actor_user_id=user_id,
                actor_email=email,
                action="auth.logout",
                resource_type="user_session",
                resource_id=jti,
                ip_address=ip_address,
            )
            session.commit()

    def switch_organization(
        self,
        *,
        user_id: str,
        target_organization_id: str,
        old_jti: str,
        old_exp_ts: int,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        with self.session_factory() as session:
            user = session.get(User, user_id)
            if user is None or not user.is_active:
                raise AuthError("User not found or inactive", status_code=401)
            org = session.get(Organization, target_organization_id)
            if org is None or org.deleted_at is not None:
                raise AuthError("Target organization not found", status_code=404)

            set_tenant_context(
                session,
                target_organization_id,
                is_super_admin=user.is_super_admin,
                user_id=user.id,
            )

            membership = (
                session.query(OrganizationMembership)
                .filter_by(user_id=user_id, organization_id=target_organization_id)
                .first()
            )
            if membership is None and not user.is_super_admin:
                raise AuthError("You do not have membership in that organization", status_code=403)

            role_name = membership.role_name if membership else "super_admin"
            ttl = max(1, old_exp_ts - int(datetime.now(timezone.utc).timestamp()))
            self.redis_store.revoke_jti(old_jti, ttl)

            tokens = self._issue_session_tokens(
                session,
                user,
                target_organization_id,
                role_name,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            self._audit(
                session,
                organization_id=target_organization_id,
                actor_user_id=user.id,
                actor_email=user.email,
                action="auth.switch_organization",
                resource_type="organization",
                resource_id=target_organization_id,
                ip_address=ip_address,
            )
            session.commit()
            return {
                **tokens,
                "organization": {"id": org.id, "name": org.name, "slug": org.slug},
                "role": role_name,
            }

    def verify_email(self, token: str) -> dict:
        token_hash = hash_token(token)
        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            user = session.query(User).filter_by(email_verification_token_hash=token_hash).first()
            if user is None:
                raise AuthError("Invalid or expired verification token", status_code=400)
            exp = user.email_verification_expires_at
            if exp is not None:
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp < now:
                    raise AuthError("Verification token has expired", status_code=400)
            user.is_email_verified = True
            user.email_verification_token_hash = None
            user.email_verification_expires_at = None
            set_tenant_context(session, None, is_super_admin=user.is_super_admin, user_id=user.id)
            self._audit(
                session,
                organization_id=None,
                actor_user_id=user.id,
                actor_email=user.email,
                action="auth.email_verified",
                resource_type="user",
                resource_id=user.id,
            )
            session.commit()
            return {"verified": True, "email": user.email}

    def request_password_reset(self, email: str) -> str | None:
        normalized_email = email.strip().lower()
        with self.session_factory() as session:
            user = session.query(User).filter_by(email=normalized_email).first()
            if user is None or user.deleted_at is not None:
                return None
            raw_token = generate_secure_token(24)
            user.password_reset_token_hash = hash_token(raw_token)
            user.password_reset_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
            set_tenant_context(session, None, is_super_admin=user.is_super_admin, user_id=user.id)
            self._audit(
                session,
                organization_id=None,
                actor_user_id=user.id,
                actor_email=user.email,
                action="auth.password_reset_requested",
                resource_type="user",
                resource_id=user.id,
            )
            session.commit()
            return raw_token

    def confirm_password_reset(self, token: str, new_password: str) -> dict:
        token_hash = hash_token(token)
        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            user = session.query(User).filter_by(password_reset_token_hash=token_hash).first()
            if user is None or user.password_reset_expires_at is None:
                raise AuthError("Invalid or expired password reset token", status_code=400)
            exp = user.password_reset_expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp < now:
                raise AuthError("Password reset token has expired", status_code=400)

            user.password_hash = hash_password(new_password)
            user.password_reset_token_hash = None
            user.password_reset_expires_at = None
            # Revoke all existing sessions on password reset
            session.query(UserSession).filter(
                UserSession.user_id == user.id,
                UserSession.revoked_at.is_(None),
            ).update({"revoked_at": now})
            set_tenant_context(session, None, is_super_admin=user.is_super_admin, user_id=user.id)
            self._audit(
                session,
                organization_id=None,
                actor_user_id=user.id,
                actor_email=user.email,
                action="auth.password_reset_completed",
                resource_type="user",
                resource_id=user.id,
            )
            session.commit()
            return {"reset": True, "email": user.email}

    def invite_member(
        self,
        *,
        organization_id: str,
        inviter_user_id: str,
        inviter_email: str,
        email: str,
        role_name: str,
        inviter_is_super_admin: bool = False,
    ) -> dict:
        if role_name not in ("org_admin", "supervisor", "support_agent"):
            if not (role_name == "super_admin" and inviter_is_super_admin):
                raise AuthError("Invalid or unauthorized role assignment", status_code=403)

        normalized_email = email.strip().lower()
        raw_token = generate_secure_token(24)

        with self.session_factory() as session:
            ensure_rbac_seeded(session)
            set_tenant_context(session, organization_id, is_super_admin=inviter_is_super_admin, user_id=inviter_user_id)
            invitation = OrganizationInvitation(
                organization_id=organization_id,
                email=normalized_email,
                role_name=role_name,
                token_hash=hash_token(raw_token),
                invited_by=inviter_user_id,
                status="pending",
                expires_at=datetime.now(timezone.utc) + timedelta(days=7),
            )
            session.add(invitation)
            self._audit(
                session,
                organization_id=organization_id,
                actor_user_id=inviter_user_id,
                actor_email=inviter_email,
                action="team.member_invited",
                resource_type="organization_invitation",
                resource_id=invitation.id,
                details={"email": normalized_email, "role": role_name},
            )
            session.commit()
            return {
                "invitation_id": invitation.id,
                "email": normalized_email,
                "role": role_name,
                "invite_token": raw_token,
                "expires_at": invitation.expires_at.isoformat(),
            }

    def accept_invitation(
        self,
        *,
        token: str,
        full_name: str,
        password: str,
        user_agent: str = "",
        ip_address: str = "",
    ) -> dict:
        token_hash = hash_token(token)
        now = datetime.now(timezone.utc)

        with self.session_factory() as session:
            roles = ensure_rbac_seeded(session)
            set_tenant_context(session, None, invite_token_hash=token_hash)
            invitation = session.query(OrganizationInvitation).filter_by(token_hash=token_hash).first()
            if invitation is None or invitation.status != "pending":
                raise AuthError("Invalid or already used invitation", status_code=400)
            exp = invitation.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if exp < now:
                invitation.status = "expired"
                session.commit()
                raise AuthError("Invitation has expired", status_code=400)

            user = session.query(User).filter_by(email=invitation.email).first()
            if user is None:
                user = User(
                    email=invitation.email,
                    password_hash=hash_password(password),
                    full_name=full_name.strip(),
                    is_active=True,
                    is_email_verified=True,
                    last_login_at=now,
                )
                session.add(user)
                session.flush()

            set_tenant_context(session, invitation.organization_id, user_id=user.id)
            existing_m = (
                session.query(OrganizationMembership)
                .filter_by(organization_id=invitation.organization_id, user_id=user.id)
                .first()
            )
            if existing_m is None:
                role_obj = roles.get(invitation.role_name)
                session.add(
                    OrganizationMembership(
                        organization_id=invitation.organization_id,
                        user_id=user.id,
                        role_id=role_obj.id if role_obj else None,
                        role_name=invitation.role_name,
                        is_default=False,
                        invited_by=invitation.invited_by,
                    )
                )
            invitation.status = "accepted"
            tokens = self._issue_session_tokens(
                session,
                user,
                invitation.organization_id,
                invitation.role_name,
                user_agent=user_agent,
                ip_address=ip_address,
            )
            self._audit(
                session,
                organization_id=invitation.organization_id,
                actor_user_id=user.id,
                actor_email=user.email,
                action="team.invitation_accepted",
                resource_type="organization_membership",
                resource_id=user.id,
                details={"role": invitation.role_name},
                ip_address=ip_address,
            )
            session.commit()
            return {
                **tokens,
                "user": {"id": user.id, "email": user.email, "full_name": user.full_name},
                "organization_id": invitation.organization_id,
                "role": invitation.role_name,
            }
