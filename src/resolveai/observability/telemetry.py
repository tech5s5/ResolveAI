from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from typing import Any, Iterator

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

logger = logging.getLogger(__name__)

_SENSITIVE_KEYS = ("password", "token", "secret", "api_key", "apikey", "authorization", "ssn", "card")
_EMAIL_RE = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")


def scrub_span_value(key: str, value: Any) -> Any:
    lower_key = key.lower()
    if any(s in lower_key for s in _SENSITIVE_KEYS):
        return "[REDACTED]"
    if isinstance(value, str):
        return _EMAIL_RE.sub("[REDACTED_EMAIL]", value)
    return value


class PIIScrubbingSpanProcessor(SpanProcessor):
    """Ensures no secrets, tokens, or raw customer email PII are exported in OTel spans."""

    def on_start(self, span, parent_context=None) -> None:  # noqa: ANN001
        if span.attributes:
            for k, v in list(span.attributes.items()):
                cleaned = scrub_span_value(k, v)
                if cleaned != v:
                    span.set_attribute(k, cleaned)


class TelemetryManager:
    def __init__(self, service_name: str = "resolveai-api", otlp_endpoint: str | None = None, enabled: bool = True):
        self.enabled = enabled
        self.service_name = service_name
        self.otlp_endpoint = otlp_endpoint
        self.recent_spans: list[dict[str, Any]] = []
        self._provider: TracerProvider | None = None

        if enabled:
            resource = Resource.create({"service.name": service_name})
            provider = TracerProvider(resource=resource)
            provider.add_span_processor(PIIScrubbingSpanProcessor())
            if otlp_endpoint:
                try:
                    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

                    exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
                    provider.add_span_processor(BatchSpanProcessor(exporter))
                    logger.info("Configured OTLP HTTP trace exporter -> %s", otlp_endpoint)
                except Exception:
                    logger.warning("Failed to configure OTLP exporter; continuing with local tracer", exc_info=True)
            self._provider = provider
            trace.set_tracer_provider(provider)

        self.tracer = trace.get_tracer(service_name)

    @contextmanager
    def span(self, name: str, attributes: dict[str, Any] | None = None) -> Iterator[Any]:
        safe_attrs = {k: scrub_span_value(k, v) for k, v in (attributes or {}).items()}
        with self.tracer.start_as_current_span(name, attributes=safe_attrs) as sp:
            yield sp
            ctx = sp.get_span_context()
            self.recent_spans.append(
                {
                    "name": name,
                    "trace_id": format(ctx.trace_id, "032x") if ctx else "",
                    "attributes": safe_attrs,
                }
            )
            if len(self.recent_spans) > 200:
                self.recent_spans = self.recent_spans[-200:]

    def instrument_fastapi(self, app: Any) -> None:
        if not self.enabled:
            return
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app)
        except Exception:
            logger.debug("FastAPI OTel instrumentation skipped", exc_info=True)
