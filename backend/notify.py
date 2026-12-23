"""Sends alerts out of the dashboard to wherever people are.

One operator-configured webhook (SENTINEL_WEBHOOK_URL). Slack and Discord get
their own message shape; anything else gets the full JSON, signed when
SENTINEL_WEBHOOK_SECRET is set. Only registered sessions send, so a visitor
breaking things in the public demo cannot page anybody, and the address comes
from the environment alone, so no caller can point it somewhere else.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
from urllib.parse import urlsplit

import httpx

from session_manager import is_registered

log = logging.getLogger("sentinel.notify")

ATTEMPTS = 4
_tasks: set[asyncio.Task] = set()


def _checked(url: str) -> str:
    parts = urlsplit(url)
    if url and (parts.scheme not in ("https", "http") or not parts.hostname):
        raise ValueError("SENTINEL_WEBHOOK_URL must be a full http(s) address")
    if url and parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("SENTINEL_WEBHOOK_URL must use https, except on this machine")
    return url


WEBHOOK_URL = _checked(os.environ.get("SENTINEL_WEBHOOK_URL", "").strip())
WEBHOOK_SECRET = os.environ.get("SENTINEL_WEBHOOK_SECRET", "")


def _plain(text: str) -> str:
    """Endpoint names come from outside: no mentions and no markup from them."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "@\u200b")


def _request(url: str, sid: str, kind: str, lines: list[str], details: list[dict]) -> tuple[bytes, dict]:
    title = {"alert": "Sentinel alert", "resolved": "Sentinel: resolved", "coverage": "Sentinel: new blind spot",
             "still_open": "Sentinel: no longer muted, and still going on"}[kind]
    text = f"{title} ({sid})\n" + "\n".join(lines[:10]) + (f"\nand {len(lines) - 10} more" if len(lines) > 10 else "")
    host = urlsplit(url).hostname
    if host == "hooks.slack.com":
        body = {"text": _plain(text)}
    elif host in ("discord.com", "discordapp.com"):
        body = {"content": text[:1900], "allowed_mentions": {"parse": []}}
    else:
        body = {"event": kind, "session": sid, "text": text, "details": details}
    raw = json.dumps(body, default=str).encode()
    headers = {"Content-Type": "application/json"}
    if WEBHOOK_SECRET:
        headers["X-Sentinel-Signature"] = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, headers


async def _deliver(url: str, raw: bytes, headers: dict, pause: float = 1.0) -> bool:
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        for attempt in range(ATTEMPTS):
            wait = pause * 4 ** attempt
            try:
                response = await client.post(url, content=raw, headers=headers)
                if response.status_code < 300:
                    return True
                problem = f"HTTP {response.status_code}"
                if response.status_code < 500 and response.status_code != 429:
                    break           # refused for good: repeating it will not help
                asked = response.headers.get("retry-after", "")
                wait = min(60.0, float(asked)) if asked.isdigit() else wait
            except httpx.HTTPError as exc:
                problem = type(exc).__name__
            if attempt < ATTEMPTS - 1:
                await asyncio.sleep(wait)
    # The address itself is a secret for most providers, so it is never logged.
    log.error("an alert could not be delivered to the webhook: %s", problem)
    return False


def sends(sid: str) -> bool:
    """Does this session send messages at all?"""
    return bool(WEBHOOK_URL) and is_registered(sid)


def send(sid: str, kind: str, lines: list[str], details: list[dict]) -> None:
    """Queue one message. Never blocks and never raises into detection."""
    if not lines or not sends(sid):
        return
    task = asyncio.create_task(_deliver(WEBHOOK_URL, *_request(WEBHOOK_URL, sid, kind, lines, details)))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def alerts(sid: str, anomalies: list[dict]) -> None:
    """New incidents, except those that began while alerts were muted (mutes.py)."""
    anomalies = [a for a in anomalies if not a.get("muted")]
    send(sid, "alert", [f"[{a['severity']}] {a['endpoint']}: {a['description']}" for a in anomalies], anomalies)


def still_open(sid: str, anomalies: list[dict]) -> None:
    send(sid, "still_open", [f"[{a['severity']}] {a['endpoint']}: noticed at {a['detected_at'].replace('T', ' ')} UTC. At that time: {a['description']}"
                             for a in anomalies], anomalies)


def resolved(sid: str, ended: list[dict]) -> None:
    def line(e: dict) -> str:
        lasted = f" after {e['lasted_seconds']}s" if "lasted_seconds" in e else ""
        return f"{e['endpoint']}: {'accepted as the new normal' if e.get('new_normal') else 'recovered'}{lasted}"
    send(sid, "resolved", [line(e) for e in ended], ended)
