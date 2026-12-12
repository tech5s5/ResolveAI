from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, sessionmaker

from resolveai.agent.multi_agent import MultiAgentOrchestrator
from resolveai.agent.runtime import AgentRuntime
from resolveai.api.routers.agents_kb import router as agents_kb_router
from resolveai.api.routers.auth import router as auth_router
from resolveai.api.routers.conversations import router as conversations_router
from resolveai.api.routers.customers import router as customers_router
from resolveai.api.routers.operations import router as operations_router
from resolveai.api.routers.organizations import router as organizations_router
from resolveai.auth.dependencies import AuthContext, require_permission
from resolveai.auth.service import AuthService
from resolveai.channels.whatsapp import WhatsAppService
from resolveai.config import EnvironmentSettings, ResolveAIConfig, load_config, load_settings
from resolveai.db.models import KnowledgeBase
from resolveai.db.redis_store import RedisStore, RedisUnavailableError
from resolveai.db.seed_rbac import ensure_rbac_seeded
from resolveai.db.session import (
    build_db_session_factory,
    check_database_health,
    resolve_database_url,
    set_tenant_context,
)
from resolveai.evaluation.enterprise_eval import EnterpriseEvaluationService
from resolveai.generation import ResolveAIService
from resolveai.llm.client import LLMClient, LLMProviderUnavailableError
from resolveai.logging_config import configure_logging
from resolveai.mcp.gateway import MCPGateway
from resolveai.memory.service import CustomerMemoryService
from resolveai.models import ChatRequest, ChatResponse, ErrorResponse, PendingApproval, QueryRequest, QueryResponse
from resolveai.observability.telemetry import TelemetryManager
from resolveai.orders.seed import seed_database
from resolveai.retrieval.pipeline import RetrievalService
from resolveai.voice.service import VoiceSupportService

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "webui" / "static"


@dataclass
class AppContainer:
    config: ResolveAIConfig
    settings: EnvironmentSettings
    session_factory: sessionmaker[Session]
    redis_store: RedisStore
    telemetry: TelemetryManager
    retrieval_service: RetrievalService
    llm_client: LLMClient
    rag_service: ResolveAIService
    agent_runtime: AgentRuntime
    auth_service: AuthService
    memory_service: CustomerMemoryService
    mcp_gateway: MCPGateway
    orchestrator: MultiAgentOrchestrator
    whatsapp_service: WhatsAppService
    eval_service: EnterpriseEvaluationService
    voice_service: VoiceSupportService

    def close(self) -> None:
        self.agent_runtime.close()


def build_container(
    config: ResolveAIConfig | None = None,
    settings: EnvironmentSettings | None = None,
    *,
    session_factory: sessionmaker[Session] | None = None,
    redis_store: RedisStore | None = None,
    llm_client: Any = None,
    retrieval_service: RetrievalService | None = None,
    seed_demo_orders: bool = False,
) -> AppContainer:
    cfg = config or load_config()
    env = settings or load_settings()
    configure_logging(cfg.app.log_level)

    db_url = resolve_database_url(cfg, env)
    sf = session_factory or build_db_session_factory(
        db_url,
        pool_size=env.db_pool_size,
        max_overflow=env.db_max_overflow,
        create_tables=True,
    )
    with sf() as session:
        ensure_rbac_seeded(session)

    if seed_demo_orders:
        seed_database(sf, cfg)

    is_prod = env.resolveai_env == "production" or cfg.app.environment == "production"
    redis_cli = redis_store or RedisStore(env.redis_url, require_redis=is_prod)
    telemetry = TelemetryManager(
        service_name=env.otel_service_name,
        otlp_endpoint=env.otel_exporter_otlp_endpoint,
        enabled=env.otel_enabled,
    )
    ret_svc = retrieval_service or RetrievalService(cfg, require_manifest=False, eager_load_models=False)
    llm_cli = llm_client or LLMClient(cfg, env)
    rag_svc = ResolveAIService(cfg, env, retrieval_service=ret_svc, llm_client=llm_cli)
    agent_rt = AgentRuntime(
        cfg,
        env,
        retrieval_service=ret_svc,
        session_factory=sf,
        llm_client=llm_cli,
        seed_demo_orders=seed_demo_orders,
    )
    auth_svc = AuthService(session_factory=sf, redis_store=redis_cli, settings=env)
    memory_svc = CustomerMemoryService(session_factory=sf, embedding_service=ret_svc.embedding_service)
    mcp_gw = MCPGateway(session_factory=sf, settings=env)
    orchestrator = MultiAgentOrchestrator(
        session_factory=sf,
        graph=agent_rt.graph,
        memory_service=memory_svc,
        llm_client=llm_cli,
        telemetry=telemetry,
    )
    wa_svc = WhatsAppService(session_factory=sf, settings=env, agent_runner=orchestrator.run_turn)
    eval_svc = EnterpriseEvaluationService(session_factory=sf, llm_client=llm_cli)
    voice_svc = VoiceSupportService(session_factory=sf, settings=env, agent_runner=orchestrator.run_turn)

    logger.info("ResolveAI container initialized (env=%s, cache=%s)", env.resolveai_env, redis_cli.backend_name)
    return AppContainer(
        config=cfg,
        settings=env,
        session_factory=sf,
        redis_store=redis_cli,
        telemetry=telemetry,
        retrieval_service=ret_svc,
        llm_client=llm_cli,
        rag_service=rag_svc,
        agent_runtime=agent_rt,
        auth_service=auth_svc,
        memory_service=memory_svc,
        mcp_gateway=mcp_gw,
        orchestrator=orchestrator,
        whatsapp_service=wa_svc,
        eval_service=eval_svc,
        voice_service=voice_svc,
    )


