"""Holds back alert messages for a while: a known problem, or planned work.

Muting only concerns the messages. Detection goes on and incidents are stored
and shown as always. A mute always has an end, and whatever is still open at
that moment is sent then, so muting can delay news but not lose it."""
from datetime import datetime, timedelta, timezone

import db
import notify
import state

EVERYTHING = ""            # stored in place of an endpoint
MAX_MINUTES = 7 * 24 * 60
FORMAT = "%Y-%m-%dT%H:%M:%S"


def _now() -> datetime:
    return datetime.fromtimestamp(state.now(), timezone.utc)


def _silent(anomaly: dict, muted: set[str]) -> bool:
    """A group is only silent if every endpoint in it is muted: the others are news."""
    return EVERYTHING in muted or set(anomaly.get("affected_endpoints") or [anomaly["endpoint"]]) <= muted


async def _muted(sid: str) -> set[str]:
    return set(await db.get_mutes(sid, _now().strftime(FORMAT)))


async def overview(sid: str) -> dict:
    rows = await db.get_mutes(sid, _now().strftime(FORMAT))
    return {"alerts": notify.sends(sid),
            "mutes": [{"endpoint": endpoint or None, "until": until} for endpoint, until in sorted(rows.items())]}


async def start(sid: str, endpoints: list[str] | None, minutes: int) -> None:
    until = (_now() + timedelta(minutes=minutes)).strftime(FORMAT)
    await db.set_mutes(sid, [EVERYTHING] if endpoints is None else sorted(set(endpoints)), until)


async def end(sid: str, endpoints: list[str] | None) -> bool:
    """End mutes early. None stands for the mute on everything."""
    return await _remind(sid, await db.remove_mutes(sid, endpoints=[EVERYTHING] if endpoints is None else endpoints))


async def expire(sid: str) -> bool:
    """End the mutes whose time is up. True if there were any."""
    return await _remind(sid, await db.remove_mutes(sid, until=_now().strftime(FORMAT)))


async def _remind(sid: str, ended: list[str]) -> bool:
    if not ended:
        return False
    muted = await _muted(sid)
    still = [a for a in await db.get_open_anomalies(sid)
             if not _silent(a, muted) and (EVERYTHING in ended or {a["endpoint"], *(a["affected_endpoints"] or [])} & set(ended))]
    notify.still_open(sid, still)
    # Their recovery is news from here on.
    await db.mark_announced(sid, [a["id"] for a in still])
    return True


async def mark(sid: str, anomalies: list[dict]) -> None:
    """Flag the new incidents nobody will be told about. Call before storing them."""
    muted = await _muted(sid) if anomalies else set()
    for anomaly in anomalies if muted else []:
        if _silent(anomaly, muted):
            anomaly["muted"] = True


async def not_muted(sid: str, endpoint: str) -> bool:
    return not _silent({"endpoint": endpoint}, await _muted(sid))


async def announced(sid: str, ended: list[dict]) -> list[dict]:
    """The recoveries worth a message: of incidents that were themselves sent."""
    quiet = await db.get_unannounced(sid, [i for e in ended for i in e["ids"]]) if ended else set()
    return [e for e in ended if not e["ids"] or set(e["ids"]) - quiet]
