from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from langgraph.types import Command

from resolveai.api.schemas import (
    CreateEvalDatasetRequest,
    CreateIntegrationRequest,
    ExecuteMCPToolRequest,
    ReviewEvalResultRequest,
    RunEvalRequest,
    VoiceTurnRequest,
)
from resolveai.auth.dependencies import AuthContext, require_permission
from resolveai.db.models import (
    AgentExecution,
    AIAgent,
    Approval,
    AuditLog,
    Conversation,
    EvaluationDataset,
    EvaluationResult,
    EvaluationRun,
    ToolExecutionLog,
    ToolIntegration,
    UsageRecord,
    VoiceSession,
    WebhookEvent,
)
from resolveai.db.session import set_tenant_context
from resolveai.mcp.gateway import MCPApprovalRequiredError, MCPSecurityError, MCPValidationError
from resolveai.models import ApprovalDecisionRequest, ApprovalDecisionResponse, ApprovalSummary
from resolveai.orders.client import ApprovalExpiredError

router = APIRouter(prefix="/api/v1", tags=["operations"])


# =============================================================================
# Dashboard & Real-Data Analytics
# =============================================================================


@router.get("/analytics/overview")
def get_analytics_overview(
    request: Request,
    date_from: str | None = None,
    date_to: str | None = None,
    auth: AuthContext = Depends(require_permission("analytics:read")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    org_id = auth.organization_id

    with container.session_factory() as session:
        set_tenant_context(session, org_id, is_super_admin=auth.is_super_admin)
        conv_q = session.query(Conversation).filter(
            Conversation.organization_id == org_id,
            Conversation.deleted_at.is_(None),
        )
        if date_from:
            conv_q = conv_q.filter(Conversation.created_at >= datetime.fromisoformat(date_from))
        if date_to:
            conv_q = conv_q.filter(Conversation.created_at <= datetime.fromisoformat(date_to))

        convs = conv_q.all()
        total_conversations = len(convs)
        active_conversations = sum(1 for c in convs if c.status == "active")
        resolved_conversations = sum(1 for c in convs if c.status == "resolved")
        escalated_conversations = sum(1 for c in convs if c.status == "escalated")
        csat_scores = [c.csat_score for c in convs if c.csat_score is not None]
        avg_csat = round(sum(csat_scores) / len(csat_scores), 2) if csat_scores else None

        pending_approvals = (
            session.query(Approval)
            .filter_by(organization_id=org_id, status="pending")
            .count()
        )
        active_agents = (
            session.query(AIAgent)
            .filter_by(organization_id=org_id, enabled=True)
            .count()
        )

        execs = session.query(AgentExecution).filter_by(organization_id=org_id).all()
        failed_executions = sum(1 for e in execs if e.status == "failed")
        latencies = [e.latency_ms for e in execs if e.latency_ms > 0]
        avg_latency_ms = round(sum(latencies) / len(latencies), 2) if latencies else 0.0
        total_tokens = sum(e.total_tokens for e in execs)
        total_cost = round(sum(e.estimated_cost_usd for e in execs), 6)

        trends_map: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "resolved": 0, "escalated": 0})
        channel_counts: dict[str, int] = defaultdict(int)
        for c in convs:
            day = c.created_at.strftime("%Y-%m-%d")
            trends_map[day]["total"] += 1
            if c.status == "resolved":
                trends_map[day]["resolved"] += 1
            elif c.status == "escalated":
                trends_map[day]["escalated"] += 1
            channel_counts[c.channel] += 1

        trends = [{"date": d, **vals} for d, vals in sorted(trends_map.items())]

        return {
            "total_conversations": total_conversations,
            "active_conversations": active_conversations,
            "resolved_conversations": resolved_conversations,
            "escalated_conversations": escalated_conversations,
            "pending_approvals": pending_approvals,
            "active_ai_agents": active_agents,
            "failed_agent_executions": failed_executions,
            "total_agent_executions": len(execs),
            "avg_response_latency_ms": avg_latency_ms,
            "token_consumption": total_tokens,
            "estimated_ai_cost_usd": total_cost,
            "customer_satisfaction": avg_csat,
            "channel_breakdown": dict(channel_counts),
            "resolution_trends": trends,
        }


# =============================================================================
# Human Approval Center
# =============================================================================


