"""S4.5.1b: runtime arming and clearing of the OAuth auth park (RED; NEVER EXECUTED).

Item: S4.5.1b, allocated by R-76 (COORDINATOR-REPLIES-2026-11-25-ROUND7.md:168, :184-187), which
authorises red authoring now. This is a NEW file, because tests/tools/test_mcp_circuit_breaker.py
is frozen into the reserved B-POSTFIX-02 list (R7:130) and the S4.5.1b red does not join that grant
(R7:187-188). Design context: DOC-B-V3-SLICE2-FENCE-V3-UNACCEPTED.md, S-8 and S-9 (an UNACCEPTED draft).

NEVER EXECUTED. This file was authored in a no-execution pass: it has not been run, imported,
collected or compiled. Every expectation below is a prediction, not an observation.

"At base" means this worktree as it stands: HEAD 786120ffcd plus this lane's uncommitted change set
(R-39 / R-75). That change set already contains the S4.5.1 wake gate _auth_park_blocks_wake
(tools/mcp_tool_discovery.py:330-371, consulted at :413-418), the _auth_park slot
(tools/mcp_tool.py:332), its initializer (:382) and credential_stamp (tools/mcp_oauth.py:521-562).
This red is NOT premised on credential_stamp existing. It asserts wake counts, and it fails at
base for the reason below.

Why it is RED at base
---------------------
Nothing arms the park at runtime. A Grep of tools/ for an assignment to _auth_park finds no
hit; the only write is the annotated initializer ``self._auth_park: Optional[tuple] = None`` at
tools/mcp_tool.py:382. The gate at tools/mcp_tool_discovery.py:413-418 therefore never fires in
production, and R7:173-177 records that zero tests assert runtime arming or clearing. So:

* ARMING red (test_rejected_credentials_arm_the_park_until_the_token_file_changes). A server
  parked by the real background refusal is still woken on every one of the 5 discovery passes,
  where 0 wakes are expected while the token file is unchanged.
* CLEARING red (test_revival_clears_the_park_so_a_later_transport_park_is_woken). At base this
  test fails at its ARMING PRECONDITION (step 1), not at the clearing assertion, and it says so in
  its failure text. It cannot be an independent clearing red at this base: nothing arms, and a
  test may not write _auth_park. It becomes a clearing red only after S4.5.1b-arm lands. That
  sequencing is proposed in DOC-B-V3-SLICE2 section 2.6 (B-BLK-11 note).

Write-set note (R-76, R7:185)
-----------------------------
The tools/mcp_tool_health.py extension, which clears _auth_park in _mark_session_proven
(tools/mcp_tool_health.py:239-259), is CONDITIONAL. It takes effect only after this red has run
under a grant and been acknowledged. The arm sites in tools/mcp_tool_server_run.py (:490-498 and
:532) are gated the same way. This pass authors the red and makes NO production arming or clearing edit.

Controls (expected GREEN at base, and green after a correct fix)
----------------------------------------------------------------
Only rejected credentials may arm. Port in use, callback timeout, user skip and transport timeout
must not arm (B-BLK-12's first bullet: _is_auth_error is true for the first three,
tools/mcp_tool_errors.py:475, :480-485). A fix that arms on _is_auth_error alone turns these red.

False-green exclusions built in
-------------------------------
* The real path is driven. MCPServerTask.run (tools/mcp_tool_server_run.py:342-384) parks through
  _on_initial_connect_error (:488-513) and _park (:197-250), and every exception comes from its real
  producer, never from a hand-built message:
  - rejected credentials: the background refusal through _make_redirect_handler
    (tools/mcp_oauth.py:913-940, refusal at :935);
  - port in use: _start_callback_server (:943-962), with a stub HTTPServer whose bind fails, so no
    real socket is bound;
  - callback timeout and user skip: _callback_outcome (:965-980);
  - transport: a plain TimeoutError.
* No assertion matches error text. "Already in use" text would pass before any fix.
* Counts, not membership: wakes are counted at _signal_reconnect (tools/mcp_tool_discovery.py:418)
  by a stand-in that does NOT revive the task, so a woken server cannot repark and blur the count.
* The self-probe interval is pushed out of range (_PARKED_RETRY_INTERVAL and
  _PARKED_RETRY_MAX_INTERVAL = 10**6), so only discovery can wake the server.
* _auth_park is never written by these tests; the only executable touch so far arms it directly,
  at tests/tools/test_mcp_circuit_breaker.py:707.
* Nothing enters through discover_mcp_tools, whose cross-process lock would serialise and hide
  passes. _select_new_servers (tools/mcp_tool_discovery.py:374-419) is called directly.

At-risk suites, which must stay green; this file edits none of them:
test_mcp_failure_classification.py, test_mcp_circuit_breaker.py, test_mcp_register_wakes_stale.py,
test_mcp_parked_probe_no_browser.py, test_mcp_discovery_cross_process.py, test_mcp_cimd.py,
test_mcp_interactive_oauth_config.py.
"""

