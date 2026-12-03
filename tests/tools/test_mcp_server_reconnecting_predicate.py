"""``mcp_server_reconnecting`` (cron preflight's "is this outage healing on its own?" question)
must say True only for a transient park. A server parked on a PERMANENT error (revoked
credentials, endpoint gone) fails its self-probe identically every time, so treating it as
reconnecting would run the job tool-less forever with no blocked_config alert.
"""

import asyncio

import pytest

import tools.mcp_tool as core
from tools.mcp_tool_discovery import mcp_server_reconnecting


@pytest.fixture
def parked_server(monkeypatch):
    server = core.MCPServerTask("x")
    server._ever_connected = True
    server.session = None
    server._task = None
    monkeypatch.setitem(core._servers, "x", server)
    return server


def test_transient_park_is_reconnecting(parked_server):
    assert mcp_server_reconnecting("x") is True
    parked_server._park_reason = "from parked state"  # rapid-drop budget exhausted, still probing
    assert mcp_server_reconnecting("x") is True


def test_permanent_error_park_is_not_reconnecting(parked_server):
    parked_server._park_reason = "from parked state (permanent error)"
    assert mcp_server_reconnecting("x") is False


def test_park_records_reason_and_proven_session_clears_it(parked_server, monkeypatch):
    """The run loop hands ``_park`` its revival reason; a proven healthy session forgets it."""
    async def _shutdown_at_once(timeout=None):
        return "shutdown"
    monkeypatch.setattr(parked_server, "_wait_for_reconnect_or_shutdown", _shutdown_at_once)

    asyncio.run(parked_server._park("from parked state (permanent error)"))
    assert parked_server._park_reason == "from parked state (permanent error)"
    assert mcp_server_reconnecting("x") is False

    parked_server._mark_session_proven()
    assert parked_server._park_reason is None


# ── S4.5.8 — alive vs dead vs reconnecting for an application-backed server ──────────────────
#
# Lane B / Track S4.5, item S4.5.8 (Q10 "Unity liveness"; R-U.2). Companion to S4.5.9 in
# tests/tools/test_mcp_r8_zero_tool_cache.py.
#
# The two tests above cover the only tri-state this tree knows: transient park vs permanent-error
# park, decided by a SUBSTRING of the park reason at ``tools/mcp_tool_discovery.py:779``
# (``if server._park_reason and "permanent" in server._park_reason``). An application-backed
# server (the Unity bridge: stdio child + named pipe, ``auth`` unset) has a third state that is
# neither — the Editor is closed, so the outage is real, is NOT self-healing, and clears only
# after a USER ACTION ("open Unity"). Upstream ``eb5d735e9a`` models it as
# ``Status(state="app_not_running", retry="after_user_action")``; ``tools/mcp_liveness.py`` is
# ABSENT here (verified: ``ls tools/mcp_liveness.py`` -> No such file), so both tests stub that
# ported seam and assert production code CONSULTS it.
#
# Why it matters beyond cosmetics: the audit found 534 transport ``TimeoutError`` parks (83 % of
# 641) all ending in the auth park line, which is why a liveness outage was remembered as a
# Unity "constant reauth" problem. Unity has no credential at all (no ``auth:``, no ``oauth:``,
# no ``mcp-tokens/unity-*.json``), so neither surface below may mention re-authentication.
#
# Fully offline: no Unity, no bridge file, no relay, no socket, no sleep.
#
# Status: RED-UNVERIFIED (awaiting a coordinator test slot) — authored, never executed.


def _stub_liveness(monkeypatch, *, down, app_name="Unity Editor"):
    """Install the ``tools.mcp_liveness`` seam ``eb5d735e9a`` introduces, reporting the backing
    app of every server in *down* as not running. Returns ``(sentence, asked)``; *asked* records
    which server names production code consulted.
    """
    import sys
    from types import ModuleType, SimpleNamespace

    sentence = f"{app_name} is not running. Start {app_name}, then try again."
    asked: list = []
    status = SimpleNamespace(
        state="app_not_running",
        retry="after_user_action",
        user_action=f"Start {app_name}, then try again.",
        availability=SimpleNamespace(state="available", version=None, path=None, offerable=True))
    decl = SimpleNamespace(name=app_name)

    def unavailable_details(server_name):
        asked.append(server_name)
        return (decl, status, sentence) if server_name in down else None

    module = ModuleType("tools.mcp_liveness")
    module.unavailable_details = unavailable_details
    module.status = lambda server_name: status if server_name in down else None
    monkeypatch.setitem(sys.modules, "tools.mcp_liveness", module)
    import tools as _tools_pkg
    monkeypatch.setattr(_tools_pkg, "mcp_liveness", module, raising=False)
    return sentence, asked


