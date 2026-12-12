from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from resolveai.api.schemas import (
    CreateConversationRequest,
    SendMessageRequest,
    UpdateConversationRequest,
)
from resolveai.auth.dependencies import AuthContext, require_permission, require_tenant
from resolveai.db.models import (
    AgentExecution,
    Approval,
    Conversation,
    Customer,
    Message,
    Order,
    Ticket,
)
from resolveai.db.session import set_tenant_context

router = APIRouter(prefix="/api/v1", tags=["conversations"])


@router.get("/conversations")
def list_conversations(
    request: Request,
    status: str | None = None,
    channel: str | None = None,
    q: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        query = session.query(Conversation).filter(
            Conversation.organization_id == auth.organization_id,
            Conversation.deleted_at.is_(None),
        )
        if auth.role_name == "support_agent":
            query = query.filter(
                (Conversation.assigned_user_id == auth.user_id) | (Conversation.assigned_user_id.is_(None))
            )
        if status:
            query = query.filter(Conversation.status == status)
        if channel:
            query = query.filter(Conversation.channel == channel)
        if q:
            like = f"%{q.strip()}%"
            query = query.filter((Conversation.subject.ilike(like)) | (Conversation.thread_id.ilike(like)))
        if date_from:
            dt_from = datetime.fromisoformat(date_from)
            query = query.filter(Conversation.created_at >= dt_from)
        if date_to:
            dt_to = datetime.fromisoformat(date_to)
            query = query.filter(Conversation.created_at <= dt_to)

        convs = query.order_by(Conversation.last_message_at.desc()).limit(min(limit, 500)).all()
        customer_ids = {c.customer_id for c in convs if c.customer_id is not None}
        customers = (
            {c.id: c for c in session.query(Customer).filter(Customer.id.in_(customer_ids)).all()}
            if customer_ids
            else {}
        )
        return [
            {
                "id": c.id,
                "thread_id": c.thread_id,
                "customer_id": c.customer_id,
                "customer_name": customers[c.customer_id].name if c.customer_id in customers else "Guest",
                "customer_email": customers[c.customer_id].email if c.customer_id in customers else "",
                "assigned_user_id": c.assigned_user_id,
                "channel": c.channel,
                "status": c.status,
                "subject": c.subject,
                "ai_handled": c.ai_handled,
                "human_takeover": c.human_takeover,
                "csat_score": c.csat_score,
                "last_message_at": c.last_message_at.isoformat(),
                "created_at": c.created_at.isoformat(),
            }
            for c in convs
        ]


@router.post("/conversations", status_code=201)
def create_conversation(
    payload: CreateConversationRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    thread_id = f"thr-{uuid.uuid4().hex[:12]}"

    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        customer_id = payload.customer_id
        if customer_id is not None:
            cust = session.get(Customer, customer_id)
            if cust is None or cust.organization_id != auth.organization_id:
                raise HTTPException(status_code=404, detail="Customer not found in organization")
        elif payload.customer_email:
            cust = (
                session.query(Customer)
                .filter_by(organization_id=auth.organization_id, email=payload.customer_email.strip().lower())
                .first()
            )
            if cust is None:
                cust = Customer(
                    organization_id=auth.organization_id,
                    name=payload.customer_name or payload.customer_email.split("@")[0],
                    email=payload.customer_email.strip().lower(),
                )
                session.add(cust)
                session.flush()
            customer_id = cust.id

        conv = Conversation(
            organization_id=auth.organization_id,
            customer_id=customer_id,
            thread_id=thread_id,
            channel=payload.channel,
            status="active",
            subject=payload.subject or (payload.message[:80] if payload.message else "New Conversation"),
        )
        session.add(conv)
        session.commit()
        conv_id = conv.id

    agent_result = None
    if payload.message:
        agent_result = container.orchestrator.run_turn(
            organization_id=auth.organization_id,
            thread_id=thread_id,
            message=payload.message,
            customer_id=customer_id,
            channel=payload.channel,
            conversation_id=conv_id,
        )

    return {
        "conversation_id": conv_id,
        "thread_id": thread_id,
        "agent_result": agent_result,
    }


@router.get("/conversations/{conversation_id}")
def get_conversation_detail(
    conversation_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        conv = session.get(Conversation, conversation_id)
        if conv is None or conv.organization_id != auth.organization_id or conv.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Conversation not found")

        messages = (
            session.query(Message)
            .filter_by(organization_id=auth.organization_id, conversation_id=conv.id)
            .order_by(Message.created_at.asc())
            .all()
        )
        executions = (
            session.query(AgentExecution)
            .filter_by(organization_id=auth.organization_id, thread_id=conv.thread_id)
            .order_by(AgentExecution.created_at.asc())
            .all()
        )
        customer = session.get(Customer, conv.customer_id) if conv.customer_id else None
        orders = (
            session.query(Order)
            .filter_by(organization_id=auth.organization_id, customer_id=customer.id)
            .order_by(Order.created_at.desc())
            .limit(10)
            .all()
            if customer
            else []
        )
        memories = (
            container.memory_service.list_memories(organization_id=auth.organization_id, customer_id=customer.id)
            if customer
            else []
        )

        return {
            "id": conv.id,
            "thread_id": conv.thread_id,
            "channel": conv.channel,
            "status": conv.status,
            "subject": conv.subject,
            "ai_handled": conv.ai_handled,
            "human_takeover": conv.human_takeover,
            "assigned_user_id": conv.assigned_user_id,
            "csat_score": conv.csat_score,
            "created_at": conv.created_at.isoformat(),
            "messages": [
                {
                    "id": m.id,
                    "sender_type": m.sender_type,
                    "content": m.content,
                    "delivery_status": m.delivery_status,
                    "created_at": m.created_at.isoformat(),
                }
                for m in messages
            ],
            "executions": [
                {
                    "id": e.id,
                    "agent_name": e.agent_name,
                    "status": e.status,
                    "latency_ms": e.latency_ms,
                    "total_tokens": e.total_tokens,
                    "estimated_cost_usd": e.estimated_cost_usd,
                    "output_summary": e.output_summary,
                    "created_at": e.created_at.isoformat(),
                }
                for e in executions
            ],
            "customer": {
                "id": customer.id,
                "name": customer.name,
                "email": customer.email,
                "phone": customer.phone,
                "orders": [
                    {
                        "id": o.id,
                        "product_name": o.product_name,
                        "amount": o.amount,
                        "status": o.status,
                    }
                    for o in orders
                ],
                "memories": [
                    {
                        "id": mem.id,
                        "memory_type": mem.memory_type,
                        "summary": mem.summary,
                        "importance": mem.importance,
                    }
                    for mem in memories[:10]
                ],
            }
            if customer
            else None,
        }


@router.post("/conversations/{conversation_id}/messages")
def send_conversation_message(
    conversation_id: str,
    payload: SendMessageRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        conv = session.get(Conversation, conversation_id)
        if conv is None or conv.organization_id != auth.organization_id:
            raise HTTPException(status_code=404, detail="Conversation not found")
        thread_id = conv.thread_id
        customer_id = conv.customer_id
        channel = conv.channel

        if payload.sender_type == "human_agent":
            msg = Message(
                organization_id=auth.organization_id,
                conversation_id=conv.id,
                sender_type="human_agent",
                sender_id=auth.user_id,
                content=payload.content,
            )
            conv.last_message_at = datetime.now(timezone.utc)
            conv.human_takeover = True
            session.add(msg)
            session.commit()
            return {"message_id": msg.id, "sender_type": "human_agent", "content": msg.content}

    try:
        return container.orchestrator.run_turn(
            organization_id=auth.organization_id,
            thread_id=thread_id,
            message=payload.content,
            customer_id=customer_id,
            channel=channel,
            conversation_id=conversation_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.patch("/conversations/{conversation_id}")
def update_conversation(
    conversation_id: str,
    payload: UpdateConversationRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        conv = session.get(Conversation, conversation_id)
        if conv is None or conv.organization_id != auth.organization_id:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if payload.assigned_user_id is not None:
            if not auth.has_permission("conversation:assign"):
                raise HTTPException(status_code=403, detail="Only supervisors/admins can assign conversations")
            conv.assigned_user_id = payload.assigned_user_id
        if payload.status is not None:
            conv.status = payload.status
            if payload.status == "resolved":
                conv.resolved_at = datetime.now(timezone.utc)
        if payload.human_takeover is not None:
            conv.human_takeover = payload.human_takeover
            conv.ai_handled = not payload.human_takeover
        if payload.csat_score is not None:
            conv.csat_score = payload.csat_score
        if payload.csat_comment is not None:
            conv.csat_comment = payload.csat_comment
        session.commit()
        return {"id": conv.id, "status": conv.status, "human_takeover": conv.human_takeover}


@router.get("/tickets")
def list_tickets(request: Request, auth: AuthContext = Depends(require_permission("conversation:read"))) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        rows = (
            session.query(Ticket)
            .filter_by(organization_id=auth.organization_id)
            .order_by(Ticket.created_at.desc())
            .limit(200)
            .all()
        )
        return [
            {
                "id": t.id,
                "title": t.title,
                "priority": t.priority,
                "status": t.status,
                "category": t.category,
                "assigned_user_id": t.assigned_user_id,
                "conversation_id": t.conversation_id,
                "created_at": t.created_at.isoformat(),
            }
            for t in rows
        ]


@router.get("/events/stream")
async def stream_live_events(
    request: Request,
    max_events: int = 30,
    interval_seconds: float = 5.0,
    auth: AuthContext = Depends(require_tenant),
):
    """Server-Sent Events endpoint pushing live conversation, approval, and execution counts."""
    container = request.app.state.container
    org_id = auth.organization_id
    count_limit = max(1, min(max_events, 500))
    sleep_secs = max(0.01, min(interval_seconds, 30.0))

    async def event_generator():
        yield "retry: 3000\n\n"
        for idx in range(count_limit):
            if await request.is_disconnected():
                break
            with container.session_factory() as session:
                set_tenant_context(session, org_id, is_super_admin=auth.is_super_admin)
                active_convs = (
                    session.query(Conversation)
                    .filter(Conversation.organization_id == org_id, Conversation.status == "active")
                    .count()
                )
                pending_approvals = (
                    session.query(Approval)
                    .filter(Approval.organization_id == org_id, Approval.status == "pending")
                    .count()
                )
                escalated = (
                    session.query(Conversation)
                    .filter(Conversation.organization_id == org_id, Conversation.status == "escalated")
                    .count()
                )
            data = json.dumps(
                {
                    "active_conversations": active_convs,
                    "pending_approvals": pending_approvals,
                    "escalated_conversations": escalated,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            yield f"event: pulse\ndata: {data}\n\n"
            if idx + 1 < count_limit:
                await asyncio.sleep(sleep_secs)

    return StreamingResponse(event_generator(), media_type="text/event-stream")
