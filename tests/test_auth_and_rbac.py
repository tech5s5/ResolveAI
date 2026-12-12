from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt

from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def test_invalid_login_rejected(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    register_org(client, "Acme Corp", "admin@acme.com", "CorrectPass123!")

    bad_pw = client.post("/api/v1/auth/login", json={"email": "admin@acme.com", "password": "WrongPassword!"})
    assert bad_pw.status_code == 401

    bad_email = client.post("/api/v1/auth/login", json={"email": "nobody@acme.com", "password": "CorrectPass123!"})
    assert bad_email.status_code == 401


def test_expired_token_rejected(tmp_path):
    client, container, _llm = build_test_app(tmp_path)
    reg = register_org(client, "Acme Corp", "admin@acme.com")

    expired_payload = {
        "sub": reg["user"]["id"],
        "email": reg["user"]["email"],
        "org_id": reg["organization"]["id"],
        "role": "org_admin",
        "is_super_admin": False,
        "jti": "expired-jti",
        "type": "access",
        "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
        "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
    }
    expired_token = jwt.encode(
        expired_payload,
        container.settings.jwt_secret_key,
        algorithm=container.settings.jwt_algorithm,
    )
    resp = client.get("/api/v1/auth/me", headers=auth_headers(expired_token))
    assert resp.status_code == 401
    assert "expired" in resp.json()["detail"].lower()


def test_refresh_rotation_and_revoked_session(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    reg = register_org(client, "Acme Corp", "admin@acme.com")
    access1 = reg["access_token"]
    refresh1 = reg["refresh_token"]

    # Rotate refresh token
    rot = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh1})
    assert rot.status_code == 200
    access2 = rot.json()["access_token"]
    refresh2 = rot.json()["refresh_token"]
    assert refresh2 != refresh1

    # Reusing rotated refresh1 triggers replay protection and revokes all sessions
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh1})
    assert replay.status_code == 401

    # refresh2 is now also revoked by replay protection
    after_replay = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh2})
    assert after_replay.status_code == 401

    # Explicit logout revokes access token JTI immediately
    logout = client.post("/api/v1/auth/logout", json={}, headers=auth_headers(access1))
    assert logout.status_code == 200
    me_after = client.get("/api/v1/auth/me", headers=auth_headers(access1))
    assert me_after.status_code == 401
    assert access2 != ""


def test_rbac_permissions_and_privilege_escalation_blocked(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    admin = register_org(client, "Acme Corp", "admin@acme.com")
    admin_hdr = auth_headers(admin["access_token"])

    # Admin invites a support_agent
    inv = client.post(
        "/api/v1/organizations/current/invitations",
        json={"email": "agent@acme.com", "role_name": "support_agent"},
        headers=admin_hdr,
    )
    assert inv.status_code == 201
    invite_token = inv.json()["invite_token"]

    # Cannot invite someone as super_admin
    priv_inv = client.post(
        "/api/v1/organizations/current/invitations",
        json={"email": "hacker@acme.com", "role_name": "super_admin"},
        headers=admin_hdr,
    )
    assert priv_inv.status_code == 403

    # Accept invite as support_agent
    accepted = client.post(
        "/api/v1/organizations/invitations/accept",
        json={"token": invite_token, "full_name": "Frontline Agent", "password": "AgentPass123!"},
    )
    assert accepted.status_code == 200
    agent_hdr = auth_headers(accepted.json()["access_token"])

    # Support agent can read conversations, but CANNOT manage org settings, invite members, or decide approvals
    assert client.get("/api/v1/conversations", headers=agent_hdr).status_code == 200
    assert client.patch("/api/v1/organizations/current", json={"refund_approval_cap": 9999}, headers=agent_hdr).status_code == 403
    assert client.post("/api/v1/organizations/current/invitations", json={"email": "x@acme.com", "role_name": "org_admin"}, headers=agent_hdr).status_code == 403
    assert client.post("/api/v1/approvals/nonexistent", json={"approved": True}, headers=agent_hdr).status_code == 403


def test_email_verification_and_password_reset_flow(tmp_path):
    client, _container, _llm = build_test_app(tmp_path)
    reg = register_org(client, "Acme Corp", "admin@acme.com", "OldPass123!")

    verif = client.post("/api/v1/auth/verify-email", json={"token": reg["verification_token"]})
    assert verif.status_code == 200
    assert verif.json()["verified"] is True

    req = client.post("/api/v1/auth/password-reset/request", json={"email": "admin@acme.com"})
    assert req.status_code == 200
    reset_token = req.json()["dev_reset_token"]

    conf = client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": reset_token, "new_password": "NewStrongPass456!"},
    )
    assert conf.status_code == 200

    # Old password fails, new password succeeds
    assert client.post("/api/v1/auth/login", json={"email": "admin@acme.com", "password": "OldPass123!"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": "admin@acme.com", "password": "NewStrongPass456!"}).status_code == 200