import asyncio
import errno
from types import SimpleNamespace

import pytest

SERVER = "s451b-oauth-srv"
CONFIG = {"url": "https://mcp.s451b.example.invalid/mcp", "auth": "oauth"}
PASSES = 5          # routine discovery passes: one per agent build; Lake's scale is a parameter
_FAR = 10 ** 6      # the parked self-probe never fires during a test
_REJECTED = '{"access_token": "rejected-s451b", "refresh_token": "rejected-s451b", "token_type": "Bearer"}'
_REAUTHORIZED = '{"access_token": "fresh-s451b", "refresh_token": "fresh-s451b", "token_type": "Bearer"}'


@pytest.fixture
def park_env(monkeypatch, tmp_path):
    """A temporary profile with a token file holding the credentials that will be rejected. The
    self-probe is out of range, and discovery wakes are counted but never revive the task."""
    from tools import mcp_tool
    from tools import mcp_tool_loop
    from tools.mcp_oauth import _get_token_dir, _safe_filename

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_tool, "_MCP_AVAILABLE", True)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_INTERVAL", _FAR)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_MAX_INTERVAL", _FAR)
    monkeypatch.setattr(mcp_tool, "_MAX_INITIAL_CONNECT_RETRIES", 0)
    monkeypatch.setattr(mcp_tool, "_MAX_RECONNECT_RETRIES", 0)
    token = _get_token_dir(tmp_path) / f"{_safe_filename(SERVER)}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(_REJECTED, encoding="utf-8")
    wakes = []

    def counted_wake(server):
        wakes.append(getattr(server, "name", None))
        return True  # counted at the discovery boundary; deliberately does NOT revive the task

    monkeypatch.setattr(mcp_tool_loop, "_signal_reconnect", counted_wake)
    try:
        yield SimpleNamespace(home=tmp_path, token=token, wakes=wakes)
    finally:
        mcp_tool._servers.pop(SERVER, None)
        mcp_tool._server_connecting.discard(SERVER)


async def _capture(producer):
    """Run a real producer and hand back the exception it raises, unmodified."""
    try:
        await producer()
    except Exception as exc:
        return exc
    raise AssertionError("precondition: the producer did not raise")


async def _rejected_credentials():
    """The refusal a background authorization meets when the stored credentials were rejected
    (tools/mcp_oauth.py:935 -> _raise_if_non_interactive :390-400)."""
    from tools import mcp_oauth

    handler = mcp_oauth._make_redirect_handler(0)
    with mcp_oauth.suppress_interactive_oauth():
        await handler("https://auth.s451b.example.invalid/authorize?state=s451b")


async def _callback_timeout():
    from tools import mcp_oauth

    mcp_oauth._callback_outcome({"auth_code": None, "state": None, "error": None, "iss": None}, None)


