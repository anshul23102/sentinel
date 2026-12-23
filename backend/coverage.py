"""Keeps an up-to-date answer to "what would we miss?" for every endpoint.

blind_spots.py does the thinking. This module feeds it: it copies the live
detectors, runs the rehearsals in one low-priority process so they can never
slow monitoring down, and stores the reports. One endpoint is examined per
turn, and a turn is skipped whenever the process is busy, so the cost is capped
at a fraction of one core however many sessions are open.
"""
import asyncio
import logging
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool

import blind_spots
import state
from anomaly_detector import DETECTOR_SETTINGS, bucket_plan
from config import EXPECT_ERRORS, EXPECT_HANGING, EXPECT_SLOWDOWN

log = logging.getLogger("sentinel.coverage")

REFRESH_S = 120
EXPECTED = {"slowdown": EXPECT_SLOWDOWN, "hanging": EXPECT_HANGING, "errors": EXPECT_ERRORS, "silence": 1.0}

_pool: ProcessPoolExecutor | None = None
_busy = asyncio.Lock()


def _be_nice() -> None:
    if hasattr(os, "nice"):
        os.nice(10)


async def _in_background(fn, *args):
    global _pool
    if _pool is None:
        # Never fork: this process has threads and open sockets.
        _pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn"), initializer=_be_nice)
    try:
        return await asyncio.get_running_loop().run_in_executor(_pool, fn, *args)
    except BrokenProcessPool:
        _pool = None        # killed from outside, for example out of memory: start afresh next time
        raise


def shutdown() -> None:
    global _pool
    if _pool is not None:
        _pool.shutdown(wait=False, cancel_futures=True)
        _pool = None


async def _copy(sid: str, endpoint: str) -> tuple[dict | None, dict | None]:
    """(request detector state, traffic model) of one endpoint, as they stand."""
    requests = (await state.load_models(sid, "requests", [endpoint]))[endpoint]
    traffic = (await state.load_models(sid, "traffic", [endpoint]))[endpoint]
    seconds, per_day = bucket_plan(sid)
    silence = None
    if traffic and traffic["seen"] >= 60:
        silence = {"state": traffic, "period": per_day, "seconds": seconds, "slot": int(state.now() // seconds) - 1}
    return requests, silence


async def refresh(sid: str) -> dict | None:
    """Re-examine the endpoint whose report is oldest. Returns a report whose
    endpoint has just gone from covered to blind, if this is one."""
    if _busy.locked():
        return None
    async with _busy:
        endpoints = await state.get_known_endpoints(sid)
        reports = await state.load_models(sid, "coverage", endpoints)
        now = state.now()

        def due(ep: str) -> float:
            report = reports[ep]
            if report is None:
                return float("inf")
            # While learning or alerting the answer can change any moment.
            wait = REFRESH_S if report["status"] in ("covered", "blind") else 15
            return now - report["at"] - wait

        endpoint = max(endpoints, key=due, default=None)
        if endpoint is None or due(endpoint) <= 0:
            return None
        requests, silence = await _copy(sid, endpoint)
        report = await _in_background(blind_spots.examine, requests, silence, int(now), EXPECTED, DETECTOR_SETTINGS)
        before = reports[endpoint] or {}
        # An incident in between must not hide that coverage was lost.
        settled = before.get("settled")
        report["at"] = now
        report["settled"] = report["status"] if report["status"] in ("covered", "blind") else settled
        report["since"] = before.get("since", now) if before.get("status") == report["status"] else now
        await state.save_models(sid, "coverage", {endpoint: report})
        lost = settled == "covered" and report["status"] == "blind"
        return {"endpoint": endpoint, **report} if lost else None


async def overview(sid: str) -> dict:
    """Every endpoint's report, worst first, and the totals."""
    endpoints = await state.get_known_endpoints(sid)
    reports = await state.load_models(sid, "coverage", endpoints)
    rank = {"blind": 0, "alerting": 1, "learning": 2, "covered": 3}
    rows = [{"endpoint": ep, **(reports[ep] or {"status": "learning", "at": None})} for ep in endpoints]
    rows.sort(key=lambda r: (rank[r["status"]], -len(r.get("gaps", [])), r["endpoint"]))
    totals = {s: sum(r["status"] == s for r in rows) for s in rank}
    return {"endpoints": rows, "totals": totals, "expected": EXPECTED, "within_seconds": blind_spots.WITHIN_S,
            "sizes": blind_spots.SIZES}


async def what_if(sid: str, endpoint: str, fault: str, size: float) -> dict:
    """Answer one "if this happened now, would we know?" question."""
    requests, silence = await _copy(sid, endpoint)
    return await _in_background(blind_spots.ask, requests, fault, size, silence, int(state.now()), DETECTOR_SETTINGS)


_WORDS = {
    "slowdown": lambda s: f"responses {s:g}x slower",
    "hanging":  lambda s: f"{s:.0%} of requests hanging",
    "errors":   lambda s: f"{s:.0%} of requests failing",
    "silence":  lambda s: "requests stopping altogether" if s >= 1 else f"{s:.0%} of requests going missing",
}


def describe_gaps(report: dict) -> str:
    """One plain sentence: what would be missed here, and why."""
    missed = " or ".join(_WORDS[g](EXPECTED[g]) for g in report["gaps"])
    why = report.get("why", {})
    reason = {
        "low_traffic": f"It gets only about {why.get('requests_per_minute', 0):g} requests a minute"
                       + (f"; about {why['needed_per_minute']} would be enough." if why.get("needed_per_minute") else "."),
        "recent_alerts": "It alerted recently, so for now it needs stronger evidence.",
        "unsteady": "Its healthy traffic already goes up and down by enough to hide a change that size.",
    }.get(why.get("cause"), "")
    return f"{report['endpoint']}: {missed} could go unnoticed for more than {blind_spots.WITHIN_S / 60:.0f} minutes. {reason}".strip()


async def for_assistant(sid: str) -> list[str]:
    """The blind spots as text, for the AI assistant's context."""
    return [describe_gaps(r) for r in (await overview(sid))["endpoints"] if r["status"] == "blind"]