def create_app(
    config: ResolveAIConfig | None = None,
    settings: EnvironmentSettings | None = None,
    container: AppContainer | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if container is not None:
            application.state.container = container
        else:
            application.state.container = build_container(config=config, settings=settings)
        application.state.container.telemetry.instrument_fastapi(application)
        yield
        application.state.container.close()

    env = settings or load_settings()
    application = FastAPI(
        title="ResolveAI Enterprise Agent Platform",
        description="Don't just answer. Resolve.",
        version="1.0.0",
        lifespan=lifespan,
    )
    if container is not None:
        application.state.container = container

    application.add_middleware(
        CORSMiddleware,
        allow_origins=env.cors_origin_list(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.exception_handler(RedisUnavailableError)
    async def redis_unavailable_handler(request: Request, exc: RedisUnavailableError):
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                error="service_unavailable",
                detail=str(exc),
                code="redis_unavailable",
                request_id=getattr(request.state, "request_id", None),
            ).model_dump(),
        )

    @application.exception_handler(LLMProviderUnavailableError)
    async def llm_unavailable_handler(request: Request, exc: LLMProviderUnavailableError):
        return JSONResponse(
            status_code=503,
            content=ErrorResponse(
                error="service_unavailable",
                detail=str(exc),
                code="llm_unavailable",
                request_id=getattr(request.state, "request_id", None),
            ).model_dump(),
        )

    @application.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorResponse(
                error="http_error",
                detail=str(exc.detail),
                code=f"http_{exc.status_code}",
                request_id=getattr(request.state, "request_id", None),
            ).model_dump(),
        )

    health_router = APIRouter()

    @health_router.get("/health")
    @health_router.get("/api/v1/health")
    def health(request: Request) -> dict[str, Any]:
        c: AppContainer = request.app.state.container
        db_ok = check_database_health(c.session_factory)
        redis_ok = c.redis_store.ping()
        return {
            "status": "ok" if db_ok else "degraded",
            "app": c.config.app.name,
            "full_name": c.config.app.full_name,
            "tagline": c.config.app.tagline,
            "version": "1.0.0",
            "database": "ok" if db_ok else "error",
            "redis": c.redis_store.backend_name if redis_ok else "error",
        }

    ai_router = APIRouter(prefix="/api/v1", tags=["ai-copilot-and-resolution"])

    @ai_router.post("/query", response_model=QueryResponse)
    def query(
        payload: QueryRequest,
        request: Request,
        auth: AuthContext = Depends(require_permission("conversation:read")),
    ) -> QueryResponse:
        if not auth.organization_id:
            raise HTTPException(status_code=400, detail="Organization context required")
        c: AppContainer = request.app.state.container
        if payload.knowledge_base_id:
            with c.session_factory() as session:
                set_tenant_context(session, auth.organization_id, is_super_admin=auth.is_super_admin)
                kb = session.get(KnowledgeBase, payload.knowledge_base_id)
                if kb is None or kb.organization_id != auth.organization_id:
                    raise HTTPException(status_code=404, detail="Knowledge base not found")
        try:
            return c.rag_service.answer(payload, organization_id=auth.organization_id)
        except LLMProviderUnavailableError:
            raise
        except Exception as exc:
            logger.exception("Query processing failed")
            raise HTTPException(status_code=500, detail="Query processing failed") from exc

    @ai_router.post("/chat", response_model=ChatResponse)
    def chat(
        payload: ChatRequest,
        request: Request,
        auth: AuthContext = Depends(require_permission("conversation:write")),
    ) -> ChatResponse:
        if not auth.organization_id:
            raise HTTPException(status_code=400, detail="Organization context required")
        c: AppContainer = request.app.state.container
        thread_id = payload.thread_id or str(uuid.uuid4())
        customer_id = int(payload.customer_id) if payload.customer_id is not None else None
        try:
            out = c.orchestrator.run_turn(
                organization_id=auth.organization_id,
                thread_id=thread_id,
                message=payload.message,
                customer_id=customer_id,
                channel=payload.channel,
            )
        except (PermissionError, LLMProviderUnavailableError) as exc:
            if isinstance(exc, LLMProviderUnavailableError):
                raise
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Chat processing failed")
            raise HTTPException(status_code=500, detail="Chat processing failed") from exc

        pa = out.get("pending_approval")
        return ChatResponse(
            thread_id=out["thread_id"],
            conversation_id=out.get("conversation_id"),
            reply=out["reply"],
            escalated=out.get("escalated", False),
            pending_approval=PendingApproval(**pa) if pa else None,
            agents_invoked=out.get("agents_invoked", []),
            quality_score=out.get("quality_score"),
        )

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(organizations_router)
    application.include_router(conversations_router)
    application.include_router(customers_router)
    application.include_router(agents_kb_router)
    application.include_router(operations_router)
    application.include_router(ai_router)

    if STATIC_DIR.exists():
        application.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="webui")

    return application


app = create_app()
