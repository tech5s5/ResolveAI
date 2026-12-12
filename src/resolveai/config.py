from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppConfig(BaseModel):
    name: str = "ResolveAI"
    full_name: str = "ResolveAI Enterprise Agent Platform"
    tagline: str = "Don't just answer. Resolve."
    environment: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"


class PathConfig(BaseModel):
    raw_data: Path = Path("data/raw/bitext_support.csv")
    processed_chunks: Path = Path("data/processed/chunks.jsonl")
    evaluation_dataset: Path = Path("data/processed/eval_dataset.jsonl")
    vectorstore_dir: Path = Path("data/vectorstore/resolveai")
    orders_db: Path = Path("data/resolveai.db")
    checkpoints_db: Path = Path("data/checkpoints.db")
    llm_cache: Path = Path("data/llm_cache.json")


class ModelConfig(BaseModel):
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    reranker_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    llm_model: str = "openai/gpt-oss-20b"


class ChunkingConfig(BaseModel):
    chunk_size: int = 300
    chunk_overlap: int = 50


class RetrievalConfig(BaseModel):
    semantic_top_k: int = 12
    bm25_top_k: int = 12
    final_top_k: int = 6
    rerank_top_k: int = 8
    rrf_k: int = 60


class GenerationConfig(BaseModel):
    temperature: float = 0.1
    max_tokens: int = 700
    request_timeout_seconds: int = 45


class EvaluationConfig(BaseModel):
    sample_size: int = Field(default=30, ge=1, le=500)
    random_seed: int = 42


class OrdersSeedConfig(BaseModel):
    customer_count: int = 50
    order_count: int = 200
    failure_injection_rate: float = 0.05
    random_seed: int = 7


class AgentConfig(BaseModel):
    brain_model: str = "openai/gpt-oss-120b"
    fallback_model: str = "gemini-3.5-flash-lite"
    max_tool_iterations: int = 4
    refund_approval_cap: float = 200.0
    approval_timeout_hours: int = 24
    max_consecutive_failures: int = 2
    max_graph_steps: int = 12


class SecurityConfig(BaseModel):
    rate_limit_per_minute: int = 120
    auth_rate_limit_per_minute: int = 20
    memory_retention_days: int = 365


class ResolveAIConfig(BaseModel):
    app: AppConfig = AppConfig()
    paths: PathConfig = PathConfig()
    models: ModelConfig = ModelConfig()
    chunking: ChunkingConfig = ChunkingConfig()
    retrieval: RetrievalConfig = RetrievalConfig()
    generation: GenerationConfig = GenerationConfig()
    evaluation: EvaluationConfig = EvaluationConfig()
    orders_seed: OrdersSeedConfig = OrdersSeedConfig()
    agent: AgentConfig = AgentConfig()
    security: SecurityConfig = SecurityConfig()


# Backward compatibility alias
SupportMindConfig = ResolveAIConfig


class EnvironmentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    resolveai_config_path: str | None = None
    supportmind_config_path: str | None = None
    resolveai_env: str = "development"
    log_level: str = "INFO"
    port: int = 8000
    cors_origins: str = "http://localhost:8000,http://127.0.0.1:8000"

    # Database & Cache
    database_url: str = "sqlite:///data/resolveai.db"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    redis_url: str | None = None

    # Security & Auth
    jwt_secret_key: str = "resolveai-dev-secret-change-in-production-32bytes"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 14
    encryption_key: str | None = None

    # LLM Providers
    groq_api_key: str | None = None
    groq_eval_api_key: str | None = None
    gemini_api_key: str | None = None
    groq_base_url: str | None = None

    # WhatsApp Business Platform
    whatsapp_api_version: str = "v21.0"
    whatsapp_verify_token: str | None = None
    whatsapp_app_secret: str | None = None
    whatsapp_access_token: str | None = None
    whatsapp_phone_number_id: str | None = None

    # OpenTelemetry
    otel_enabled: bool = True
    otel_service_name: str = "resolveai-api"
    otel_exporter_otlp_endpoint: str | None = None

    # Voice / Speech
    speech_provider: str = "mock"
    openai_api_key: str | None = None

    def for_eval(self) -> "EnvironmentSettings":
        """Return a settings copy pointing Groq calls at GROQ_EVAL_API_KEY when set."""
        return self.model_copy(update={"groq_api_key": self.groq_eval_api_key or self.groq_api_key})

    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


def _resolve_config_file(config_path: str | None, env: EnvironmentSettings) -> Path:
    candidates = [
        config_path,
        env.resolveai_config_path,
        os.environ.get("RESOLVEAI_CONFIG_PATH"),
        env.supportmind_config_path,
        os.environ.get("SUPPORTMIND_CONFIG_PATH"),
        "config/resolveai.yaml",
        "config/supportmind.yaml",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return Path(candidate)
    return Path("config/resolveai.yaml")


def load_config(config_path: str | None = None) -> ResolveAIConfig:
    env = EnvironmentSettings()
    path = _resolve_config_file(config_path, env)
    if path.exists():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        config = ResolveAIConfig.model_validate(raw)
    else:
        config = ResolveAIConfig()

    for field_name, value in config.paths:
        resolved = Path(value)
        if not resolved.is_absolute():
            resolved = Path.cwd() / resolved
        setattr(config.paths, field_name, resolved)

    return config


def load_settings() -> EnvironmentSettings:
    return EnvironmentSettings()
