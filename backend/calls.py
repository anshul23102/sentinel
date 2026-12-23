"""Works out which endpoint calls which, from OpenTelemetry traces.

A request a service answers names its parent, and following parents upwards
leads to the request that caused it, usually in another service. Each service
exports its own part of a trace, in any order and to any worker, so the parts
are collected in Redis for a short while and read again whenever one arrives.
"""
import json
import zlib

import state
from log_generator import CALLS as SHOP_CALLS
from session_manager import is_live_session

TRACE_SECONDS  = 120        # how long to wait for the other parts of a trace
MAX_SPANS      = 2000       # kept per batch; connections repeat, so a sample finds them
MAX_HOPS       = 50
MAX_CALLS      = 500        # per session
FORGET_SECONDS = 7 * 86400  # a connection not used for a week is gone

# trace id -> {span id: (parent span id or None, route or None)}
Traces = dict[str, dict[str, tuple[str | None, str | None]]]


def _key(sid: str) -> str:
    return state._k(sid, "calls")


def follow(links: dict[str, set[str]], start: str) -> set[str]:
    """Everything reachable from `start`, without `start` itself."""
    seen, queue = set(), [start]
    while queue:
        for name in links.get(queue.pop(), ()):
            if name not in seen:
                seen.add(name)
                queue.append(name)
    return seen - {start}


def find(spans: dict[str, tuple[str | None, str | None]]) -> set[tuple[str, str]]:
    """(caller, called) for every request in one trace whose cause is known.
    Spans without a route, such as the outgoing request itself, are passed through."""
    found = set()
    for parent, route in spans.values():
        if route is None:
            continue
        for _ in range(MAX_HOPS):
            if parent not in spans:
                break
            parent, caller = spans[parent]
            if caller is not None:
                if caller != route:  # a proxy reports the same request twice
                    found.add((caller, route))
                    break
    return found


def sample(traces: Traces) -> Traces:
    """At most MAX_SPANS spans. Which traces are kept depends only on their ids,
    so services that export separately keep the same ones."""
    kept, room = {}, MAX_SPANS
    for trace in sorted(traces, key=lambda t: zlib.crc32(t.encode())):
        if len(traces[trace]) <= room:
            kept[trace] = traces[trace]
            room -= len(traces[trace])
    return kept


async def learn(sid: str, traces: Traces, endpoints: set[str]) -> bool:
    """Take in one batch. True if it revealed a connection not seen before."""
    found = set().union(*map(find, traces.values())) if traces else set()
    kept = sample(traces)
    if kept:
        async with state.get_client().pipeline(transaction=True) as pipe:
            for trace, spans in kept.items():
                key = state._k(sid, "trace", trace)
                pipe.hset(key, mapping={span: json.dumps(at) for span, at in spans.items()})
                pipe.expire(key, TRACE_SECONDS)
                pipe.hgetall(key)
            replies = await pipe.execute()
        for whole in replies[2::3]:
            found |= find({span: tuple(json.loads(at)) for span, at in whole.items()})
    found = {call for call in found if endpoints.issuperset(call)}
    if not found:
        return False
    at = state.now()
    async with state.get_client().pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(_key(sid), 0, at - FORGET_SECONDS)
        pipe.zadd(_key(sid), {json.dumps(call): at for call in found})
        pipe.zremrangebyrank(_key(sid), 0, -MAX_CALLS - 1)
        pipe.expire(_key(sid), state._ttl(sid))
        return (await pipe.execute())[1] > 0


async def known(sid: str) -> list[list[str]]:
    """[caller, called] pairs, in a steady order."""
    if not is_live_session(sid):
        return sorted(map(list, SHOP_CALLS))
    since = state.now() - FORGET_SECONDS
    return sorted(json.loads(call) for call in await state.get_client().zrangebyscore(_key(sid), since, "+inf"))
