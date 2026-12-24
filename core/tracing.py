"""
OpenTelemetry-based Tracing System for Jennifer Bot.
Provides comprehensive tracing and observability for all bot operations.
"""

import contextvars
import functools
import inspect
import logging
import os
from collections.abc import Callable
from enum import Enum
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)
from opentelemetry.trace import Status, StatusCode

logger = logging.getLogger(__name__)


class SpanStatus(Enum):
    """Span execution status (mapping to OpenTelemetry StatusCode)."""
    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"


# Initialize OpenTelemetry
def _initialize_otel(service_name: str = "jennifer"):
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    # Check for OTLP exporter endpoint
    otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if otlp_endpoint:
        logger.info(f"Configuring OTLP exporter to {otlp_endpoint}")
        otlp_exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
        provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
    else:
        # Fallback to console for debugging if enabled
        if os.getenv("ENABLE_CONSOLE_SPAN_LOGGING", "false").lower() == "true":
            logger.debug("Configuring console span exporter")
            provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))

    trace.set_tracer_provider(provider)


_initialize_otel()
otel_tracer = trace.get_tracer("jennifer")


class Tracer:
    """Wrapper around OpenTelemetry Tracer to maintain compatibility with legacy Tracer API."""

    def __init__(self, service_name: str = "jennifer"):
        self.service_name = service_name
        self._otel_tracer = otel_tracer
        # Active spans keyed by hex span id; safe to share across concurrent tasks
        self._spans: dict[str, trace.Span] = {}
        # Spans started by the current task, most recent last (for implicit targets)
        self._task_spans: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
            "jennifer_task_spans", default=()
        )
        # Root trace id -> span ids started under it
        self._trace_spans: dict[str, list[str]] = {}

    @staticmethod
    def _span_hex(span: trace.Span) -> str:
        return format(span.get_span_context().span_id, '016x')

    def _register(self, span: trace.Span) -> str:
        span_id = self._span_hex(span)
        self._spans[span_id] = span
        self._task_spans.set(self._task_spans.get() + (span_id,))
        return span_id

    def _current_span_id(self) -> str | None:
        for span_id in reversed(self._task_spans.get()):
            if span_id in self._spans:
                return span_id
        return None

    def _resolve(self, span_id: str | None) -> trace.Span | None:
        if span_id is None:
            span_id = self._current_span_id()
        if span_id is None:
            return None
        return self._spans.get(span_id)

    def start_trace(self, name: str, attributes: dict | None = None) -> str:
        """Start a new trace (root span)."""
        span = self._otel_tracer.start_span(name, attributes=attributes)
        span_id = self._register(span)
        trace_id = format(span.get_span_context().trace_id, '032x')
        self._trace_spans.setdefault(trace_id, []).append(span_id)
        logger.info(f"[TRACE:{trace_id[:8]}] Started trace: {name}")
        return trace_id

    def start_span(self, name: str, service: str,
                   trace_id: str | None = None,
                   parent_id: str | None = None,
                   attributes: dict | None = None) -> str:
        """Start a new span, parented to ``parent_id`` when it is still active."""
        attrs = dict(attributes or {})
        attrs["service.name"] = service

        context = None
        parent = self._spans.get(parent_id) if parent_id else None
        if parent is not None:
            context = trace.set_span_in_context(parent)

        span = self._otel_tracer.start_span(name, context=context, attributes=attrs)
        span_id = self._register(span)
        if trace_id:
            self._trace_spans.setdefault(trace_id, []).append(span_id)

        logger.debug(f"[SPAN:{span_id[:8]}] Started: {name} ({service})")
        return span_id

    def end_span(self, span_id: str | None = None,
                 status: SpanStatus = SpanStatus.SUCCESS,
                 error: str | None = None):
        """End the span identified by ``span_id``.

        If ``span_id`` is None, the most recent span started by the current
        task is ended. Unknown or already-ended ids are ignored.
        """
        if span_id is None:
            span_id = self._current_span_id()
        if span_id is None:
            return
        task_spans = self._task_spans.get()
        if span_id in task_spans:
            self._task_spans.set(tuple(s for s in task_spans if s != span_id))
        span = self._spans.pop(span_id, None)
        if span is None:
            return

        if status == SpanStatus.ERROR:
            span.set_status(Status(StatusCode.ERROR, description=error or "Unknown error"))
            if error:
                span.record_exception(Exception(error))
        else:
            span.set_status(Status(StatusCode.OK))

        span.end()
        logger.debug(f"[SPAN:{span_id[:8]}] Ended: {span.name} ({status.value})")

    def end_trace(self, trace_id: str | None = None):
        """End remaining spans of a trace (or all spans started by this task)."""
        if trace_id is not None:
            span_ids = self._trace_spans.pop(trace_id, [])
        else:
            span_ids = list(self._task_spans.get())
            for tid, ids in list(self._trace_spans.items()):
                if any(sid in span_ids for sid in ids):
                    self._trace_spans.pop(tid, None)
                    span_ids.extend(ids)
        for span_id in reversed(span_ids):
            self.end_span(span_id)

    def add_event(self, name: str, attributes: dict | None = None,
                  span_id: str | None = None):
        """Add an event to the given span, or the current task's latest span."""
        span = self._resolve(span_id)
        if span is not None:
            span.add_event(name, attributes=attributes or {})

    def add_attribute(self, key: str, value: Any, span_id: str | None = None):
        """Add an attribute to the given span, or the current task's latest span."""
        span = self._resolve(span_id)
        if span is not None:
            span.set_attribute(key, value)

    def trace_method(self, service: str, name: str | None = None):
        """Decorator to trace a method."""
        def decorator(func: Callable) -> Callable:
            span_name = name or func.__name__

            @functools.wraps(func)
            async def async_wrapper(*args, **kwargs):
                with self._otel_tracer.start_as_current_span(span_name) as span:
                    span.set_attribute("service.name", service)
                    try:
                        # Extract useful attributes from args
                        sig = inspect.signature(func)
                        bound = sig.bind(*args, **kwargs)
                        bound.apply_defaults()

                        for param_name, value in bound.arguments.items():
                            if param_name in ['user_id', 'message', 'command']:
                                span.set_attribute(param_name, str(value)[:100])

                        return await func(*args, **kwargs)
                    except Exception as e:
                        span.set_status(Status(StatusCode.ERROR, description=str(e)))
                        span.record_exception(e)
                        raise

            @functools.wraps(func)
            def sync_wrapper(*args, **kwargs):
                with self._otel_tracer.start_as_current_span(span_name) as span:
                    span.set_attribute("service.name", service)
                    try:
                        return func(*args, **kwargs)
                    except Exception as e:
                        span.set_status(Status(StatusCode.ERROR, description=str(e)))
                        span.record_exception(e)
                        raise

            return async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper
        return decorator


# Global tracer instance
tracer = Tracer()


def get_tracer() -> Tracer:
    """Get the global tracer instance."""
    return tracer
