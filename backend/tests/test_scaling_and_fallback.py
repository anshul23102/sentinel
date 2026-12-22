"""Several workers, one session: events cross workers and stay in order. And the
AI layer still explains an incident when the model cannot be reached."""
import asyncio

import pytest

import ai_agent
import main
import state


class Socket:
    def __init__(self):
        self.got = []

    async def send_json(self, message):
        self.got.append(message)


@pytest.mark.asyncio
async def test_an_event_published_anywhere_reaches_local_sockets_in_order(sid):
    socket, other = Socket(), Socket()
    main.manager.active[sid] = [socket]
    main.manager.active[sid + "-other"] = [other]
    relay = asyncio.create_task(main.relay_events())
    try:
        for _ in range(50):         # the subscription needs a moment
            if (await state.get_client().pubsub_numsub(state.EVENT_CHANNEL))[0][1] > 0:
                break
            await asyncio.sleep(0.05)
        for n in range(20):
            await state.publish_event(sid, {"type": "logs", "data": n})     # as another worker would
        for _ in range(100):
            if len(socket.got) == 20:
                break
            await asyncio.sleep(0.05)
    finally:
        relay.cancel()
        main.manager.active.pop(sid, None)
        main.manager.active.pop(sid + "-other", None)
    assert [m["data"] for m in socket.got] == list(range(20))
    assert other.got == []


@pytest.mark.asyncio
async def test_without_a_model_the_analysis_is_built_from_measured_facts(sid):
    anomaly = {"id": 5, "detected_at": "2026-01-01T00:00:00", "anomaly_type": "latency_spike", "severity": "critical", "endpoint": "/api/pay",
               "description": "p95 rose from 90ms to 700ms.",
               "root_cause_chain": [{"step": 1, "component": "Latency", "signal": "92% over 180ms", "confidence": 0.9}]}
    logs = [{"endpoint": "/api/pay", "status_code": 503, "latency_ms": 700, "error_message": "pool exhausted"}]
    result = await ai_agent.analyze_anomaly(sid, anomaly, logs)
    assert result["anomaly_id"] == 5 and "no AI" in result["model"]
    for fact in ("p95 rose from 90ms to 700ms.", "92% over 180ms", "pool exhausted"):
        assert fact in result["analysis"]


def test_the_model_is_told_whether_the_data_is_real():
    assert "real service" in ai_agent._source_note("live-shop")
    assert "simulated" in ai_agent._source_note("demo")
