"""S4.5.6: headless MCP auth notification queue (RED; NEVER EXECUTED).

Item: S4.5.6 (PLAN-02-TRACKS-HOST-HARDENING.md:351). Status semantics follow P1-B9
(REVIEW-LANE-B-AUTHORIZE-FENCE-v1.md:75), as fence v3 restates them in
DOC-B-V3-SLICE2-FENCE-V3-UNACCEPTED.md sections 2.2 and 2.4 (an UNACCEPTED draft). That covers
v2 section 12 (V2:716-768) and the v2 section 16 queue list (V2:880).

NEVER EXECUTED. This file was authored in a no-execution pass: it has not been run,
imported, collected or compiled. Every expectation is a prediction, not an observation.

"At base" means this worktree as it stands: HEAD 786120ffcd plus this lane's uncommitted change
set (R-39 / R-75).

Why it is RED at base
---------------------
* ABSENCE red, labelled in the failure text: tools/mcp_auth_queue.py does not exist. Every test
  here starts by importing it and fails with an AssertionError, never a skip, when it is missing.
  That red proves absence only.
* PRODUCER red (test_auth_park_enqueues_exactly_one_pending_record). Even after the module
  exists, this test stays red until the S4.5.1b arm site writes the record, because nothing
  arms at runtime today. The only write of _auth_park is the annotated initializer at
  tools/mcp_tool.py:382. This test is the guard against queue tests that pass with no producer
  wired.

Controls
--------
* test_transport_timeout_park_enqueues_zero_records is red at base only through absence. Once
  the module exists it must be green: a transport park must never raise an auth notice
  (S4.5.10, PLAN-02:355).

False-green exclusions built in
-------------------------------
* Producer wiring is asserted by driving the real MCPServerTask.run
  (tools/mcp_tool_server_run.py:342-384) through a real background refusal, produced by
  tools/mcp_oauth.py:935 through _make_redirect_handler. No test calls the arm site directly,
  and none writes _auth_park.
* "No browser" is observed through the autouse recorder (tests/conftest.py:812-839). Forcing
  interactivity is recorded through a replaced force_interactive_oauth.
* The import fence ("the queue imports nothing from tools.mcp_oauth*", V2:726) is checked
  through the module's runtime namespace, never by reading source.
* Epochs come from utils.file_content_signature (utils.py:161), which is base product code.
  Nothing here is premised on credential_stamp existing in product code.

Exclusions, with reasons
------------------------
* v2's two claim() items ("claim as follower -> already in progress, no browser" and "claim as
  leader -> force_interactive_oauth exactly once", V2:764-765). v2's claim() needed the fence
  (V2:728), but the queue may not import tools.mcp_oauth* (V2:726). Fence v3 therefore routes a
  click to the existing explicit-login path (P1-B9 in DOC-B-V3-SLICE2), which takes the fence as
  an explicit leader. Those two behaviours become integration reds on the login path, not
  queue reds.

At-risk suites, which must stay green; this file edits none of them:
test_mcp_failure_classification.py, test_mcp_circuit_breaker.py, test_mcp_register_wakes_stale.py,
test_mcp_parked_probe_no_browser.py, test_mcp_discovery_cross_process.py, test_mcp_cimd.py,
test_mcp_interactive_oauth_config.py.

Headless only: no UI, no i18n, no apps/desktop/src/store/notifications.ts.
"""

import asyncio
import json
import stat

import pytest

QUEUE = "tools.mcp_auth_queue"
SERVER = "q456-srv"
PARK_SERVER = "q456-park-srv"
PARK_CONFIG = {"url": "https://mcp.q456.example.invalid/mcp", "auth": "oauth"}
_FAR = 10 ** 6


