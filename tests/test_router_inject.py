"""The injecting port: a caller that holds no credential of its own.

A Claude Code on a rented sandbox cannot hold one. Eden's rule is that a
credential never leaves this box, and the sandbox does not need it to: it reaches
this box through a reverse tunnel, and the router authenticates on its behalf as
whichever account cswap has active.

Reaching that port is the whole permission, so these tests pin the two things
that keep it honest: the caller's own auth header never survives the hop, and a
box with no readable credential answers 401 rather than reaching upstream
unauthenticated.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

from aiohttp import ClientSession, web  # noqa: E402
from aiohttp.test_utils import TestServer  # noqa: E402

from claude_swap.router.mode import RouterMode, write_mode  # noqa: E402
from claude_swap.router.server import Router, build_app  # noqa: E402


def _echo_app(seen: list[dict]) -> web.Application:
    async def handler(request):
        seen.append({"headers": dict(request.headers)})
        return web.json_response({"ok": True, "type": "message"})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    return app


async def _exchange(mode_file: Path, *, inject: bool, headers: dict):
    seen: list[dict] = []
    upstream = TestServer(_echo_app(seen))
    await upstream.start_server()
    base = str(upstream.make_url("")).rstrip("/")
    router = Router(mode_path=mode_file, anthropic_upstream=base, cliproxy_upstream=base)
    proxy = TestServer(build_app(router, inject=inject))
    await proxy.start_server()
    try:
        async with ClientSession() as session:
            async with session.post(
                str(proxy.make_url("/v1/messages")),
                data=json.dumps({"model": "claude-opus-5", "messages": []}),
                headers={**headers, "Content-Type": "application/json"},
            ) as response:
                return response.status, await response.json(), seen
    finally:
        await proxy.close()
        await upstream.close()


def _write_oauth(home: Path, token: str) -> None:
    claude = home / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (claude / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": token}}), encoding="utf-8"
    )


def test_the_injecting_port_authenticates_as_the_active_account(temp_home: Path):
    # The sandbox sends a placeholder, because Claude Code will not start without
    # some credential set. What reaches Anthropic is the active account's.
    _write_oauth(temp_home, "oat-active-account")
    path = temp_home / "mode.json"
    write_mode(RouterMode(provider="claude"), path)

    status, _payload, seen = asyncio.run(
        _exchange(path, inject=True, headers={"x-api-key": "placeholder-from-the-sandbox"})
    )

    assert status == 200
    sent = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert sent["authorization"] == "Bearer oat-active-account"
    # The placeholder must not survive. Two credentials on one request and
    # Anthropic answers on the one it was not meant to read.
    assert "x-api-key" not in sent


def test_the_verbatim_port_is_untouched_by_the_injecting_one(temp_home: Path):
    # Every local session runs through the verbatim path, and cswap's whole
    # credential switching depends on it forwarding the caller's own header.
    _write_oauth(temp_home, "oat-active-account")
    path = temp_home / "mode.json"
    write_mode(RouterMode(provider="claude"), path)

    _status, _payload, seen = asyncio.run(
        _exchange(path, inject=False, headers={"Authorization": "Bearer sk-the-callers-own"})
    )

    sent = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert sent["authorization"] == "Bearer sk-the-callers-own"


def test_a_managed_key_is_injected_as_x_api_key(temp_home: Path):
    # An OAuth login and a setup token authenticate with Authorization; a managed
    # key uses x-api-key. Sending one as the other fails upstream.
    claude = temp_home / ".claude"
    claude.mkdir(parents=True, exist_ok=True)
    (claude / ".credentials.json").write_text("sk-ant-api-managed-key", encoding="utf-8")
    path = temp_home / "mode.json"
    write_mode(RouterMode(provider="claude"), path)

    _status, _payload, seen = asyncio.run(
        _exchange(path, inject=True, headers={"x-api-key": "placeholder"})
    )

    sent = {k.lower(): v for k, v in seen[0]["headers"].items()}
    assert sent["x-api-key"] == "sk-ant-api-managed-key"
    assert "authorization" not in sent


def test_no_readable_credential_is_a_401_and_never_an_unauthenticated_hop(temp_home: Path):
    # Reaching upstream with the caller's placeholder would burn a request and
    # report an error that blames the sandbox for this box's problem.
    path = temp_home / "mode.json"
    write_mode(RouterMode(provider="claude"), path)

    status, payload, seen = asyncio.run(
        _exchange(path, inject=True, headers={"x-api-key": "placeholder"})
    )

    assert status == 401
    assert seen == []
    assert "cswap" in payload["error"]["message"]


def test_a_switched_account_reaches_the_next_request(temp_home: Path):
    # The credential is read per request, which is what lets `cswap switch` move
    # a caller that cannot re-authenticate itself.
    path = temp_home / "mode.json"
    write_mode(RouterMode(provider="claude"), path)
    _write_oauth(temp_home, "oat-first")
    _status, _payload, seen = asyncio.run(
        _exchange(path, inject=True, headers={"x-api-key": "placeholder"})
    )
    _write_oauth(temp_home, "oat-second")
    _status2, _payload2, seen2 = asyncio.run(
        _exchange(path, inject=True, headers={"x-api-key": "placeholder"})
    )

    assert seen[0]["headers"]["Authorization"] == "Bearer oat-first"
    assert seen2[0]["headers"]["Authorization"] == "Bearer oat-second"
