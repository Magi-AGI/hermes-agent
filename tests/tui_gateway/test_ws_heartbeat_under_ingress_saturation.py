"""Premise test for Track 2 item 2.1: the desktop liveness probe moves from ``ping`` to ``gateway.ping``.

Characterizes ONE fault on the real WebSocket reader and dispatcher (``tui_gateway/ws.py``): no
ingress worker is free while THIS connection's reader is free. The reader answers ``gateway.ping``
itself, before any dispatch; a plain ``ping`` is handed to the ingress pool and waits for a worker.
A one-worker pool whose worker is held by a stand-in job reproduces "no free worker"; that says
nothing about how often the real 48-worker pool fills in production.

Green on the base commit by design. It pins the server behaviour the desktop change relies on; it is
not a red-first regression test and not evidence about any observed disconnect.

The controlling test thread's waits and joins all have timeouts. The two threads this file starts
(the session thread and the stand-in pool's one worker) are daemons that are only ever joined with a
timeout; the worker itself blocks on its job queue until cleanup posts its stop sentinel. If a
handshake or dispatch job never returns, the test fails after those bounded waits and leaves the
stuck daemon thread to interpreter exit. The stand-in pool is deliberately not a ThreadPoolExecutor,
whose workers are joined without a timeout both by ``shutdown(wait=True)`` and at interpreter exit.
What this file cannot bound is ``handle_ws``'s own teardown (``asyncio.to_thread`` on its loop's
default executor), reached only after the read loop ends; every ``handle_ws`` test shares that
exposure.

Each test first checks, inside the pytest worker running it, that ``tui_gateway`` and both modules
under test were imported from this checkout, so another checkout's code cannot produce the result.
"""

import asyncio
import concurrent.futures
import json
import queue
import threading
from pathlib import Path

import tui_gateway
from tui_gateway import server
from tui_gateway import ws as ws_mod

_PROBE_ID = "liveness-probe-1"
_GUARD_S = 10.0
_CHECKOUT_ROOT = Path(__file__).resolve().parents[2]


def _assert_modules_under_test_are_this_checkouts() -> None:
    """Import provenance, checked in the worker itself: an editable install could supply another checkout."""
    origins = {module.__name__: Path(module.__file__).resolve() for module in (tui_gateway, ws_mod, server)}
    foreign = {name: str(path) for name, path in origins.items() if not path.is_relative_to(_CHECKOUT_ROOT)}
    assert not foreign, f"modules under test were imported from outside {_CHECKOUT_ROOT}: {foreign}"


def _carries_probe(fn) -> bool:
    """A pool submission that dispatches OUR probe frame (not the stand-in job, not handshake setup)."""
    return any(isinstance(arg, dict) and arg.get("id") == _PROBE_ID for arg in getattr(fn, "args", ()))


class _OneWorkerIngressPool(concurrent.futures.Executor):
    """Stand-in for ``ws._INGRESS_EXECUTOR`` with one daemon worker: holding it means no worker is free."""

    def __init__(self):
        self.worker_held = threading.Event()
        self.release = threading.Event()
        self.probe_dispatch_queued = threading.Event()
        self._jobs = queue.SimpleQueue()
        self._worker = threading.Thread(target=self._work, name="p1-ingress", daemon=True)
        self._worker.start()

    def _work(self) -> None:
        while True:
            job = self._jobs.get()
            if job is None:
                return
            future, fn, args, kwargs = job
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as exc:  # delivered to the awaiting caller, as ThreadPoolExecutor does
                future.set_exception(exc)

    def submit(self, fn, /, *args, **kwargs):
        if _carries_probe(fn):
            self.probe_dispatch_queued.set()
        future = concurrent.futures.Future()
        self._jobs.put((future, fn, args, kwargs))
        return future

    def hold_only_worker(self) -> None:
        """Occupy the single worker, as another connection's slow inline request would."""

        def _hold():
            self.worker_held.set()
            # Bounded even if a cleanup path were ever skipped.
            self.release.wait(_GUARD_S * 3)

        self.submit(_hold)
        self.worker_held.wait(_GUARD_S)

    def close(self) -> None:
        """Free the held worker, cancel work it has not started, and ask it to exit. Never blocks."""
        self.release.set()
        while True:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                break
            if job is not None:
                job[0].cancel()
        self._jobs.put(None)

    def drained(self) -> bool:
        """Bounded wait for the worker to exit; a job that never returns leaves it to interpreter exit."""
        self._worker.join(_GUARD_S)
        return not self._worker.is_alive()


