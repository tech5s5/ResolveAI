from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from resolveai.api.schemas import CreateCustomerRequest, CreateMemoryRequest, UpdateMemoryRequest
from resolveai.auth.dependencies import AuthContext, require_permission
from resolveai.db.models import Conversation, Customer, Order
from resolveai.db.session import set_tenant_context

router = APIRouter(prefix="/api/v1/customers", tags=["customers"])


@router.get("")
def list_customers(
    request: Request,
    q: str | None = None,
    limit: int = 100,
    auth: AuthContext = Depends(require_permission("customer:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        query = session.query(Customer).filter(
            Customer.organization_id == auth.organization_id,
            Customer.deleted_at.is_(None),
        )
        if q:
            like = f"%{q.strip()}%"
            query = query.filter((Customer.name.ilike(like)) | (Customer.email.ilike(like)))
        rows = query.order_by(Customer.id.desc()).limit(min(limit, 500)).all()
        return [
            {
                "id": c.id,
                "name": c.name,
                "email": c.email,
                "phone": c.phone,
                "preferences": c.preferences,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in rows
        ]


@router.post("", status_code=201)
def create_customer(
    payload: CreateCustomerRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("customer:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        cust = Customer(
            organization_id=auth.organization_id,
            name=payload.name.strip(),
            email=payload.email.strip().lower(),
            phone=payload.phone,
            preferences=payload.preferences,
        )
        session.add(cust)
        session.flush()
        session.commit()
        return {"id": cust.id, "name": cust.name, "email": cust.email}


@router.get("/{customer_id}")
def get_customer_detail(
    customer_id: int,
    request: Request,
    auth: AuthContext = Depends(require_permission("customer:read")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        cust = session.get(Customer, customer_id)
        if cust is None or cust.organization_id != auth.organization_id or cust.deleted_at is not None:
            raise HTTPException(status_code=404, detail="Customer not found")

        orders = session.query(Order).filter_by(organization_id=auth.organization_id, customer_id=cust.id).all()
        convs = session.query(Conversation).filter_by(organization_id=auth.organization_id, customer_id=cust.id).all()
        memories = container.memory_service.list_memories(organization_id=auth.organization_id, customer_id=cust.id)
        return {
            "id": cust.id,
            "name": cust.name,
            "email": cust.email,
            "phone": cust.phone,
            "preferences": cust.preferences,
            "orders": [
                {"id": o.id, "product_name": o.product_name, "amount": o.amount, "status": o.status}
                for o in orders
            ],
            "conversations": [
                {"id": cv.id, "thread_id": cv.thread_id, "channel": cv.channel, "status": cv.status, "subject": cv.subject}
                for cv in convs
            ],
            "memories": [
                {
                    "id": m.id,
                    "memory_type": m.memory_type,
                    "summary": m.summary,
                    "content": m.content,
                    "importance": m.importance,
                    "expires_at": m.expires_at.isoformat() if m.expires_at else None,
                    "created_at": m.created_at.isoformat(),
                }
                for m in memories
            ],
        }


@router.post("/{customer_id}/memories", status_code=201)
def create_customer_memory(
    customer_id: int,
    payload: CreateMemoryRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("customer:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        mem = container.memory_service.add_memory(
            organization_id=auth.organization_id,
            customer_id=customer_id,
            memory_type=payload.memory_type,
            content=payload.content,
            summary=payload.summary,
            importance=payload.importance,
        )
        return {
            "id": mem.id,
            "memory_type": mem.memory_type,
            "summary": mem.summary,
            "content": mem.content,
            "importance": mem.importance,
        }
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.patch("/{customer_id}/memories/{memory_id}")
def update_customer_memory(
    customer_id: int,
    memory_id: str,
    payload: UpdateMemoryRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("customer:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    try:
        mem = container.memory_service.update_memory(
            organization_id=auth.organization_id,
            memory_id=memory_id,
            content=payload.content,
            summary=payload.summary,
            importance=payload.importance,
        )
        return {"id": mem.id, "summary": mem.summary, "content": mem.content, "importance": mem.importance}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/{customer_id}/memories/{memory_id}")
def delete_customer_memory(
    customer_id: int,
    memory_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("customer:write")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    deleted = container.memory_service.delete_memory(organization_id=auth.organization_id, memory_id=memory_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"status": "deleted", "memory_id": memory_id}
