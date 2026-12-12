from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from resolveai.db.models import Customer, CustomerMemory, Organization
from resolveai.db.session import set_tenant_context

logger = logging.getLogger(__name__)

# Patterns for sensitive info that must not be persisted in long-term customer memory
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,16}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_SECRET_RE = re.compile(r"(?i)(password|passcode|pin|secret|cvv|api[_-]?key|token)\s*[:=]\s*\S+")


def scrub_sensitive_memory(text: str) -> str:
    cleaned = _CARD_RE.sub("[REDACTED_CARD]", text)
    cleaned = _SSN_RE.sub("[REDACTED_SSN]", cleaned)
    cleaned = _SECRET_RE.sub(r"\1=[REDACTED]", cleaned)
    return cleaned.strip()


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _token_overlap_score(query: str, text: str) -> float:
    q_tokens = set(re.findall(r"\b\w+\b", query.lower()))
    t_tokens = set(re.findall(r"\b\w+\b", text.lower()))
    if not q_tokens or not t_tokens:
        return 0.0
    return len(q_tokens & t_tokens) / max(1, len(q_tokens))


class CustomerMemoryService:
    """Manages short-term, persistent, semantic, and retention-aware customer memory."""

    def __init__(self, session_factory: sessionmaker[Session], embedding_service: Any = None):
        self.session_factory = session_factory
        self.embedding_service = embedding_service

    def _compute_embedding(self, text: str) -> list[float] | None:
        if self.embedding_service is None:
            return None
        try:
            # Only compute vector embedding if model is already loaded or requested
            if getattr(self.embedding_service, "_model", None) is not None:
                return self.embedding_service.embed_query(text)
        except Exception:
            logger.debug("Skipping memory vector embedding", exc_info=True)
        return None

    def add_memory(
        self,
        *,
        organization_id: str,
        customer_id: int,
        memory_type: str,
        content: str,
        summary: str | None = None,
        importance: float = 0.6,
        source_conversation_id: str | None = None,
        retention_days: int | None = None,
    ) -> CustomerMemory:
        safe_content = scrub_sensitive_memory(content)
        safe_summary = scrub_sensitive_memory(summary or safe_content[:240])
        vec = self._compute_embedding(safe_content)

        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            customer = session.get(Customer, customer_id)
            if customer is None or customer.organization_id != organization_id:
                raise ValueError(f"Customer {customer_id} not found in organization {organization_id}")

            org = session.get(Organization, organization_id)
            days = retention_days if retention_days is not None else (org.retention_days if org else 365)
            expires_at = datetime.now(timezone.utc) + timedelta(days=max(1, days))

            mem = CustomerMemory(
                organization_id=organization_id,
                customer_id=customer_id,
                memory_type=memory_type,
                content=safe_content,
                summary=safe_summary,
                importance=max(0.0, min(1.0, importance)),
                source_conversation_id=source_conversation_id,
                embedding_json=json.dumps(vec) if vec else None,
                expires_at=expires_at,
            )
            session.add(mem)
            session.flush()
            session.commit()
            return mem

    def list_memories(self, *, organization_id: str, customer_id: int) -> list[CustomerMemory]:
        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            rows = (
                session.query(CustomerMemory)
                .filter(
                    CustomerMemory.organization_id == organization_id,
                    CustomerMemory.customer_id == customer_id,
                    CustomerMemory.is_deleted.is_(False),
                )
                .order_by(CustomerMemory.created_at.desc())
                .all()
            )
            active: list[CustomerMemory] = []
            for row in rows:
                exp = row.expires_at
                if exp is not None:
                    if exp.tzinfo is None:
                        exp = exp.replace(tzinfo=timezone.utc)
                    if exp < now:
                        continue
                active.append(row)
            return active

    def retrieve_relevant_memories(
        self,
        *,
        organization_id: str,
        customer_id: int,
        query: str,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        memories = self.list_memories(organization_id=organization_id, customer_id=customer_id)
        if not memories:
            return []

        q_vec = self._compute_embedding(query)
        scored: list[tuple[float, CustomerMemory]] = []
        for mem in memories:
            sim = 0.0
            if q_vec and mem.embedding_json:
                try:
                    sim = _cosine_similarity(q_vec, json.loads(mem.embedding_json))
                except Exception:
                    sim = 0.0
            else:
                sim = _token_overlap_score(query, f"{mem.summary} {mem.content}")
            score = 0.65 * sim + 0.35 * mem.importance
            scored.append((score, mem))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "id": m.id,
                "memory_type": m.memory_type,
                "summary": m.summary,
                "content": m.content,
                "importance": m.importance,
                "score": round(score, 4),
                "created_at": m.created_at.isoformat(),
            }
            for score, m in scored[:top_k]
        ]

    def update_memory(
        self,
        *,
        organization_id: str,
        memory_id: str,
        content: str | None = None,
        summary: str | None = None,
        importance: float | None = None,
    ) -> CustomerMemory:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            mem = session.get(CustomerMemory, memory_id)
            if mem is None or mem.organization_id != organization_id or mem.is_deleted:
                raise ValueError("Memory record not found")
            if content is not None:
                mem.content = scrub_sensitive_memory(content)
            if summary is not None:
                mem.summary = scrub_sensitive_memory(summary)
            if importance is not None:
                mem.importance = max(0.0, min(1.0, importance))
            session.flush()
            session.commit()
            return mem

    def delete_memory(self, *, organization_id: str, memory_id: str) -> bool:
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            mem = session.get(CustomerMemory, memory_id)
            if mem is None or mem.organization_id != organization_id:
                return False
            mem.is_deleted = True
            session.commit()
            return True

    def purge_expired_memories(self, *, organization_id: str | None = None) -> int:
        now = datetime.now(timezone.utc)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id, is_super_admin=(organization_id is None))
            q = session.query(CustomerMemory).filter(
                CustomerMemory.expires_at.is_not(None),
                CustomerMemory.expires_at < now,
                CustomerMemory.is_deleted.is_(False),
            )
            if organization_id:
                q = q.filter(CustomerMemory.organization_id == organization_id)
            count = q.update({"is_deleted": True})
            session.commit()
            return int(count)

    def summarize_interaction(
        self,
        *,
        organization_id: str,
        customer_id: int,
        conversation_id: str,
        intent: str | None,
        user_message: str,
        agent_reply: str,
        escalated: bool = False,
    ) -> CustomerMemory | None:
        if not user_message.strip():
            return None
        memory_type = "issue" if escalated else ("resolution" if intent in ("cancel_order", "refund") else "fact")
        summary = f"[{intent or 'support'}] Customer: {user_message[:120]} -> Outcome: {agent_reply[:120]}"
        content = f"Intent: {intent or 'general'}\nCustomer said: {user_message}\nResolution: {agent_reply}"
        return self.add_memory(
            organization_id=organization_id,
            customer_id=customer_id,
            memory_type=memory_type,
            content=content,
            summary=summary,
            importance=0.85 if escalated else 0.65,
            source_conversation_id=conversation_id,
        )
