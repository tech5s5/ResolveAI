from __future__ import annotations

from typing import Any

from pydantic import BaseModel, EmailStr, Field

# --- Auth & Multi-tenancy ---


class RegisterOrganizationRequest(BaseModel):
    organization_name: str = Field(min_length=2, max_length=200)
    organization_slug: str | None = None
    full_name: str = Field(min_length=2, max_length=200)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1)
    organization_id: str | None = None


class RefreshTokenRequest(BaseModel):
    refresh_token: str = Field(min_length=10)


class LogoutRequest(BaseModel):
    refresh_token: str | None = None
    revoke_all: bool = False


class SwitchOrganizationRequest(BaseModel):
    organization_id: str


class VerifyEmailRequest(BaseModel):
    token: str


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class InviteMemberRequest(BaseModel):
    email: EmailStr
    role_name: str = Field(default="support_agent")


class AcceptInvitationRequest(BaseModel):
    token: str
    full_name: str = Field(min_length=2, max_length=200)
    password: str = Field(min_length=8, max_length=128)


class UpdateMemberRoleRequest(BaseModel):
    role_name: str


class UpdateOrganizationSettingsRequest(BaseModel):
    name: str | None = None
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    refund_approval_cap: float | None = Field(default=None, ge=0.0)
    monthly_token_limit: int | None = Field(default=None, ge=1000)
    monthly_conversation_limit: int | None = Field(default=None, ge=10)
    settings: dict[str, Any] | None = None


class CreateOrganizationRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    slug: str | None = None
    plan: str = "enterprise"


# --- Conversations, Tickets, Customers & Memory ---


class CreateConversationRequest(BaseModel):
    customer_id: int | None = None
    customer_email: str | None = None
    customer_name: str | None = None
    subject: str = ""
    channel: str = "web"
    message: str | None = None


class SendMessageRequest(BaseModel):
    content: str = Field(min_length=1)
    sender_type: str = "human_agent"


class UpdateConversationRequest(BaseModel):
    status: str | None = None
    assigned_user_id: str | None = None
    human_takeover: bool | None = None
    csat_score: float | None = Field(default=None, ge=1.0, le=5.0)
    csat_comment: str | None = None


class CreateCustomerRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=200)
    phone: str | None = None
    preferences: str | None = None


class CreateMemoryRequest(BaseModel):
    memory_type: str = "fact"
    content: str = Field(min_length=1)
    summary: str | None = None
    importance: float = Field(default=0.7, ge=0.0, le=1.0)


class UpdateMemoryRequest(BaseModel):
    content: str | None = None
    summary: str | None = None
    importance: float | None = Field(default=None, ge=0.0, le=1.0)


# --- AI Agents & Knowledge Base ---


class UpdateAIAgentRequest(BaseModel):
    name: str | None = None
    description: str | None = None
    model_name: str | None = None
    system_prompt: str | None = None
    enabled: bool | None = None
    config: dict[str, Any] | None = None


class CreateKnowledgeBaseRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    description: str = ""


class IngestDocumentRequest(BaseModel):
    knowledge_base_id: str | None = None
    title: str = Field(min_length=1, max_length=300)
    category: str = "general"
    intent: str = "documentation"
    content: str = Field(min_length=5)


# --- MCP Integrations ---


class CreateIntegrationRequest(BaseModel):
    name: str = Field(min_length=2, max_length=150)
    connector_type: str = "mcp_http"
    endpoint_url: str = ""
    auth_config: dict[str, Any] = Field(default_factory=dict)
    tools_schema: list[dict[str, Any]] = Field(default_factory=list)
    allowed_roles: list[str] = Field(default_factory=lambda: ["org_admin", "supervisor", "support_agent"])
    requires_approval_tools: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=15, ge=1, le=120)
    max_retries: int = Field(default=2, ge=0, le=5)


class ExecuteMCPToolRequest(BaseModel):
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    thread_id: str | None = None


# --- Evaluations ---


class CreateEvalDatasetRequest(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    description: str = ""
    items: list[dict[str, Any]] = Field(default_factory=list)


class RunEvalRequest(BaseModel):
    dataset_id: str | None = None
    name: str = "Evaluation Run"
    prompt_version: str = "v1"
    model_name: str | None = None


class ReviewEvalResultRequest(BaseModel):
    human_reviewed: bool = True
    human_notes: str = ""


# --- Voice ---


class VoiceTurnRequest(BaseModel):
    session_id: str | None = None
    transcript_text: str | None = None
    audio_base64: str | None = None
    customer_id: int | None = None
    escalate: bool = False