class _ProbeOnlyWS:
    """Client that sends one probe frame once the handshake is done, then disconnects on its next read."""

    def __init__(self, method: str, pool: _OneWorkerIngressPool):
        self._frame = json.dumps({"jsonrpc": "2.0", "id": _PROBE_ID, "method": method, "params": {}})
        self._pool = pool
        self._probe_sent = False
        self.frames: list[dict] = []
        self.probe_answered = threading.Event()

    async def accept(self):
        pass

    async def send_text(self, line):
        frame = json.loads(line)
        self.frames.append(frame)
        if frame.get("id") == _PROBE_ID:
            self.probe_answered.set()

    async def receive_text(self):
        if not self._probe_sent:
            self._probe_sent = True
            # The handshake has already used the then-free pool for resolve_skin; take the only
            # worker now, so the probe arrives while no worker is free and this reader is idle.
            self._pool.hold_only_worker()
            return self._frame
        raise ws_mod._WebSocketDisconnect()

    async def close(self):
        pass

    def probe_reply(self):
        return next((frame for frame in self.frames if frame.get("id") == _PROBE_ID), None)


class _Session:
    """``handle_ws`` on its own thread and loop, so the test thread can observe it while it is blocked."""

    def __init__(self, ws: _ProbeOnlyWS):
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, args=(ws,), name="p1-handle-ws", daemon=True)
        self._thread.start()

    def _run(self, ws):
        try:
            asyncio.run(ws_mod.handle_ws(ws))
        except BaseException as exc:  # reported by the test, not swallowed
            self.error = exc

    def finished(self) -> bool:
        self._thread.join(_GUARD_S)
        return not self._thread.is_alive()


def _start(monkeypatch, method: str):
    _assert_modules_under_test_are_this_checkouts()
    # As the sibling WS tests do: grace 0 so no orphan-reap Timer outlives the test.
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)
    pool = _OneWorkerIngressPool()
    monkeypatch.setattr(ws_mod, "_INGRESS_EXECUTOR", pool)
    ws = _ProbeOnlyWS(method, pool)
    return pool, ws, _Session(ws)


def _stop(pool: _OneWorkerIngressPool, session: _Session) -> tuple[bool, bool]:
    """Bounded on every path: free the worker and cancel unstarted work, then wait at most _GUARD_S
    each for the session and for the pool's worker."""
    pool.close()
    return session.finished(), pool.drained()


def test_gateway_ping_is_answered_by_the_reader_while_no_ingress_worker_is_free(monkeypatch):
    pool, ws, session = _start(monkeypatch, "gateway.ping")
    try:
        assert pool.worker_held.wait(_GUARD_S), "the stand-in job never took the only ingress worker"
        # The worker is released only by _stop, so an answer here arrived while no worker was free.
        assert ws.probe_answered.wait(_GUARD_S), "gateway.ping went unanswered while no ingress worker was free"
        assert not pool.probe_dispatch_queued.is_set(), "gateway.ping was handed to the ingress pool"
        assert ws.probe_reply() == {"jsonrpc": "2.0", "result": {"ok": True}, "id": _PROBE_ID}
    finally:
        session_ended, pool_drained = _stop(pool, session)
    assert session_ended, "handle_ws did not end after the probe session"
    assert pool_drained, "the stand-in ingress worker did not finish"
    assert session.error is None


def test_plain_ping_waits_for_a_free_ingress_worker(monkeypatch):
    pool, ws, session = _start(monkeypatch, "ping")
    try:
        assert pool.worker_held.wait(_GUARD_S), "the stand-in job never took the only ingress worker"
        assert pool.probe_dispatch_queued.wait(_GUARD_S), "the reader never handed ping to the ingress pool"
        # Deterministic, not timing-based: the pool's only worker is held, so the queued dispatch
        # cannot have run yet.
        assert not ws.probe_answered.is_set()
        assert ws.probe_reply() is None

        pool.release.set()
        assert ws.probe_answered.wait(_GUARD_S), (
            "ping went unanswered after the worker freed (dropped, or its dispatch never returned)"
        )
        assert ws.probe_reply() == {"jsonrpc": "2.0", "id": _PROBE_ID, "result": {"pong": True}}
    finally:
        session_ended, pool_drained = _stop(pool, session)
    assert session_ended, "handle_ws did not end after the probe session"
    assert pool_drained, "the stand-in ingress worker did not finish"
    assert session.error is None
