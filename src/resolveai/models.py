from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    error: str
    detail: str
    code: str = "internal_error"
    request_id: str | None = None


class ChunkRecord(BaseModel):
    chunk_id: str
    row_id: int
    source_instruction: str
    source_response: str
    category: str
    intent: str
    text: str
    metadata: dict[str, Any]


class RetrievedChunk(BaseModel):
    chunk_id: str
    text: str
    score: float
    source: Literal["semantic", "bm25", "hybrid", "rerank"]
    metadata: dict[str, Any]


class LatencyBreakdown(BaseModel):
    retrieval_ms: float = 0.0
    rerank_ms: float = 0.0
    generation_ms: float = 0.0
    total_ms: float = 0.0


class QueryRequest(BaseModel):
    query: str = Field(min_length=3)
    mode: Literal["semantic", "hybrid"] = "hybrid"
    use_reranker: bool = True
    top_k: int | None = None
    knowledge_base_id: str | None = None


class Citation(BaseModel):
    chunk_id: str
    category: str
    intent: str
    row_id: int
    excerpt: str


class QueryResponse(BaseModel):
    query: str
    mode: Literal["semantic", "hybrid"]
    use_reranker: bool
    answer: str
    citations: list[Citation]
    retrieved_chunks: list[RetrievedChunk]
    latency: LatencyBreakdown


class EvaluationRow(BaseModel):
    question: str
    ground_truth: str
    category: str
    intent: str


class ChatRequest(BaseModel):
    message: str = Field(min_length=1)
    thread_id: str | None = None
    customer_id: str | int | None = None
    channel: str = "web"


class PendingApproval(BaseModel):
    approval_id: str
    order_id: int | None = None
    amount: float | None = None
    action_type: str = "refund"
    reason: str = ""


class ChatResponse(BaseModel):
    thread_id: str
    conversation_id: str | None = None
    reply: str
    escalated: bool = False
    pending_approval: PendingApproval | None = None
    agents_invoked: list[str] = Field(default_factory=list)
    quality_score: float | None = None


class ApprovalSummary(BaseModel):
    id: str
    thread_id: str
    order_id: int | None = None
    amount: float | None = None
    action_type: str = "refund"
    status: str
    reason: str = ""
    payload_preview: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    expires_at: str
    decided_at: str | None = None
    decided_by: str | None = None
    decision_reason: str | None = None


class ApprovalDecisionRequest(BaseModel):
    approved: bool
    reason: str = ""


class ApprovalDecisionResponse(BaseModel):
    approval_id: str
    status: str
    reply: str
