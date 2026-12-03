"""Tests for exception-group unwrapping and failure classification in
``tools/mcp_tool.py`` (#65673, #66092).

The MCP SDK's anyio TaskGroups wrap real errors in ``BaseExceptionGroup``,
whose ``str()`` is "unhandled errors in a TaskGroup (N sub-exceptions)" —
useless in logs. ``_unwrap_exception_group`` digs out the root cause;
``_classify_mcp_failure`` decides whether a failure is worth retrying.
"""

import asyncio
import errno
import logging

import pytest

from tools.mcp_tool_errors import (
    InvalidMcpUrlError, NonMcpEndpointError, _classify_mcp_failure, _unwrap_exception_group)
from tools.mcp_tool import MCPServerTask


def _group(*excs, msg="unhandled errors in a TaskGroup") -> BaseExceptionGroup:
    return BaseExceptionGroup(msg, list(excs))


# ── _unwrap_exception_group ──────────────────────────────────────────────────

class TestUnwrapExceptionGroup:
    def test_plain_exception_passes_through(self):
        exc = ConnectionError("boom")
        assert _unwrap_exception_group(exc) is exc

    def test_single_level_group(self):
        inner = BrokenPipeError()
        assert _unwrap_exception_group(_group(inner)) is inner


    def test_system_exit_reraises(self):
        with pytest.raises(SystemExit):
            _unwrap_exception_group(_group(SystemExit(2)))


# ── _classify_mcp_failure ────────────────────────────────────────────────────

class TestClassifyMcpFailure:
    @pytest.mark.parametrize("exc", [
        ConnectionError("connection refused"),
        ConnectionResetError("reset by peer"),
        BrokenPipeError(),
        EOFError(),
        TimeoutError("read timeout"),
        OSError(errno.ECONNRESET, "reset"),
        RuntimeError("something odd"),
    ])
    def test_transient_failures(self, exc):
        assert _classify_mcp_failure(exc) == "transient"


    def test_closed_resource_transient(self):
        anyio = pytest.importorskip("anyio")
        assert _classify_mcp_failure(anyio.ClosedResourceError()) == "transient"


    def test_permanent_inside_taskgroup(self):
        # Classification must apply to the UNWRAPPED root cause.
        g = _group(_group(FileNotFoundError("cmd not found")))
        assert _classify_mcp_failure(g) == "permanent"


# ── Keepalive failure log surfaces the root cause ────────────────────────────

@pytest.mark.no_isolate
def test_keepalive_failure_logs_root_cause(monkeypatch, tmp_path, caplog):
    """A keepalive that dies with a TaskGroup-wrapped BrokenPipeError (empty
    str) must log 'BrokenPipeError', not 'unhandled errors in a TaskGroup'."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from tools import mcp_tool

    class _Task(MCPServerTask):
        async def _keepalive_probe(self):
            raise _group(BrokenPipeError())

    task = _Task("pipey")
    task._config = {"keepalive_interval": 0.01}
    task.session = object()

    monkeypatch.setattr(mcp_tool, "_MIN_KEEPALIVE_INTERVAL", 0.01)

    async def _scenario():
        with caplog.at_level(logging.WARNING, logger="tools.mcp_tool"):
            reason = await task._wait_for_lifecycle_event()
        assert reason == "reconnect"

    asyncio.run(_scenario())

    keepalive_logs = [
        r.getMessage() for r in caplog.records if "keepalive failed" in r.getMessage()
    ]
    assert keepalive_logs, "keepalive failure was not logged"
    assert any("BrokenPipeError" in m for m in keepalive_logs), keepalive_logs
    assert not any("unhandled errors in a TaskGroup" in m for m in keepalive_logs)


# ── run() parks permanent failures immediately ───────────────────────────────

@pytest.mark.no_isolate
def test_permanent_failure_parks_without_retry_ladder(monkeypatch, tmp_path, caplog):
    """A stdio command that doesn't exist (FileNotFoundError) must park after
    ONE attempt — not burn _MAX_INITIAL_CONNECT_RETRIES identical warnings."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from tools import mcp_tool

    _real_sleep = asyncio.sleep

    async def _fast_sleep(_delay, *a, **kw):
        await _real_sleep(0)

    monkeypatch.setattr(mcp_tool.asyncio, "sleep", _fast_sleep)

    state = {"transport_calls": 0, "parked": False}

    async def _scenario():
        class _Task(MCPServerTask):
            def _is_http(self):
                return False

            def _deregister_tools(self):
                state["parked"] = True
                self._registered_tool_names = []

            async def _run_stdio(self, config):
                state["transport_calls"] += 1
                raise FileNotFoundError("nonexistent-mcp-command")

        task = _Task("missing-cmd")

        with caplog.at_level(logging.DEBUG, logger="tools.mcp_tool"):
            run_task = asyncio.ensure_future(task.run({"command": "nope"}))
            for _ in range(500):
                await _real_sleep(0)
                if state["parked"]:
                    break

        assert state["parked"], "permanent failure never parked"
        assert state["transport_calls"] == 1, (
            f"permanent failure burned {state['transport_calls']} attempts — "
            "should park immediately"
        )

        task._shutdown_event.set()
        task._reconnect_event.set()
        try:
            await asyncio.wait_for(run_task, timeout=15)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            run_task.cancel()

    asyncio.run(_scenario())

    park_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "permanent error" in r.getMessage()
    ]
    assert len(park_warnings) == 1
    assert "FileNotFoundError" in park_warnings[0].getMessage()


