from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from jsonschema import ValidationError
from jsonschema import validate as jsonschema_validate
from sqlalchemy.orm import Session, sessionmaker

from resolveai.config import EnvironmentSettings
from resolveai.db.models import Approval, ToolExecutionLog, ToolIntegration
from resolveai.db.seed_rbac import role_has_permission
from resolveai.db.session import set_tenant_context
from resolveai.utils.crypto import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

# Security guard: explicitly forbid arbitrary shell execution or raw SQL tools via MCP
FORBIDDEN_TOOL_NAMES = {
    "exec",
    "shell",
    "bash",
    "powershell",
    "cmd",
    "run_command",
    "raw_sql",
    "execute_sql",
    "drop_table",
}


class MCPSecurityError(Exception):
    pass


class MCPValidationError(Exception):
    pass


class MCPApprovalRequiredError(Exception):
    def __init__(self, approval: Approval):
        super().__init__(f"Tool execution requires human approval ({approval.id})")
        self.approval = approval


class MCPGateway:
    """Permission-controlled MCP client gateway with schema validation, secrets encryption, and approval gating."""

    def __init__(self, session_factory: sessionmaker[Session], settings: EnvironmentSettings):
        self.session_factory = session_factory
        self.settings = settings

    @property
    def _secret_key(self) -> str:
        return self.settings.encryption_key or self.settings.jwt_secret_key

    def register_integration(
        self,
        *,
        organization_id: str,
        name: str,
        connector_type: str,
        endpoint_url: str,
        auth_config: dict[str, Any],
        tools_schema: list[dict[str, Any]],
        allowed_roles: list[str],
        requires_approval_tools: list[str],
        timeout_seconds: int = 15,
        max_retries: int = 2,
    ) -> ToolIntegration:
        # Validate schemas don't register forbidden arbitrary command/SQL tools
        for tool in tools_schema:
            tname = str(tool.get("name", "")).lower().strip()
            if tname in FORBIDDEN_TOOL_NAMES or "raw_sql" in tname or "shell" in tname:
                raise MCPSecurityError(f"Tool '{tname}' is prohibited by ResolveAI security policy")

        encrypted_auth = encrypt_secret(json.dumps(auth_config), self._secret_key)
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            integration = ToolIntegration(
                organization_id=organization_id,
                name=name,
                connector_type=connector_type,
                endpoint_url=endpoint_url,
                auth_config_encrypted=encrypted_auth,
                tools_schema_json=json.dumps(tools_schema),
                allowed_roles_json=json.dumps(allowed_roles),
                requires_approval_tools_json=json.dumps(requires_approval_tools),
                timeout_seconds=timeout_seconds,
                max_retries=max_retries,
                enabled=True,
            )
            session.add(integration)
            session.flush()
            session.commit()
            return integration

    def discover_tools(self, *, organization_id: str, integration_id: str) -> list[dict[str, Any]]:
        """Discover tools via MCP JSON-RPC `tools/list` if endpoint configured, else return stored schema."""
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            integration = session.get(ToolIntegration, integration_id)
            if integration is None or integration.organization_id != organization_id:
                raise ValueError("Integration not found")

            stored_tools = json.loads(integration.tools_schema_json or "[]")
            if integration.connector_type == "mcp_http" and integration.endpoint_url:
                try:
                    auth_cfg = json.loads(decrypt_secret(integration.auth_config_encrypted, self._secret_key) or "{}")
                    headers = {"Content-Type": "application/json"}
                    if auth_cfg.get("bearer_token"):
                        headers["Authorization"] = f"Bearer {auth_cfg['bearer_token']}"
                    elif auth_cfg.get("api_key"):
                        headers["X-API-Key"] = str(auth_cfg["api_key"])
                    resp = httpx.post(
                        integration.endpoint_url,
                        json={"jsonrpc": "2.0", "id": "discover", "method": "tools/list", "params": {}},
                        headers=headers,
                        timeout=integration.timeout_seconds,
                    )
                    if resp.status_code == 200:
                        body = resp.json()
                        discovered = (body.get("result") or {}).get("tools")
                        if isinstance(discovered, list):
                            safe_tools = [
                                t
                                for t in discovered
                                if str(t.get("name", "")).lower() not in FORBIDDEN_TOOL_NAMES
                            ]
                            integration.tools_schema_json = json.dumps(safe_tools)
                            session.commit()
                            return safe_tools
                except Exception:
                    logger.warning("Live MCP discovery failed for %s; using cached schema", integration.id, exc_info=True)
            return stored_tools

    def execute_tool(
        self,
        *,
        organization_id: str,
        integration_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        actor_role: str,
        thread_id: str,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        lower_name = tool_name.lower().strip()
        if lower_name in FORBIDDEN_TOOL_NAMES or "raw_sql" in lower_name or "shell" in lower_name:
            raise MCPSecurityError(f"Execution of prohibited tool '{tool_name}' blocked")

        start = time.perf_counter()
        with self.session_factory() as session:
            set_tenant_context(session, organization_id)
            integration = session.get(ToolIntegration, integration_id)
            if integration is None or integration.organization_id != organization_id:
                raise ValueError("Tool integration not found in organization")
            if not integration.enabled:
                raise MCPSecurityError("Integration is disabled")

            allowed_roles = json.loads(integration.allowed_roles_json or "[]")
            if actor_role not in allowed_roles and actor_role != "super_admin" and not role_has_permission(actor_role, "integration:manage"):
                raise MCPSecurityError(f"Role '{actor_role}' is not permitted to invoke tools on '{integration.name}'")

            tools = json.loads(integration.tools_schema_json or "[]")
            tool_def = next((t for t in tools if t.get("name") == tool_name), None)
            if tool_def is None:
                raise MCPValidationError(f"Tool '{tool_name}' is not registered on integration '{integration.name}'")

            # Strict JSON-schema validation
            input_schema = tool_def.get("inputSchema") or tool_def.get("parameters")
            if input_schema:
                try:
                    jsonschema_validate(instance=arguments, schema=input_schema)
                except ValidationError as exc:
                    raise MCPValidationError(f"Invalid arguments for tool '{tool_name}': {exc.message}") from exc

            # Check sensitive-tool approval requirement
            requires_approval_list = json.loads(integration.requires_approval_tools_json or "[]")
            needs_approval = tool_name in requires_approval_list or bool(tool_def.get("requires_approval"))
            if needs_approval:
                approved = False
                if approval_id:
                    appr = session.get(Approval, approval_id)
                    if appr and appr.organization_id == organization_id and appr.status == "approved":
                        approved = True
                if not approved:
                    idem_key = hashlib.sha256(
                        f"mcp:{organization_id}:{integration_id}:{thread_id}:{tool_name}:{json.dumps(arguments, sort_keys=True)}".encode()
                    ).hexdigest()[:64]
                    existing_appr = session.query(Approval).filter_by(idempotency_key=idem_key).first()
                    if existing_appr is None:
                        existing_appr = Approval(
                            organization_id=organization_id,
                            thread_id=thread_id,
                            integration_id=integration_id,
                            action_type="mcp_tool",
                            tool_name=tool_name,
                            idempotency_key=idem_key,
                            payload_json=json.dumps({"integration_id": integration_id, "tool_name": tool_name, "arguments": arguments}),
                            reason=f"MCP tool invocation: {tool_name}",
                            amount=float(arguments.get("amount", 0.0) or 0.0),
                            status="pending",
                            expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
                        )
                        session.add(existing_appr)
                        session.flush()
                        session.commit()
                    elif existing_appr.status == "approved":
                        approved = True

                    if not approved:
                        raise MCPApprovalRequiredError(existing_appr)

            # Execute HTTP/MCP call with retries & timeout
            auth_cfg = json.loads(decrypt_secret(integration.auth_config_encrypted, self._secret_key) or "{}")
            headers = {"Content-Type": "application/json"}
            if auth_cfg.get("bearer_token"):
                headers["Authorization"] = f"Bearer {auth_cfg['bearer_token']}"
            elif auth_cfg.get("api_key"):
                headers["X-API-Key"] = str(auth_cfg["api_key"])

            result_payload: dict[str, Any] = {}
            status = "success"
            error_msg: str | None = None

            if integration.endpoint_url:
                attempts = max(1, integration.max_retries + 1)
                last_exc: Exception | None = None
                for _ in range(attempts):
                    try:
                        resp = httpx.post(
                            integration.endpoint_url,
                            json={
                                "jsonrpc": "2.0",
                                "id": f"call-{int(time.time() * 1000)}",
                                "method": "tools/call",
                                "params": {"name": tool_name, "arguments": arguments},
                            },
                            headers=headers,
                            timeout=integration.timeout_seconds,
                        )
                        resp.raise_for_status()
                        body = resp.json()
                        result_payload = body.get("result", body)
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                if last_exc is not None:
                    status = "failed"
                    error_msg = str(last_exc)
            else:
                # Local declarative/sandboxed connector mode (when no external URL is attached)
                result_payload = {
                    "connector": integration.connector_type,
                    "tool": tool_name,
                    "arguments": arguments,
                    "status": "executed_sandboxed",
                }

            latency_ms = (time.perf_counter() - start) * 1000
            log_entry = ToolExecutionLog(
                organization_id=organization_id,
                integration_id=integration_id,
                thread_id=thread_id,
                tool_name=tool_name,
                arguments_json=json.dumps(arguments),
                result_json=json.dumps(result_payload),
                status=status,
                latency_ms=latency_ms,
                error_message=error_msg,
                approval_request_id=approval_id,
            )
            session.add(log_entry)
            session.commit()

            if status == "failed":
                raise RuntimeError(f"MCP tool execution failed: {error_msg}")

            return {
                "execution_id": log_entry.id,
                "tool_name": tool_name,
                "status": status,
                "latency_ms": round(latency_ms, 2),
                "result": result_payload,
            }
