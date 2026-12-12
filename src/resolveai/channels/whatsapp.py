from __future__ import annotations

import json
import logging
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy.orm import Session, sessionmaker

from resolveai.config import EnvironmentSettings
from resolveai.db.models import (
    Conversation,
    Customer,
    Message,
    ToolIntegration,
    UsageRecord,
    WebhookEvent,
)
from resolveai.db.session import set_tenant_context
from resolveai.utils.crypto import decrypt_secret, verify_hmac_sha256

logger = logging.getLogger(__name__)


class MessagingProvider(ABC):
    """Channel-agnostic messaging provider abstraction so WhatsApp, Slack, SMS, etc. plug in uniformly."""

    @abstractmethod
    def verify_webhook_challenge(self, mode: str | None, token: str | None, challenge: str | None) -> str | None:
        ...

    @abstractmethod
    def verify_signature(self, raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
        ...

    @abstractmethod
    def send_text_message(self, recipient_id: str, text: str, *, config: dict[str, Any]) -> dict[str, Any]:
        ...

    @abstractmethod
    def send_template_message(
        self,
        recipient_id: str,
        template_name: str,
        language_code: str,
        components: list[dict[str, Any]],
        *,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        ...


class WhatsAppCloudProvider(MessagingProvider):
    """Official WhatsApp Business Platform / Cloud API adapter."""

    def __init__(self, api_version: str = "v21.0"):
        self.api_version = api_version

    def verify_webhook_challenge(self, mode: str | None, token: str | None, challenge: str | None, expected_token: str = "") -> str | None:
        if mode == "subscribe" and expected_token and token == expected_token and challenge:
            return challenge
        return None

    def verify_signature(self, raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
        return verify_hmac_sha256(raw_body, signature_header, app_secret)

    def send_text_message(self, recipient_id: str, text: str, *, config: dict[str, Any]) -> dict[str, Any]:
        phone_number_id = config.get("phone_number_id")
        access_token = config.get("access_token")
        if not phone_number_id or not access_token:
            logger.info("WhatsApp credentials not configured; recording outbound message in dry-run mode")
            return {
                "provider": "whatsapp",
                "mode": "unconfigured_dry_run",
                "message_id": f"wa-dry-{uuid.uuid4().hex[:12]}",
                "status": "queued_dry_run",
            }

        url = f"https://graph.facebook.com/{self.api_version}/{phone_number_id}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient_id,
            "type": "text",
            "text": {"preview_url": False, "body": text[:4096]},
        }
        resp = httpx.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        msg_id = ((data.get("messages") or [{}])[0]).get("id", f"wa-{uuid.uuid4().hex[:12]}")
        return {"provider": "whatsapp", "mode": "live", "message_id": msg_id, "status": "sent", "raw": data}

    def send_template_message(
        self,
        recipient_id: str,
        template_name: str,
        language_code: str = "en_US",
        components: list[dict[str, Any]] | None = None,
        *,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        phone_number_id = config.get("phone_number_id")
        access_token = config.get("access_token")
        if not phone_number_id or not access_token:
            return {
                "provider": "whatsapp",
                "mode": "unconfigured_dry_run",
                "message_id": f"wa-tpl-dry-{uuid.uuid4().hex[:12]}",
                "status": "queued_dry_run",
            }

        url = f"https://graph.facebook.com/{self.api_version}/{phone_number_id}/messages"
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": recipient_id,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language_code},
                "components": components or [],
            },
        }
        resp = httpx.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            timeout=15.0,
        )
        resp.raise_for_status()
        data = resp.json()
        msg_id = ((data.get("messages") or [{}])[0]).get("id", f"wa-{uuid.uuid4().hex[:12]}")
        return {"provider": "whatsapp", "mode": "live", "message_id": msg_id, "status": "sent", "raw": data}


