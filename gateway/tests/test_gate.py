import re
import stat
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from fastmcp.exceptions import AuthorizationError
from fastmcp.server.auth.providers.google import GoogleProvider
from starlette.applications import Starlette

from waveapps_gateway import gate

EMAILS = frozenset({"owner@example.com"})
CONTEXT: Any = SimpleNamespace()  # the allowlist never reads its context


async def _ok(context):
    return "ok"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "claims, allowed",
    [
        ({"email": "Owner@Example.com", "email_verified": True}, True),
        ({"email": "owner@example.com", "email_verified": "true"}, True),
        ({"email": "owner@example.com", "email_verified": False}, False),
        ({"email": "owner@example.com"}, False),
        ({"email": "stranger@example.com", "email_verified": True}, False),
        ({}, False),
    ],
)
async def test_the_allowlist_admits_verified_listed_emails_only(monkeypatch, claims, allowed):
    monkeypatch.setattr(gate, "get_access_token", lambda: SimpleNamespace(claims=claims))
    middleware = gate.EmailAllowlist(EMAILS)
    if allowed:
        assert await middleware.on_request(CONTEXT, _ok) == "ok"
    else:
        with pytest.raises(AuthorizationError, match="not authorized"):
            await middleware.on_request(CONTEXT, _ok)


@pytest.mark.anyio
async def test_a_request_without_a_token_is_refused(monkeypatch):
    monkeypatch.setattr(gate, "get_access_token", lambda: None)
    with pytest.raises(AuthorizationError, match="your account"):
        await gate.EmailAllowlist(EMAILS).on_request(CONTEXT, _ok)


def test_oauth_state_lives_in_a_private_directory(config):
    gate.client_storage(config)
    for path in (config.state_dir, config.state_dir / "oauth"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_build_auth_is_a_google_provider_on_the_base_url(config):
    auth = gate.build_auth(config)
    assert isinstance(auth, GoogleProvider)
    assert str(auth.base_url).rstrip("/") == "https://gateway.example"


CLAUDE = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
async def browser(config):
    """One browser, with its cookies, in front of the gate's own routes."""
    app = Starlette(routes=gate.build_auth(config).get_routes(mcp_path="/mcp"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="https://gateway.example") as client:
        yield client


async def _register(browser, redirect_uri):
    client = {"client_name": "Claude", "redirect_uris": [redirect_uri], "token_endpoint_auth_method": "none"}
    return await browser.post("/register", json=client)


async def _authorize(browser, client_id, redirect_uri):
    """Opens a sign-in link the way a pasted one opens."""
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        "code_challenge_method": "S256",
        "state": "state",
    }
    return await browser.get("/authorize", params=query, headers={"Sec-Fetch-Site": "none"})


async def _consent_page(browser, client_id):
    location = (await _authorize(browser, client_id, CLAUDE)).headers["location"]
    assert location.startswith("https://gateway.example/consent?")
    return await browser.get(location, headers={"Sec-Fetch-Site": "none"})


@pytest.mark.anyio
async def test_consent_is_asked_again_after_a_yes(browser):
    client_id = (await _register(browser, CLAUDE)).json()["client_id"]
    page = await _consent_page(browser, client_id)
    assert page.status_code == 200
    fields = dict(re.findall(r'name="(txn_id|csrf_token)" value="([^"]+)"', page.text))
    yes = await browser.post("/consent", data={**fields, "action": "approve"}, headers={"Sec-Fetch-Site": "same-origin"})
    assert yes.headers["location"].startswith("https://accounts.google.com/")
    assert (await _consent_page(browser, client_id)).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    "redirect_uri, allowed",
    [
        (CLAUDE, True),
        ("http://localhost:51234/callback", True),
        ("http://127.0.0.1:51234/callback", True),
        ("https://claude.ai.example.com/api/mcp/auth_callback", False),
        ("https://example.com/callback", False),
    ],
)
async def test_a_sign_in_code_goes_only_to_claude_or_this_computer(browser, redirect_uri, allowed):
    client_id = (await _register(browser, redirect_uri)).json().get("client_id", "refused")
    started = await _authorize(browser, client_id, redirect_uri)
    assert started.headers.get("location", "").startswith("https://gateway.example/consent?") is allowed