@router.get("/approvals", response_model=list[ApprovalSummary])
def list_org_approvals(
    request: Request,
    status: str | None = None,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[ApprovalSummary]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    rows = container.agent_runtime.orders_client.list_approvals(
        status=status,
        organization_id=auth.organization_id,
    )
    return [
        ApprovalSummary(
            id=a.id,
            thread_id=a.thread_id,
            order_id=a.order_id,
            amount=a.amount,
            action_type=a.action_type,
            status=a.status,
            reason=a.reason,
            payload_preview=json.loads(a.payload_json or "{}"),
            created_at=a.created_at.isoformat(),
            expires_at=a.expires_at.isoformat(),
            decided_at=a.decided_at.isoformat() if a.decided_at else None,
            decided_by=a.decided_by,
            decision_reason=a.decision_reason,
        )
        for a in rows
    ]


@router.post("/approvals/{approval_id}", response_model=ApprovalDecisionResponse)
def decide_org_approval(
    approval_id: str,
    payload: ApprovalDecisionRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("approval:decide")),
) -> ApprovalDecisionResponse:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    approval = container.agent_runtime.orders_client.get_approval(approval_id, organization_id=auth.organization_id)
    if approval is None:
        raise HTTPException(status_code=404, detail=f"No approval found with id {approval_id}")
    if approval.status != "pending":
        raise HTTPException(status_code=409, detail=f"Approval {approval_id} already {approval.status}")

    try:
        updated = container.agent_runtime.orders_client.decide_approval(
            approval_id,
            payload.approved,
            decided_by=auth.user_id,
            decision_reason=payload.reason or None,
            organization_id=auth.organization_id,
        )
    except ApprovalExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    reply = ""
    if updated.action_type == "mcp_tool" and updated.integration_id:
        if payload.approved:
            args = json.loads(updated.payload_json or "{}").get("arguments", {})
            exec_res = container.mcp_gateway.execute_tool(
                organization_id=auth.organization_id,
                integration_id=updated.integration_id,
                tool_name=updated.tool_name or "",
                arguments=args,
                actor_role=auth.role_name,
                thread_id=updated.thread_id,
                approval_id=updated.id,
            )
            reply = f"Approved and executed MCP tool '{updated.tool_name}': {json.dumps(exec_res['result'])}"
        else:
            reply = f"Rejected MCP tool '{updated.tool_name}'."
    else:
        checkpoint_thread_id = f"{auth.organization_id}:{updated.thread_id}"
        thread_config = {"configurable": {"thread_id": checkpoint_thread_id}}
        decision = {"decision": "approved" if payload.approved else "rejected"}
        try:
            result = container.agent_runtime.graph.invoke(Command(resume=decision), config=thread_config)
            reply = result.get("final_response", "")
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Failed to resume workflow: {exc}") from exc

    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        appr = session.get(Approval, approval_id)
        if appr:
            appr.executed_at = datetime.now(timezone.utc)
            appr.execution_result_json = json.dumps({"reply": reply})
        session.add(
            AuditLog(
                organization_id=auth.organization_id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action=f"approval.{updated.status}",
                resource_type="approval_request",
                resource_id=approval_id,
                details_json=json.dumps({"reason": payload.reason, "action_type": updated.action_type}),
            )
        )
        session.commit()

    return ApprovalDecisionResponse(approval_id=approval_id, status=updated.status, reply=reply)


# =============================================================================
# MCP Integrations
# =============================================================================


