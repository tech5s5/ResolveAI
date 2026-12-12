from __future__ import annotations

import logging
from contextlib import ExitStack

from langgraph.checkpoint.sqlite import SqliteSaver

from resolveai.agent.graph import AgentDeps, build_agent_graph
from resolveai.config import EnvironmentSettings, ResolveAIConfig
from resolveai.llm.client import LLMClient
from resolveai.orders.client import OrdersClient
from resolveai.orders.db import build_session_factory
from resolveai.orders.seed import seed_database
from resolveai.retrieval.pipeline import RetrievalService

logger = logging.getLogger(__name__)


class AgentRuntime:
    """Owns the long-lived resources the agent needs (DB session factory,
    retrieval service, LLM client, checkpointer) and exposes the compiled
    LangGraph app."""

    def __init__(
        self,
        config: ResolveAIConfig,
        settings: EnvironmentSettings,
        retrieval_service: RetrievalService | None = None,
        session_factory=None,
        llm_client: LLMClient | None = None,
        *,
        seed_demo_orders: bool = True,
    ):
        self.config = config
        self._exit_stack = ExitStack()

        self.session_factory = session_factory or build_session_factory(config.paths.orders_db)
        if seed_demo_orders:
            seed_database(self.session_factory, config)
        self.orders_client = OrdersClient(
            session_factory=self.session_factory,
            failure_rate=config.orders_seed.failure_injection_rate,
            approval_timeout_hours=config.agent.approval_timeout_hours,
        )
        self.retrieval_service = retrieval_service or RetrievalService(config)
        self.llm_client = llm_client or LLMClient(config, settings)

        config.paths.checkpoints_db.parent.mkdir(parents=True, exist_ok=True)
        checkpointer_cm = SqliteSaver.from_conn_string(str(config.paths.checkpoints_db))
        self.checkpointer = self._exit_stack.enter_context(checkpointer_cm)

        deps = AgentDeps(
            llm_client=self.llm_client,
            orders_client=self.orders_client,
            retrieval_service=self.retrieval_service,
            config=config,
        )
        self.graph = build_agent_graph(deps, self.checkpointer)

    def close(self) -> None:
        self._exit_stack.close()
