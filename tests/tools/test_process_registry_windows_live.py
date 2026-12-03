"""LIVE Windows E2E for background-executor spawn parity (#70716 / PR salvage).

Runs ONLY on a real Windows host (the on-demand ``windows-venv-e2e.yml``
lane). The systemd cgroup-isolation feature for local background executors
must be a strict no-op on Windows: jobs spawn exactly as before, output is
captured, exit codes are correct, and no systemd code path is ever reached
— even when the process claims gateway identity.

These tests drive the REAL ``ProcessRegistry.spawn_local`` pipe path on the
live Windows process table (real Popen, real Git Bash shell, real reader
thread) — no mocked spawn.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="live Windows background-executor E2E"
)


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    import tools.process_registry as pr

    reg = pr.ProcessRegistry()
    yield reg
    for sid in list(reg._running):
        try:
            reg.kill_process(sid)
        except Exception:
            pass


def _wait_exit(reg, sid, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        sess = reg._finished.get(sid) or reg._running.get(sid)
        if sess is not None and sess.exited:
            return sess
        time.sleep(0.2)
    raise AssertionError(f"session {sid} did not exit within {timeout}s")


class TestWindowsSpawnParity:
    def test_background_job_runs_output_and_exit_code_unchanged(self, registry):
        """Plain background job: spawned, output captured, exit code correct."""
        session = registry.spawn_local("echo win-live-parity; exit 7")
        done = _wait_exit(registry, session.id)

        assert done.exit_code == 7
        assert "win-live-parity" in done.output_buffer
        # The systemd scope identity must never be recorded on Windows.
        assert done.systemd_unit == ""

    def test_gateway_identity_never_reaches_systemd_path_on_windows(
        self, registry, monkeypatch
    ):
        """Even with full (faked) gateway identity, the Windows spawn takes
        the legacy path: no scope argv is built, no probe runs, and the job
        behaves exactly as without the identity."""
        import tools.process_registry as pr

        monkeypatch.setenv("_HERMES_GATEWAY", "1")
        monkeypatch.setattr(
            "gateway.status.get_running_pid",
            lambda *, cleanup_stale=False: os.getpid(),
        )
        monkeypatch.setattr(
            "gateway.restart.is_gateway_supervisor_process", lambda: True
        )
        monkeypatch.setattr(pr, "_SYSTEMD_SCOPE_AVAILABLE", None)

        scope_builds = []
        monkeypatch.setattr(
            pr,
            "_build_systemd_scope_argv",
            lambda *a, **k: scope_builds.append(a) or a[0],
        )

        session = registry.spawn_local("echo win-live-gateway; exit 3")
        done = _wait_exit(registry, session.id)

        assert done.exit_code == 3
        assert "win-live-gateway" in done.output_buffer
        assert done.systemd_unit == ""
        assert scope_builds == [], "Windows must never build a systemd scope argv"
        # The availability probe must not have flipped to True on Windows.
        assert pr._SYSTEMD_SCOPE_AVAILABLE is not True

    def test_kill_process_windows_plain_path(self, registry):
        """kill_process on Windows works without any systemd unit cleanup."""
        session = registry.spawn_local("sleep 60")
        time.sleep(1.0)
        result = registry.kill_process(session.id)
        assert result.get("status") in {"killed", "already_exited"}
        assert session.systemd_unit == ""


# ---------------------------------------------------------------------------
# Track 1 items 1.3 + 1.5 — EXPANDED ACCEPTANCE (coordinator, 2026-11-24).
#
# After the owning backend exits, ZERO processes descended from Hermes-spawned
# tool/terminal/delegate work may remain — dev servers, http.server,
# browser_harness daemons, ``claude -p`` workers, and grandchildren included.
# Independently scheduled services (the claudetriad gateway, the relay
# dashboard) MUST survive; they are not registry descendants.
#
# Identity rule, asserted structurally: survival/termination is decided by
# captured PID + start-time identity, NEVER by image name and NEVER by port.
# The test therefore records pids at spawn time and censuses exactly those.
#
# Evidence this encodes: 11-24, eleven orphaned ``browser_harness`` daemons
# with dead parents; 11-18, dev servers on 8973/8974 surviving a full Hermes
# restart. Daemon reuse alone is insufficient — containment is the fix.
# ---------------------------------------------------------------------------

_REAP_BUDGET_SECONDS = 15.0


def _psutil_or_skip():
    psutil = pytest.importorskip("psutil")
    return psutil


def _alive(psutil, pid: int, expected_create_time=None) -> bool:
    """PID-identity-checked liveness. Never matches on image name or port."""
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        if expected_create_time is not None and abs(proc.create_time() - expected_create_time) > 1.0:
            return False  # PID reuse: a different process now holds this pid
        return True
    except Exception:
        return False


class TestOwnerExitDescendantReap:
    """1.3 + 1.5 — owning-backend exit must leave no owned descendants."""

    def test_backend_exit_reaps_whole_registry_descendant_tree(self, tmp_path):
        """A separate 'backend' process spawns a nested-shell server tree through the
        registry, then exits. Every pid it spawned must be gone within the budget,
        while an independently scheduled service spawned OUTSIDE the registry survives.
        """
        psutil = _psutil_or_skip()
        repo_root = Path(__file__).resolve().parents[2]

        # Stand-in for the independently scheduled gateway / relay dashboard:
        # started outside the registry, so nothing in the reap path owns it.
        service = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        service_create_time = psutil.Process(service.pid).create_time()

        backend = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "backend", str(tmp_path)],
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": str(repo_root), "HERMES_HOME": str(tmp_path / "hermes-home")},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        )
        try:
            assert backend.returncode == 0, backend.stdout + backend.stderr
            spawned = json.loads(
                [ln for ln in backend.stdout.splitlines() if ln.startswith("{")][-1]
            )
            tracked = spawned["pids"]
            assert tracked, "the backend probe reported no spawned pids"

            deadline = time.monotonic() + _REAP_BUDGET_SECONDS
            survivors = tracked
            while time.monotonic() < deadline:
                survivors = [
                    entry for entry in tracked
                    if _alive(psutil, entry["pid"], entry.get("create_time"))
                ]
                if not survivors:
                    break
                time.sleep(0.5)

            assert survivors == [], (
                "owned descendants survived the owning backend's exit "
                f"(budget {_REAP_BUDGET_SECONDS}s): {survivors} — registry children are not "
                "contained in a kill-on-close job, so dev servers, harness daemons and "
                "grandchildren outlive their owner"
            )
            assert _alive(psutil, service.pid, service_create_time), (
                "an independently scheduled service (gateway / relay dashboard stand-in) was "
                "terminated — cleanup must be scoped to registry-owned descendants only"
            )
        finally:
            for entry in locals().get("tracked", []) or []:
                with contextlib.suppress(Exception):
                    if _alive(psutil, entry["pid"], entry.get("create_time")):
                        psutil.Process(entry["pid"]).kill()
            with contextlib.suppress(Exception):
                service.kill()
                service.wait(timeout=10)

    # NOTE (coordinator, 2026-11-24): an interrupted-work-record preservation
    # test lived here and was REMOVED as invalid — the embedded ``_backend``
    # helper wrote ``owner-exit-record.json`` itself, so the test asserted a
    # harness-generated artifact rather than any registry behaviour. Durable
    # records / recovery of interrupted work are explicitly Track 2's scope
    # (item 2.4); ``reap_owner_descendants`` persists nothing by contract, so
    # no test in THIS lane may require the registry to write a record.


# ---------------------------------------------------------------------------
# Track 1 items 1.3 + 1.5 — acceptance criterion 1.3/1.5-A, sub-test A-3:
# ABRUPT backend death (coordinator packet lines 184-204).
#
# A-1 above lets the owning backend exit NORMALLY, so ANY in-process shutdown
# hook (atexit, a ``finally`` block, a signal handler, registry teardown) is
# enough to make it green. A-3 removes that escape hatch: the owner is hard
# killed, so no graceful code in the owner ever executes and the guarantee
# must come from the OS — children placed in a kill-on-close job AT SPAWN
# TIME. Separate class, separate owner process, separate kill path, so a pass
# on A-1/A-2 cannot mask a failure here.
#
# Identity safety (same rule as the block above): every liveness and death
# assertion goes through ``_alive`` on the (pid, create_time) pair recorded
# BEFORE anything is killed. Never an image name, never a port, and never a
# host-wide ``process_iter`` census — only the pids the owner itself reported
# plus the throwaway stand-ins this test created.
#
# RED today: nothing places registry grandchildren in a job object, so an
# abruptly-killed owner leaves exactly the 11-24 orphan shape behind.
# ---------------------------------------------------------------------------

_OWNER_READY_TIMEOUT_SECONDS = 45.0
_ABRUPT_MANIFEST_NAME = "abrupt-owner-manifest.json"


def _kill_if_identity_matches(psutil, pid: int, create_time=None) -> None:
    """Teardown primitive: kill ``pid`` only while it is still the SAME process.

    ``_alive`` already refuses a create_time mismatch, so a recycled pid is
    skipped rather than killed, and an already-dead pid is a no-op.
    """
    if not _alive(psutil, pid, create_time):
        return
    with contextlib.suppress(Exception):
        proc = psutil.Process(pid)
        if create_time is not None and abs(proc.create_time() - create_time) > 1.0:
            return  # pid was reused between the check and the kill: refuse
        proc.kill()


class TestAbruptOwnerDeathContainment:
    """1.3 + 1.5 criterion A, sub-test A-3 — containment with no graceful path."""

    def test_abrupt_backend_death_contains_owned_descendant_tree(self, tmp_path):
        """A stand-in 'backend' spawns an owned tree through the registry (a nested
        shell whose backgrounded python sleeper is a grandchild, plus a harness-daemon
        stand-in), publishes the identity ledger, then is HARD KILLED. Every owned pid
        must be dead within the reap budget, while a process created outside the
        owner's spawn set (the scheduled gateway / relay dashboard shape) survives.
        """
        psutil = _psutil_or_skip()
        repo_root = Path(__file__).resolve().parents[2]
        root = tmp_path / "abrupt"
        manifest_path = root / _ABRUPT_MANIFEST_NAME

        # Independent-service stand-in for the independently scheduled services
        # (claudetriad gateway, relay dashboard). Created by THIS test, OUTSIDE the
        # owner's spawn set, so it is excluded by ownership identity alone — no name
        # allowlist is consulted anywhere below. Never a real host service.
        service = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        service_create_time = psutil.Process(service.pid).create_time()

        owner = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "backend_abrupt", str(root)],
            cwd=repo_root,
            env={
                **os.environ,
                "PYTHONPATH": str(repo_root),
                "HERMES_HOME": str(tmp_path / "hermes-home-abrupt"),
            },
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        owner_create_time = None
        tracked = []
        try:
            owner_create_time = psutil.Process(owner.pid).create_time()

            # The manifest is this harness's own identity ledger, NOT a registry
            # artifact: unlike the removed record-preservation test nothing below
            # asserts on it as registry behaviour — it only names the (pid,
            # create_time) pairs to census. ``reap_owner_descendants`` still
            # persists nothing by contract.
            manifest = {}
            deadline = time.monotonic() + _OWNER_READY_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if manifest_path.exists():
                    with contextlib.suppress(Exception):
                        manifest = json.loads(manifest_path.read_text())
                    if manifest:
                        break
                assert owner.poll() is None, (
                    "the owner stand-in died before publishing its spawn set"
                )
                time.sleep(0.25)

            if manifest.get("error"):
                pytest.skip(f"owner stand-in could not record identity: {manifest['error']}")
            tracked = manifest.get("pids") or []
            assert tracked, (
                f"owner published no spawn set within {_OWNER_READY_TIMEOUT_SECONDS}s"
            )
            assert any(str(e.get("role", "")).endswith("-descendant") for e in tracked), (
                "no grandchild was recorded — A-3 must exercise a nested shell -> child tree"
            )

            # Pre-kill baseline: without this, a tree that had already died would make
            # the post-kill census pass vacuously. This is what keeps A-3 honest.
            pre_kill_dead = [
                entry for entry in tracked
                if not _alive(psutil, entry["pid"], entry.get("create_time"))
            ]
            assert pre_kill_dead == [], (
                f"owned tree was not fully alive before the abrupt kill: {pre_kill_dead}"
            )
            assert _alive(psutil, service.pid, service_create_time), (
                "the independent-service stand-in died before the abrupt kill"
            )

            # ABRUPT death: on Windows ``psutil.Process.kill()`` is TerminateProcess,
            # the SIGKILL equivalent. The owner gets no opportunity to run atexit
            # hooks, ``finally`` blocks, signal handlers or any registry teardown —
            # and ``_backend_abrupt`` deliberately installs none. Only the OWNER is
            # killed here; nothing in this test touches the tree or the service.
            psutil.Process(owner.pid).kill()
            with contextlib.suppress(Exception):
                owner.wait(timeout=10)
            assert not _alive(psutil, owner.pid, owner_create_time), (
                "the owner stand-in survived the hard kill: abrupt death was not simulated"
            )

            deadline = time.monotonic() + _REAP_BUDGET_SECONDS
            survivors = tracked
            while time.monotonic() < deadline:
                survivors = [
                    entry for entry in tracked
                    if _alive(psutil, entry["pid"], entry.get("create_time"))
                ]
                if not survivors:
                    break
                time.sleep(0.5)

            assert survivors == [], (
                "owned descendants survived the owning backend's ABRUPT death "
                f"(budget {_REAP_BUDGET_SECONDS}s): {survivors} — no graceful shutdown code "
                "ran, so containment must come from a kill-on-close job assigned at spawn "
                "time; today nothing contains them and the 11-24 orphan shape reappears"
            )
            assert _alive(psutil, service.pid, service_create_time), (
                "an independently scheduled service (gateway / relay dashboard stand-in) was "
                "terminated — containment must be scoped by ownership identity, never by "
                "image name or port"
            )
        finally:
            # Identity-safe, leak-proof teardown: kill only pids still matching the
            # (pid, create_time) pairs recorded above; refuse on pid reuse.
            for entry in tracked:
                _kill_if_identity_matches(psutil, entry["pid"], entry.get("create_time"))
            if owner_create_time is None:
                with contextlib.suppress(Exception):
                    owner.kill()  # handle-based: immune to pid reuse
            else:
                _kill_if_identity_matches(psutil, owner.pid, owner_create_time)
            with contextlib.suppress(Exception):
                owner.wait(timeout=10)
            _kill_if_identity_matches(psutil, service.pid, service_create_time)
            with contextlib.suppress(Exception):
                service.wait(timeout=10)


def _backend(root: Path) -> None:
    """Child 'backend': spawn an owned nested-shell tree through the registry, record
    what it owns, then exit WITHOUT killing anything explicitly. Containment (1.3) and
    owner-end reaping (1.5) are what must make the tree disappear."""
    import tools.process_registry as module

    root.mkdir(parents=True, exist_ok=True)
    registry = module.ProcessRegistry()
    module._SYSTEMD_SCOPE_AVAILABLE = False
    holder = (
        f"{shlex.quote(sys.executable)} -c "
        f"{shlex.quote('import time; time.sleep(300)')} &"
    )
    sessions = [
        # A nested-shell long-running server (the dev-server / http.server shape).
        registry.spawn_local(holder, cwd=str(root), task_id="t-server", owner_task_id="sa-owner"),
        # A second detached tree standing in for the browser_harness daemon: same
        # structural case (grandchild outliving its direct parent), no browser launched.
        registry.spawn_local(holder, cwd=str(root), task_id="t-harness", owner_task_id="sa-owner"),
    ]
    deadline = time.monotonic() + 20
    pids = []
    try:
        import psutil
    except ImportError:
        psutil = None
    while time.monotonic() < deadline:
        pids = []
        for session in sessions:
            if not session.pid:
                continue
            entry = {"pid": session.pid, "role": session.task_id}
            if psutil is not None:
                try:
                    proc = psutil.Process(session.pid)
                    entry["create_time"] = proc.create_time()
                    for child in proc.children(recursive=True):
                        with contextlib.suppress(Exception):
                            pids.append({
                                "pid": child.pid, "role": session.task_id + "-descendant",
                                "create_time": child.create_time(),
                            })
                except Exception:
                    pass
            pids.append(entry)
        if len(pids) > len(sessions):  # at least one grandchild observed
            break
        time.sleep(0.25)

    # No record is written here on purpose: the removed record-preservation test
    # made this harness self-fulfilling, and ``reap_owner_descendants`` persists
    # nothing by contract (durability is Track 2 item 2.4). The backend exits
    # normally, so only production containment/reaping can clear the tree.
    print(json.dumps({"pids": pids}), flush=True)


def _backend_abrupt(root: Path) -> None:
    """Child 'backend' for A-3: spawn an owned tree through the registry, publish the
    (pid, create_time) identity ledger, then BLOCK so the parent can hard-kill us.

    Deliberately installs NO atexit hook, NO signal handler and NO ``finally`` kill:
    the whole point of A-3 is that containment must survive an owner that never gets
    to run any shutdown code. Kept separate from ``_backend`` on purpose — that helper
    backs A-1's graceful-exit path and must not be rewritten.
    """
    root.mkdir(parents=True, exist_ok=True)
    try:
        # Imported BEFORE anything is spawned: without start-time identity this
        # probe must not leave a tree behind for the parent to census.
        import psutil
    except ImportError:
        payload = {"pids": [], "error": "psutil-missing-in-owner"}
    else:
        import tools.process_registry as module

        registry = module.ProcessRegistry()
        module._SYSTEMD_SCOPE_AVAILABLE = False
        holder = (
            f"{shlex.quote(sys.executable)} -c "
            f"{shlex.quote('import time; time.sleep(300)')} &"
        )
        sessions = [
            # Nested-shell server: shell -> backgrounded python sleeper (grandchild).
            registry.spawn_local(
                holder, cwd=str(root), task_id="t-abrupt-server", owner_task_id="sa-abrupt-owner"
            ),
            # Harness-daemon stand-in: same structural shape, no browser harness
            # launched, no dev server, no port bound.
            registry.spawn_local(
                holder, cwd=str(root), task_id="t-abrupt-harness", owner_task_id="sa-abrupt-owner"
            ),
        ]
        deadline = time.monotonic() + 20
        pids = []
        while time.monotonic() < deadline:
            pids = []
            for session in sessions:
                if not session.pid:
                    continue
                try:
                    proc = psutil.Process(session.pid)
                    pids.append({
                        "pid": session.pid, "role": session.task_id,
                        "create_time": proc.create_time(),
                    })
                    # Descendants of THIS session only — never a host-wide census.
                    for child in proc.children(recursive=True):
                        with contextlib.suppress(Exception):
                            pids.append({
                                "pid": child.pid, "role": session.task_id + "-descendant",
                                "create_time": child.create_time(),
                            })
                except Exception:
                    pass
            if len(pids) > len(sessions):  # at least one grandchild observed
                break
            time.sleep(0.25)
        payload = {"pids": pids, "owner_pid": os.getpid()}

    # Written atomically so the parent never reads a partial ledger. This file is
    # harness bookkeeping only; no test asserts it as registry behaviour.
    staged = root / (_ABRUPT_MANIFEST_NAME + ".tmp")
    staged.write_text(json.dumps(payload))
    staged.replace(root / _ABRUPT_MANIFEST_NAME)
    if payload.get("error"):
        return
    # Bounded hold so a crashed parent can never leave this probe running forever.
    hold_deadline = time.monotonic() + 180
    while time.monotonic() < hold_deadline:
        time.sleep(0.5)


if __name__ == "__main__":
    {"backend": _backend, "backend_abrupt": _backend_abrupt}[sys.argv[1]](Path(sys.argv[2]))


# ---------------------------------------------------------------------------
# A-LOCK-1 Phase 2 — M5, criterion C3.4 (item 3: A-P1-7, A-BLK-05). EXPECTED RED. Windows-live.
# Authored and NOT executed (stamp 20261126T082942Z).
#
# NOT part of the platform-neutral RED slot (A-LOCK1-RED-01): it runs real processes and needs its own,
# later, separate grant. Placed here by the Phase 2 supervisor override (the Phase 1 packet had put it in the
# main test file). Independent of A-1 / A-3 (PLAN-02:296): its own class, registry and processes; it does not
# touch TestOwnerExitDescendantReap, TestAbruptOwnerDeathContainment or anything above this block.
#
# Containment boundary (acceptance packet §4 S5): this pins the failed-registration path only. If the fix needs
# more than the per-command job terminate that _signal_kill already uses (end_command(..., terminate=True),
# tools/process_registry.py:2630-2631), such as kill-on-close, job-handle lifetime, a change to
# hermes_cli/local_runtime/processes.py or an owner-end reap, the lane stops: that is deferred behind Track 2
# item 2.4.
# ---------------------------------------------------------------------------

# The wedged registration fails after this long. The command's tree reports itself well inside it; Phase 1
# said 5 s, widened so a cold Git Bash login shell on a loaded host cannot make the red a harness failure.
_ALOCK_C34_REGISTRATION_BUDGET_SECONDS = 15.0
# PLAN-02:267's 10 s for descendants to be gone.
_ALOCK_C34_DEATH_BUDGET_SECONDS = 10.0

_ALOCK_C34_MIDDLE = """\
import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
time.sleep(120)
"""

_ALOCK_C34_GRANDCHILD = """\
import json, os, sys, time
import psutil
me = psutil.Process()
parent = me.parent()
staged = sys.argv[1] + ".tmp"
with open(staged, "w", encoding="utf-8") as fh:
    json.dump({"pid": me.pid, "create_time": me.create_time(),
               "parent_pid": parent.pid, "parent_create_time": parent.create_time()}, fh)
