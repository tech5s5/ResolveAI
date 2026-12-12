from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from resolveai.db.models import AgentExecution, Conversation, Message, Organization, UsageRecord
from resolveai.db.session import set_tenant_context
from resolveai.llm.client import estimate_cost_usd

logger = logging.getLogger(__name__)


class MultiAgentOrchestrator:
    """Coordinates the 6 specialized ResolveAI agents around the durable LangGraph core:

    1. CustomerContextAgent: fetches tenant-isolated persistent memory & history.
    2. SupervisorAgent: intent understanding & delegation inside LangGraph.
    3. KnowledgeAgent: tenant-scoped hybrid RAG + reranking + citation grounding.
    4. ResolutionAgent: order & MCP tools with idempotency & HITL approval gates.
    5. EscalationAgent: escalation record creation & ticket handoff.
    6. QualityEvaluationAgent: post-response groundedness, citation & policy compliance audit.
    """

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        graph: Any,
        memory_service: Any,
        llm_client: Any,
        telemetry: Any = None,
    ):
        self.session_factory = session_factory
        self.graph = graph
        self.memory_service = memory_service
        self.llm_client = llm_client
        self.telemetry = telemetry

    def _run_customer_context_agent(
        self,
        *,
        organization_id: str | None,
        customer_id: int | None,
        query: str,
    ) -> list[dict[str, Any]]:
        if not organization_id or not customer_id or self.memory_service is None:
            return []
        try:
            return self.memory_service.retrieve_relevant_memories(
                organization_id=organization_id,
                customer_id=customer_id,
                query=query,
                top_k=5,
            )
        except Exception:
            logger.debug("CustomerContextAgent memory fetch failed", exc_info=True)
            return []

    @staticmethod
    def _run_quality_evaluation_agent(
        *,
        intent: str | None,
        reply: str,
        escalated: bool,
        pending_approval: Any,
    ) -> tuple[float, str, str]:
        """Deterministic policy, placeholder-leak, and citation verification."""
        issues: list[str] = []
        score = 1.0
        updated_reply = reply

        # Guard 1: never leak raw {{Placeholder}} tags
        if re.search(r"\{\{[^}]+\}\}", updated_reply):
            updated_reply = re.sub(r"\{\{([^}]+)\}\}", lambda m: m.group(1).lower(), updated_reply)
            score -= 0.2
            issues.append("sanitized_raw_placeholders")

        # Guard 2: never claim an unapproved pending refund is completed
        if pending_approval is not None and "processed a refund" in updated_reply.lower():
            updated_reply = (
                f"Your refund request for order #{pending_approval.get('order_id')} requires supervisor approval."
            )
            score -= 0.3
            issues.append("corrected_premature_refund_claim")

        # Guard 3: verify citations on kb_question when not escalated
        if intent == "kb_question" and not escalated and "sources:" not in updated_reply.lower():
            score -= 0.25
            issues.append("missing_sources_section")

        notes = ", ".join(issues) if issues else "grounded_and_policy_compliant"
        return max(0.0, round(score, 2)), notes, updated_reply

    def run_turn(
        self,
        *,
        organization_id: str | None,
        thread_id: str,
        message: str,
        customer_id: int | None = None,
        channel: str = "web",
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        calls_before = len(getattr(self.llm_client, "call_history", []))

        # Check org monthly quota and configured refund approval cap
        org_refund_cap: float | None = None
        if organization_id:
            with self.session_factory() as session:
                set_tenant_context(session, organization_id)
                org = session.get(Organization, organization_id)
                if org:
                    org_refund_cap = org.refund_approval_cap
                    month = time.strftime("%Y-%m")
                    used_tokens = sum(
                        u.quantity
                        for u in session.query(UsageRecord)
                        .filter_by(organization_id=organization_id, period_month=month, metric_type="tokens")
                        .all()
                    )
                    if used_tokens >= org.monthly_token_limit:
                        return {
                            "thread_id": thread_id,
                            "conversation_id": conversation_id,
                            "reply": "Organization monthly AI token quota reached. Escalating to human support.",
                            "escalated": True,
                            "pending_approval": None,
                            "agents_invoked": ["quota_guard"],
                            "quality_score": 1.0,
                        }

        # 1. Customer Context Agent
        memories = self._run_customer_context_agent(
            organization_id=organization_id,
            customer_id=customer_id,
            query=message,
        )
        agents_invoked = ["customer_context"] if memories else []

        # Ensure conversation record exists and prevent cross-tenant thread_id collision
        conv_id = conversation_id
        if organization_id and not conv_id:
            with self.session_factory() as session:
                # Check globally whether thread_id is already owned by a different organization
                set_tenant_context(session, None, is_super_admin=True)
                global_conv = session.query(Conversation).filter_by(thread_id=thread_id).first()
                if global_conv is not None and global_conv.organization_id != organization_id:
                    raise PermissionError("Thread ID belongs to a different organization")

                set_tenant_context(session, organization_id)
                conv = global_conv
                if conv is None:
                    conv = Conversation(
                        organization_id=organization_id,
                        customer_id=customer_id,
                        thread_id=thread_id,
                        channel=channel,
                        status="active",
                        subject=message[:120],
                    )
                    session.add(conv)
                    session.flush()
                conv_id = conv.id
                if channel == "web":
                    session.add(
                        Message(
                            organization_id=organization_id,
                            conversation_id=conv_id,
                            sender_type="customer",
                            sender_id=str(customer_id) if customer_id else None,
                            content=message,
                        )
                    )
                session.commit()

        # 2. Invoke LangGraph with tenant-namespaced checkpoint thread_id
        checkpoint_thread_id = f"{organization_id}:{thread_id}" if organization_id else thread_id
        graph_config = {"configurable": {"thread_id": checkpoint_thread_id}}
        graph_input = {
            "thread_id": thread_id,
            "organization_id": organization_id,
            "customer_id": customer_id,
            "refund_approval_cap": org_refund_cap,
            "customer_memories": memories,
            "messages": [{"role": "user", "content": message}],
        }

        if self.telemetry is not None:
            with self.telemetry.span("agent.graph.invoke", {"organization_id": organization_id or "global", "thread_id": thread_id}):
                result = self.graph.invoke(graph_input, config=graph_config)
        else:
            result = self.graph.invoke(graph_input, config=graph_config)

        for a in result.get("agents_invoked") or []:
            if a not in agents_invoked:
                agents_invoked.append(a)

        pending_approval = None
        if "__interrupt__" in result:
            interrupt_payload = result["__interrupt__"][0].value
            pending_approval = {
                "approval_id": interrupt_payload["approval_id"],
                "order_id": interrupt_payload["order_id"],
                "amount": interrupt_payload["amount"],
                "action_type": "refund",
                "reason": interrupt_payload.get("reason", ""),
            }
            reply = (
                f"Your refund request for order #{interrupt_payload['order_id']} "
                f"(${interrupt_payload['amount']:.2f}) needs supervisor approval before I can process it. "
                "I'll follow up once it has been reviewed."
            )
        else:
            reply = result.get("final_response", "")

        escalated = bool(result.get("escalated", False))

        # 3. Quality Evaluation Agent
        quality_score, quality_notes, reply = self._run_quality_evaluation_agent(
            intent=result.get("intent"),
            reply=reply,
            escalated=escalated,
            pending_approval=pending_approval,
        )
        agents_invoked.append("quality_evaluation")

        # 4. Persist execution telemetry, conversation message & memory
        elapsed_ms = (time.perf_counter() - start) * 1000
        new_calls = getattr(self.llm_client, "call_history", [])[calls_before:]
        p_tok = sum(c.prompt_tokens for c in new_calls)
        c_tok = sum(c.completion_tokens for c in new_calls)
        t_tok = sum(c.total_tokens for c in new_calls)
        cost = sum(c.estimated_cost_usd for c in new_calls) or estimate_cost_usd("openai/gpt-oss-120b", p_tok, c_tok)

        if organization_id:
            with self.session_factory() as session:
                set_tenant_context(session, organization_id)
                if conv_id:
                    conv = session.get(Conversation, conv_id)
                    if conv:
                        if escalated:
                            conv.status = "escalated"
                        elif pending_approval:
                            conv.status = "waiting_approval"
                        elif result.get("intent") in ("order_status", "cancel_order", "refund", "kb_question"):
                            conv.status = "resolved"
                        if customer_id is None and (result.get("order_snapshot") or {}).get("customer_id"):
                            conv.customer_id = result["order_snapshot"]["customer_id"]
                            customer_id = conv.customer_id
                    if channel == "web":
                        session.add(
                            Message(
                                organization_id=organization_id,
                                conversation_id=conv_id,
                                sender_type="ai",
                                content=reply,
                            )
                        )

                session.add(
                    AgentExecution(
                        organization_id=organization_id,
                        conversation_id=conv_id,
                        thread_id=thread_id,
                        agent_name=",".join(agents_invoked),
                        status="interrupted" if pending_approval else "completed",
                        latency_ms=round(elapsed_ms, 2),
                        prompt_tokens=p_tok,
                        completion_tokens=c_tok,
                        total_tokens=t_tok,
                        estimated_cost_usd=cost,
                        input_summary=message[:300],
                        output_summary=f"{reply[:240]} [quality={quality_score}:{quality_notes}]",
                    )
                )
                month = time.strftime("%Y-%m")
                if t_tok > 0:
                    session.add(
                        UsageRecord(
                            organization_id=organization_id,
                            period_month=month,
                            metric_type="tokens",
                            quantity=float(t_tok),
                            estimated_cost_usd=cost,
                        )
                    )
                session.add(
                    UsageRecord(
                        organization_id=organization_id,
                        period_month=month,
                        metric_type="conversations",
                        quantity=1.0,
                        estimated_cost_usd=0.0,
                    )
                )
                session.commit()

            if customer_id and self.memory_service is not None:
                try:
                    self.memory_service.summarize_interaction(
                        organization_id=organization_id,
                        customer_id=customer_id,
                        conversation_id=conv_id or thread_id,
                        intent=result.get("intent"),
                        user_message=message,
                        agent_reply=reply,
                        escalated=escalated,
                    )
                except Exception:
                    logger.debug("Failed to summarize interaction memory", exc_info=True)

        return {
            "thread_id": thread_id,
            "conversation_id": conv_id,
            "reply": reply,
            "escalated": escalated,
            "pending_approval": pending_approval,
            "agents_invoked": agents_invoked,
            "quality_score": quality_score,
            "tools": [entry.get("tool") for entry in (result.get("tool_log") or []) if entry.get("tool")],
        }
