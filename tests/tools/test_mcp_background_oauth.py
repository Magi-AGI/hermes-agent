"""MCP background OAuth (2026-09-22 pass, queue item 11b).

- Background OAuth: a long-lived server task must never run an interactive authorization-code
  flow on a reconnect, even when it was created inside a login (forced-interactive / dashboard)
  context. Live evidence: a keepalive-triggered reconnect bound the loopback listener and waited
  out the full 300 s callback timeout (claudetriad errors.log, 2026-09-16 08:31:33 -> 08:35:35).
- Suppression beats a dashboard flow at both OAuth boundaries.
"""

import asyncio
import logging
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _flow():
    from tools.mcp_dashboard_oauth import DashboardOAuthFlow

    return DashboardOAuthFlow(flow_id="f", server_name="srv", profile=None, hermes_home=".",
                              redirect_uri="https://example.invalid/cb")


# --- suppression beats a dashboard flow ------------------------------------------------------

def test_redirect_handler_suppression_beats_dashboard_flow():
    from tools.mcp_dashboard_oauth import dashboard_oauth_flow
    from tools.mcp_oauth import OAuthNonInteractiveError, _make_redirect_handler, suppress_interactive_oauth

    flow = _flow()
    handler = _make_redirect_handler(0)

    async def _go():
        with suppress_interactive_oauth(), dashboard_oauth_flow(flow):
            await handler("https://auth.invalid/authorize?state=abc")

    with pytest.raises(OAuthNonInteractiveError):
        asyncio.run(_go())
    assert flow.authorization_url is None  # never published to the dashboard


def test_callback_waiter_suppression_beats_dashboard_flow_and_fails_fast():
    from tools.mcp_dashboard_oauth import dashboard_oauth_flow
    from tools.mcp_oauth import (OAuthNonInteractiveError, _make_callback_waiter, force_interactive_oauth,
                                 suppress_interactive_oauth)

    flow = _flow()
    waiter = _make_callback_waiter(0, timeout=300.0)

    async def _go():
        with force_interactive_oauth(), dashboard_oauth_flow(flow), suppress_interactive_oauth():
            await waiter()

    start = time.monotonic()
    with pytest.raises(OAuthNonInteractiveError):
        asyncio.run(_go())
    assert time.monotonic() - start < 5.0  # never the 300 s wait


def test_dashboard_flow_still_used_when_not_suppressed():
    """Foreground dashboard login is unchanged."""
    from tools.mcp_dashboard_oauth import dashboard_oauth_flow
    from tools.mcp_oauth import _make_redirect_handler

    flow = _flow()
    handler = _make_redirect_handler(0)

    async def _go():
        with dashboard_oauth_flow(flow):
            await handler("https://auth.invalid/authorize?state=abc")

    asyncio.run(_go())
    assert flow.authorization_url == "https://auth.invalid/authorize?state=abc"


# --- background pin ---------------------------------------------------------------------------

def test_enter_background_oauth_mode_is_task_scoped():
    from tools.mcp_dashboard_oauth import dashboard_oauth_flow, get_dashboard_oauth_flow
    from tools.mcp_oauth import _is_interactive, enter_background_oauth_mode, force_interactive_oauth

    seen = {}

    async def _task_body():
        seen["before"] = (_is_interactive(), get_dashboard_oauth_flow() is not None)
        enter_background_oauth_mode()
        seen["after"] = (_is_interactive(), get_dashboard_oauth_flow() is not None)

    async def _go():
        with force_interactive_oauth(), dashboard_oauth_flow(_flow()):
            await asyncio.ensure_future(_task_body())  # task gets a context COPY
            seen["caller"] = (_is_interactive(), get_dashboard_oauth_flow() is not None)

    asyncio.run(_go())
    assert seen["before"] == (True, True)
    assert seen["after"] == (False, False)
    assert seen["caller"] == (True, True)  # the login context itself is untouched


def test_server_task_reconnect_runs_non_interactive_even_if_created_in_login_context():
    from tools.mcp_dashboard_oauth import dashboard_oauth_flow, get_dashboard_oauth_flow
    from tools.mcp_oauth import _is_interactive, force_interactive_oauth
    from tools.mcp_tool import MCPServerTask

    observed = []

    async def patched_run_stdio(self_srv, config):
        observed.append((_is_interactive(), get_dashboard_oauth_flow() is not None))
        if len(observed) == 1:
            self_srv.session = MagicMock()
            self_srv._tools = []
            self_srv._ready.set()
            raise ConnectionError("keepalive failed")  # -> reconnect
        self_srv._shutdown_event.set()
        await self_srv._shutdown_event.wait()

    async def _go():
        server = MCPServerTask("srv")
        with patch.object(MCPServerTask, "_run_stdio", patched_run_stdio), \
                patch("asyncio.sleep", new_callable=AsyncMock):
            with force_interactive_oauth(), dashboard_oauth_flow(_flow()):
                task = asyncio.ensure_future(server.run({"command": "test"}))
            await task

    asyncio.run(_go())
    assert len(observed) >= 2
    assert observed[0] == (True, True)  # first connect keeps the creator's (login) context
    assert all(o == (False, False) for o in observed[1:])  # every reconnect is background