@router.get("/integrations")
def list_integrations(
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = session.query(ToolIntegration).filter_by(organization_id=auth.organization_id).all()
        return [
            {
                "id": r.id,
                "name": r.name,
                "connector_type": r.connector_type,
                "endpoint_url": r.endpoint_url,
                "tools_schema": json.loads(r.tools_schema_json or "[]"),
                "allowed_roles": json.loads(r.allowed_roles_json or "[]"),
                "requires_approval_tools": json.loads(r.requires_approval_tools_json or "[]"),
                "timeout_seconds": r.timeout_seconds,
                "max_retries": r.max_retries,
                "enabled": r.enabled,
            }
            for r in rows
        ]


@router.post("/integrations", status_code=201)
def create_integration(
    payload: CreateIntegrationRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("integration:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        integration = container.mcp_gateway.register_integration(
            organization_id=auth.organization_id,
            name=payload.name,
            connector_type=payload.connector_type,
            endpoint_url=payload.endpoint_url,
            auth_config=payload.auth_config,
            tools_schema=payload.tools_schema,
            allowed_roles=payload.allowed_roles,
            requires_approval_tools=payload.requires_approval_tools,
            timeout_seconds=payload.timeout_seconds,
            max_retries=payload.max_retries,
        )
        return {"id": integration.id, "name": integration.name, "connector_type": integration.connector_type}
    except MCPSecurityError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/integrations/{integration_id}/discover")
def discover_integration_tools(
    integration_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("integration:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        tools = container.mcp_gateway.discover_tools(organization_id=auth.organization_id, integration_id=integration_id)
        return {"integration_id": integration_id, "tools": tools}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/integrations/{integration_id}/execute")
def execute_mcp_tool(
    integration_id: str,
    payload: ExecuteMCPToolRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        return container.mcp_gateway.execute_tool(
            organization_id=auth.organization_id,
            integration_id=integration_id,
            tool_name=payload.tool_name,
            arguments=payload.arguments,
            actor_role=auth.role_name,
            thread_id=payload.thread_id or f"mcp-{auth.user_id[:8]}",
        )
    except MCPApprovalRequiredError as exc:
        return {
            "status": "pending_approval",
            "approval_id": exc.approval.id,
            "tool_name": payload.tool_name,
            "message": str(exc),
        }
    except MCPSecurityError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except MCPValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/integrations/logs")
def list_tool_execution_logs(
    request: Request,
    limit: int = 100,
    auth: AuthContext = Depends(require_permission("observability:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = (
            session.query(ToolExecutionLog)
            .filter_by(organization_id=auth.organization_id)
            .order_by(ToolExecutionLog.created_at.desc())
            .limit(min(limit, 500))
            .all()
        )
        return [
            {
                "id": r.id,
                "integration_id": r.integration_id,
                "tool_name": r.tool_name,
                "status": r.status,
                "latency_ms": r.latency_ms,
                "error_message": r.error_message,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


# =============================================================================
# WhatsApp Business Platform Integration
# =============================================================================


@router.get("/webhooks/whatsapp/{organization_id}")
def verify_whatsapp_webhook(
    organization_id: str,
    request: Request,
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
):
    container = request.app.state.container
    cfg = container.whatsapp_service.get_org_whatsapp_config(organization_id)
    expected = cfg.get("verify_token") or ""
    challenge = container.whatsapp_service.provider.verify_webhook_challenge(
        hub_mode, hub_verify_token, hub_challenge, expected_token=expected
    )
    if not challenge:
        raise HTTPException(status_code=403, detail="WhatsApp webhook verification failed")
    return PlainTextResponse(content=challenge, status_code=200)


@router.post("/webhooks/whatsapp/{organization_id}")
async def receive_whatsapp_webhook(organization_id: str, request: Request) -> dict:
    container = request.app.state.container
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload") from exc

    sig = request.headers.get("X-Hub-Signature-256")
    try:
        return container.whatsapp_service.process_webhook(
            organization_id=organization_id,
            raw_body=raw_body,
            signature_header=sig,
            payload=payload,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/whatsapp/events")
def list_whatsapp_events(
    request: Request,
    auth: AuthContext = Depends(require_permission("observability:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        events = (
            session.query(WebhookEvent)
            .filter_by(organization_id=auth.organization_id, provider="whatsapp")
            .order_by(WebhookEvent.created_at.desc())
            .limit(100)
            .all()
        )
        return [
            {
                "id": e.id,
                "external_event_id": e.external_event_id,
                "event_type": e.event_type,
                "signature_valid": e.signature_valid,
                "status": e.status,
                "error_message": e.error_message,
                "created_at": e.created_at.isoformat(),
            }
            for e in events
        ]


# =============================================================================
# AI Evaluation Dashboard
# =============================================================================


@router.get("/evaluations/datasets")
def list_eval_datasets(
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = session.query(EvaluationDataset).filter_by(organization_id=auth.organization_id).all()
        return [
            {
                "id": r.id,
                "name": r.name,
                "description": r.description,
                "item_count": len(json.loads(r.items_json or "[]")),
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


@router.post("/evaluations/datasets", status_code=201)
def create_eval_dataset(
    payload: CreateEvalDatasetRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    ds = container.eval_service.create_dataset(
        organization_id=auth.organization_id,
        name=payload.name,
        description=payload.description,
        items=payload.items,
        created_by=auth.user_id,
    )
    return {"id": ds.id, "name": ds.name, "item_count": len(payload.items)}


@router.get("/evaluations/runs")
def list_eval_runs(
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        runs = (
            session.query(EvaluationRun)
            .filter_by(organization_id=auth.organization_id)
            .order_by(EvaluationRun.created_at.desc())
            .all()
        )
        return [
            {
                "id": r.id,
                "name": r.name,
                "prompt_version": r.prompt_version,
                "model_name": r.model_name,
                "status": r.status,
                "avg_correctness": r.avg_correctness,
                "avg_groundedness": r.avg_groundedness,
                "avg_retrieval_relevance": r.avg_retrieval_relevance,
                "hallucination_rate": r.hallucination_rate,
                "task_completion_rate": r.task_completion_rate,
                "created_at": r.created_at.isoformat(),
            }
            for r in runs
        ]


@router.post("/evaluations/runs", status_code=201)
def trigger_eval_run(
    payload: RunEvalRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        return container.eval_service.run_evaluation(
            organization_id=auth.organization_id,
            dataset_id=payload.dataset_id,
            name=payload.name,
            prompt_version=payload.prompt_version,
            model_name=payload.model_name or container.config.agent.brain_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/evaluations/runs/{run_id}/results")
def list_eval_run_results(
    run_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = session.query(EvaluationResult).filter_by(organization_id=auth.organization_id, run_id=run_id).all()
        return [
            {
                "id": r.id,
                "scenario_name": r.scenario_name,
                "question": r.question,
                "expected_answer": r.expected_answer,
                "actual_answer": r.actual_answer,
                "answer_correctness": r.answer_correctness,
                "retrieval_relevance": r.retrieval_relevance,
                "groundedness": r.groundedness,
                "hallucination_risk": r.hallucination_risk,
                "citation_correctness": r.citation_correctness,
                "tool_accuracy": r.tool_accuracy,
                "task_completed": r.task_completed,
                "escalation_correctness": r.escalation_correctness,
                "policy_compliance": r.policy_compliance,
                "human_reviewed": r.human_reviewed,
                "human_notes": r.human_notes,
            }
            for r in rows
        ]


@router.patch("/evaluations/results/{result_id}")
def review_eval_result(
    result_id: str,
    payload: ReviewEvalResultRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("eval:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        return container.eval_service.review_result(
            organization_id=auth.organization_id,
            result_id=result_id,
            human_reviewed=payload.human_reviewed,
            human_notes=payload.human_notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# =============================================================================
# Observability & Voice Support
# =============================================================================


@router.get("/observability/summary")
def get_observability_summary(
    request: Request,
    auth: AuthContext = Depends(require_permission("observability:read")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        execs = (
            session.query(AgentExecution)
            .filter_by(organization_id=auth.organization_id)
            .order_by(AgentExecution.created_at.desc())
            .limit(200)
            .all()
        )
        tool_logs = (
            session.query(ToolExecutionLog)
            .filter_by(organization_id=auth.organization_id)
            .order_by(ToolExecutionLog.created_at.desc())
            .limit(100)
            .all()
        )
        usage_rows = session.query(UsageRecord).filter_by(organization_id=auth.organization_id).all()

    total_exec = len(execs)
    failed_exec = sum(1 for e in execs if e.status == "failed")
    avg_agent_ms = round(sum(e.latency_ms for e in execs) / total_exec, 2) if total_exec else 0.0
    avg_tool_ms = round(sum(t.latency_ms for t in tool_logs) / len(tool_logs), 2) if tool_logs else 0.0
    return {
        "otel_enabled": container.telemetry.enabled,
        "service_name": container.telemetry.service_name,
        "total_executions": total_exec,
        "error_rate": round(failed_exec / total_exec, 4) if total_exec else 0.0,
        "avg_agent_latency_ms": avg_agent_ms,
        "avg_tool_latency_ms": avg_tool_ms,
        "total_tokens": sum(e.total_tokens for e in execs),
        "estimated_cost_usd": round(sum(e.estimated_cost_usd for e in execs), 6),
        "failover_events": [
            {
                "timestamp": f.timestamp.isoformat(),
                "from_model": f.from_model,
                "to_model": f.to_model,
                "reason": f.reason,
            }
            for f in container.llm_client.failover_events[-20:]
        ],
        "recent_spans": [
            sp for sp in container.telemetry.recent_spans[-30:]
            if sp.get("attributes", {}).get("organization_id") in (auth.organization_id, "global", None)
        ],
        "usage_records_count": len(usage_rows),
    }


@router.get("/voice/sessions")
def list_voice_sessions(
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = (
            session.query(VoiceSession)
            .filter_by(organization_id=auth.organization_id)
            .order_by(VoiceSession.created_at.desc())
            .limit(100)
            .all()
        )
        return [
            {
                "id": v.id,
                "conversation_id": v.conversation_id,
                "thread_id": v.thread_id,
                "provider": v.provider,
                "status": v.status,
                "duration_seconds": v.duration_seconds,
                "escalated": v.escalated,
                "transcript": json.loads(v.transcript_json or "[]"),
                "created_at": v.created_at.isoformat(),
            }
            for v in rows
        ]


@router.post("/voice/turn")
def process_voice_turn(
    payload: VoiceTurnRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        return container.voice_service.process_voice_turn(
            organization_id=auth.organization_id,
            session_id=payload.session_id,
            transcript_text=payload.transcript_text,
            audio_base64=payload.audio_base64,
            customer_id=payload.customer_id,
            escalate=payload.escalate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
