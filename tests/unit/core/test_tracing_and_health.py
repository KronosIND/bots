"""Request tracing and the service health gate."""

import json
import logging

import pytest

from core import service_health, tracing
from core.service_health import ServiceHealth, ServiceRegistry
from core.tracing import SpanStatus, Tracer


@pytest.fixture
def tracer():
    tracing.current_trace_id.set(None)
    tracing.current_span_id.set(None)
    yield Tracer("test")
    tracing.current_trace_id.set(None)
    tracing.current_span_id.set(None)


class TestTracer:
    def finished(self, caplog):
        lines = [r.message for r in caplog.records if r.message.startswith("TRACE_JSON: ")]
        return json.loads(lines[-1][len("TRACE_JSON: "):])

    def test_trace_is_logged_with_its_spans(self, tracer, caplog):
        caplog.set_level(logging.INFO, logger="core.tracing")
        tracer.start_trace("message", {"user_id": 1})
        child = tracer.start_span("draw", "image_gen")
        tracer.add_event("started", {"n": 1})
        tracer.add_attribute("size", 5)
        tracer.end_span(child, SpanStatus.ERROR, "no backend")
        assert tracing.current_span_id.get() != child
        tracer.end_trace()

        trace = self.finished(caplog)
        root, draw = trace["spans"]
        assert (root["status"], root["attributes"]) == ("cancelled", {"user_id": 1})
        assert (draw["parent_id"], draw["error"], draw["attributes"]) == (
            root["span_id"], "no backend", {"size": 5})
        assert draw["events"][0]["name"] == "started"
        assert draw["duration_ms"] >= 0
        assert tracer._active_traces == {} and tracer._active_spans == {}
        assert tracing.current_trace_id.get() is None

    def test_nothing_happens_without_a_span(self, tracer):
        tracer.end_span()
        tracer.end_trace()
        tracer.add_event("x")
        tracer.add_attribute("x", 1)
        assert tracer._active_spans == {}

    async def test_traced_async_method(self, tracer, caplog):
        caplog.set_level(logging.INFO, logger="core.tracing")

        @tracer.trace_method("svc")
        async def work(user_id, other=None):
            if other:
                raise ValueError("bad")
            return user_id * 2

        tracer.start_trace("t")
        root = tracing.current_span_id.get()
        assert await work(4) == 8
        with pytest.raises(ValueError):
            await work(4, other=1)
        assert tracing.current_span_id.get() == root
        tracer.end_trace()
        _, good, bad = self.finished(caplog)["spans"]
        assert (good["name"], good["status"], good["attributes"]) == ("work", "success", {"user_id": "4"})
        assert (bad["status"], bad["error"]) == ("error", "bad")

    def test_traced_plain_method(self, tracer, caplog):
        caplog.set_level(logging.INFO, logger="core.tracing")

        @tracer.trace_method("svc", name="named")
        def work(fail):
            if fail:
                raise ValueError("bad")
            return "ok"

        tracer.start_trace("t")
        assert work(False) == "ok"
        with pytest.raises(ValueError):
            work(True)
        tracer.end_trace()
        assert [s["status"] for s in self.finished(caplog)["spans"][1:]] == ["success", "error"]


class TestServiceHealth:
    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(service_health.time, "time", lambda: now[0])
        return now

    def test_goes_down_and_comes_back(self, clock):
        service = ServiceHealth("svc", failure_threshold=2, cooldown_seconds=30)
        service.mark_failure()
        assert service.is_available and service.wait_seconds() == 0
        service.mark_failure("refused")
        assert not service.is_available
        clock[0] += 10
        assert service.wait_seconds() == 20
        assert service.status_summary() == "svc: UNAVAILABLE (retry in 20s, 2 failures)"
        clock[0] += 20
        assert service.is_available and service.status_summary() == "svc: OK"

    def test_success_resets_the_count(self, clock):
        service = ServiceHealth("svc", failure_threshold=1)
        service.mark_failure()
        service.mark_success()
        assert service.is_available and service._failure_count == 0

    def test_registry(self):
        assert ServiceRegistry.get("a") is ServiceRegistry.get("a", failure_threshold=9)
        ServiceRegistry.get("b")
        assert ServiceRegistry.all_statuses() == ["a: OK", "b: OK"]