def _queue():
    """Import tools.mcp_auth_queue, or fail with an ABSENCE RED (an AssertionError, never a skip)."""
    import importlib

    try:
        return importlib.import_module(QUEUE)
    except ModuleNotFoundError as exc:
        if exc.name != QUEUE:
            raise
        raise AssertionError(
            "ABSENCE RED: tools/mcp_auth_queue.py does not exist yet; fence v3 (DOC-B-V3-SLICE2 "
            "section 2.4) introduces it. This red proves absence only.") from None


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _records_for(queue, server):
    return [record for record in queue.list_pending() if record["server_name"] == server]


def test_four_observers_one_need_one_record(home):
    """Four windows notice one re-auth need. That makes exactly one record per (server, epoch), with
    observer_count 4 (PLAN-02:351; V2:753)."""
    queue = _queue()
    for _ in range(4):
        queue.record_auth_needed(SERVER, "epoch-1", "auth_required")
    records = _records_for(queue, SERVER)
    assert len(records) == 1, records
    assert records[0]["observer_count"] == 4
    assert records[0]["state"] == "pending"
    assert records[0]["epoch"] == "epoch-1"


def test_a_second_record_only_after_the_token_file_changes(home):
    """Re-observing unchanged credentials adds nothing. A real change to the token file is a new
    auth epoch, so it gets a second record."""
    queue = _queue()
    from utils import file_content_signature

    token = home / "mcp-tokens" / f"{SERVER}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text('{"access_token": "v1", "token_type": "Bearer"}', encoding="utf-8")

    def observe():
        queue.record_auth_needed(SERVER, queue.auth_epoch(file_content_signature(token)), "auth_required")

    observe()
    observe()
    assert len(_records_for(queue, SERVER)) == 1, "unchanged credentials must not create a second record"
    token.write_text('{"access_token": "v2-rotated", "token_type": "Bearer"}', encoding="utf-8")
    observe()
    records = _records_for(queue, SERVER)
    assert len(records) == 2, records
    assert sorted(record["observer_count"] for record in records) == [1, 2]


def test_identical_rewrite_yields_a_new_epoch_and_exactly_one_extra_record(home):
    """The declared bias (V2:609-620): an atomic rewrite with identical bytes is a new file, so the
    stamp and the epoch change, and it costs exactly one extra record with observer_count 1."""
    queue = _queue()
    from utils import atomic_json_write, file_content_signature

    token = home / "mcp-tokens" / f"{SERVER}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    body = {"access_token": "AAAA", "token_type": "Bearer"}
    atomic_json_write(token, body, mode=0o600)
    first = queue.auth_epoch(file_content_signature(token))
    queue.record_auth_needed(SERVER, first, "auth_required")
    atomic_json_write(token, body, mode=0o600)
    second = queue.auth_epoch(file_content_signature(token))
    assert second != first, "an identical-bytes rewrite must still read as a new epoch (prefer an extra wake)"
    queue.record_auth_needed(SERVER, second, "auth_required")
    records = _records_for(queue, SERVER)
    assert len(records) == 2, records
    assert [record["observer_count"] for record in records if record["epoch"] == second] == [1]


def test_pending_is_a_notice_never_consent(home, monkeypatch, _neutralize_webbrowser):
    """A pending record is a notice. Writing one never forces interactive OAuth and never opens a
    browser, and the queue binds nothing from tools.mcp_oauth* (V2:720-726)."""
    queue = _queue()
    from tools import mcp_oauth

    forced = []
    monkeypatch.setattr(mcp_oauth, "force_interactive_oauth", lambda *args, **kwargs: forced.append(1))
    queue.record_auth_needed(SERVER, "epoch-4", "auth_required")
    assert forced == [], "recording a notice must never force interactive OAuth"
    assert _neutralize_webbrowser == [], "recording a notice must never open a browser"
    assert _records_for(queue, SERVER)[0]["state"] == "pending"
    oauth_bound = sorted(
        name for name, value in vars(queue).items()
        if str(getattr(value, "__name__", "") or "").startswith("tools.mcp_oauth")
        or str(getattr(value, "__module__", "") or "").startswith("tools.mcp_oauth"))
    assert oauth_bound == [], f"tools.mcp_auth_queue must bind nothing from tools.mcp_oauth*: {oauth_bound}"


