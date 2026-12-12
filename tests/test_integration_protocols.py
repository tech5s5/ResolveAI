from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

from resolveai.config import EnvironmentSettings, load_config
from resolveai.llm.client import LLMClient
from tests.enterprise_fixtures import auth_headers, build_test_app, register_org


class _MockMCPServerHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body.get("method")
        if method == "tools/list":
            res = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {
                    "tools": [
                        {
                            "name": "lookup_shipment",
                            "description": "Fetch carrier tracking",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"tracking_id": {"type": "string"}},
                                "required": ["tracking_id"],
                            },
                        }
                    ]
                },
            }
        elif method == "tools/call":
            args = (body.get("params") or {}).get("arguments") or {}
            res = {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"tracking_id": args.get("tracking_id"), "carrier": "DHL", "status": "in_transit"},
            }
        else:
            res = {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": -32601, "message": "Method not found"}}

        encoded = json.dumps(res).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):  # noqa: A002
        pass


def test_mcp_live_jsonrpc_discovery_and_execution(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockMCPServerHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        client, _container, _llm = build_test_app(tmp_path)
        org = register_org(client, "MCP Live Co", "admin@mcplive.com")
        hdr = auth_headers(org["access_token"])

        reg = client.post(
            "/api/v1/integrations",
            json={
                "name": "Carrier MCP",
                "connector_type": "mcp_http",
                "endpoint_url": f"http://127.0.0.1:{port}/rpc",
                "auth_config": {"api_key": "secret-carrier-key"},
                "tools_schema": [],
            },
            headers=hdr,
        )
        assert reg.status_code == 201
        int_id = reg.json()["id"]

        # Discover tools from live HTTP JSON-RPC MCP server
        disc = client.post(f"/api/v1/integrations/{int_id}/discover", headers=hdr)
        assert disc.status_code == 200
        assert disc.json()["tools"][0]["name"] == "lookup_shipment"

        # Invalid schema rejected (422)
        bad_call = client.post(
            f"/api/v1/integrations/{int_id}/execute",
            json={"tool_name": "lookup_shipment", "arguments": {}},
            headers=hdr,
        )
        assert bad_call.status_code == 422

        # Valid call executes over HTTP JSON-RPC
        ok_call = client.post(
            f"/api/v1/integrations/{int_id}/execute",
            json={"tool_name": "lookup_shipment", "arguments": {"tracking_id": "TRK-7788"}},
            headers=hdr,
        )
        assert ok_call.status_code == 200
        assert ok_call.json()["result"]["carrier"] == "DHL"
        assert ok_call.json()["result"]["status"] == "in_transit"
    finally:
        server.shutdown()
        server.server_close()


def test_groq_to_gemini_failover_and_sse_stream(tmp_path):
    cfg = load_config()
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"llm_cache": tmp_path / "cache.json"})})
    settings = EnvironmentSettings(groq_api_key="fake-groq", gemini_api_key="fake-gemini")
    llm_cli = LLMClient(cfg, settings)

    # Simulate Groq outage / rate limit, Gemini succeeds
    llm_cli._groq = MagicMock()
    llm_cli._groq.chat.completions.create.side_effect = RuntimeError("Groq 429 rate limit")
    gemini_resp = MagicMock()
    gemini_resp.text = "Fallback Gemini response"
    gemini_resp.usage_metadata = MagicMock(prompt_token_count=10, candidates_token_count=5)
    llm_cli._gemini = MagicMock()
    llm_cli._gemini.models.generate_content.return_value = gemini_resp

    out = llm_cli.complete("sys", "user", use_cache=False)
    assert out == "Fallback Gemini response"
    assert len(llm_cli.failover_events) == 1
    assert llm_cli.failover_events[0].from_model == cfg.agent.brain_model
    assert llm_cli.failover_events[0].to_model == cfg.agent.fallback_model

    # Verify SSE endpoint emits retry directive + pulse event and supports reconnection
    client, _container, _llm = build_test_app(tmp_path)
    org = register_org(client, "SSE Corp", "admin@sse.com")
    with client.stream("GET", f"/api/v1/events/stream?token={org['access_token']}&max_events=1") as stream_resp:
        assert stream_resp.status_code == 200
        body = stream_resp.read().decode("utf-8")
        assert "retry: 3000" in body
        assert "event: pulse" in body
        assert "pending_approvals" in body
