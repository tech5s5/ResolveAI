from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class AgentState(TypedDict, total=False):
    thread_id: str
    organization_id: str | None
    customer_id: int | str | None
    refund_approval_cap: float | None
    messages: Annotated[list[dict[str, Any]], operator.add]

    intent: str | None
    order_id: int | None
    amount: float | None
    reason: str | None
    confidence: float
    missing_field: str | None

    order_snapshot: dict[str, Any] | None
    kb_chunks: list[dict[str, Any]]
    customer_memories: list[dict[str, Any]]
    tool_log: list[dict[str, Any]]
    agents_invoked: list[str]
    consecutive_failures: int

    escalated: bool
    escalation_reason: str | None
    quality_score: float | None
    quality_notes: str | None
    final_response: str | None
