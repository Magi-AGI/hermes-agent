"""``session.history``'s full read must serve durable truth, and compacted history must keep its identity.

Item 4.1 (S6/B3): a keyed session whose store cannot be opened or read gets an error, never its in-memory
copy (the post-compaction MODEL projection) served as if it were the durable display transcript. The tail
arm already fails closed this way; the full-read arm suppressed the failure and answered from memory.

Item 4.2 (prerequisite, trace only, no production change): the gateway display projection of an
in-place-compacted session keeps every visible user turn's durable identity and its display typing. The
oracle is the fixture's own appended row ids and types, not the projector compared with itself.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import tui_gateway.server as server
from agent.context_compressor import HISTORICAL_TASK_HEADING, SUMMARY_PREFIX, _SUMMARY_END_MARKER
from agent.system_turn_display import SYSTEM_NOTICE_DISPLAY_KIND
from hermes_state import SessionDB

SENTINEL = "MEMORY-ONLY-SENTINEL"
RUNTIME_ID = "rt-history-projection"
# A pure compaction handoff in the canonical production shape (prefix, historical heading, end marker), so
# every marker-aware helper treats it exactly as it treats a real carrier.
CARRIER = f"{SUMMARY_PREFIX}\n\n{HISTORICAL_TASK_HEADING}\nold work\n\n{_SUMMARY_END_MARKER}"


@pytest.fixture(autouse=True, scope="module")
def _code_under_test_is_this_checkout():
    """The modules under test must come from the checkout holding this file (tests/conftest.py puts its root
    first on sys.path), never from another tree that an editable install maps the same names to."""
    import agent.compaction_display
    import hermes_state_messages
    import tui_gateway.methods_session
    import tui_gateway.session_history

    root = Path(__file__).resolve().parents[2]
    for module in (server, tui_gateway.methods_session, tui_gateway.session_history, hermes_state_messages,
                   agent.compaction_display):
        origin = Path(module.__file__).resolve()
        assert origin.is_relative_to(root), f"{module.__name__} was imported from {origin}, not under {root}"


@pytest.fixture
def db(tmp_path):
    handle = SessionDB(db_path=tmp_path / "state.db")
    yield handle
    handle.close()


def _clock():
    # Explicit, strictly increasing timestamps: rows equal in (role, content, timestamp) share one display identity.
    return iter(float(second) for second in range(1_000, 2_000))


def _compact_in_place(db, sid):
    """Archive every active row in place (active=0, compacted=1, ids kept) behind one pure carrier."""
    db.archive_and_compact(sid, [{"role": "user", "content": CARRIER}], tail_count=0)


def _user_identity(projected):
    return [(m.get("row_id"), m.get("text"), m.get("display_kind")) for m in projected if m.get("role") == "user"]


def _live_record(session_key):
    record = {"history": [{"role": "user", "content": SENTINEL}], "history_lock": threading.Lock(),
              "running": False, "agent": None}
    if session_key:
        record["session_key"] = session_key
    return record


def _session_history():
    return server.handle_request({"id": "1", "method": "session.history", "params": {"session_id": RUNTIME_ID}})


_DISPLAY_READS = {
    # A warm session switch (tui_gateway/server.py _live_visible_history).
    "warm_switch_read": lambda db, sid: db.get_messages_as_conversation(
        sid, include_ancestors=True, include_row_ids=True, include_compacted=True),
    # What a cold session.resume paints.
    "cold_resume": lambda db, sid: db.get_resume_conversations(sid)[1],
}


@pytest.mark.parametrize("read", sorted(_DISPLAY_READS))
def test_gateway_display_preserves_every_visible_user_turn_identity(db, read):
    sid, clock = "answered", _clock()
    db.create_session(sid, source="desktop")
    expected = []
    for epoch, turns in ((0, 2), (1, 1)):
        for turn in range(turns):
            text = f"epoch {epoch} user {turn}"
            expected.append((db.append_message(sid, "user", content=text, timestamp=next(clock)), text, None))
            db.append_message(sid, "assistant", content=f"epoch {epoch} reply {turn}", timestamp=next(clock))
        if epoch == 0:
            _compact_in_place(db, sid)

    projected = server._history_to_messages(_DISPLAY_READS[read](db, sid))

    # Independent oracle: the ids and texts the fixture itself appended, archived turns included.
    assert _user_identity(projected) == expected
    # Cross-path agreement with the REST display read (display_order SQL, no decode-time replay dedupe).
    # It shares the projector and the display-generation identity policy, so it is a cross-check only.
    rest = server._history_to_messages(
        [{**row, "_row_id": row["id"]} for row in db.get_messages(sid, include_compacted=True)])
    assert _user_identity(rest) == _user_identity(projected)


def test_archiving_does_not_change_how_earlier_turns_project(db):
    sid, clock = "typed", _clock()
    db.create_session(sid, source="desktop")
    db.append_message(sid, "user", content="plain ask", timestamp=next(clock))
    db.append_message(sid, "assistant", content="", timestamp=next(clock), tool_calls=[
        {"id": "call-1", "type": "function", "function": {"name": "terminal", "arguments": '{"command": "ls"}'}}])
    db.append_message(sid, "tool", content="ok", tool_call_id="call-1", tool_name="terminal", timestamp=next(clock))
    db.append_message(sid, "assistant", content="done", timestamp=next(clock))
    notice_id = db.append_message(sid, "user", content="fixture notice 7f3a",
                                  display_kind=SYSTEM_NOTICE_DISPLAY_KIND, timestamp=next(clock))
    db.append_message(sid, "assistant", content="noted", timestamp=next(clock))
    expected_notice = {"row_id": notice_id, "text": "fixture notice 7f3a", "display_kind": SYSTEM_NOTICE_DISPLAY_KIND}

    def _notice(projected):
        rows = [m for m in projected if m.get("row_id") == notice_id]
        assert len(rows) == 1, projected
        return {key: rows[0].get(key) for key in expected_notice}

    before = server._history_to_messages(
        db.get_messages_as_conversation(sid, include_ancestors=True, include_row_ids=True))
    _compact_in_place(db, sid)
    after = server._history_to_messages(
        db.get_messages_as_conversation(sid, include_ancestors=True, include_row_ids=True, include_compacted=True))

    assert after == before
    # The typing half is tied to the fixture's own row and type, not to the projector compared with itself.
    assert _notice(before) == expected_notice
    assert _notice(after) == expected_notice


def _fail_durable_read(*_args, **_kwargs):
    raise RuntimeError("simulated durable read failure")


@pytest.mark.parametrize("store", ["read_raises", "unavailable"])
def test_session_history_full_read_never_serves_memory_as_durable(db, monkeypatch, store):
    db.create_session("stored", source="desktop")
    db.append_message("stored", "user", content="durable turn", timestamp=1_000.0)
    if store == "read_raises":
        monkeypatch.setattr(server, "_db", db)
        monkeypatch.setattr(db, "get_messages_as_conversation", _fail_durable_read)
    else:  # the store cannot be opened: _session_db yields None
        monkeypatch.setattr(server, "_get_db", lambda: None)
    monkeypatch.setitem(server._sessions, RUNTIME_ID, _live_record("stored"))

    response = _session_history()

    assert response.get("error", {}).get("code") == 5000, response
    assert SENTINEL not in json.dumps(response)


@pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "unkeyed"])
def test_session_history_serves_durable_rows_on_success(db, monkeypatch, keyed):
    db.create_session("stored", source="desktop")
    user_id = db.append_message("stored", "user", content="DURABLE-1", timestamp=1_000.0)
    reply_id = db.append_message("stored", "assistant", content="durable reply", timestamp=1_001.0)
    monkeypatch.setattr(server, "_db", db)
    monkeypatch.setitem(server._sessions, RUNTIME_ID, _live_record("stored" if keyed else None))

    response = _session_history()

    served = [(m.get("role"), m.get("text"), m.get("row_id")) for m in response["result"]["messages"]]
    if keyed:  # durable rows win; memory is never substituted
        assert served == [("user", "DURABLE-1", user_id), ("assistant", "durable reply", reply_id)]
        assert SENTINEL not in json.dumps(response)
    else:  # no persisted key: memory is all there is (the arm's own contract)
        assert served == [("user", SENTINEL, None)]