def test_unavailable_is_reportable_and_survives_reobservation(home):
    """An unavailable record is a terminal report. It stays listed, a re-observation bumps its
    counters, and a later plain notice must not launder it back to pending (V2:732-737)."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-5", "leader_failed", state="unavailable")
    first_seen = _records_for(queue, SERVER)
    queue.record_auth_needed(SERVER, "epoch-5", "leader_failed", state="unavailable")
    queue.record_auth_needed(SERVER, "epoch-5", "auth_required")
    records = _records_for(queue, SERVER)
    assert len(records) == 1, records
    assert records[0]["state"] == "unavailable", "unavailable must never be downgraded to pending"
    assert records[0]["observer_count"] == 3
    assert records[0]["last_seen_wall"] >= first_seen[0]["last_seen_wall"]


def test_adopted_without_a_stamp_change_is_not_resolved(home):
    """Adopting a leader that finished without moving the stamp is not success. It must be written as
    unavailable with reason leader_failed, and it stays listed (V2:746-747)."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-6", "auth_required")
    assert queue.resolve(SERVER, "epoch-6", "adopted_no_change", new_epoch="epoch-6") == "unavailable"
    records = _records_for(queue, SERVER)
    assert len(records) == 1, records
    assert records[0]["state"] == "unavailable"
    assert records[0]["reason_class"] == "leader_failed"


def test_resolved_requires_a_changed_epoch(home):
    """resolved is written only when the stamp actually moved: new_epoch is set and differs (V2:745)."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-7", "auth_required")
    assert queue.resolve(SERVER, "epoch-7", "ok", new_epoch="epoch-7") != "resolved"
    assert queue.resolve(SERVER, "epoch-7", "ok", new_epoch=None) != "resolved"
    assert len(_records_for(queue, SERVER)) == 1, "a refused resolution must leave the record listed"
    assert queue.resolve(SERVER, "epoch-7", "ok", new_epoch="epoch-7b") == "resolved"
    assert _records_for(queue, SERVER) == [], "a resolved record leaves the pending surface"


def test_list_pending_is_a_pure_read(home):
    """list_pending() writes nothing, and mutating what it returns never reaches the store (V2:754)."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-8", "auth_required")
    store = home / "mcp" / "auth-queue.json"
    before = store.read_bytes()
    listed = queue.list_pending()
    for record in listed:
        record["state"] = "resolved"
    listed.clear()
    again = queue.list_pending()
    assert store.read_bytes() == before, "list_pending must not write the store"
    assert [record["state"] for record in again if record["server_name"] == SERVER] == ["pending"]