class WhatsAppService:
    """Orchestrates tenant-scoped WhatsApp inbound/outbound messaging, deduplication, and takeover."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: EnvironmentSettings,
        agent_runner: Any = None,
    ):
        self.session_factory = session_factory
        self.settings = settings
        self.provider = WhatsAppCloudProvider(api_version=settings.whatsapp_api_version)
        self.agent_runner = agent_runner

    @property
    def _secret_key(self) -> str:
        return self.settings.encryption_key or self.settings.jwt_secret_key

    def get_org_whatsapp_config(self, organization_id: str) -> dict[str, Any]:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            integration = (
                session.query(ToolIntegration)
                .filter_by(organization_id=organization_id, connector_type="whatsapp", enabled=True)
                .first()
            )
            if integration and integration.auth_config_encrypted:
                try:
                    return json.loads(decrypt_secret(integration.auth_config_encrypted, self._secret_key) or "{}")
                except Exception:
                    logger.warning("Failed to decrypt WhatsApp config for org %s", organization_id)
        return {
            "verify_token": self.settings.whatsapp_verify_token or "",
            "app_secret": self.settings.whatsapp_app_secret or "",
            "access_token": self.settings.whatsapp_access_token or "",
            "phone_number_id": self.settings.whatsapp_phone_number_id or "",
        }

    def process_webhook(
        self,
        *,
        organization_id: str,
        raw_body: bytes,
        signature_header: str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        cfg = self.get_org_whatsapp_config(organization_id)
        app_secret = cfg.get("app_secret") or ""
        if not app_secret:
            raise PermissionError("WhatsApp app_secret is not configured for this organization")

        sig_valid = self.provider.verify_signature(raw_body, signature_header, app_secret)
        if not sig_valid:
            with self.session_factory() as session:
                session.add(
                    WebhookEvent(
                        organization_id=organization_id,
                        provider="whatsapp",
                        external_event_id=f"invalid-{uuid.uuid4().hex}",
                        event_type="signature_failed",
                        signature_valid=False,
                        payload_json=raw_body.decode("utf-8", errors="replace")[:4000],
                        status="failed",
                        error_message="Invalid X-Hub-Signature-256",
                    )
                )
                session.commit()
            raise PermissionError("Invalid WhatsApp webhook signature")

        processed_messages: list[dict[str, Any]] = []
        duplicates: list[str] = []
        statuses_updated = 0

        entries = payload.get("entry") or []
        if not isinstance(entries, list):
            raise ValueError("Invalid WhatsApp payload: 'entry' must be a list")

        for entry in entries:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}

                # 1. Handle delivery status callbacks
                for st in value.get("statuses") or []:
                    ext_id = st.get("id")
                    status_val = st.get("status")
                    if ext_id and status_val:
                        with self.session_factory() as session:
                            msg = session.query(Message).filter_by(
                                organization_id=organization_id,
                                external_message_id=ext_id,
                            ).first()
                            if msg:
                                msg.delivery_status = str(status_val)
                                session.commit()
                                statuses_updated += 1

                # 2. Handle incoming customer messages
                contacts = {c.get("wa_id"): (c.get("profile") or {}).get("name", "WhatsApp User") for c in (value.get("contacts") or [])}
                for incoming in value.get("messages") or []:
                    msg_id = str(incoming.get("id") or "")
                    from_wa = str(incoming.get("from") or "")
                    if not msg_id or not from_wa:
                        continue

                    # Duplicate protection via unique (provider, external_event_id)
                    with self.session_factory() as session:
                        existing_evt = session.query(WebhookEvent).filter_by(
                            provider="whatsapp",
                            external_event_id=msg_id,
                        ).first()
                        if existing_evt is not None:
                            duplicates.append(msg_id)
                            continue

                        session.add(
                            WebhookEvent(
                                organization_id=organization_id,
                                provider="whatsapp",
                                external_event_id=msg_id,
                                event_type="message",
                                signature_valid=True,
                                payload_json=json.dumps(incoming),
                                status="received",
                            )
                        )
                        session.commit()

                    text_body = ((incoming.get("text") or {}).get("body") or "").strip()
                    if not text_body:
                        text_body = f"[{incoming.get('type', 'unsupported')} message]"

                    contact_name = contacts.get(from_wa, f"WhatsApp {from_wa[-4:]}")
                    reply_info = self._handle_incoming_message(
                        organization_id=organization_id,
                        wa_id=from_wa,
                        contact_name=contact_name,
                        external_message_id=msg_id,
                        text_body=text_body,
                        cfg=cfg,
                    )
                    processed_messages.append(reply_info)

                    with self.session_factory() as session:
                        evt = session.query(WebhookEvent).filter_by(provider="whatsapp", external_event_id=msg_id).first()
                        if evt:
                            evt.status = "processed"
                            evt.processed_at = datetime.now(timezone.utc)
                            session.commit()

        return {
            "processed": len(processed_messages),
            "duplicates": len(duplicates),
            "statuses_updated": statuses_updated,
            "messages": processed_messages,
        }

    def _handle_incoming_message(
        self,
        *,
        organization_id: str,
        wa_id: str,
        contact_name: str,
        external_message_id: str,
        text_body: str,
        cfg: dict[str, Any],
    ) -> dict[str, Any]:
        thread_id = f"wa-{organization_id[:8]}-{wa_id}"
        now = datetime.now(timezone.utc)
        period_month = now.strftime("%Y-%m")

        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            customer = (
                session.query(Customer)
                .filter_by(organization_id=organization_id, whatsapp_wa_id=wa_id)
                .first()
            )
            if customer is None:
                customer = Customer(
                    organization_id=organization_id,
                    name=contact_name,
                    email=f"{wa_id}@whatsapp.resolveai.local",
                    phone=wa_id,
                    whatsapp_wa_id=wa_id,
                )
                session.add(customer)
                session.flush()

            conv = (
                session.query(Conversation)
                .filter_by(organization_id=organization_id, thread_id=thread_id)
                .first()
            )
            if conv is None:
                conv = Conversation(
                    organization_id=organization_id,
                    customer_id=customer.id,
                    thread_id=thread_id,
                    channel="whatsapp",
                    status="active",
                    subject=f"WhatsApp: {contact_name}",
                    ai_handled=True,
                    human_takeover=False,
                    last_message_at=now,
                )
                session.add(conv)
                session.flush()
            else:
                conv.last_message_at = now

            session.add(
                Message(
                    organization_id=organization_id,
                    conversation_id=conv.id,
                    sender_type="customer",
                    sender_id=str(customer.id),
                    content=text_body,
                    external_message_id=external_message_id,
                    delivery_status="received",
                )
            )
            session.add(
                UsageRecord(
                    organization_id=organization_id,
                    period_month=period_month,
                    metric_type="whatsapp_messages",
                    quantity=1.0,
                    estimated_cost_usd=0.005,
                )
            )
            session.commit()
            conv_id = conv.id
            human_takeover = conv.human_takeover
            customer_id = customer.id

        if human_takeover:
            return {
                "conversation_id": conv_id,
                "thread_id": thread_id,
                "human_takeover": True,
                "reply": None,
            }

        reply_text = "Thank you for contacting support. An agent will review your message shortly."
        if self.agent_runner is not None:
            agent_out = self.agent_runner(
                organization_id=organization_id,
                thread_id=thread_id,
                customer_id=customer_id,
                message=text_body,
                channel="whatsapp",
            )
            reply_text = agent_out.get("reply") or reply_text

        send_res = self.provider.send_text_message(wa_id, reply_text, config=cfg)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            session.add(
                Message(
                    organization_id=organization_id,
                    conversation_id=conv_id,
                    sender_type="ai",
                    content=reply_text,
                    external_message_id=send_res.get("message_id"),
                    delivery_status=send_res.get("status", "sent"),
                )
            )
            session.commit()

        return {
            "conversation_id": conv_id,
            "thread_id": thread_id,
            "reply": reply_text,
            "outbound": send_res,
        }
