"""Which endpoint calls which, worked out from traces that arrive in pieces."""
import re
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

import calls
import main
import otlp
import state

@pytest.fixture
def sid():
    return f"live-{uuid.uuid4()}"     # only real services learn from traces


TRACE = "0af7651916cd43dd8448eb211c80319c"
SERVER, CLIENT = 2, 3


def span(own, parent=None, route=None, kind=SERVER, trace=TRACE):
    attributes = [{"key": "http.route", "value": {"stringValue": route}},
                  {"key": "http.response.status_code", "value": {"intValue": "200"}}] if route else []
    return {"traceId": trace, "spanId": f"{own:016x}", "parentSpanId": f"{parent:016x}" if parent else "", "kind": kind,
            "startTimeUnixNano": "1000000000", "endTimeUnixNano": "1025000000", "attributes": attributes}


def batch(*spans):
    return {"resourceSpans": [{"scopeSpans": [{"spans": list(spans)}]}]}


def found(*spans):
    return calls.find(otlp.read_links(batch(*spans)).get(TRACE, {}))


def test_the_caller_is_found_through_whatever_lies_between():
    assert found(span(1, route="/checkout"), span(2, 1, kind=1), span(3, 2, kind=CLIENT), span(4, 3, "/pay")) == {("/checkout", "/pay")}


def test_only_the_direct_caller_counts():
    chain = [span(1, route="/a"), span(2, 1, "/b"), span(3, 2, "/c")]
    assert found(*chain) == {("/a", "/b"), ("/b", "/c")}


def test_a_proxy_in_front_of_a_service_is_not_a_call_to_itself():
    assert found(span(1, route="/a"), span(2, 1, "/b"), span(3, 2, "/b")) == {("/a", "/b")}


def test_loops_and_missing_parents_end():
    assert found(span(1, 2, "/a"), span(2, 1, kind=CLIENT)) == set()
    assert found(span(4, 9, "/pay")) == set()


@pytest.mark.parametrize("junk", [None, [], {"resourceSpans": [{"scopeSpans": [{"spans": [7, {"traceId": 5}, {"traceId": TRACE, "spanId": "xyz"}]}]}]}])
def test_malformed_ids_are_ignored(junk):
    assert otlp.read_links(junk) == {}


def test_services_that_export_apart_keep_the_same_traces(monkeypatch):
    monkeypatch.setattr(calls, "MAX_SPANS", 20)
    ids = [uuid.uuid4().hex for _ in range(200)]
    one, two = ({t: {side: (None, None)} for t in order} for side, order in (("a", ids), ("b", ids[::-1])))
    assert len(calls.sample(one)) == 20 and calls.sample(one).keys() == calls.sample(two).keys()


async def test_the_practice_shop_has_the_same_calls_on_both_sides():
    source = (Path(__file__).parents[2] / "frontend/src/lib/shop.js").read_text().split("export const CALLS = [")[1].split("\n]")[0]
    assert sorted(map(list, re.findall(r"\['([^']+)', '([^']+)'\]", source))) == await calls.known("demo-1")


async def test_parts_of_a_trace_are_joined_in_any_order(sid):
    parts = [span(4, 3, "/pay"), span(3, 1, kind=CLIENT), span(1, route="/checkout")]
    everything = {"/checkout", "/pay"}
    news = [await calls.learn(sid, otlp.read_links(batch(part)), everything) for part in parts]
    assert news == [False, False, True] and await calls.known(sid) == [["/checkout", "/pay"]]
    assert not await calls.learn(sid, otlp.read_links(batch(*parts)), everything)   # nothing new the second time
    assert await calls.known(sid + "-other") == []


async def test_untracked_endpoints_and_old_connections_are_left_out(sid, monkeypatch):
    pair = otlp.read_links(batch(span(1, route="/a"), span(2, 1, "/b")))
    assert not await calls.learn(sid, pair, {"/a"}) and await calls.known(sid) == []
    assert await calls.learn(sid, pair, {"/a", "/b"})
    later = state.now() + calls.FORGET_SECONDS + 1
    monkeypatch.setattr(state, "now", lambda: later)
    assert await calls.known(sid) == []


async def test_traces_sent_by_two_services_draw_the_map():
    live = f"live-{uuid.uuid4()}"
    headers = {"X-Session-Id": live, "X-Forwarded-For": live}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        try:
            for part in (batch(span(3, 2, "/pay")), batch(span(1, route="/checkout"), span(2, 1, kind=CLIENT))):
                r = await client.post("/v1/traces", headers=headers, json=part)
                assert r.status_code == 200 and r.json() == {}
            assert (await client.get("/api/calls", headers=headers)).json() == [["/checkout", "/pay"]]
        finally:
            await main._cleanup_session(live)
            main.session_manager._sessions.pop(live, None)
