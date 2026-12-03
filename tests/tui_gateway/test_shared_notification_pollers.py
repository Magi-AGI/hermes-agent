"""S4: notification polling is shared, not one thread per session.

A thread per window woke every 0.5 s on the one process-wide completion queue, so N windows ran N threads and 2N
timed wakeups/s before any event arrived. These tests pin the contract the shared pollers must keep: the thread count
does not grow with sessions, one session's failing step never hides another session's events, a retiring session's
events still get its shutdown drain, and a finalized session stops being polled.
"""

from __future__ import annotations

import queue as queue_mod
import threading
import time

import pytest

import tui_gateway.server as server
from tools.process_registry import RegistryLockTimeout, process_registry


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _hub_threads():
    return [t for t in threading.enumerate() if t.name.startswith("tui-notif-poller-") and t.is_alive()]


def _retire_all():
    with server._notif_hub_lock:
        entries = list(server._notif_entries)
    for entry in entries:
        entry.stop.set()
    server._notif_cadence_wake.set()
    for thread in list(server._notif_hub_threads.values()):
        thread.join(timeout=3.0)


@pytest.fixture
def hub(monkeypatch):
    """A clean hub on an isolated queue, with the cadence steps recorded instead of run."""
    _retire_all()
    assert not _hub_threads(), "a shared poller from an earlier test is still alive"
    isolated: queue_mod.Queue = queue_mod.Queue()
    monkeypatch.setattr(process_registry, "completion_queue", isolated)
    monkeypatch.setattr(server, "_wire_desktop_sinks", lambda: None)
    cadence: list = []
    monkeypatch.setattr(server, "_poll_bot_live_delivery_guarded", lambda sid, s, now: cadence.append(sid))
    monkeypatch.setattr(server, "_maybe_fire_tui_loop_tick", lambda sid, s: None)
    monkeypatch.setattr(server, "_maybe_fire_tui_heartbeat_tick", lambda sid, s: None)
    monkeypatch.setattr(server, "_notif_poll_kanban", lambda sid, s: None)
    for name in ("_BOT_DELIVERY_POLL_SECONDS", "_LOOP_POLL_SECONDS", "_KANBAN_POLL_SECONDS"):
        monkeypatch.setattr(server, name, 0.05)
    yield isolated, cadence
    _retire_all()


def _register(monkeypatch, sid: str) -> tuple[dict, threading.Event]:
    session = {"session_key": f"key-{sid}", "history": [], "history_lock": threading.Lock(), "running": False}
    monkeypatch.setitem(server._sessions, sid, session)
    return session, server._start_notification_poller(sid, session)


def _event(owner_sid: str, n: int) -> dict:
    return {"type": "completion", "session_id": f"proc-{owner_sid}-{n}", "origin_ui_session_id": owner_sid}


def test_thread_count_does_not_scale_with_sessions(hub, monkeypatch):
    _register(monkeypatch, "only")
    assert _wait_for(lambda: len(_hub_threads()) == 2)
    one = sorted(t.name for t in _hub_threads())

    for i in range(15):
        _register(monkeypatch, f"s{i}")
    assert _wait_for(lambda: len(server._notif_entries) == 16)
    assert sorted(t.name for t in _hub_threads()) == one, "registering more sessions started more threads"

    _retire_all()
    assert _wait_for(lambda: not _hub_threads()), "shared pollers outlived every session"


def test_one_sessions_failure_does_not_hide_anothers_events(hub, monkeypatch):
    isolated, _cadence = hub
    delivered: list = []

    def handle(sid, session, events, emitted, registry, fmt, deferred, *, owned=False):
        if sid == "a":
            raise RegistryLockTimeout("simulated wedged registry holder")
        delivered.extend((sid, e["session_id"]) for e in events)

    monkeypatch.setattr(server, "_notif_handle_ready", handle)
    failures: list = []
    monkeypatch.setattr(server, "_notif_log_failure", lambda what, exc: failures.append((what, type(exc).__name__)))
    _register(monkeypatch, "a")
    _register(monkeypatch, "b")
    # One batch carrying both sessions' events: A's step raises, B's must still run.
    for evt in (_event("a", 1), _event("b", 1), _event("a", 2), _event("b", 2)):
        isolated.put(evt)

    assert _wait_for(lambda: len(delivered) == 2)
    assert sorted(delivered) == [("b", "proc-b-1"), ("b", "proc-b-2")]
    assert any("session a" in what and kind == "RegistryLockTimeout" for what, kind in failures), failures
    assert len(_hub_threads()) == 2, "a failing session took a shared poller down"