# ── An initial 401 must stay revivable ───────────────────────────────────────

@pytest.mark.no_isolate
def test_initial_auth_failure_parks_and_revives_after_relogin(
    monkeypatch, tmp_path, caplog,
):
    """A 401 on the FIRST connect must park, not end the run task.

    Ending the task drops the only listener on ``_reconnect_event``, so the
    server stayed dead for the life of the process even after the user
    re-authenticated. Parking keeps it revivable via the self-probe.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    httpx = pytest.importorskip("httpx")

    from tools import mcp_tool

    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_INTERVAL", 0.05)

    from tools import mcp_tool_config as _config
    monkeypatch.setattr(_config, "_load_mcp_config", lambda: {"figma": {"command": "x"}})

    _real_sleep = asyncio.sleep

    async def _fast_sleep(_delay, *a, **kw):
        await _real_sleep(0)

    monkeypatch.setattr(mcp_tool.asyncio, "sleep", _fast_sleep)

    def _auth_error():
        request = httpx.Request("POST", "https://mcp.example.test/mcp")
        response = httpx.Response(401, request=request)
        return httpx.HTTPStatusError("401", request=request, response=response)

    state = {"transport_calls": 0, "parked": False, "authenticated": False}

    async def _scenario():
        class _Task(MCPServerTask):
            def _is_http(self):
                return False

            def _deregister_tools(self):
                state["parked"] = True
                self._registered_tool_names = []

            async def _run_stdio(self, config):
                state["transport_calls"] += 1
                if not state["authenticated"]:
                    raise _group(_auth_error())
                self.session = object()
                await self._wait_for_lifecycle_event()

        task = _Task("figma")

        with caplog.at_level(logging.DEBUG, logger="tools.mcp_tool"):
            run_task = asyncio.ensure_future(task.run({"command": "x"}))
            for _ in range(500):
                await _real_sleep(0)
                if state["parked"]:
                    break

            assert state["parked"], "auth failure never parked"
            assert state["transport_calls"] == 1, (
                f"auth failure burned {state['transport_calls']} attempts"
            )
            assert not run_task.done(), (
                "run task exited on a 401 — the server is now unrevivable"
            )

            # The user re-authenticates. Nothing sets _reconnect_event:
            # revival must come from the timed self-probe alone.
            state["authenticated"] = True
            for _ in range(200):
                await _real_sleep(0.01)
                if task.session is not None:
                    break

        assert task.session is not None, (
            "parked server never recovered after re-authentication "
            f"(transport_calls={state['transport_calls']})"
        )

        task._shutdown_event.set()
        task._reconnect_event.set()
        try:
            await asyncio.wait_for(run_task, timeout=15)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            run_task.cancel()

    asyncio.run(_scenario())

    auth_warnings = [
        r for r in caplog.records
        if r.levelno == logging.WARNING
        and "failed initial authentication" in r.getMessage()
    ]
    assert len(auth_warnings) == 1
    assert "hermes mcp login figma" in auth_warnings[0].getMessage()


# ── S4.5.11 — port prerequisites for the auth-park circuit breaker ───────────
#
# Lane B / Track S4.5, item S4.5.11. BLOCKS S4.5.1.
#
# ``items/S4.md`` left one prerequisite explicitly unverified before the
# ``f7b26efc2f`` port ("Whether the fork's ``_is_auth_error`` and ``_auth_type``
# attributes exist with upstream semantics... Must be checked before porting").
# Upstream's ``_arm_auth_park`` hangs entirely off those two hooks:
#
#     if self._auth_type == "oauth" and _errors._is_auth_error(root):
#         storage = HermesTokenStorage(self.name, hermes_home=get_hermes_home())
#         self._auth_park = (storage, storage.credential_stamp())
#
# so this test pins the hooks AND the two symbols the port must introduce.
# The classification half is expected GREEN (the hooks are present and match
# upstream byte-for-byte); the ``credential_stamp`` / ``_auth_park`` half is
# expected RED until the port lands.


@pytest.mark.no_isolate
def test_auth_park_port_prerequisites_exist(monkeypatch, tmp_path):
    """The hooks ``_arm_auth_park`` needs, and the two symbols it introduces.

    Red-first for S4.5.11: ``HermesTokenStorage.credential_stamp`` and the
    ``_auth_park`` slot are absent at this base commit, so the final two
    assertions fail. Without the ``__slots__`` entry every ``self._auth_park =
    ...`` assignment raises AttributeError, which would surface as an error
    rather than a clean failure in S4.5.1 — hence a dedicated prereq test.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    from tools import mcp_tool_errors as _errors
    from tools.mcp_oauth import HermesTokenStorage, OAuthNonInteractiveError

    # --- hook 1: _is_auth_error recognises the exact exception the storm raises.
    assert _errors._is_auth_error(
        OAuthNonInteractiveError("browser authorization required")), (
        "_is_auth_error must classify OAuthNonInteractiveError as auth; "
        "_arm_auth_park would never arm for the observed qcellect failure")
    assert not _errors._is_auth_error(TimeoutError()), (
        "a transport TimeoutError must NOT read as auth — 83% of the observed "
        "log volume is transport and must not arm an auth park (see S4.5.10)")
    assert _classify_mcp_failure(
        OAuthNonInteractiveError("nope")) == "permanent"

    # --- hook 2: _auth_type is a plain lower-cased str slot, set from config.
    task = MCPServerTask("qcellect-provenance")
    assert hasattr(task, "_auth_type")
    assert task._auth_type == ""
    task._auth_type = "oauth"
    assert task._auth_type == "oauth", (
        "_auth_type must be assignable; it is _arm_auth_park's gate")

    # --- new symbol 1: the stat-only credential stamp (no bytes read).
    storage = HermesTokenStorage("qcellect-provenance")
    assert hasattr(storage, "credential_stamp"), (
        "HermesTokenStorage.credential_stamp() is absent at this commit "
        "(upstream f7b26efc2f, tools/mcp_oauth.py) — the circuit breaker in "
        "S4.5.1 has no cheap token-change detector without it")
    token_file = storage._tokens_path()
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text('{"access_token": "a", "token_type": "Bearer"}')
    first = storage.credential_stamp()
    assert storage.credential_stamp() == first, "stamp must be stable"
    token_file.write_text('{"access_token": "b", "token_type": "Bearer"}')
    assert storage.credential_stamp() != first, (
        "a re-authorization rewriting the token file must change the stamp")

    # --- new symbol 2: the _auth_park slot. MCPServerTask uses __slots__, so a
    # missing entry makes the assignment an AttributeError, not a silent no-op.
    assert "_auth_park" in MCPServerTask.__slots__, (
        "_auth_park is not in MCPServerTask.__slots__ at this commit; every "
        "_arm_auth_park assignment would raise AttributeError")
    assert task._auth_park is None, "_auth_park must default to None"
