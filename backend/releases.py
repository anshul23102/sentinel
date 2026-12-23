"""Connects incidents to what was released just before them.

Releases arrive in two ways: a release process reports one with a single
request, or the traces of a service start to carry a version not seen before.
A release is only ever a lead: it came shortly before the trouble, in the
service concerned or in one it relies on. That is not proof."""
import json
import re
from datetime import datetime, timezone

import calls
import db
import state

LOOKBACK_SECONDS = 1800   # how long before an incident a release still counts as "just before"
SLACK_SECONDS    = 20     # the beginning of an incident is itself an estimate
RETURN_SECONDS   = 600    # an old version seen again after this long is a rollback
MAX_VERSIONS     = 500    # remembered per session
MAX_NOTICED_HOUR = 10     # per service: beyond this the "version" is something else, such as an instance id
NAME = r"^[A-Za-z0-9][A-Za-z0-9 _.+:/@\-]{0,99}$"
FORMAT = "%Y-%m-%dT%H:%M:%S"


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime(FORMAT)


async def record(sid: str, version: str, service: str | None = None, noticed: bool = False) -> dict | None:
    """Store a release that is happening now. None if it is already known: a
    release process and the traces usually both tell about the same one."""
    at = state.now()
    return await db.add_release(sid, _stamp(at), service, version, same_since=_stamp(at - 3600),
                                most=MAX_NOTICED_HOUR if noticed else None)


async def notice(sid: str, versions: set[tuple[str, str]]) -> list[dict]:
    """Take in the (service, version) pairs of one batch of traces and return
    the releases they reveal. The first version of a service is not a release:
    it was simply there when watching began."""
    versions = {pair for pair in versions if all(re.fullmatch(NAME, part) for part in pair)}
    if not versions:
        return []
    key, now = state._k(sid, "versions"), state.now()
    seen = {tuple(json.loads(pair)): float(at) for pair, at in (await state.get_client().hgetall(key)).items()}
    found = []
    for service, version in sorted(versions):
        others = [at for (name, v), at in seen.items() if name == service and v != version]
        last = seen.get((service, version))
        # During a gradual rollout both versions answer for a while, so an old
        # one has only returned if it was gone and another was seen meanwhile.
        back = last is not None and now - last > RETURN_SECONDS and any(at > last for at in others)
        if (last is None and others) or back:
            found.append(await record(sid, version, service, noticed=True))
    fresh = {json.dumps(pair): now for pair in versions if pair in seen or len(seen) < MAX_VERSIONS}
    if fresh:
        async with state.get_client().pipeline(transaction=True) as pipe:
            pipe.hset(key, mapping=fresh)
            pipe.expire(key, state._ttl(sid))
            await pipe.execute()
    return [r for r in found if r]


async def suspect(sid: str, endpoint: str, began: float, slack: float = SLACK_SECONDS) -> dict | None:
    """The last release before `began` that could have affected this endpoint:
    of its own service, of one it relies on, or of everything at once."""
    recent = await db.get_releases(sid, 50, since=_stamp(began - LOOKBACK_SECONDS), until=_stamp(began + slack))
    if not recent:
        return None
    needs: dict[str, set[str]] = {}
    for caller, called in await calls.known(sid):
        needs.setdefault(caller, set()).add(called)
    involved = {endpoint} | calls.follow(needs, endpoint)
    serving = await db.get_services(sid)
    for release in recent:
        if release["service"] is None or serving.get(release["service"], set()) & involved:
            at = datetime.fromisoformat(release["released_at"]).replace(tzinfo=timezone.utc).timestamp()
            return {k: release[k] for k in ("service", "version", "released_at")} | {"seconds_before": max(0, round(began - at))}
    return None


async def link(sid: str, anomaly: dict, endpoint: str, began: float, slack: float = SLACK_SECONDS) -> dict:
    """Add the release that came just before to an incident, if there is one."""
    release = await suspect(sid, endpoint, began, slack)
    if release:
        anomaly["release"] = release
        anomaly["description"] += f" {describe(release)}"
    return anomaly


def describe(release: dict) -> str:
    seconds = release["seconds_before"]
    when = "about when" if seconds < 5 else f"{seconds}s before" if seconds < 120 else f"{round(seconds / 60)} min before"
    of = f" of {release['service']}" if release["service"] else ""
    return f"Version {release['version']}{of} was released {when} it began."