def test_retiring_session_drains_its_events_and_the_rest_keep_polling(hub, monkeypatch):
    isolated, cadence = hub
    seen: list = []

    def handle(sid, session, events, emitted, registry, fmt, deferred, *, owned=False):
        for evt in events:
            owner = evt["origin_ui_session_id"]
            if owner != sid:  # foreign: deferred during a drain, else back on the queue, as the real gate does
                (deferred.append if deferred is not None else registry.completion_queue.put)(evt)
                continue
            seen.append((sid, evt["session_id"], "drain" if deferred is not None else "live"))

    monkeypatch.setattr(server, "_notif_handle_ready", handle)
    _session_a, stop_a = _register(monkeypatch, "a")
    _register(monkeypatch, "b")
    assert _wait_for(lambda: {"a", "b"} <= set(cadence))

    with server._notif_hub_lock:  # queue both events and retire A together; whatever the hub dequeues meanwhile
        isolated.put(_event("a", 1))  # reaches A's drain before any live session
        isolated.put(_event("b", 1))
        stop_a.set()

    assert _wait_for(lambda: ("b", "proc-b-1", "live") in seen)
    assert _wait_for(lambda: any(s == "a" and pid == "proc-a-1" for s, pid, _ in seen)), seen
    assert not any(s == "b" and pid == "proc-a-1" for s, pid, _ in seen), "B consumed A's event"

    cadence.clear()
    assert _wait_for(lambda: cadence.count("b") >= 3), "B stopped being polled after A retired"
    assert "a" not in cadence, "the retired session is still being polled"


class _FlipEntry(server._NotifEntry):
    """An entry whose retirement flips between two looks, as an unlocked ``_finalize_session`` can make it."""

    __slots__ = ("looks",)

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.looks = 0

    def retired(self) -> bool:
        self.looks += 1
        return self.looks > 1


def test_retirement_flipping_between_looks_still_gets_the_shutdown_drain(hub, monkeypatch):
    """Regression (R3 review, blocker 1): one pass read retirement twice, once to collect the retired and once to keep
    the live, so an entry that retired in between landed in neither list and its events never reached its drain."""
    isolated, _cadence = hub
    handled: list = []

    def handle(sid, session, events, emitted, registry, fmt, deferred, *, owned=False):
        handled.extend((sid, e["session_id"], "drain" if deferred is not None else "live") for e in events)

    monkeypatch.setattr(server, "_notif_handle_ready", handle)
    session = {"session_key": "key-flip", "history": [], "history_lock": threading.Lock(), "running": False}
    entry = _FlipEntry("flip", session, threading.Event())
    isolated.put(_event("flip", 1))
    with server._notif_hub_lock:
        server._notif_entries.append(entry)

    loop = threading.Thread(target=server._notif_events_loop, name="flip-events-loop", daemon=True)
    loop.start()
    loop.join(timeout=5.0)

    assert not loop.is_alive(), "the events loop must end once its only session has retired"
    assert entry not in server._notif_entries
    assert handled == [("flip", "proc-flip-1", "drain")], "the retiring entry lost its shutdown drain"


def test_a_failing_retirement_drain_keeps_a_live_sessions_queued_event(hub, monkeypatch):
    """Regression (R3 review, blocker 2): the shutdown drain takes the whole process-wide queue in one batch; when the
    retiring session's handler raised on its own event, the live session's event queued behind it was neither
    requeued nor handled."""
    isolated, _cadence = hub
    received: list = []

    def handle(sid, session, events, emitted, registry, fmt, deferred, *, owned=False):
        if sid == "a":
            raise RegistryLockTimeout("simulated wedged registry holder")
        received.extend(e["session_id"] for e in events if e["origin_ui_session_id"] == sid)

    monkeypatch.setattr(server, "_notif_handle_ready", handle)
    failures: list = []
    monkeypatch.setattr(server, "_notif_log_failure", lambda what, exc: failures.append(what))
    # A was finalized and popped before the hub's first pass, with its event queued ahead of B's.
    session_a = {"session_key": "key-a", "history": [], "history_lock": threading.Lock(), "running": False,
                 "_finalized": True}
    retiring = server._NotifEntry("a", session_a, threading.Event())
    retiring.stop.set()
    isolated.put(_event("a", 1))
    isolated.put(_event("b", 1))
    with server._notif_hub_lock:
        server._notif_entries.append(retiring)
    _register(monkeypatch, "b")

    assert _wait_for(lambda: received == ["proc-b-1"]), (received, failures)
    assert any(what.startswith("notification shutdown drain failed (session a)") for what in failures), failures


def test_finalized_session_stops_being_polled(hub, monkeypatch):
    _isolated, cadence = hub
    session_a, _stop = _register(monkeypatch, "a")
    _register(monkeypatch, "b")
    assert _wait_for(lambda: "a" in cadence)

    session_a["_finalized"] = True
    assert _wait_for(lambda: all(e.sid != "a" for e in server._notif_entries))
    cadence.clear()
    assert _wait_for(lambda: cadence.count("b") >= 3)
    assert "a" not in cadence