async def _user_skip():
    from tools import mcp_oauth

    mcp_oauth._callback_outcome(
        {"auth_code": None, "state": None, "error": mcp_oauth._USER_SKIPPED_SENTINEL, "iss": None}, None)


async def _transport_timeout():
    raise TimeoutError("MCP transport timed out (s451b control)")


def _port_in_use_producer(monkeypatch):
    """_start_callback_server's real port-in-use refusal (tools/mcp_oauth.py:957-961). The bind is
    refused by a stub HTTPServer, so no socket is bound and the result does not depend on the host's
    SO_REUSEADDR semantics."""
    from tools import mcp_oauth

    class _PortTaken:
        def __init__(self, *_args, **_kwargs):
            self.allow_reuse_address = False

        def server_bind(self):
            raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr(mcp_oauth, "HTTPServer", _PortTaken)

    async def produce():
        mcp_oauth._start_callback_server(49152, object)

    return produce


def _raising(producer):
    async def step(_task):
        raise await _capture(producer)

    return step


async def _revived_on_the_same_credentials(task):
    """A connect that PROVES healthy on unchanged credentials, as when the refusal was transient on the
    server side. _mark_session_proven is the real health hook (tools/mcp_tool_health.py:239-259)."""
    task._ever_connected = True
    task.session = object()
    task._ready.set()
    task._mark_session_proven()
    task.session = None
    return "reconnect"


def _scripted_task(steps):
    from tools.mcp_tool import MCPServerTask

    class _ScriptedTask(MCPServerTask):
        def __init__(self, server_name):
            super().__init__(server_name)
            self.script_calls = 0

        def _deregister_tools(self):
            self._registered_tool_names = []

        async def _run_http(self, config):
            self.script_calls += 1
            step = steps[min(self.script_calls, len(steps)) - 1]
            return await step(self)

    return _ScriptedTask(SERVER)