# --- S4.5.7: the announce helper itself must honour the interactivity gate ---------------------
# Defect: tools/mcp_oauth.py:865 calls `webbrowser.open(authorization_url)` with no interactivity
# condition (it sits inside `with contextlib.suppress(Exception):` and is reached whenever
# `_can_open_browser()` at :860 is true — unconditionally true on Windows, see :466).
# `_announce_authorization_url` (:850) consults NEITHER `_is_interactive()` (:373) NOR
# `_config_allows_unattended_oauth()` (:333) NOR `_oauth_interactive_enabled` (:219), so any path
# reaching it launches a real browser window: a background/startup reconnect that bypassed or
# pre-dated the `_raise_if_non_interactive` guard at :892, or any direct call. The guard lives one
# frame up in `_redirect_handler`, not in the function that actually opens the browser.
# No `@pytest.mark.no_isolate`: `suppress_interactive_oauth()` (:413) and `force_interactive_oauth()`
# (:403) are scoped context managers that reset their ContextVars on exit and monkeypatch undoes the
# rest, so neither test below leaves module-level/ContextVar state behind.

def _recording_browser(monkeypatch):
    """Patch the module's ``webbrowser.open`` to RECORD and return False — it opens nothing.

    Patched through ``mod.webbrowser`` (the stdlib module imported at tools/mcp_oauth.py:26),
    matching existing practice in tests/tools/test_codex_r5_hb_closure.py:40. Returning False
    keeps the helper on its "could not open browser" message branch (:866), so the recorded call
    list is the only evidence of an attempt. ``_can_open_browser`` is forced True so the test is
    not vacuous on a headless Linux runner (:860 would otherwise skip the branch entirely).
    """
    import tools.mcp_oauth as mod

    calls: list[str] = []
    monkeypatch.setattr(mod.webbrowser, "open", lambda url, *_a, **_kw: calls.append(url) or False)
    monkeypatch.setattr(mod, "_can_open_browser", lambda: True)
    monkeypatch.delenv("SSH_CLIENT", raising=False)  # keep the SSH hint branch (:855) out of stderr
    monkeypatch.delenv("SSH_TTY", raising=False)
    return mod, calls


def test_announce_authorization_url_opens_no_browser_when_unattended_oauth_disallowed(monkeypatch, capsys):
    """S4.5.7: with unattended OAuth disallowed, announcing must print the URL and open nothing."""
    mod, calls = _recording_browser(monkeypatch)
    url = "https://idp.example.invalid/authorize?state=s4507"

    # Both real gates are set to "no unattended browser": the context gate
    # (`suppress_interactive_oauth`, highest precedence — tools/mcp_oauth.py:381) and the config
    # gate (`mcp.interactive_oauth: false` — :385). Setting both keeps this assertion valid
    # whichever one the fix consults at the :865 call site.
    monkeypatch.setattr(mod, "_config_allows_unattended_oauth", lambda: False)
    with mod.suppress_interactive_oauth():
        assert mod._is_interactive() is False  # precondition, not the behaviour under test
        mod._announce_authorization_url(url, 49317, None)

    err = capsys.readouterr().err
    # EXPECTED GREEN: printing is the safe fallback; the fix must not silently drop the announcement.
    assert url in err, "the authorization URL must still be printed to stderr as the manual fallback"
    # EXPECTED RED against HEAD: tools/mcp_oauth.py:865 opens the browser unconditionally.
    assert calls == [], (
        f"webbrowser.open was called {len(calls)} time(s) ({calls}) while unattended OAuth was "
        "disallowed; _announce_authorization_url must gate the open at tools/mcp_oauth.py:865"
    )


def test_announce_authorization_url_opens_browser_once_under_explicit_interactive_login(monkeypatch, capsys):
    """Positive control — EXPECTED GREEN today AND after the fix: an explicit, user-started login
    still opens exactly one browser window. ``force_interactive_oauth()`` beats the config key by
    design (tools/mcp_oauth.py:378), so the config gate is deliberately left untouched here."""
    mod, calls = _recording_browser(monkeypatch)
    url = "https://idp.example.invalid/authorize?state=s4508"

    with mod.force_interactive_oauth():
        assert mod._is_interactive() is True  # precondition: forced wins over the TTY heuristic
        mod._announce_authorization_url(url, 49318, None)

    assert calls == [url], f"expected exactly one browser open for {url}, got {len(calls)}: {calls}"
    assert url in capsys.readouterr().err