def test_store_lives_in_the_profile_home(home):
    """The store is profile-scoped: <HERMES_HOME>/mcp/auth-queue.json, resolved at call time (V2:752)."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-9", "auth_required")
    store = home / "mcp" / "auth-queue.json"
    assert store.exists(), "the queue store must live under the active profile home"
    assert json.loads(store.read_text(encoding="utf-8")), "the store must hold the record just written"


@pytest.mark.linux_only
def test_store_is_private_0600(home):
    """The POSIX half of V2:535: the store is written 0600 even though it holds no secret."""
    queue = _queue()
    queue.record_auth_needed(SERVER, "epoch-9b", "auth_required")
    store = home / "mcp" / "auth-queue.json"
    assert stat.S_IMODE(store.stat().st_mode) == 0o600


# ── Producer wiring: a real server task parks; the queue must hear about it ───────────────────────


@pytest.fixture
def park_env(monkeypatch, tmp_path):
    """A real parked-server setting. The self-probe is pushed out of range, discovery wakes are only
    counted, and a token file stands in for the rejected credentials."""
    from tools import mcp_tool
    from tools import mcp_tool_loop
    from tools.mcp_oauth import _get_token_dir, _safe_filename

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_tool, "_MCP_AVAILABLE", True)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_INTERVAL", _FAR)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_MAX_INTERVAL", _FAR)
    monkeypatch.setattr(mcp_tool, "_MAX_INITIAL_CONNECT_RETRIES", 0)
    token = _get_token_dir(tmp_path) / f"{_safe_filename(PARK_SERVER)}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text('{"access_token": "rejected-q456", "refresh_token": "rejected-q456", '
                     '"token_type": "Bearer"}', encoding="utf-8")
    monkeypatch.setattr(mcp_tool_loop, "_signal_reconnect", lambda server: True)
    try:
        yield tmp_path
    finally:
        mcp_tool._servers.pop(PARK_SERVER, None)
        mcp_tool._server_connecting.discard(PARK_SERVER)


async def _capture(producer):
    """Run a real producer and hand back the exception it raises, unmodified."""
    try:
        await producer()
    except Exception as exc:
        return exc
    raise AssertionError("precondition: the producer did not raise")


async def _background_refusal():
    """The real refusal a background authorization meets (tools/mcp_oauth.py:935 -> :390-400)."""
    from tools import mcp_oauth

    handler = mcp_oauth._make_redirect_handler(0)
    with mcp_oauth.suppress_interactive_oauth():
        await handler("https://auth.q456.example.invalid/authorize?state=q456")


async def _transport_timeout():
    raise TimeoutError("MCP transport timed out (q456 control)")


def _park_once(producer):
    """Drive a real MCPServerTask through one failing connect and wait until it has parked."""
    from tools import mcp_tool
    from tools.mcp_tool import MCPServerTask

    class _ScriptedTask(MCPServerTask):
        def __init__(self, server_name):
            super().__init__(server_name)
            self.script_calls = 0

        def _deregister_tools(self):
            self._registered_tool_names = []

        async def _run_http(self, config):
            self.script_calls += 1
            raise await _capture(producer)

    async def scenario():
        task = _ScriptedTask(PARK_SERVER)
        mcp_tool._servers[PARK_SERVER] = task
        run_task = asyncio.ensure_future(task.run(dict(PARK_CONFIG)))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        try:
            while not (task.script_calls >= 1 and task._was_parked):
                if loop.time() > deadline:
                    raise AssertionError("timed out waiting for the park")
                await asyncio.sleep(0.01)
        finally:
            task._shutdown_event.set()
            task._reconnect_event.set()
            try:
                await asyncio.wait_for(run_task, timeout=10)
            except asyncio.TimeoutError:
                run_task.cancel()

    asyncio.run(scenario())


@pytest.mark.no_isolate
def test_auth_park_enqueues_exactly_one_pending_record(park_env):
    """PRODUCER red. A server parked on rejected credentials, through the real background refusal,
    must leave exactly one pending record. That record is what makes interactive_oauth: false humane
    (PLAN-02:351). It stays red until the S4.5.1b arm site enqueues (DOC-B-V3-SLICE2 S-8)."""
    queue = _queue()
    _park_once(_background_refusal)
    records = _records_for(queue, PARK_SERVER)
    assert len(records) == 1, (
        f"PRODUCER RED: an auth park left {len(records)} queue record(s); the arm site "
        "(tools/mcp_tool_server_run.py:490-498, R-76) must record exactly one pending notice")
    assert records[0]["state"] == "pending"


@pytest.mark.no_isolate
def test_transport_timeout_park_enqueues_zero_records(park_env):
    """Control (S4.5.10, PLAN-02:355). A transport TimeoutError park is not an auth need and must leave
    zero records. It is red at base only because the module is absent."""
    queue = _queue()
    _park_once(_transport_timeout)
    assert _records_for(queue, PARK_SERVER) == [], "a transport park must never enqueue an auth notice"