async def _until(predicate, what, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


async def _stop(task, run_task):
    task._shutdown_event.set()
    task._reconnect_event.set()
    try:
        await asyncio.wait_for(run_task, timeout=10)
    except asyncio.TimeoutError:
        run_task.cancel()


def _discovery_passes(count):
    from tools import mcp_tool_discovery as discovery

    for _ in range(count):
        discovery._select_new_servers({SERVER: dict(CONFIG)})


@pytest.mark.no_isolate
def test_rejected_credentials_arm_the_park_until_the_token_file_changes(park_env):
    """ARMING red (S4.5.1b-arm, R7:184). Rejected credentials park the server. Routine discovery must
    then leave it alone while the token file is unchanged (PLAN-02:346), and wake it exactly once
    after a re-authorization rewrites that file."""
    from tools import mcp_tool
    from tools.mcp_oauth import OAuthNonInteractiveError

    async def scenario():
        refused = await _capture(_rejected_credentials)
        assert isinstance(refused, OAuthNonInteractiveError), "precondition: the real background refusal"
        task = _scripted_task([_raising(_rejected_credentials)])
        mcp_tool._servers[SERVER] = task
        run_task = asyncio.ensure_future(task.run(dict(CONFIG)))
        try:
            await _until(lambda: task.script_calls >= 1 and task._was_parked, "the auth park")
            _discovery_passes(PASSES)
            silenced = park_env.wakes.count(SERVER)
            park_env.token.write_text(_REAUTHORIZED, encoding="utf-8")
            _discovery_passes(1)
            return silenced, park_env.wakes.count(SERVER) - silenced
        finally:
            await _stop(task, run_task)

    silenced, after_change = asyncio.run(scenario())
    assert silenced == 0, (
        f"ARMING RED: a server parked on rejected credentials was re-nudged {silenced} time(s) in "
        f"{PASSES} discovery passes with its token file unchanged. Nothing arms _auth_park at runtime "
        "(only the initializer at tools/mcp_tool.py:382 writes it), so every pass replays the "
        "rejected credentials")
    assert after_change == 1, "a re-authorization that rewrote the token file must wake the server exactly once"


@pytest.mark.no_isolate
def test_revival_clears_the_park_so_a_later_transport_park_is_woken(park_env):
    """CLEARING red (S4.5.1b-clear, R7:185).

    Steps:
      1. Rejected credentials park the server; discovery must stay silent (the arming precondition).
      2. An explicit reconnect (as from ``hermes mcp login`` or a manual refresh, never discovery)
         revives it on the SAME credentials, and the session proves healthy.
      3. A transport drop then parks it again. That is a transport park, so routine discovery must
         wake it on every pass. A stale arming left over from step 1 would silence it for good.

    At base this test FAILS AT STEP 1 (no arming), which is the arming red. It is a clearing red only
    once arming lands.
    """
    from tools import mcp_tool

    async def scenario():
        steps = [_raising(_rejected_credentials), _revived_on_the_same_credentials, _raising(_transport_timeout)]
        task = _scripted_task(steps)
        mcp_tool._servers[SERVER] = task
        run_task = asyncio.ensure_future(task.run(dict(CONFIG)))
        try:
            await _until(lambda: task.script_calls >= 1 and task._was_parked, "the auth park")
            _discovery_passes(PASSES)
            armed_wakes = park_env.wakes.count(SERVER)
            if armed_wakes:
                return armed_wakes, None
            task._reconnect_event.set()
            await _until(lambda: task.script_calls >= 3 and task._was_parked, "the transport park after revival")
            before = park_env.wakes.count(SERVER)
            _discovery_passes(PASSES)
            return armed_wakes, park_env.wakes.count(SERVER) - before
        finally:
            await _stop(task, run_task)

    armed_wakes, woken_after_revival = asyncio.run(scenario())
    assert armed_wakes == 0, (
        f"PRECONDITION (ARMING) RED, which is this test's red at base: discovery woke the auth-parked server "
        f"{armed_wakes} time(s) in {PASSES} passes; nothing arms _auth_park at runtime yet")
    assert woken_after_revival == PASSES, (
        f"CLEARING RED: after a revival on the same credentials and a later transport park, discovery "
        f"woke the server {woken_after_revival} of {PASSES} times; a stale _auth_park must be cleared "
        "when the session proves healthy (tools/mcp_tool_health.py:239-259)")


_CONTROLS = ("port_in_use", "callback_timeout", "user_skip", "transport_timeout")


@pytest.mark.no_isolate
@pytest.mark.parametrize("failure", _CONTROLS)
def test_non_credential_failures_never_arm_the_park(park_env, monkeypatch, failure):
    """CONTROLS (expected GREEN at base, and green after a correct fix). These parks are not rejected
    credentials, so discovery keeps waking them on every pass. Port in use, callback timeout and user
    skip are all OAuthNonInteractiveError, which _is_auth_error accepts; arming on _is_auth_error
    alone would silence them (B-BLK-12's first bullet)."""
    from tools import mcp_tool

    producers = {
        "port_in_use": _port_in_use_producer(monkeypatch) if failure == "port_in_use" else None,
        "callback_timeout": _callback_timeout,
        "user_skip": _user_skip,
        "transport_timeout": _transport_timeout,
    }
    producer = producers[failure]

    async def scenario():
        await _capture(producer)  # precondition: the real producer raises
        task = _scripted_task([_raising(producer)])
        mcp_tool._servers[SERVER] = task
        run_task = asyncio.ensure_future(task.run(dict(CONFIG)))
        try:
            await _until(lambda: task.script_calls >= 1 and task._was_parked, f"the {failure} park")
            _discovery_passes(PASSES)
            return park_env.wakes.count(SERVER)
        finally:
            await _stop(task, run_task)

    woken = asyncio.run(scenario())
    assert woken == PASSES, (
        f"a {failure} park is not a credential rejection and must keep its discovery wake: "
        f"woken {woken} of {PASSES} times")