os.replace(staged, sys.argv[1])
time.sleep(120)
"""


@pytest.mark.windows_only
class TestFailedRegistrationLeavesNoTree:
    """EXPECTED RED — A-LOCK-1 M5 (Windows-live), criterion C3.4. A later, separate slot; not in A-LOCK1-RED-01."""

    def test_failed_pipe_registration_terminates_the_command_tree(self, tmp_path, monkeypatch):
        # Pins spawn_local's pipe path (tools/process_registry.py:1529-1542): the command starts in its own job
        # (spawn_command, :1532), its registration (_track_started, :1450) times out on the wedged registry lock,
        # and _reap_untracked kills only the root with proc.kill() (:1563-1564), so the command's job-contained
        # descendants outlive a command the caller was told failed. Under the login shell the tree is a middle
        # python and its grandchild; the grandchild reports both identities (pid + create time) to a file before
        # the registration times out, and only those two pids are ever censused or killed.
        # No sleep and no polling: one existence check after the raise, then psutil's bounded wait per process.
        # Expected red: both reported processes are still alive _ALOCK_C34_DEATH_BUDGET_SECONDS after the raise.
        import threading

        psutil = _psutil_or_skip()
        import tools.process_registry as pr

        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
        monkeypatch.setattr(pr, "REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS", _ALOCK_C34_REGISTRATION_BUDGET_SECONDS)
        registry = pr.ProcessRegistry()
        middle = tmp_path / "alock_c34_middle.py"
        grandchild = tmp_path / "alock_c34_grandchild.py"
        report = tmp_path / "alock_c34_identity.json"
        middle.write_text(_ALOCK_C34_MIDDLE, encoding="utf-8")
        grandchild.write_text(_ALOCK_C34_GRANDCHILD, encoding="utf-8")
        command = " ".join(shlex.quote(str(part)) for part in (sys.executable, middle, grandchild, report))

        wedge_held, wedge_release = threading.Event(), threading.Event()

        def _wedge():
            with registry._lock:
                wedge_held.set()
                wedge_release.wait(_ALOCK_C34_REGISTRATION_BUDGET_SECONDS * 4)

        wedger = threading.Thread(target=_wedge, daemon=True, name="alock-c34-wedge")
        wedger.start()
        identity = {}
        try:
            assert wedge_held.wait(30), "harness: the wedge never took the registry lock"
            raised = None
            try:
                registry.spawn_local(command, cwd=str(tmp_path))
            except pr.RegistryLockTimeout as exc:
                raised = exc
            assert raised is not None, (
                "harness: spawn_local registered the command although the registry lock was wedged")
            assert report.exists(), (
                "harness: the command's descendants never reported their identity before the registration timed out")
            identity = json.loads(report.read_text(encoding="utf-8"))
            deadline = time.monotonic() + _ALOCK_C34_DEATH_BUDGET_SECONDS
            survivors = []
            for pid, create_time in (
                (identity["pid"], identity["create_time"]),
                (identity["parent_pid"], identity["parent_create_time"]),
            ):
                if not _alive(psutil, pid, create_time):
                    continue
                try:
                    psutil.Process(pid).wait(timeout=max(0.0, deadline - time.monotonic()))
                except psutil.TimeoutExpired:
                    survivors.append({"pid": pid, "create_time": create_time})
                except psutil.Error:
                    pass
            assert not survivors, (
                "a command whose registration failed left a live descendant "
                f"(alive {_ALOCK_C34_DEATH_BUDGET_SECONDS}s after the raise: {survivors}) — _reap_untracked killed "
                "only the root (tools/process_registry.py:1563-1564), not the command's job tree")
        finally:
            wedge_release.set()
            wedger.join(timeout=30)
            # Only if the harness failed and the command WAS registered: end what this test itself started,
            # the same teardown the file's ``registry`` fixture uses.
            for sid in list(registry._running):
                with contextlib.suppress(Exception):
                    registry.kill_process(sid)
            if not identity and report.exists():
                with contextlib.suppress(Exception):
                    identity = json.loads(report.read_text(encoding="utf-8"))
            for pid_key, time_key in (("pid", "create_time"), ("parent_pid", "parent_create_time")):
                if pid_key in identity:
                    _kill_if_identity_matches(psutil, identity[pid_key], identity.get(time_key))
