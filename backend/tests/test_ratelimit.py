import uuid
import pytest
from fastapi import HTTPException
import ratelimit


class _FakeClient:
    def __init__(self, host):
        self.host = host


class _FakeRequest:
    def __init__(self, ip="1.2.3.4", headers=None):
        self.client = _FakeClient(ip)
        self.headers = headers or {}


def _unique_bucket() -> str:
    return f"testbucket-{uuid.uuid4()}"


@pytest.mark.asyncio
async def test_allows_requests_under_the_limit():
    dep = ratelimit.rate_limit(_unique_bucket(), limit=3, window_seconds=60)
    req = _FakeRequest()
    for _ in range(3):
        await dep(req)  # must not raise


@pytest.mark.asyncio
async def test_blocks_requests_over_the_limit_with_429():
    dep = ratelimit.rate_limit(_unique_bucket(), limit=3, window_seconds=60)
    req = _FakeRequest()
    for _ in range(3):
        await dep(req)
    with pytest.raises(HTTPException) as exc_info:
        await dep(req)
    assert exc_info.value.status_code == 429
    assert "Retry-After" in exc_info.value.headers


# _client_ip / TRUST_PROXY_HEADERS: X-Forwarded-For is a plain client-supplied
# header unless something in front of this process is known to overwrite it.
# Trusting it unconditionally lets any caller mint a fresh IP on every
# request and bypass rate limiting entirely — see ratelimit.py's comment on
# TRUST_PROXY_HEADERS. Covered directly here since conftest.py enables it for
# the rest of the suite (tests use X-Forwarded-For to get independent
# buckets), so this module attribute is already True by the time these run.

def test_client_ip_ignores_forwarded_header_when_proxy_not_trusted(monkeypatch):
    monkeypatch.setattr(ratelimit, "TRUST_PROXY_HEADERS", False)
    req = _FakeRequest(ip="9.9.9.9", headers={"x-forwarded-for": "1.1.1.1"})
    assert ratelimit._client_ip(req) == "9.9.9.9"


def test_client_ip_uses_forwarded_header_when_proxy_trusted(monkeypatch):
    monkeypatch.setattr(ratelimit, "TRUST_PROXY_HEADERS", True)
    req = _FakeRequest(ip="9.9.9.9", headers={"x-forwarded-for": "1.1.1.1, 9.9.9.9"})
    assert ratelimit._client_ip(req) == "1.1.1.1"


# _api_key_matches: must be constant-time (hmac.compare_digest), not `==`,
# so response timing can't leak how many leading characters of a guess
# matched the real key.

@pytest.mark.asyncio
async def test_api_key_matches_accepts_correct_key(monkeypatch):
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    req = _FakeRequest(headers={"x-api-key": "secret-test-key"})
    assert ratelimit._api_key_matches(req) is True


@pytest.mark.asyncio
async def test_api_key_matches_rejects_wrong_or_missing_key(monkeypatch):
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    assert ratelimit._api_key_matches(_FakeRequest(headers={"x-api-key": "wrong"})) is False
    assert ratelimit._api_key_matches(_FakeRequest(headers={})) is False


def test_api_key_matches_is_false_when_no_admin_key_configured(monkeypatch):
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "")
    req = _FakeRequest(headers={"x-api-key": "anything"})
    assert ratelimit._api_key_matches(req) is False


@pytest.mark.asyncio
async def test_different_ips_have_independent_limits():
    dep = ratelimit.rate_limit(_unique_bucket(), limit=2, window_seconds=60)
    req_a = _FakeRequest(ip="1.1.1.1")
    req_b = _FakeRequest(ip="2.2.2.2")
    await dep(req_a)
    await dep(req_a)  # exhaust A's limit
    await dep(req_b)  # B is unaffected
    with pytest.raises(HTTPException):
        await dep(req_a)


@pytest.mark.asyncio
async def test_admin_key_bypasses_the_limit(monkeypatch):
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    dep = ratelimit.rate_limit(_unique_bucket(), limit=1, window_seconds=60)
    req = _FakeRequest(headers={"x-api-key": "secret-test-key"})
    for _ in range(5):
        await dep(req)  # must never raise, regardless of limit


@pytest.mark.asyncio
async def test_wrong_api_key_does_not_bypass(monkeypatch):
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    dep = ratelimit.rate_limit(_unique_bucket(), limit=1, window_seconds=60)
    req = _FakeRequest(headers={"x-api-key": "wrong-key"})
    await dep(req)
    with pytest.raises(HTTPException):
        await dep(req)


@pytest.mark.asyncio
async def test_respects_x_forwarded_for():
    dep = ratelimit.rate_limit(_unique_bucket(), limit=1, window_seconds=60)
    req = _FakeRequest(ip="10.0.0.1", headers={"x-forwarded-for": "203.0.113.5, 10.0.0.1"})
    await dep(req)
    with pytest.raises(HTTPException):
        # same forwarded client should be limited even though req.client.host differs
        await dep(_FakeRequest(ip="10.0.0.1", headers={"x-forwarded-for": "203.0.113.5, 10.0.0.1"}))


# require_api_key: an optional hard gate on top of rate limiting, off by
# default (see ratelimit.py's docstring for why — rate limiting alone is the
# public-demo-friendly default; this is for a private/staging lockdown).

@pytest.mark.asyncio
async def test_require_api_key_is_a_noop_by_default(monkeypatch):
    monkeypatch.setattr(ratelimit, "REQUIRE_API_KEY", False)
    await ratelimit.require_api_key(_FakeRequest())  # must not raise, no header needed


@pytest.mark.asyncio
async def test_require_api_key_rejects_missing_or_wrong_key_when_enabled(monkeypatch):
    monkeypatch.setattr(ratelimit, "REQUIRE_API_KEY", True)
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    with pytest.raises(HTTPException) as exc_info:
        await ratelimit.require_api_key(_FakeRequest())
    assert exc_info.value.status_code == 401
    with pytest.raises(HTTPException):
        await ratelimit.require_api_key(_FakeRequest(headers={"x-api-key": "wrong"}))


@pytest.mark.asyncio
async def test_require_api_key_accepts_the_correct_key_when_enabled(monkeypatch):
    monkeypatch.setattr(ratelimit, "REQUIRE_API_KEY", True)
    monkeypatch.setattr(ratelimit, "ADMIN_API_KEY", "secret-test-key")
    await ratelimit.require_api_key(_FakeRequest(headers={"x-api-key": "secret-test-key"}))  # must not raise


def test_a_named_header_is_the_only_one_believed(monkeypatch):
    monkeypatch.setattr(ratelimit, "CLIENT_IP_HEADER", "x-real-ip")
    forged = _FakeRequest(ip="10.0.0.1", headers={"x-forwarded-for": "6.6.6.6", "x-real-ip": "203.0.113.9"})
    assert ratelimit._client_ip(forged) == "203.0.113.9"
    assert ratelimit._client_ip(_FakeRequest(ip="10.0.0.1", headers={"x-forwarded-for": "6.6.6.6"})) == "10.0.0.1"
