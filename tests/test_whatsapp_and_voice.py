from __future__ import annotations

import hashlib
import hmac
import json

from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


def _wa_signature(body_bytes: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()


def test_whatsapp_webhook_verification_signature_dedup_and_takeover(tmp_path):
    client, _container, llm = build_test_app(tmp_path)
    org = register_org(client, "WA Corp", "admin@wacorp.com")
    org_id = org["organization"]["id"]
    hdr = auth_headers(org["access_token"])

    # Configure org WhatsApp credentials encrypted in tool_integrations
    wa_secret = "wa-super-secret-123"
    reg = client.post(
        "/api/v1/integrations",
        json={
            "name": "WhatsApp Cloud",
            "connector_type": "whatsapp",
            "auth_config": {
                "verify_token": "verify-me-token",
                "app_secret": wa_secret,
                "access_token": "",
                "phone_number_id": "",
            },
        },
        headers=hdr,
    )
    assert reg.status_code == 201

    # 1. GET challenge verification
    ok_ch = client.get(
        f"/api/v1/webhooks/whatsapp/{org_id}?hub.mode=subscribe&hub.verify_token=verify-me-token&hub.challenge=12345"
    )
    assert ok_ch.status_code == 200
    assert ok_ch.text == "12345"

    bad_ch = client.get(
        f"/api/v1/webhooks/whatsapp/{org_id}?hub.mode=subscribe&hub.verify_token=wrong&hub.challenge=12345"
    )
    assert bad_ch.status_code == 403

    # 2. Invalid signature rejected
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": "15551234567", "profile": {"name": "Maria"}}],
                            "messages": [{"id": "wamid.001", "from": "15551234567", "type": "text", "text": {"body": "How do I reset my password?"}}],
                        }
                    }
                ]
            }
        ]
    }
    raw = json.dumps(payload).encode("utf-8")
    bad_sig = client.post(
        f"/api/v1/webhooks/whatsapp/{org_id}",
        content=raw,
        headers={"X-Hub-Signature-256": "sha256=invalid", "Content-Type": "application/json"},
    )
    assert bad_sig.status_code == 403

    # 3. Valid signature processes message once
    llm.queue(
        json.dumps({"intent": "kb_question", "order_id": None, "amount": None, "reason": "reset password", "confidence": 0.9, "missing_field": None}),
        "Reset via forgot password.\n\nSources: [doc-1]",
    )
    good = client.post(
        f"/api/v1/webhooks/whatsapp/{org_id}",
        content=raw,
        headers={"X-Hub-Signature-256": _wa_signature(raw, wa_secret), "Content-Type": "application/json"},
    )
    assert good.status_code == 200
    assert good.json()["processed"] == 1
    assert good.json()["duplicates"] == 0

    # 4. Duplicate webhook delivery is ignored safely
    dup = client.post(
        f"/api/v1/webhooks/whatsapp/{org_id}",
        content=raw,
        headers={"X-Hub-Signature-256": _wa_signature(raw, wa_secret), "Content-Type": "application/json"},
    )
    assert dup.status_code == 200
    assert dup.json()["processed"] == 0
    assert dup.json()["duplicates"] == 1

    # 5. Invalid payload structure returns 400
    bad_payload = json.dumps({"entry": "not-a-list"}).encode("utf-8")
    bad_resp = client.post(
        f"/api/v1/webhooks/whatsapp/{org_id}",
        content=bad_payload,
        headers={"X-Hub-Signature-256": _wa_signature(bad_payload, wa_secret), "Content-Type": "application/json"},
    )
    assert bad_resp.status_code == 400


def test_voice_support_turn_and_escalation(tmp_path):
    client, _container, llm = build_test_app(tmp_path)
    org = register_org(client, "Voice Corp", "admin@voice.com")
    hdr = auth_headers(org["access_token"])

    llm.queue(json.dumps({"intent": "kb_question", "order_id": None, "amount": None, "reason": "shipping", "confidence": 0.9, "missing_field": None}))
    turn1 = client.post(
        "/api/v1/voice/turn",
        json={"transcript_text": "What are your shipping options?"},
        headers=hdr,
    )
    assert turn1.status_code == 200
    data1 = turn1.json()
    assert data1["tts"]["provider"] == "mock"
    session_id = data1["session_id"]

    # Escalate in second voice turn
    turn2 = client.post(
        "/api/v1/voice/turn",
        json={"session_id": session_id, "transcript_text": "Transfer me to a human", "escalate": True},
        headers=hdr,
    )
    assert turn2.status_code == 200
    assert turn2.json()["escalated"] is True
    assert len(turn2.json()["transcript"]) == 4
