from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request

from resolveai.api.schemas import CreateKnowledgeBaseRequest, IngestDocumentRequest, UpdateAIAgentRequest
from resolveai.auth.dependencies import AuthContext, require_permission
from resolveai.db.models import AgentExecution, AIAgent, AuditLog, Document, KnowledgeBase
from resolveai.db.session import set_tenant_context
from resolveai.ingestion.chunker import chunk_plain_document

router = APIRouter(prefix="/api/v1", tags=["agents-and-kb"])


@router.get("/agents")
def list_agents(request: Request, auth: AuthContext = Depends(require_permission("conversation:read"))) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        agents = session.query(AIAgent).filter_by(organization_id=auth.organization_id).all()
        return [
            {
                "id": a.id,
                "name": a.name,
                "role_type": a.role_type,
                "description": a.description,
                "model_name": a.model_name,
                "system_prompt": a.system_prompt,
                "enabled": a.enabled,
                "config": json.loads(a.config_json or "{}"),
            }
            for a in agents
        ]


@router.patch("/agents/{agent_id}")
def update_agent(
    agent_id: str,
    payload: UpdateAIAgentRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("agent:configure")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        agent = session.get(AIAgent, agent_id)
        if agent is None or agent.organization_id != auth.organization_id:
            raise HTTPException(status_code=404, detail="AI agent not found")
        if payload.name is not None:
            agent.name = payload.name
        if payload.description is not None:
            agent.description = payload.description
        if payload.model_name is not None:
            agent.model_name = payload.model_name
        if payload.system_prompt is not None:
            agent.system_prompt = payload.system_prompt
        if payload.enabled is not None:
            agent.enabled = payload.enabled
        if payload.config is not None:
            agent.config_json = json.dumps(payload.config)
        session.add(
            AuditLog(
                organization_id=auth.organization_id,
                actor_user_id=auth.user_id,
                actor_email=auth.email,
                action="agent.updated",
                resource_type="ai_agent",
                resource_id=agent.id,
            )
        )
        session.commit()
        return {"id": agent.id, "name": agent.name, "enabled": agent.enabled, "model_name": agent.model_name}


@router.get("/agents/executions")
def list_agent_executions(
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
            session.query(AgentExecution)
            .filter_by(organization_id=auth.organization_id)
            .order_by(AgentExecution.created_at.desc())
            .limit(min(limit, 500))
            .all()
        )
        return [
            {
                "id": r.id,
                "thread_id": r.thread_id,
                "agent_name": r.agent_name,
                "status": r.status,
                "latency_ms": r.latency_ms,
                "total_tokens": r.total_tokens,
                "estimated_cost_usd": r.estimated_cost_usd,
                "input_summary": r.input_summary,
                "output_summary": r.output_summary,
                "error_message": r.error_message,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]


@router.get("/knowledge-bases")
def list_knowledge_bases(
    request: Request,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        kbs = (
            session.query(KnowledgeBase)
            .filter(KnowledgeBase.organization_id == auth.organization_id, KnowledgeBase.deleted_at.is_(None))
            .all()
        )
        return [
            {
                "id": kb.id,
                "name": kb.name,
                "description": kb.description,
                "is_default": kb.is_default,
                "document_count": kb.document_count,
                "created_at": kb.created_at.isoformat(),
            }
            for kb in kbs
        ]


@router.post("/knowledge-bases", status_code=201)
def create_knowledge_base(
    payload: CreateKnowledgeBaseRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("kb:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        kb = KnowledgeBase(
            organization_id=auth.organization_id,
            name=payload.name.strip(),
            description=payload.description,
        )
        session.add(kb)
        session.flush()
        session.commit()
        return {"id": kb.id, "name": kb.name, "description": kb.description}


@router.get("/knowledge-bases/documents")
def list_documents(
    request: Request,
    knowledge_base_id: str | None = None,
    auth: AuthContext = Depends(require_permission("conversation:read")),
) -> list[dict]:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        q = session.query(Document).filter(
            Document.organization_id == auth.organization_id,
            Document.deleted_at.is_(None),
        )
        if knowledge_base_id:
            q = q.filter(Document.knowledge_base_id == knowledge_base_id)
        docs = q.order_by(Document.created_at.desc()).all()
        return [
            {
                "id": d.id,
                "knowledge_base_id": d.knowledge_base_id,
                "title": d.title,
                "category": d.category,
                "intent": d.intent,
                "chunk_count": d.chunk_count,
                "status": d.status,
                "created_at": d.created_at.isoformat(),
            }
            for d in docs
        ]


@router.post("/knowledge-bases/documents", status_code=201)
def ingest_document(
    payload: IngestDocumentRequest,
    request: Request,
    auth: AuthContext = Depends(require_permission("kb:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        kb = None
        if payload.knowledge_base_id:
            kb = session.get(KnowledgeBase, payload.knowledge_base_id)
            if kb is None or kb.organization_id != auth.organization_id:
                raise HTTPException(status_code=404, detail="Knowledge base not found")
        else:
            kb = (
                session.query(KnowledgeBase)
                .filter_by(organization_id=auth.organization_id, is_default=True)
                .first()
            )
            if kb is None:
                kb = KnowledgeBase(organization_id=auth.organization_id, name="Default KB", is_default=True)
                session.add(kb)
                session.flush()

        doc = Document(
            organization_id=auth.organization_id,
            knowledge_base_id=kb.id,
            title=payload.title.strip(),
            category=payload.category,
            intent=payload.intent,
            content=payload.content,
            created_by=auth.user_id,
        )
        session.add(doc)
        session.flush()

        chunks = chunk_plain_document(
            payload.content,
            document_id=doc.id,
            title=doc.title,
            category=doc.category,
            intent=doc.intent,
            chunk_size=container.config.chunking.chunk_size,
            chunk_overlap=container.config.chunking.chunk_overlap,
            organization_id=auth.organization_id,
            knowledge_base_id=kb.id,
        )
        doc.chunk_count = len(chunks)
        kb.document_count += 1
        session.commit()
        doc_id = doc.id
        kb_id = kb.id

    container.retrieval_service.add_chunks(chunks, embed_and_upsert=True)
    return {
        "id": doc_id,
        "knowledge_base_id": kb_id,
        "title": payload.title,
        "chunk_count": len(chunks),
        "status": "indexed",
    }


@router.delete("/knowledge-bases/documents/{document_id}")
def delete_document(
    document_id: str,
    request: Request,
    auth: AuthContext = Depends(require_permission("kb:manage")),
) -> dict:
    if not auth.organization_id:
        raise HTTPException(status_code=400, detail="Organization context required")
    container = request.app.state.container
    with container.session_factory() as session:
        set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
        doc = session.get(Document, document_id)
        if doc is None or doc.organization_id != auth.organization_id:
            raise HTTPException(status_code=404, detail="Document not found")
        from resolveai.db.models import utcnow

        doc.deleted_at = utcnow()
        kb = session.get(KnowledgeBase, doc.knowledge_base_id)
        if kb and kb.document_count > 0:
            kb.document_count -= 1
        session.commit()
    container.retrieval_service.remove_document(document_id)
    return {"status": "deleted", "document_id": document_id}