@pytest.mark.no_isolate
def test_app_not_running_park_is_not_reported_as_reconnecting(parked_server, monkeypatch):
    """S4.5.8: a park whose cause is "the backing app is closed" is NOT self-healing.

    Red-first. ``mcp_server_reconnecting`` (``tools/mcp_tool_discovery.py:767-781``) returns True
    for any ever-connected, session-less server whose park reason lacks the literal substring
    ``"permanent"``, and consults nothing else — so the first assertion fails (observed: ``True``)
    and ``asked`` stays empty, pinning the structural cause: the predicate has no liveness input.
    A caller therefore waits forever for an outage that only Lake opening the Unity Editor can
    clear, which is precisely the "no blocked_config alert" failure this module exists to prevent.

    Note the fix may NOT be "add 'app not running' to the permanent list": the two assertions at
    the end require the state to stay distinguishable — an app-down park becomes reconnecting
    again the moment the app is reported up, which a permanent-error park never does.
    """
    _sentence, asked = _stub_liveness(monkeypatch, down={"x"})
    parked_server._park_reason = "from parked state"  # transport park: the pipe went away

    assert mcp_server_reconnecting("x") is False, (
        "a park caused by a closed backing app heals only after a user action, so it must not be "
        "reported as self-healing; mcp_tool_discovery.py:779 only looks for 'permanent' in the "
        "park reason")
    assert "x" in asked, (
        "mcp_server_reconnecting must consult tools.mcp_liveness for an application-backed "
        "server; mcp_tool_discovery.py:767-781 reads only _park_reason/_task")

    # Same park, app now reported up: the outage IS transient again. A permanent-error park never
    # recovers this way, so the two states must not be collapsed.
    asked.clear()
    _stub_liveness(monkeypatch, down=set())
    assert mcp_server_reconnecting("x") is True
    parked_server._park_reason = "from parked state (permanent error)"
    assert mcp_server_reconnecting("x") is False


@pytest.mark.no_isolate
def test_call_to_a_down_app_explains_itself_and_never_asks_for_credentials(monkeypatch):
    """S4.5.8: a tool call while the Editor is closed must say WHY, and must never prompt for a
    credential — the Unity servers have no ``auth:`` key and no token file at all.

    Red-first. ``_acquire_call_server`` (``tools/mcp_tool_handlers.py:104-118``) builds its
    ``not_connected`` payload as the bare string ``f"MCP server '{name}' is not connected"`` with
    no liveness consult (upstream's port injects ``state`` / ``app`` / ``user_action`` / ``retry``
    there), so the error carries no state and no action: the assertions on ``state`` and on the
    sentence fail, and ``asked`` is empty. This is the exact user-visible line the audit captured
    for a down backing app.

    The last assertion is the "no credential prompt ever" clause: the reauth instruction must not
    appear for an app-liveness outage.
    """
    import json

    from tools import mcp_tool_discovery as _discovery
    from tools.mcp_tool_handlers import _acquire_call_server

    sentence, asked = _stub_liveness(monkeypatch, down={"unity_editor_bridge"})
    monkeypatch.setattr(_discovery, "_get_connected_server_for_call", lambda name: None)
    monkeypatch.setattr(core, "_bump_server_error", lambda *a, **kw: None)

    server, error = _acquire_call_server("unity_editor_bridge", 1.0)
    assert server is None and error is not None
    payload = json.loads(error)

    assert payload.get("state") == "app_not_running", (
        "the call error must carry the structured liveness state; "
        "mcp_tool_handlers.py:109 emits only \"is not connected\"")
    assert sentence in payload.get("error", ""), (
        "the error must tell the user the app is closed and what to do about it")
    assert payload.get("retry") == "after_user_action", (
        "retry guidance must say this clears only after a user action, not on its own")
    assert "unity_editor_bridge" in asked, (
        "_acquire_call_server must consult tools.mcp_liveness before reporting 'not connected'")
    blob = json.dumps(payload).lower()
    assert "hermes mcp login" not in blob and "re-authenticat" not in blob, (
        "Unity auth is none (no auth: key, no mcp-tokens/unity-*.json): an app-liveness outage "
        "must never surface a credential prompt")
