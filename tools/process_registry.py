"""Process Registry -- in-memory registry for background processes spawned via
terminal(background=true): rolling 200KB output buffer, poll/log/wait/kill, JSON
checkpoint for crash recovery, session-scoped tracking for gateway reset protection.
Nothing runs on the host unless TERMINAL_ENV=local; other backends run in their sandbox.
"""

import atexit
import codecs
from contextlib import contextmanager, suppress
import json
import logging
import os
import platform
import shlex
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid
import weakref
from pathlib import Path

_IS_WINDOWS = platform.system() == "Windows"
# systemd transient scopes exist only on Linux; gate every scope-path branch on this
# (not merely "not Windows") so macOS and other POSIX platforms never touch systemd.
# See #70716.
_IS_LINUX = platform.system() == "Linux"
from tools.environments.local import _find_shell, _resolve_safe_cwd, _sanitize_subprocess_env
from hermes_cli._subprocess_compat import windows_hide_flags
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, NamedTuple, Optional

from hermes_cli.config import get_hermes_home

from tools.process_registry_notifications import format_process_notification
from tools.process_registry_checkpoint import ProcessCheckpointMixin
from tools.process_registry_results import load_completed_results, save_completed_result

logger = logging.getLogger(__name__)

# Crash-recovery checkpoint (gateway only)
CHECKPOINT_PATH = get_hermes_home() / "processes.json"
_CHECKPOINT_PATH_AT_IMPORT = CHECKPOINT_PATH


def _checkpoint_path() -> Path:
    """Active profile's checkpoint file at call time: the patched ``CHECKPOINT_PATH`` when a test
    changed it, else live profile-scoped HERMES_HOME — the multiplexed gateway serves every
    profile from one process, so the import-time constant would pin every profile's process
    checkpoint to the launch home."""
    return CHECKPOINT_PATH if CHECKPOINT_PATH != _CHECKPOINT_PATH_AT_IMPORT else get_hermes_home() / "processes.json"

MAX_OUTPUT_CHARS = 200_000      # rolling output buffer
# Tail of the output a completion notification carries. Right for a build log; a spawner whose
# output IS the payload (a bot DM's reply) asks for more per process (completion_output_chars).
COMPLETION_OUTPUT_CHARS = 2000
FINISHED_TTL_SECONDS = 1800     # keep finished processes 30 minutes
MAX_PROCESSES = 64              # max tracked processes (LRU pruning)

# Watch-pattern rate limiting, PER SESSION: one watch-match notification per
# WATCH_MIN_INTERVAL_SECONDS; a match inside the cooldown is dropped and counts as one
# strike per window; WATCH_STRIKE_LIMIT consecutive strike windows permanently disable
# watching and fall back to notify_on_complete semantics.
WATCH_MIN_INTERVAL_SECONDS = 15
WATCH_STRIKE_LIMIT = 3
# Lifetime cap, independent of strikes: a pattern recurring just above the cooldown never
# strikes yet forces a full-context agent turn each time; watch_patterns is "ONLY for
# rare one-shot signals", so after this many deliveries fall back to notify_on_complete.
# MAX_ACTIVE_PROCESS_AGE = 86400  # 24h default — see session_reset.bg_process_max_age_hours (#29177)
# A process whose pattern recurs at a cadence just above WATCH_MIN_INTERVAL_SECONDS (e.g. a service
# restarted repeatedly over a day) never trips the consecutive-strike limit, since each match lands in its
# own clean cooldown window, yet still forces a full-context agent turn every single time (#93513).
# watch_patterns is documented as "ONLY for rare one-shot mid-process signals", so once a session has
# delivered this many matches over its whole life we disable it and fall back to notify_on_complete, same as
# the strike-limit path.
WATCH_LIFETIME_MAX_HITS = 8
# Global circuit breaker across all sessions so concurrent siblings can't collectively
# flood the user even when each is under its own cap.
WATCH_GLOBAL_MAX_PER_WINDOW = 15
WATCH_GLOBAL_WINDOW_SECONDS = 10
WATCH_GLOBAL_COOLDOWN_SECONDS = 30


# --- Registry in-memory lock bounds (Track 1 item 1.1) ----------------------
# ``ProcessRegistry._lock`` used to be acquired with a bare, unbounded
# ``with self._lock:`` from every status, stop, spawn and teardown path. One
# wedged holder therefore stalled EVERY caller for as long as it held the lock
# (measured: a 5 s holder stalled ``list_sessions()`` the full 5 s against a
# 1 s answer budget). Every acquisition is now bounded:
#
#   * READ/QUERY paths get ``REGISTRY_LOCK_TIMEOUT_SECONDS`` and, on timeout,
#     DEGRADE deterministically — they answer from a best-effort unlocked
#     snapshot (or fail closed where "unknown" must mean "still busy"). They
#     never mutate registry state off-lock, so a degrade cannot corrupt it.
#   * MUTATION paths get the longer ``REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS``
#     and raise :class:`RegistryLockTimeout` rather than mutating unprotected.
#
# The budget is deliberately short: the critical sections are pure in-memory
# dict/set mutation (microseconds), so anything above a few ms already means a
# pathological holder, and an immediate degraded answer beats an unbounded wait.
REGISTRY_LOCK_TIMEOUT_SECONDS = 0.25
REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS = 10.0
# Retries for an unlocked dict copy (``RuntimeError: dictionary changed size
# during iteration`` is the only failure mode, and it is transient).
_UNLOCKED_SNAPSHOT_ATTEMPTS = 8


class RegistryLockTimeout(RuntimeError):
    """The in-memory registry lock was not acquired inside its budget.

    Raised only by MUTATION paths, which must never write registry state
    without the lock. Query paths catch their own timeout and degrade (see
    :data:`REGISTRY_LOCK_TIMEOUT_SECONDS`); callers that merely read are not
    expected to handle this exception.
    """


# --- Owner-scoped descendant containment (Track 1 items 1.3 / 1.5) ----------
# Hermes-spawned background work (nested-shell dev servers, ``http.server``,
# browser-harness daemons, ``claude -p`` workers and their grandchildren)
# outlived the backend that spawned it: the direct child exits, its children
# are re-parented, and nothing owned them any more. The registry now records
# the identity (PID + start-time fingerprint) of every descendant it observes
# below a tracked root, so an exiting owner can terminate exactly its own
# descendants — by recorded identity, NEVER by image name and NEVER by port.
OWNER_REAP_BUDGET_SECONDS = 10.0
# Steady-state descendant sampling cadence per tracked root.
OWNED_DESCENDANT_SAMPLE_INTERVAL_SECONDS = 2.0
# A nested shell backgrounds its grandchild and exits within a few hundred ms,
# and once the root is gone the kernel parent links no longer lead to the
# grandchild. Sample young roots fast so the grandchild is recorded while the
# link still exists; after the window, drop to the steady cadence.
OWNED_DESCENDANT_FAST_SAMPLE_INTERVAL_SECONDS = 0.1
OWNED_DESCENDANT_FAST_SAMPLE_WINDOW_SECONDS = 3.0
# Sampler wake-up granularity (it re-decides per session which roots are due).
_DESCENDANT_SAMPLER_TICK_SECONDS = 0.05
# Grace between a descendant's terminate() and the escalated kill().
_OWNED_DESCENDANT_TERM_GRACE_SECONDS = 1.5


class OwnedProcess(NamedTuple):
    """One process provably owned by a tracked registry session.

    ``start_time`` is the per-process creation fingerprint captured while the
    process was observed alive (``gateway.status.get_process_start_time``). It
    is re-validated immediately before any signal: a mismatch means the PID was
    recycled onto an unrelated process and the reap REFUSES it.
    """
    pid: int
    start_time: Optional[int]
    session_id: str
    owner_task_id: str
    role: str  # "root" (the tracked child) | "descendant" (observed below it)


class OwnerReapReport(NamedTuple):
    """Outcome of one owner-scoped reap. Pure in-memory value; nothing persisted.

    ``timed_out`` means the budget expired before every owned process was
    confirmed gone — ``survivors`` then names what was still alive. Durable
    recording / recovery of interrupted work is explicitly NOT part of this
    report (see ``docs/PROCESS-REGISTRY-OWNER-REAP.md``).
    """
    owner_task_id: str
    session_ids: tuple
    terminated: tuple                  # tuple[OwnedProcess, ...] signalled here
    refused_identity_mismatch: tuple   # tuple[OwnedProcess, ...] PID reuse / no identity
    survivors: tuple                   # tuple[OwnedProcess, ...] still alive at deadline
    elapsed_seconds: float
    budget_seconds: float
    timed_out: bool


# Every live ProcessRegistry in this interpreter, weakly held so a test-local
# registry is collectable. Used ONLY by the process-exit hook that reaps
# whatever this interpreter still owns (item 1.5): the registry is normally a
# module singleton, but tests and the multiplexed gateway can build more.
_LIVE_REGISTRIES: "weakref.WeakSet" = weakref.WeakSet()
# Set once the atexit reap hook is installed (idempotent, per interpreter).
_EXIT_REAP_HOOK_INSTALLED = False
_EXIT_REAP_HOOK_MUTEX = threading.Lock()


# --- systemd cgroup isolation for gateway-spawned local executors ------------------
# Under a systemd gateway with MemoryMax, local background commands inherit the gateway's
# cgroup, so a memory-heavy executor can get the ENTIRE gateway killed by systemd-oomd;
# ``systemd-run --user --scope`` gives the worker its own transient cgroup. Usability is
# probed and cached for a bounded TTL (binary present but user D-Bus absent in system services/containers).
# A memory-heavy executor (Codex, tests, Node) can push the whole cgroup past MemoryMax and trigger
# systemd-oomd to kill the ENTIRE gateway — taking down the messaging control plane and silently losing the
# active turn. We probe whether ``systemd-run --user --scope`` is actually usable (the binary can
# exist on the PATH while the user D-Bus session is unavailable — common for system services and
# containers), and cache the verdict for a bounded TTL. See #70716.
_SYSTEMD_SCOPE_AVAILABLE: Optional[bool] = None
_SYSTEMD_SCOPE_PROBE_LOCK = threading.Lock()
_SYSTEMD_SCOPE_PROBED_AT = 0.0
# Both verdicts expire: the user bus can vanish after a True (session logout without linger,
# #110803) and reappear after a False (linger enabled later, #104893).
_SYSTEMD_SCOPE_PROBE_TTL_SECONDS = 60.0
_MIN_WORKER_MEMORY_MAX_BYTES = 64 * 1024 * 1024
_DEFAULT_WORKER_MEMORY_MAX_BYTES = 1024 * 1024 * 1024
_WORKER_MEMORY_MAX_CAP_BYTES = 4 * 1024 * 1024 * 1024


def _worker_memory_max_bytes() -> int:
    """Finite per-worker cgroup limit that can never widen host risk.
    ``TERMINAL_LOCAL_MEMORY_MAX_MB`` is honored only when it *tightens* the safe
    bound (min of the gateway's cgroup-v2 ``memory.max`` and half of physical RAM,
    capped at 4 GiB), so an oversized override cannot exceed the enclosing slice.

    The proposed local-memory-guard environment override is honored when it tightens the safe bound, so this
    isolation composes with PR #57121 instead of inventing a second knob.
    """
    override_bound: Optional[int] = None
    override = os.getenv("TERMINAL_LOCAL_MEMORY_MAX_MB", "").strip()
    if override:
        try:
            parsed = int(override) * 1024 * 1024
        except ValueError:
            parsed = -1
        if parsed >= _MIN_WORKER_MEMORY_MAX_BYTES:
            override_bound = parsed
        else:
            logger.warning(
                "Ignoring invalid TERMINAL_LOCAL_MEMORY_MAX_MB=%r; "
                "expected an integer representing at least %d MiB",
                override, _MIN_WORKER_MEMORY_MAX_BYTES // (1024 * 1024))
    candidates: List[int] = []
    with suppress(OSError, ValueError):
        lines = Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines()
        v2 = next((ln for ln in lines if ln.startswith("0::")), None)
        if v2 is not None:
            relative = v2.partition("::")[2].lstrip("/")
            raw_limit = (Path("/sys/fs/cgroup") / relative / "memory.max").read_text(encoding="utf-8").strip()
            if raw_limit.isdigit() and int(raw_limit) >= _MIN_WORKER_MEMORY_MAX_BYTES:
                candidates.append(int(raw_limit))
    with suppress(OSError, ValueError, TypeError):
        physical_bytes = int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
        candidates.append(min(_WORKER_MEMORY_MAX_CAP_BYTES, max(_MIN_WORKER_MEMORY_MAX_BYTES, physical_bytes // 2)))
    safe_bound = min(candidates) if candidates else _DEFAULT_WORKER_MEMORY_MAX_BYTES
    return min(override_bound, safe_bound) if override_bound else safe_bound


def _systemd_scope_argv(binary: str, unit_name: str, *argv: str) -> List[str]:
    """``systemd-run --user --scope`` argv shared by the probe and real spawns.
    ``--collect`` self-cleans the scope after exit; ``--unit`` names it for systemctl.
    No ``OOMPolicy=``: transient scopes reject it on systemd <253 (#102486)."""
    return [
        binary, "--user", "--scope", "--quiet", "--unit", unit_name, "--collect",
        "--property", "MemoryAccounting=yes",
        "--property", f"MemoryMax={_worker_memory_max_bytes()}",
        "--", *argv,
    ]


def _default_user_runtime_dir() -> Path:
    """``/run/user/<uid>``; a function so tests can point it at a temp dir with a real socket."""
    return Path(f"/run/user/{os.getuid()}")  # windows-footgun: ok — only reached behind the _IS_LINUX gate in systemd_user_bus_env


def _secure_user_runtime_dir(path: Path) -> bool:
    """Accept only an absolute, owned, non-writable real directory."""
    try:
        metadata = path.lstat()
        return (
            path.is_absolute()
            and stat.S_ISDIR(metadata.st_mode)
            and metadata.st_uid == os.getuid()  # windows-footgun: ok — only reached behind the _IS_LINUX gate in systemd_user_bus_env
            and metadata.st_mode & 0o022 == 0
        )
    except OSError:
        return False


def systemd_user_bus_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build an environment that can reach this user's lingering systemd manager.

    System-level gateway units run as an unprivileged ``User=`` but normally do
    not inherit login-session variables.  When the conventional runtime
    directory is owned by this uid and its bus exists, derive the two standard
    variables.  Derived fresh on every call rather than adopted once at boot:
    linger may be enabled after the gateway started (existing installs), so
    the bus can appear later and the probe's failure TTL must be able to
    recover (#104893).
    The returned copy is passed explicitly to the probe and every scoped spawn;
    ``os.environ`` is left unchanged.
    """
    env = dict(os.environ if base_env is None else base_env)
    if not _IS_LINUX:
        return env
    configured = env.get("XDG_RUNTIME_DIR")
    if configured and _secure_user_runtime_dir(Path(configured)):
        runtime_dir = Path(configured)
    else:
        runtime_dir = _default_user_runtime_dir()
        if not _secure_user_runtime_dir(runtime_dir):
            return env

    bus_path = runtime_dir / "bus"
    try:
        bus_metadata = bus_path.lstat()
    except OSError:
        return env
    if not stat.S_ISSOCK(bus_metadata.st_mode) or bus_metadata.st_uid != os.getuid():  # windows-footgun: ok — behind the _IS_LINUX gate above
        return env

    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"
    return env


def _systemd_scope_cached() -> Optional[bool]:
    """Cached probe verdict, or None when a (re)probe is due."""
    if _SYSTEMD_SCOPE_AVAILABLE is None:
        return None
    stale = time.monotonic() - _SYSTEMD_SCOPE_PROBED_AT >= _SYSTEMD_SCOPE_PROBE_TTL_SECONDS
    return None if stale else _SYSTEMD_SCOPE_AVAILABLE


def _systemd_run_user_scope_available() -> bool:
    """True if ``systemd-run --user --scope`` can create a cgroup.
    ``shutil.which`` alone is insufficient: system services and containers may lack
    the user D-Bus bus even with the binary on PATH (every spawn would fail with
    ``Failed to connect to user bus``), so a cheap probe is run and cached.

    Use ``/bin/sh -c 'exit 0'``: NixOS provides ``/bin/sh`` but not ``/bin/true``
    (#105365), regardless of the gateway service's PATH."""
    global _SYSTEMD_SCOPE_AVAILABLE, _SYSTEMD_SCOPE_PROBED_AT
    verdict = _systemd_scope_cached()
    if verdict is not None:
        return verdict
    # Double-checked locking: a concurrent first-use spawn must not observe a temporary
    # False mid-probe, or it would launch back inside the gateway cgroup.
    with _SYSTEMD_SCOPE_PROBE_LOCK:
        verdict = _systemd_scope_cached()
        if verdict is not None:
            return verdict
        available = False
        if _IS_LINUX:
            try:
                import shutil

                binary = shutil.which("systemd-run")
                if binary:
                    # Unique unit avoids collisions; the timeout bounds D-Bus.
                    probe_unit = f"hermes-probe-scope-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                    result = subprocess.run(
                        _systemd_scope_argv(binary, probe_unit, "/bin/sh", "-c", "exit 0"),
                        capture_output=True,
                        timeout=3,
                        env=systemd_user_bus_env(),
                    )
                    available = result.returncode == 0
                    if not available:
                        logger.debug(
                            "systemd-run --user --scope probe failed (rc=%s): %s",
                            result.returncode, (result.stderr or b"").decode("utf-8", "replace").strip(),
                        )
            except Exception as exc:
                logger.debug("systemd-run --user --scope probe error: %s", exc)
        _SYSTEMD_SCOPE_AVAILABLE = available
        _SYSTEMD_SCOPE_PROBED_AT = time.monotonic()
        return available


def _is_supervised_gateway_process() -> bool:
    """Whether this process is the live, supervised Hermes gateway itself.
    Supervisor markers and ``_HERMES_GATEWAY`` are inherited by every descendant (and
    importing ``gateway.run`` sets the latter), so also require ownership of the live
    gateway PID file — scopes are for the gateway, not terminal children or CLIs.
    Reads the launch marker (``HERMES_SUPERVISED_CHILD`` included), not the restart-route
    probe: a Windows Scheduled-Task gateway sets only that marker, and the self-kill guards
    gated here must protect it too (#113667)."""
    if os.environ.get("_HERMES_GATEWAY") != "1":
        return False
    try:
        from gateway.restart import is_supervised_gateway_launch
        from gateway.status import get_running_pid

        return is_supervised_gateway_launch() and get_running_pid(cleanup_stale=False) == os.getpid()
    except Exception as exc:
        logger.debug("Could not verify supervised gateway process identity: %s", exc)
        return False


def _build_systemd_scope_argv(shell_argv: List[str], unit_suffix: str) -> List[str]:
    """Wrap *shell_argv* in a ``systemd-run --user --scope`` invocation with its own
    memory accounting, so an OOM in the worker cannot kill the gateway cgroup.

    ``--collect`` makes the transient scope self-clean after exit; ``--unit`` gives it a recognisable name
    for ``systemctl --user status`` / journalctl. See #70716.
    """
    import shutil

    binary = shutil.which("systemd-run")
    if binary is None:
        # Caller should have probed availability; never pass None into Popen anyway.
        return shell_argv
    return _systemd_scope_argv(binary, f"hermes-worker-{unit_suffix}", *shell_argv)


_scope_degraded_warned = False


class RestartSafeScopeUnavailable(RuntimeError):
    """A ``require_restart_safe_scope=True`` child could not get its transient scope.

    Host-level (no user D-Bus / no ``systemd-run``), never a property of the
    child being launched: callers that keep per-job retry budgets must not
    charge it (a kanban card parked ``blocked`` for an unreachable bus, #114720).
    """


def _warn_scope_degraded_once(detail: str, *, consequence: str) -> None:
    """Warn once per process: the condition is host-level and the probe verdict
    is cached, so this would otherwise fire on every cron dispatch."""
    global _scope_degraded_warned
    if _scope_degraded_warned:
        return
    _scope_degraded_warned = True
    logger.warning("%s; %s", detail, consequence)


_CRON_DEGRADED_CONSEQUENCE = (
    "cron children are dispatched as direct external subprocesses without restart-safe "
    "cgroup isolation (killed if the gateway restarts mid-job). Set "
    "cron.require_restart_safe_scope=true in config.yaml to fail closed instead."
)
_UNIT_DEGRADED_CONSEQUENCE = (
    "workers are spawned unmanaged inside this systemd unit's cgroup and will be KILLED when the "
    "unit exits (Type=oneshot dispatch timers lose every worker within a second). Give the unit's "
    "user a session bus (`loginctl enable-linger <user>`) so workers get their own scope, or set "
    "KillMode=process on the unit."
)


class GatewayChildDispatch(NamedTuple):
    """How a managed-gateway child is launched.

    ``in_process``: not a managed systemd gateway, ``argv is command``, the caller
    keeps its in-process path.  ``scoped``: ``argv`` is the systemd-run wrapper.
    ``degraded``: no user scope could be created; ``argv`` is the direct command but
    the caller MUST still launch it as an external subprocess — the distinct mode
    exists so this case can never collapse into ``in_process`` and recreate the
    restart interruption #101940 closed.
    """

    mode: Literal["in_process", "scoped", "degraded"]
    argv: List[str]


def scoped_spawn_lost_user_bus(spawn_env: Dict[str, str]) -> bool:
    """After a ``systemd-run --user --scope`` wrapper exits before its child could start: True
    when the user bus is gone (:func:`systemd_user_bus_env` derives nothing), in which case the
    cached True verdict is replaced so the next dispatch re-probes and degrades instead of
    consuming another occurrence on the same dead wrapper (#110803).

    *spawn_env* is the environment the wrapper was launched with: re-deriving from it (minus the
    bus address it carried) honours a configured ``XDG_RUNTIME_DIR`` exactly as the spawn did, so
    an unrelated wrapper exit on a host whose bus lives outside ``/run/user/<uid>`` is not
    misread as a lost bus."""
    global _SYSTEMD_SCOPE_AVAILABLE, _SYSTEMD_SCOPE_PROBED_AT
    base_env = dict(spawn_env)
    base_env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    if "DBUS_SESSION_BUS_ADDRESS" in systemd_user_bus_env(base_env):
        return False
    with _SYSTEMD_SCOPE_PROBE_LOCK:
        _SYSTEMD_SCOPE_AVAILABLE = False
        _SYSTEMD_SCOPE_PROBED_AT = time.monotonic()
    return True


def restart_safe_gateway_child_argv(
    command: List[str], *, unit_suffix: str, require_restart_safe_scope: bool,
    outlives_parent: bool = False,
) -> GatewayChildDispatch:
    """Place a managed-systemd gateway child outside the gateway cgroup.

    A systemd-supervised gateway restart kills every process in the service
    cgroup, so children that must survive it run in a transient user scope.
    Hosts with no user systemd session (containers, LXCs without linger) cannot
    create one; hard-failing there is a silent cron outage, so callers state the
    policy: ``require_restart_safe_scope=True`` raises
    :class:`RestartSafeScopeUnavailable` (kanban's long-lived workers), ``False``
    degrades to a direct external subprocess with a once-per-process warning
    (cron, behind ``cron.require_restart_safe_scope``).

    ``outlives_parent=True`` (fire-and-forget kanban workers): any *other*
    systemd unit — a ``Type=oneshot`` dispatch timer, an operator's sequencer
    service — tears its cgroup down when it exits, so the child is scope-wrapped
    there too (#113612). Whether that unit actually kills its children
    (``KillMode``, lifetime) is not knowable here, so without a user bus it
    degrades with a loud warning instead of refusing: a long-lived
    ``Type=simple`` sequencer without linger keeps working. A cron job blocks its
    caller until it finishes and never needs this.
    """
    if not _IS_LINUX:
        return GatewayChildDispatch("in_process", command)
    if not os.environ.get("INVOCATION_ID"):
        return GatewayChildDispatch("in_process", command)
    supervised_gateway = _is_supervised_gateway_process()
    if not supervised_gateway and not outlives_parent:
        return GatewayChildDispatch("in_process", command)

    def _degrade(detail: str) -> GatewayChildDispatch:
        if supervised_gateway:
            if require_restart_safe_scope:
                # Stored as the cron execution's error and shown on the job row: name the remedy.
                raise RestartSafeScopeUnavailable(
                    f"cannot create restart-safe systemd scope for gateway child: {detail}"
                )
            _warn_scope_degraded_once(f"managed gateway: {detail}", consequence=_CRON_DEGRADED_CONSEQUENCE)
        else:
            _warn_scope_degraded_once(f"systemd unit dispatch: {detail}", consequence=_UNIT_DEGRADED_CONSEQUENCE)
        return GatewayChildDispatch("degraded", command)

    if not _systemd_run_user_scope_available():
        return _degrade(
            "systemd-run --user --scope is unavailable (usually no reachable user D-Bus session at "
            f"/run/user/{os.getuid()}/bus). On a system-level service install, run "  # windows-footgun: ok — behind the _IS_LINUX return above
            "`sudo loginctl enable-linger <gateway-user>` and restart the gateway."
        )
    scoped = _build_systemd_scope_argv(command, unit_suffix=unit_suffix)
    if scoped == command:
        return _degrade("systemd-run disappeared after the availability probe")
    return GatewayChildDispatch("scoped", scoped)


def _stop_systemd_unit(unit_name: str) -> bool:
    """Stop a transient systemd user scope by unit name.
    Reaps the *entire* cgroup — catching double-forked descendants reparented to init
    inside the scope that survive a plain PID signal (SIGTERM all, SIGKILL after
    ``TimeoutStopSec``). True if stopped or already gone; False if ``systemctl`` is
    unavailable or the stop failed.

    See #70716.
    """
    import shutil

    binary = shutil.which("systemctl")
    if binary is None:
        return False
    try:
        result = subprocess.run(
            [binary, "--user", "stop", unit_name],
            capture_output=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
            env=systemd_user_bus_env(),
        )
        if result.returncode != 0:
            stderr = (result.stderr or b"").decode(errors="replace").strip()
            if any(marker in stderr.lower() for marker in ("not loaded", "not found", "does not exist")):
                return True
            logger.debug("systemctl --user stop %s exited %d: %s", unit_name, result.returncode, stderr)
            return False
        return True
    except Exception as exc:
        logger.debug("systemctl --user stop %s failed: %s", unit_name, exc)
        return False


def format_uptime_short(seconds: int) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    mins, secs = divmod(s, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins}m"


def _not_found(session_id: str) -> dict:
    return {"status": "not_found", "error": f"No process with ID {session_id}"}


def _output_tail(session: "ProcessSession", n: int) -> str:
    """Last *n* chars of the session output with ANSI sequences stripped."""
    from tools.ansi_strip import strip_ansi

    return strip_ansi(session.output_buffer[-n:])


def _completion_output(session: "ProcessSession") -> dict:
    """``output`` sized by the session's ``completion_output_chars`` plus ``output_cut`` when trimmed.

    Shared by the completion notification AND the wait/poll/kill snapshots: a bot in an api_server
    or one-shot session cannot receive notifications and polls instead, so the polled result must
    carry the same whole reply and the same cut marker (#115334)."""
    limit = session.completion_output_chars or COMPLETION_OUTPUT_CHARS
    cut = len(session.output_buffer) - limit
    return {"output": _output_tail(session, limit), **({"output_cut": cut} if cut > 0 else {})}


@dataclass
class ProcessSession:
    """A tracked background process with output buffering."""
    id: str                                     # "proc_xxxxxxxxxxxx"
    command: str
    task_id: str = ""                           # Task/sandbox isolation key (CONTAINER key,
                                                # may be collapsed by _resolve_container_task_id)
    owner_task_id: str = ""                     # RAW spawning task id ("sa-..."); ownership
                                                # checks must use this, not task_id
    session_key: str = ""                       # Gateway session key (reset protection)
    pid: Optional[int] = None
    process: Optional[subprocess.Popen] = None  # Popen handle (local only)
    env_ref: Any = None                         # Environment object (sandbox spawns)
    cwd: Optional[str] = None
    started_at: float = 0.0                     # time.time() of spawn
    host_start_time: Optional[int] = None       # kernel start ticks (/proc/<pid>/stat f22) — PID-reuse guard
    exited: bool = False
    exited_at: float = 0.0                      # time.time() of the FIRST move to finished (0 = unknown)
    exit_code: Optional[int] = None             # None while running
    completion_reason: str = "exited"           # exited|killed|lost|failed_start|already_exited
    termination_source: str = ""                # process.kill|kill_all|backend_lost|failed_start
    output_buffer: str = ""                     # Rolling tail (last max_output_chars)
    max_output_chars: int = MAX_OUTPUT_CHARS
    detached: bool = False                      # Recovered from checkpoint (no pipe)
    pid_scope: str = "host"                     # "host" for local/PTY PIDs, "sandbox" for env-local PIDs
    systemd_unit: str = ""                      # transient scope unit name when spawned under systemd-run
    handoff_note: str = ""                      # why a subagent handed this process to its parent (rides the notice)
    # Watcher/notification routing (persisted for crash recovery)
    # systemd_unit: str = ""                      # transient scope unit name when spawned under systemd-run
    # (#70716)
    watcher_platform: str = ""
    watcher_chat_id: str = ""
    watcher_user_id: str = ""
    watcher_user_name: str = ""
    watcher_thread_id: str = ""
    watcher_message_id: str = ""                # Triggering message id — reply anchor for topic routing
    watcher_interval: int = 0                   # 0 = no watcher configured
    # Session-db id of the spawning conversation; lets the gateway drop completions whose
    # session was closed at a user boundary (/new) instead of injecting into the NEW one.
    parent_session_id: str = ""
    notify_on_complete: bool = False            # Queue agent notification on exit
    completion_output_chars: int = 0            # Output chars the completion carries; 0 = COMPLETION_OUTPUT_CHARS
    # Owner-scoped containment (Track 1 items 1.3/1.5): every descendant ever
    # OBSERVED below this session's root, as {pid: start_time_fingerprint}.
    # Written only by the registry's descendant sampler and read by the
    # owner-scoped reap. Entries are never dropped while the session is tracked:
    # a re-parented grandchild stops being reachable from the root the moment
    # the root exits, so the observation IS the ownership evidence. ``None`` as
    # a value means the fingerprint was unavailable at observation time, and
    # such an entry is REFUSED by the reap rather than signalled.
    owned_descendants: Dict[int, Optional[int]] = field(default_factory=dict, repr=False)
    # monotonic() of the last descendant sample for this session (0 = never).
    _descendants_sampled_at: float = field(default=0.0, repr=False)
    watch_patterns: List[str] = field(default_factory=list)
    _watch_hits: int = field(default=0, repr=False)          # total matches delivered
    _watch_suppressed: int = field(default=0, repr=False)    # matches dropped by rate limit
    _watch_disabled: bool = field(default=False, repr=False) # permanently killed after strike limit
    # Rate-limit window state (see WATCH_*). A strike is a WINDOW with drops, not a drop.
    _watch_cooldown_until: float = field(default=0.0, repr=False)
    _watch_strike_candidate: bool = field(default=False, repr=False)
    _watch_consecutive_strikes: int = field(default=0, repr=False)
    _completion_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    # One finisher at a time (``_move_to_finished``). Per session, so a slow receipt write never
    # holds up another session; bounded, so it never holds up its own finishers without a limit.
    _finish_lock: "_BoundedLock" = field(
        default_factory=lambda: _BoundedLock(REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS, "process finish"),
        repr=False)
    # Set once a finisher has held that turn. From then on an exited session that is still running
    # while its turn is free is a finish that failed or was put off: the next status query does it.
    _finish_started: bool = field(default=False, repr=False)
    # Set with an outcome that a receipt write already under way may have missed (a kill landing
    # while the reader writes "exited"); the turn holder rewrites the receipt before letting go.
    _receipt_stale: bool = field(default=False, repr=False)
    _reader_thread: Optional[threading.Thread] = field(default=None, repr=False)
    _pty: Any = field(default=None, repr=False)  # ptyprocess handle (use_pty=True)

    def append_output(self, text: str) -> None:
        """Append to the rolling output buffer under the session lock, keeping the tail."""
        with self._lock:
            self.output_buffer += text
            if len(self.output_buffer) > self.max_output_chars:
                self.output_buffer = self.output_buffer[-self.max_output_chars:]

    def mark_exited(self, exit_code, reason: str = "exited", source: str = "") -> None:
        """Record an exit. A kill that raced the observer already recorded its own
        exit_code/reason; never overwrite it."""
        self.exited = True
        if self.completion_reason != "killed":
            self.exit_code = exit_code
            self.completion_reason = reason
            if source:
                self.termination_source = source
        if self.process is not None:
            # After ``exited``: a kill that then finds the job released knows the command ended on its own.
            from hermes_cli.local_runtime.processes import end_command
            end_command(self.process, terminate=False)  # what it backgrounded keeps running


# Watcher routing fields, in event-dict key order (``watcher_<key>`` on the session).
_WATCHER_ROUTE_KEYS = ("platform", "chat_id", "user_id", "user_name", "thread_id", "message_id")
# Session fields persisted verbatim in the crash-recovery checkpoint (plus
# ``session_id``; ``command`` is redacted and ``owner_task_id`` defaulted on write).
_CHECKPOINT_FIELDS = (
    "command", "pid", "pid_scope", "host_start_time", "systemd_unit", "cwd",
    "started_at", "task_id", "owner_task_id", "session_key",
    *(f"watcher_{k}" for k in _WATCHER_ROUTE_KEYS), "watcher_interval",
    "parent_session_id", "notify_on_complete", "completion_output_chars", "watch_patterns")
_CHECKPOINT_DEFAULTS = {
    f.name: ([] if f.name == "watch_patterns" else f.default)
    for f in ProcessSession.__dataclass_fields__.values()
    if f.name in _CHECKPOINT_FIELDS
}


class _BoundedLock:
    """A ``threading.Lock`` whose ``with`` form can never wait forever (item 1.1).

    ``with lock:`` acquires with ``default_timeout`` and raises
    :class:`RegistryLockTimeout` rather than queueing behind a wedged holder
    indefinitely. ``acquire(timeout=...)`` keeps the stdlib signature so a
    caller that wants to *degrade* instead of raise (every registry query path)
    can branch on the boolean.

    Why a wrapper and not an edit at each call site: ``_lock`` is also taken by
    ``ProcessCheckpointMixin._write_checkpoint`` and by a handful of
    out-of-module readers. Bounding the lock object itself makes every existing
    ``with registry._lock:`` bounded without reaching into files this lane does
    not own. The checkpoint writer already wraps its body in
    ``except Exception`` + debug log, so its degrade path is a skipped
    checkpoint write — never a corrupted one.
    """

    __slots__ = ("_lock", "default_timeout", "name")

    def __init__(self, default_timeout: float, name: str = "process_registry"):
        self._lock = threading.Lock()
        self.default_timeout = float(default_timeout)
        self.name = name

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        """Stdlib-compatible acquire. A negative/omitted timeout means
        ``default_timeout`` here, NOT "block forever"."""
        if not blocking:
            return self._lock.acquire(False)
        wait = self.default_timeout if timeout is None or timeout < 0 else float(timeout)
        if wait <= 0:
            return self._lock.acquire(False)
        return self._lock.acquire(True, wait)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()

    def __enter__(self) -> bool:
        if not self.acquire():
            raise RegistryLockTimeout(
                f"{self.name} lock not acquired within {self.default_timeout:.3f}s "
                "(a holder is wedged); refusing to mutate registry state unprotected")
        return True

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._lock.release()
        return False


class ProcessRegistry(ProcessCheckpointMixin):
    """In-memory registry of running and finished background processes.
    Thread-safe: accessed from executor threads (terminal_tool, process handlers),
    the gateway asyncio loop (watchers, reset checks) and the cleanup thread.

    Lock discipline (Track 1 item 1.1) — ``_lock`` is a :class:`_BoundedLock`:
    no path may wait on it forever, nothing blocking (disk, pipes, subprocess,
    network) runs while it is held, and every critical section is pure in-memory
    mutation. Query paths degrade to an unlocked snapshot when the budget
    expires; mutation paths raise :class:`RegistryLockTimeout`.
    """

    _SHELL_NOISE_SUBSTRINGS = (
        "no job control in this shell", "cannot set terminal process group",
        "tcsetattr: Inappropriate ioctl for device")

    def __init__(self):
        self._running: Dict[str, ProcessSession] = {}
        self._finished: Dict[str, ProcessSession] = {}
        # Bounded (item 1.1): a bare ``with self._lock:`` now waits at most
        # REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS and then raises
        # RegistryLockTimeout instead of queueing behind a wedged holder forever.
        self._lock = _BoundedLock(REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS)
        # Degrade accounting for the bounded lock (observability only).
        self._lock_degrades: Dict[str, int] = {}
        self._lock_degrade_logged_at = 0.0
        # Sessions whose handle close was handed to a detached releaser because
        # a reader thread could be parked inside the pipe (item 1.2).
        self._deferred_releases: set = set()
        self._deferred_release_mutex = threading.Lock()
        # Owner-scoped descendant containment (items 1.3/1.5). The sampler
        # thread records PID + start-time identity for every process observed
        # below a tracked root; nothing here is persisted (Track 2 owns
        # durability) and nothing is ever matched by image name or port.
        self._sampler_mutex = threading.Lock()
        self._sampler_thread: Optional[threading.Thread] = None
        self._sampler_stop = threading.Event()
        self._owner_reap_mutex = threading.Lock()
        # Side-channel for check_interval watchers (gateway reads after agent run)
        self.pending_watchers: List[Dict[str, Any]] = []
        # Unified queue for all background events (distinguished by "type"); the CLI
        # process_loop and the gateway drain it after each agent turn to trigger new turns.
        import queue as _queue_mod
        self.completion_queue: _queue_mod.Queue = _queue_mod.Queue()
        # Rehydrate durable delegation completions once, at registry startup.
        try:
            from tools.async_delegation import restore_undelivered_completions
            restore_undelivered_completions(self.completion_queue)
        except Exception as exc:
            logger.warning("Could not restore async delegation completions: %s", exc)
        # Completions the agent already consumed via wait()/read_log() (output in
        # hand): drain loops AND gateway/tui watchers skip them.
        self._completion_consumed: set = set()
        # Sessions merely *observed* exited via poll(). poll() is read-only and must NOT
        # mark consumed (a status check would suppress the watcher's autonomous delivery
        # turn), but the CLI has the poll result inline in the same turn, so
        # drain_notifications() skips these to avoid a duplicate [SYSTEM: ...];
        # gateway/tui watchers deliberately ignore this set.
        # See #8228.
        self._poll_observed: set = set()
        # Global watch-match circuit breaker across all sessions.
        self._global_watch_lock = threading.Lock()
        self._global_watch_window_start = self._global_watch_tripped_until = 0.0
        self._global_watch_window_hits = self._global_watch_suppressed_during_trip = 0
        # Driver-installed sinks (desktop gateway): on_output(session, chunk) streams
        # live output from reader threads; on_close(session_or_none, process_id) drops
        # a read-only terminal tab without killing the process.
        self.on_output = None
        self.on_close = None
        _LIVE_REGISTRIES.add(self)

    # ----- Bounded registry lock (item 1.1) -----
    #
    # The defect: every status/stop/spawn path did a bare ``with self._lock:``.
    # One wedged holder (notably the old prune path, which closed child pipes
    # under the lock — item 1.2) stalled every other caller for as long as it
    # held on. A 5 s holder cost ``list_sessions()`` the full 5 s.
    #
    # The rule now: NO unbounded acquisition anywhere, and nothing blocking runs
    # inside a critical section. Queries use ``_read_snapshot`` /
    # ``_locked_read`` and degrade on timeout; mutations use ``with self._lock:``
    # (which raises ``RegistryLockTimeout`` at its budget) and only ever touch
    # in-memory dicts/sets.

    # DEGRADED-READ POLICY (item 1.1). When the query budget expires a caller
    # answers from an unlocked, possibly-STALE snapshot. Staleness is only
    # acceptable where a wrong answer is harmless, so every degrading caller is
    # classified, and the classification is enforced in code, not by convention:
    #
    #   FAIL-SAFE (a stale answer could destroy live work => bias to "busy"):
    #     * ``_any_running`` and its three public gates
    #       (``has_any_active`` -> scale-to-zero, ``has_active_for_session`` ->
    #       session prune, ``has_active_processes`` -> sandbox teardown).
    #       A stale ``False`` would let the gateway suspend / prune / tear down
    #       a sandbox while background work is live, losing the process. On
    #       degrade these return TRUE ("something may be running"). They must
    #       NOT raise: ``gateway/run_shutdown`` wraps the scale-to-zero probe in
    #       a suppress-and-continue block, so an exception there is read as
    #       "idle" and is therefore fail-OPEN — exactly the regression we are
    #       avoiding. The cost of the safe answer is one skipped dormancy /
    #       prune cycle, which is self-correcting on the next tick.
    #     * ``snapshot_running_ids`` -> turn-boundary baseline. The baseline is
    #       an EXCLUSION set, so a stale snapshot MISSING a long-lived session
    #       makes that session look "started this turn" and get killed by
    #       ``kill_started_since``. On degrade the baseline is tagged with
    #       ``_DEGRADED_BASELINE`` and ``kill_started_since`` refuses to kill
    #       anything, rather than risk killing work that legitimately spans
    #       turns.
    #     * ``wait_for_pending_completions`` is implicitly fail-safe: a stale
    #       snapshot can only make it wait on a session that already finished,
    #       and the wait is independently bounded.
    #
    #   INFORMATIONAL (stale is acceptable; the caller re-queries):
    #     * ``list_sessions``, ``get``, ``_resolve_prefix``,
    #       ``unread_completions_owned_by``, ``running_owned_by``, ``kill_all``
    #       target selection, and the descendant sampler's session walk. These
    #       describe state to an agent/CLI or select explicit targets; a
    #       momentarily missing row is indistinguishable from a race the caller
    #       already tolerates, and nothing is destroyed by omission.
    #
    # No degrading path mutates registry state off-lock, so a degrade can never
    # corrupt the registry — it only ever costs accuracy.

    # Sentinel session id injected into a DEGRADED ``snapshot_running_ids``
    # baseline. Not a real id (no ``proc_`` prefix), so it can never collide.
    _DEGRADED_BASELINE = "\x00degraded-baseline"

    def _note_lock_degrade(self, where: str) -> None:
        """Count (and rate-limit a warning about) one degraded query path."""
        self._lock_degrades[where] = self._lock_degrades.get(where, 0) + 1
        now = time.monotonic()
        if now - self._lock_degrade_logged_at >= 30.0:
            self._lock_degrade_logged_at = now
            logger.warning(
                "Registry lock busy beyond its %.3fs query budget; answered %s from an "
                "unlocked snapshot. Degrade counts: %s",
                REGISTRY_LOCK_TIMEOUT_SECONDS, where, dict(self._lock_degrades))

    @contextmanager
    def _locked_read(self, where: str, timeout: Optional[float] = None):
        """Hold the lock for a pure in-memory READ, or yield ``False`` on timeout.

        Yields True when the lock is held (consistent view) and False when the
        budget expired (caller must use its own degraded path). Never raises on
        timeout — a status query must always answer.
        """
        budget = REGISTRY_LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        acquired = self._lock.acquire(True, budget)
        if not acquired:
            self._note_lock_degrade(where)
            try:
                yield False
            finally:
                pass
            return
        try:
            yield True
        finally:
            self._lock.release()

    @staticmethod
    def _copy_store(store: Dict[str, ProcessSession]) -> Dict[str, ProcessSession]:
        """Best-effort unlocked copy of one session dict.

        Only ``RuntimeError: dictionary changed size during iteration`` can
        fail here, and it is transient, so retry a bounded number of times and
        otherwise return an empty dict (a degraded answer, never a wrong one).
        CPython dict reads are atomic per bytecode, so no partially-constructed
        session can be observed.
        """
        for _ in range(_UNLOCKED_SNAPSHOT_ATTEMPTS):
            try:
                return dict(store)
            except RuntimeError:
                continue
        return {}

    def _snapshot_with_degrade(
        self, where: str, *, running: bool = True, finished: bool = False,
    ) -> tuple:
        """``(snapshot, degraded)`` — the snapshot plus whether it is STALE.

        ``degraded=True`` means the lock budget expired and the snapshot was
        copied without the lock, so it may be missing or carrying outdated
        sessions. FAIL-SAFE callers (see the degraded-read policy above) MUST
        branch on this flag; informational callers can ignore it via
        :meth:`_read_snapshot`.
        """
        stores = [s for s, wanted in ((self._running, running), (self._finished, finished)) if wanted]
        with self._locked_read(where) as held:
            if held:
                snapshot: Dict[str, ProcessSession] = {}
                for store in stores:
                    snapshot.update(store)
                return snapshot, False
        snapshot = {}
        for store in stores:
            snapshot.update(self._copy_store(store))
        return snapshot, True

    def _read_snapshot(self, where: str, *, running: bool = True, finished: bool = False) -> Dict[str, ProcessSession]:
        """Snapshot of the requested stores, taken under the lock when the budget
        allows and from an unlocked copy when it does not.

        This is the deterministic degrade for item 1.1: a wedged holder costs a
        possibly-stale answer, never an unbounded stall and never a mutation
        performed off-lock.

        For INFORMATIONAL readers only — it discards the staleness flag. A
        liveness/gate predicate must use :meth:`_snapshot_with_degrade` and bias
        toward "busy" when ``degraded`` is True.
        """
        return self._snapshot_with_degrade(where, running=running, finished=finished)[0]

    @staticmethod
    def _clean_shell_noise(text: str) -> str:
        """Strip shell startup warnings from the beginning of output."""
        lines = text.split("\n")
        while lines and any(noise in lines[0] for noise in ProcessRegistry._SHELL_NOISE_SUBSTRINGS):
            lines.pop(0)
        return "\n".join(lines)

    def _emit_output(self, session: ProcessSession, chunk: str) -> None:
        """Forward a chunk to the live-output sink; called from reader threads, never raises."""
        sink = self.on_output
        if sink is None or not chunk:
            return
        with suppress(Exception):
            sink(session, chunk)

    def _check_watch_patterns(self, session: ProcessSession, new_text: str) -> None:
        """Scan a freshly-read chunk for watch patterns and queue notifications.
        Per-session rate limiting (see WATCH_* constants): one match per cooldown
        window, a match inside the window is one strike, WATCH_STRIKE_LIMIT consecutive
        strikes or WATCH_LIFETIME_MAX_HITS total deliveries disable watching and
        promote the session to notify_on_complete."""
        if not session.watch_patterns or session._watch_disabled:
            return
        # Late chunks after the reader declared exit are post-exit noise; dropping them
        # avoids stale notifications minutes after the process ended.
        if session.exited:
            return
        hits = [  # (first matching pattern, line) — one match per line
            (next(p for p in session.watch_patterns if p in line), line.rstrip())
            for line in new_text.splitlines() if any(p in line for p in session.watch_patterns)]
        if not hits:
            return
        matched_pattern = hits[0][0]
        matched_lines = [line for _, line in hits]
        now = time.time()
        with session._lock:
            if session._watch_cooldown_until and now < session._watch_cooldown_until:
                # Inside the cooldown: drop, count one strike per window, disable +
                # promote once the strike limit is hit.
                session._watch_suppressed += len(matched_lines)
                if session._watch_strike_candidate:
                    return
                session._watch_strike_candidate = True
                session._watch_consecutive_strikes += 1
                if session._watch_consecutive_strikes < WATCH_STRIKE_LIMIT:
                    return
                session._watch_disabled = True
                # Promote so the agent still gets exactly one notification on exit,
                # plus exactly one summary so it sees why things went quiet.
                session.notify_on_complete = True
                self._emit_watch_disabled(
                    session, session._watch_suppressed,
                    f"{WATCH_STRIKE_LIMIT} consecutive rate-limit windows triggered "
                    f"(min spacing {WATCH_MIN_INTERVAL_SECONDS}s). ")
                return
            # Cooldown expired. A prior window with no drops resets the
            # consecutive-strike counter (healthy cadence again).
            if session._watch_cooldown_until and not session._watch_strike_candidate:
                session._watch_consecutive_strikes = 0
            session._watch_strike_candidate = False
            # Emit and start a new cooldown window.
            session._watch_cooldown_until = now + WATCH_MIN_INTERVAL_SECONDS
            session._watch_hits += 1
            suppressed = session._watch_suppressed
            session._watch_suppressed = 0
            # Lifetime cap: this match is still delivered, but no further ones.
            lifetime_exhausted = session._watch_hits >= WATCH_LIFETIME_MAX_HITS
            if lifetime_exhausted:
                session._watch_disabled = True
                session.notify_on_complete = True
        output = "\n".join(matched_lines[:20])
        if len(output) > 2000:
            output = output[:2000] + "\n...(truncated)"
        if self._global_watch_admit(now):
            notification = {
                **self._watch_event_base(session),
                "type": "watch_match",
                "pattern": matched_pattern,
                "output": output,
                "suppressed": suppressed,
            }
            _redact_process_result(notification)
            self.completion_queue.put(notification)
        # Even when the breaker drops the final match, still explain the silence.
        if lifetime_exhausted:
            self._emit_watch_disabled(
                session, 0, f"reached the lifetime cap of {WATCH_LIFETIME_MAX_HITS} delivered matches. ",
            )

    def _emit_watch_disabled(self, session: ProcessSession, suppressed: int, why: str) -> None:
        """Queue the one-shot watch_disabled summary (strike-limit or lifetime-cap path)."""
        self.completion_queue.put({
            **self._watch_event_base(session),
            "type": "watch_disabled",
            "suppressed": suppressed,
            "message": (
                f"Watch patterns disabled for process {session.id} — {why}"
                f"Falling back to notify_on_complete semantics; you'll get "
                f"exactly one notification when the process exits."),
        })

    @staticmethod
    def _watch_event_base(session: ProcessSession) -> dict:
        """Session identity + watcher routing fields shared by every watch event."""
        return {
            "session_id": session.id,
            "session_key": session.session_key,
            "task_id": session.task_id,
            "owner_task_id": session.owner_task_id or session.task_id,
            "command": session.command,
            **{key: getattr(session, f"watcher_{key}") for key in _WATCHER_ROUTE_KEYS},
        }

    @staticmethod
    def _global_watch_event(type_: str, message: str, **extra) -> dict:
        """Unaddressed (all-sessions) watch breaker event."""
        return {
            "session_id": "", "session_key": "", "command": "", "type": type_, **extra,
            "message": message,
            "platform": "", "chat_id": "", "user_id": "", "user_name": "", "thread_id": "",
        }

    def _global_watch_admit(self, now: float) -> bool:
        """True if this watch_match may pass the global breaker.
        In cooldown: drop and count. Otherwise slide the rolling window; exceeding
        the cap trips the breaker for WATCH_GLOBAL_COOLDOWN_SECONDS with ONE
        "tripped" summary, and the cooldown's end emits ONE "released" summary."""
        events = []  # summary events, queued outside the lock
        with self._global_watch_lock:
            # Handle cooldown expiry first so we can emit the release summary.
            if self._global_watch_tripped_until and now >= self._global_watch_tripped_until:
                suppressed = self._global_watch_suppressed_during_trip
                self._global_watch_tripped_until = 0.0
                self._global_watch_suppressed_during_trip = 0
                self._global_watch_window_start, self._global_watch_window_hits = now, 0
                if suppressed > 0:
                    events.append(self._global_watch_event(
                        "watch_overflow_released",
                        f"Watch-pattern notifications resumed. "
                        f"{suppressed} match event(s) were suppressed during the flood.",
                        suppressed=suppressed))
            if self._global_watch_tripped_until and now < self._global_watch_tripped_until:
                # Still in cooldown — drop and count.
                self._global_watch_suppressed_during_trip += 1
                admit = False
            else:
                if now - self._global_watch_window_start >= WATCH_GLOBAL_WINDOW_SECONDS:
                    self._global_watch_window_start, self._global_watch_window_hits = now, 0
                admit = self._global_watch_window_hits < WATCH_GLOBAL_MAX_PER_WINDOW
                if admit:
                    self._global_watch_window_hits += 1
                else:
                    self._global_watch_tripped_until = now + WATCH_GLOBAL_COOLDOWN_SECONDS
                    self._global_watch_suppressed_during_trip += 1
                    events.append(self._global_watch_event(
                        "watch_overflow_tripped",
                        f"Watch-pattern overflow: >{WATCH_GLOBAL_MAX_PER_WINDOW} "
                        f"notifications in {WATCH_GLOBAL_WINDOW_SECONDS}s across all processes. "
                        f"Suppressing further watch_match events for "
                        f"{WATCH_GLOBAL_COOLDOWN_SECONDS}s."))
        for msg in events:
            self.completion_queue.put(msg)
        return admit

    @staticmethod
    def _is_host_pid_alive(pid: Optional[int]) -> bool:
        """Best-effort liveness check for host-visible PIDs."""
        if not pid:
            return False
        # ``os.kill(pid, 0)`` is NOT a no-op on Windows (bpo-14484) — use the
        # cross-platform existence check.
        from gateway.status import _pid_exists
        return _pid_exists(pid)

    @staticmethod
    def _safe_host_start_time(pid: Optional[int]) -> Optional[int]:
        """Kernel start ticks for a host PID, or None when unavailable."""
        try:
            from gateway.status import get_process_start_time
            return get_process_start_time(pid) if pid else None
        except Exception:
            return None

    @classmethod
    def _host_pid_is_ours(cls, pid: Optional[int], expected_start: Optional[int]) -> bool:
        """True only if ``pid`` is alive AND still the process we spawned.
        The kernel recycles PIDs, so a stored number can later name an unrelated
        process (seen in the wild: a browser's session leader tree-killed). The kernel
        start time captured at spawn must match the live one; with no baseline
        (legacy checkpoints, no ``/proc``) degrade to a bare liveness check."""
        return cls._is_host_pid_alive(pid) and (
            expected_start is None or cls._safe_host_start_time(pid) == expected_start)

    def _refresh_detached_session(self, session: Optional[ProcessSession]) -> Optional[ProcessSession]:
        """Update recovered host-PID sessions when the underlying process has exited.

        Every status query passes through here, so this is also where a finish that failed is
        completed. An exited session that a finisher started on and that is still running either
        has that finisher at work, and this query skips it without waiting, or has nobody left
        to finish it, and this query does (``_move_to_finished(blocking=False)``)."""
        if session is None:
            return session
        if session.exited:
            if session._finish_started and self._running.get(session.id) is session:
                self._move_to_finished(session, blocking=False)
            return session
        if not session.detached or session.pid_scope != "host":
            return session
        # A recycled PID (alive but not ours) counts as "our process exited" so a
        # later kill() can never tree-kill the stranger.
        if self._host_pid_is_ours(session.pid, session.host_start_time):
            return session
        with session._lock:
            if session.exited:
                return session
            # No waitable handle survives recovery, so the real exit code is unknown.
            session.exited, session.exit_code = True, None
        self._move_to_finished(session, blocking=False)
        return session

    @staticmethod
    def _proc_alive(proc) -> bool:
        """True if a psutil.Process is running and not a zombie (already dead, just unreaped)."""
        try:
            import psutil
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except Exception:
            return False

    @staticmethod
    def _config_value(section: str, key: str, fallback):
        """``config.yaml`` value for ``section.key``, else the DEFAULT_CONFIG value.
        Raises if config is unreadable; callers wrap with their own hard fallback so
        registry code paths never crash on a broken config file."""
        from hermes_cli.config import DEFAULT_CONFIG, cfg_get, read_raw_config

        val = cfg_get(read_raw_config(), section, key)
        return DEFAULT_CONFIG[section][key] if val is None else val

    @staticmethod
    def _config_seconds(key: str, fallback: float) -> float:
        """``terminal.<key>`` as a non-negative float (0 disables); *fallback* if unreadable."""
        try:
            return max(float(ProcessRegistry._config_value("terminal", key, fallback)), 0.0)
        except Exception:
            return fallback

    @staticmethod
    def _daemon_term_grace_seconds() -> float:
        """Grace (s) between SIGTERM and escalated SIGKILL; 0 disables escalation."""
        return ProcessRegistry._config_seconds("daemon_term_grace_seconds", 2.0)

    @classmethod
    def _terminate_host_pid(cls, pid: int, expected_start: Optional[int] = None) -> None:
        """Terminate a host-visible PID and its descendants.
        ``expected_start`` (kernel start time at spawn) is re-validated first: a mismatch
        or dead PID means the number was recycled onto a stranger and we refuse to touch
        it — a leaked orphan beats tree-killing someone's browser. POSIX: snapshot descendants,
        SIGTERM the parent alone so it can perform an orderly shutdown, then clean up snapshot
        descendants that survive its grace window. Survivors are SIGKILLed after a second
        ``terminal.daemon_term_grace_seconds`` window. Windows:
        ``taskkill /T /F`` (psutil's stale PPID links miss orphans there); ``os.kill``
        is the fallback."""
        if expected_start is not None and not cls._host_pid_is_ours(pid, expected_start):
            logger.warning(
                "Refusing to terminate host pid %d: start-time mismatch — "
                "PID was recycled onto an unrelated process.", pid)
            return

        def _sigterm_quietly():
            with suppress(OSError, ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
        if _IS_WINDOWS:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True,
                    encoding='utf-8', errors='replace', timeout=10, creationflags=windows_hide_flags(),
                    stdin=subprocess.DEVNULL)
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                _sigterm_quietly()
            return
        import psutil
        gone = (psutil.NoSuchProcess, psutil.AccessDenied, OSError)
        try:
            parent = psutil.Process(pid)
        except psutil.NoSuchProcess:
            return
        except (OSError, PermissionError):
            _sigterm_quietly()
            return
        # Snapshot before signalling: once the parent exits, psutil can no longer
        # reliably find children that it failed to reap.
        try:
            descendants = parent.children(recursive=True)
        except gone:
            descendants = []

        # Let self-managing parents (notably Chromium/Electron) shut down their
        # tree before touching children. Killing their zygotes first can turn a
        # graceful browser shutdown into a crash dump.
        with suppress(gone):
            parent.terminate()

        grace = cls._daemon_term_grace_seconds()

        def _wait_for_exit(targets) -> None:
            if grace <= 0:
                return
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and any(cls._proc_alive(p) for p in targets):
                time.sleep(0.05)

        # Preserve descendants during the parent's configured shutdown window.
        _wait_for_exit([parent])

        # The snapshot is an anti-orphan guarantee: only descendants still alive
        # after the parent had its chance are asked to terminate themselves.
        remaining = descendants if grace <= 0 else [
            proc for proc in descendants if cls._proc_alive(proc)
        ]
        for proc in remaining:
            with suppress(gone):
                proc.terminate()

        # Preserve the existing SIGKILL escalation semantics for every owned
        # process that remains after its SIGTERM grace window. The parent is
        # included in case it ignored the first signal.
        targets = [parent, *remaining]
        # Escalate to SIGKILL for anything that ignored SIGTERM within the grace window.
        # ``psutil.wait_procs``' gone/alive partition is deliberately NOT trusted: it
        # reaps via ``Process.wait()`` and mis-partitions across zombie transitions in a
        # parent/child tree, leaving survivors un-killed. Re-probing every target is
        # deterministic.
        if grace <= 0:
            return
        _wait_for_exit(targets)
        for proc in targets:
            with suppress(gone):
                if cls._proc_alive(proc):
                    proc.kill()  # SIGKILL on POSIX
                    logger.info("Escalated to SIGKILL for pid %d (ignored SIGTERM within %.1fs grace)", proc.pid, grace)

    @staticmethod
    def _live_descendants(pid: int) -> List[int]:
        """PIDs of living non-zombie descendants of host PID ``pid`` (best-effort)."""
        try:
            import psutil
            children = psutil.Process(pid).children(recursive=True)
        except Exception:
            return []
        return [c.pid for c in children if ProcessRegistry._proc_alive(c)]

    # SIGKILL / taskkill are asynchronous: the kernel needs a scheduling tick to
    # tear the process down and the parent must reap it before poll()/isalive()
    # stop saying "alive". Verifying survivors in that window flagged every
    # escalated kill as incomplete.
    _KILL_SETTLE_SECONDS = 1.0

    def _post_kill_survivors(self, session: "ProcessSession") -> List[int]:
        """Host PIDs still alive once the kill signals have had time to land (#115490).

        Fail-closed: anything unverifiable counts as a survivor, so a kill
        that leaves a live tree can never write a killed receipt. Sandbox
        (env) sessions have no host-visible tree and are unverifiable by
        design — they return no survivors, preserving existing behavior."""
        deadline = time.monotonic() + self._KILL_SETTLE_SECONDS
        while True:
            survivors = self._probe_survivors(session)
            if not survivors or time.monotonic() >= deadline:
                return survivors
            time.sleep(0.05)

    def _probe_survivors(self, session: "ProcessSession") -> List[int]:
        survivors: List[int] = []
        proc = getattr(session, "process", None)
        if proc is not None:
            try:
                root_alive = proc.poll() is None
            except Exception:
                root_alive = True
            if root_alive:
                survivors.append(getattr(proc, "pid", None) or session.pid)
        pty = getattr(session, "_pty", None)
        if pty is not None:
            try:
                pty_alive = bool(pty.isalive())
            except Exception:
                pty_alive = self._is_host_pid_alive(session.pid)
            if pty_alive:
                survivors.append(session.pid)
        if session.pid_scope == "host" and session.pid:
            if self._host_pid_is_ours(session.pid, session.host_start_time):
                if session.pid not in survivors:
                    survivors.append(session.pid)
                survivors.extend(
                    pid for pid in self._live_descendants(session.pid)
                    if pid not in survivors)
            # A dead/recycled root has no PID-scope descendants left to find:
            # reparented orphans are outside PID scope (systemd scope stop,
            # issued before this check, covers the cgroup case).
        return [pid for pid in survivors if pid]

    # ----- Spawn -----

    @staticmethod
    def _new_session(command, task_id, owner_task_id, session_key, cwd, **extra) -> ProcessSession:
        from gateway.session_context import get_session_env

        return ProcessSession(
            id=f"proc_{uuid.uuid4().hex[:12]}", command=command, task_id=task_id,
            owner_task_id=owner_task_id or task_id, session_key=session_key, cwd=cwd,
            parent_session_id=get_session_env("HERMES_SESSION_ID", ""),
            started_at=time.time(), **extra)

    @staticmethod
    def _env_temp_dir(env: Any) -> str:
        """Return the writable sandbox temp dir for env-backed background tasks."""
        get_temp_dir = getattr(env, "get_temp_dir", None)
        if callable(get_temp_dir):
            try:
                temp_dir = get_temp_dir()
                if isinstance(temp_dir, str) and temp_dir.startswith("/"):
                    return temp_dir.rstrip("/") or "/"
            except Exception as exc:
                logger.debug("Could not resolve environment temp dir: %s", exc)
        return tempfile.gettempdir()

    def _scope_argv(self, session: ProcessSession, safe_command: str, unit_suffix: str, label: str) -> List[str]:
        """Login-shell argv for *safe_command* (parity with LocalEnvironment: rc files
        sourced, user tools on PATH), wrapped in a transient systemd scope when we are
        the supervised gateway (own cgroup: an OOM kills only the worker, not the
        gateway and its messaging control plane)."""
        argv = [_find_shell(), "-lic", f"set +m; {safe_command}"]
        # This applies to both pipe mode and the PTY path above. See #70716.
        in_supervised_gateway = _IS_LINUX and _is_supervised_gateway_process()
        if in_supervised_gateway and _systemd_run_user_scope_available():
            session.systemd_unit = f"hermes-worker-{unit_suffix}.scope"
            return _build_systemd_scope_argv(argv, unit_suffix=unit_suffix)
        if in_supervised_gateway:
            # Under a supervisor but no private cgroup: a worker OOM can still take
            # the whole gateway down.
            logger.debug(
                "%s background executor not isolated in a systemd scope "
                "(systemd-run --user unavailable); worker shares the gateway cgroup.", label)
        return argv

    @staticmethod
    def _spawn_env(env_vars: dict) -> dict:
        """Sanitized child env; PYTHONUNBUFFERED so tqdm/datasets-style buffering
        doesn't hide progress from process(action="poll")."""
        env = _sanitize_subprocess_env(os.environ, env_vars)
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def _track_started(self, session: ProcessSession, reader_target, reader_name: str, extra_args=()) -> None:
        """Register before the reader can publish completion, even for an exited child.

        Also arms owner-scoped containment (items 1.3/1.5): the descendant
        sampler starts recording PID + start-time identity for everything this
        session spawns below itself, so an exiting owner can reap exactly its
        own tree. Both the prune and the sampler arm are bounded and
        non-blocking, so the critical section stays pure in-memory work.
        """
        from contextvars import copy_context

        # Reader completion must retain the producer's multiplex profile scope.
        reader = threading.Thread(target=copy_context().run, args=(reader_target, session, *extra_args),
                                  daemon=True, name=reader_name)
        session._reader_thread = reader
        with self._lock:
            self._prune_if_needed()
            # Completion takes this lock too. Starting here also leaves no
            # ghost entry if the interpreter cannot start another thread.
            reader.start()
            self._running[session.id] = session
        self._write_checkpoint()
        # Off-lock, bounded: arm descendant identity recording for this session.
        self._ensure_descendant_sampler()

    def _spawn_local_pty(self, session: ProcessSession, safe_command: str, env_vars: dict) -> ProcessSession:
        """PTY spawn for interactive CLI tools (Codex, Claude Code, REPLs).
        Raises ImportError when no PTY backend is installed and re-raises any spawn
        failure; ``spawn_local`` falls back to pipe mode in both cases."""
        if _IS_WINDOWS:
            from winpty import PtyProcess as _PtyProcessCls
        else:
            from ptyprocess import PtyProcess as _PtyProcessCls
        pty_argv = self._scope_argv(session, safe_command, session.id, "PTY")
        pty_env = self._spawn_env(env_vars)
        if session.systemd_unit:
            pty_env = systemd_user_bus_env(pty_env)
        # A PTY is a real TTY, so pager-happy tools (git log/diff, man) WILL page and
        # hang waiting for `q` — default them to cat, honoring any pager the user set.
        pty_env.setdefault("GIT_PAGER", "cat")
        pty_env.setdefault("PAGER", "cat")
        pty_proc = _PtyProcessCls.spawn(pty_argv, cwd=session.cwd, env=pty_env, dimensions=(30, 120))
        session.pid = pty_proc.pid
        session.host_start_time = self._safe_host_start_time(session.pid)
        session._pty = pty_proc
        self._track_started(session, self._pty_reader_loop, f"proc-pty-reader-{session.id}")
        return session

    def spawn_local(
        self, command: str, cwd: str = None, task_id: str = "", session_key: str = "",
        env_vars: dict = None, use_pty: bool = False, owner_task_id: str = "") -> ProcessSession:
        """Spawn a background process locally (TERMINAL_ENV=local; other backends use
        spawn_via_env()). ``use_pty`` requests a pseudo-terminal via ptyprocess/pywinpty
        for interactive CLIs, falling back to a plain pipe when unavailable or failing."""
        # Bash parses ``A && B &`` as ``(A && B) &`` — a subshell that holds our stdout
        # pipe open forever when B is a long-running server. The rewriter turns it into
        # ``A && { B & }``. Lazy import: terminal_tool imports this module.
        # Guard against the `A && B &` subshell-wait trap (issue #68915).
        from tools.terminal_tool_sudo import _rewrite_compound_background as _rewrite_bg

        safe_command = _rewrite_bg(command)
        session = self._new_session(command, task_id, owner_task_id, session_key, _resolve_safe_cwd(cwd or os.getcwd()))
        pty_scope_attempted = False
        if use_pty:
            try:
                return self._spawn_local_pty(session, safe_command, env_vars)
            except ImportError:
                logger.warning("ptyprocess not installed, falling back to pipe mode")
            except Exception as e:
                logger.warning("PTY spawn failed (%s), falling back to pipe mode", e)
                if session.systemd_unit:
                    pty_scope_attempted = True
                    if not _stop_systemd_unit(session.systemd_unit):
                        raise RuntimeError(
                            "PTY scope could not be reaped; refusing pipe fallback "
                            "to avoid duplicate command execution"
                        ) from e
                    session.systemd_unit = ""
        # Pipe path (non-PTY or PTY fallback).
        _popen_kwargs = {"creationflags": windows_hide_flags()} if _IS_WINDOWS else {}
        unit_suffix = f"{session.id}-pipe-fallback" if pty_scope_attempted else session.id
        spawn_argv = self._scope_argv(session, safe_command, unit_suffix, "Local")
        spawn_env = self._spawn_env(env_vars)
        if session.systemd_unit:
            spawn_env = systemd_user_bus_env(spawn_env)
        # start_new_session is REQUIRED with systemd-run --scope too: the scope does not
        # give the worker a new session, so from an interactive TUI the worker would
        # share the foreground process group and background spawns would stop the whole
        # session (observed as dead TUIs in state T). Cgroup isolation is unaffected —
        # the scope attaches to the invoked process, not the spawning session.
        popen_kwargs = dict(
            text=True, cwd=session.cwd, env=spawn_env, encoding="utf-8",
            errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, **_popen_kwargs)
        if _IS_WINDOWS:
            # Its own job, so a kill ends the whole tree (see _signal_kill).
            from hermes_cli.local_runtime.processes import spawn_command
            proc = spawn_command(spawn_argv, **popen_kwargs)
        else:
            proc = subprocess.Popen(spawn_argv, **popen_kwargs)
        session.process = proc
        session.pid = proc.pid
        session.host_start_time = self._safe_host_start_time(session.pid)
        try:
            self._track_started(session, self._reader_loop, f"proc-reader-{session.id}")
        except Exception:
            self._reap_untracked(session, proc)
            raise
        return session

    def _reap_untracked(self, session: ProcessSession, proc: subprocess.Popen) -> None:
        """Post-Popen setup failed: kill the orphaned subprocess (and any setsid
        descendants) so nothing leaks untracked."""
        with suppress(Exception):
            if session.systemd_unit:
                # Scope teardown is the authoritative cleanup for the worker cgroup
                # (never killpg here); the wrapper PID is terminated as fallback.
                _stop_systemd_unit(session.systemd_unit)
                # The worker runs in its own systemd scope and, since the #70716 session-isolation fix, its
                # own session. Stop the scope (kills every process in the worker cgroup), then terminate the
                # systemd-run wrapper PID as fallback.
                self._terminate_host_pid(proc.pid, session.host_start_time)
            elif not _IS_WINDOWS:
                try:
                    kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
                    os.killpg(os.getpgid(proc.pid), kill_signal)  # windows-footgun: ok - guarded by _IS_WINDOWS above
                except (ProcessLookupError, PermissionError, OSError):
                    proc.kill()
            else:
                proc.kill()
        with suppress(Exception):
            proc.wait(timeout=5)

    def adopt_local(
        self, proc: subprocess.Popen, *, command: str, cwd: Optional[str], task_id: str = "",
        session_key: str = "", owner_task_id: str = "", output_so_far: str = "",
        notify_on_complete: bool = True) -> ProcessSession:
        """Take over a still-running foreground Popen as a tracked background session
        (yield-to-background: the user sent a message while the command was running).
        The caller has stopped its own drain thread; the registry's reader continues from
        the pipe's current position and ``output_so_far`` seeds the buffer so nothing
        already captured is lost."""
        session = self._new_session(command, task_id, owner_task_id, session_key, cwd)
        session.process = proc
        session.pid = proc.pid
        session.host_start_time = self._safe_host_start_time(session.pid)
        session.notify_on_complete = notify_on_complete
        if output_so_far:
            session.append_output(output_so_far)
        self._track_started(session, self._reader_loop, f"proc-reader-{session.id}")
        return session

    def spawn_via_env(
        self, env: Any, command: str, cwd: str = None, task_id: str = "", session_key: str = "",
        timeout: int = 10, owner_task_id: str = "") -> ProcessSession:
        """Spawn a background process inside a non-local backend's sandbox.
        The command is wrapped to capture its in-sandbox PID and redirect output to a
        log file that later execute() calls poll. No live pipe or stdin, but it runs in
        the correct sandbox context."""
        session = self._new_session(command, task_id, owner_task_id, session_key, cwd, env_ref=env, pid_scope="sandbox")
        temp_dir = self._env_temp_dir(env)
        log_path, pid_path, exit_path = (f"{temp_dir}/hermes_bg_{session.id}.{ext}" for ext in ("log", "pid", "exit"))
        q = shlex.quote
        bg_command = (
            f"mkdir -p {q(temp_dir)} && "
            f"( nohup bash -lc {q(command)} > {q(log_path)} 2>&1; "
            f"rc=$?; printf '%s\\n' \"$rc\" > {q(exit_path)} ) & "
            f"echo $! > {q(pid_path)} && cat {q(pid_path)}")
        try:
            result = env.execute(bg_command, timeout=timeout, rewrite_compound_background=False)
            output = result.get("output", "").strip()
            session.pid = next((int(ln) for ln in map(str.strip, output.splitlines()) if ln.isdigit()), None)
            # No PID from the wrapper (syntax error, broken redirect): a failed launch,
            # not a fake running session.
            if session.pid is None:
                session.mark_exited(int(result.get("returncode", -1)) or -1, "failed_start", "failed_start")
                session.output_buffer = output
        except Exception as e:
            session.mark_exited(-1, "failed_start", "failed_start")
            session.output_buffer = f"Failed to start: {e}"
        if session.exited:
            with self._lock:
                self._prune_if_needed()
        else:
            self._track_started(
                session, self._env_poller_loop, f"proc-poller-{session.id}", (env, log_path, pid_path, exit_path))
        return session

    # ----- Reader / Poller Threads -----

    def _reader_loop(self, session: ProcessSession):
        """Background thread: read stdout from a local Popen process.
        ``buffer.read1(4096)`` not ``TextIOWrapper.read(4096)``: on pipes the latter
        blocks until EOF, landing "live" output in one burst at exit. Orphaned-pipe
        guard: a backgrounded grandchild (``node server.js &``) inherits our pipe's write
        end so EOF never arrives while it lives, which would park this thread and never
        fire ``notify_on_complete``; on POSIX we ``select()`` and stop draining shortly
        after the direct child exits (mirrors ``environments/base.py::_wait_for_process``).
        Windows pipes lack select(), so the lazy ``_reconcile_local_exit`` is the net.

        Windows pipes don't support select(); the blocking path is kept there and the lazy reconcile in
        poll()/wait() remains the safety net. See #68915, #8340.
        """
        first_chunk = True
        # A split multibyte UTF-8 char would become U+FFFD with stateless decoding; the
        # incremental decoder holds the partial sequence until the rest arrives.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        # Incremental decoder: raw pipe reads can split a multibyte UTF-8 character across two read1()
        # chunks. A stateless per-chunk ``bytes.decode(errors="replace")`` turns both halves into U+FFFD
        # mojibake. The incremental decoder holds the partial sequence until the continuation bytes arrive —
        # same treatment the foreground path already has in
        # ``tools/environments/base.py::_wait_for_process``. (Ported from openclaw/openclaw#112325.)
        def _append_chunk(chunk: str):
            nonlocal first_chunk
            if first_chunk:
                chunk = self._clean_shell_noise(chunk)
                first_chunk = False
            self._ingest_output(session, chunk)
        try:
            proc = session.process
            if proc is None or proc.stdout is None:
                return
            stdout = proc.stdout
            raw_read = getattr(getattr(stdout, "buffer", None), "read1", None)

            def _read_once():
                """One 4 KiB read: decoded text ('' for a partial multibyte tail), None at EOF."""
                if raw_read is None:  # mocked/alternate streams without a raw buffer: less "live"
                    return stdout.read(4096) or None
                raw = raw_read(4096)
                return decoder.decode(raw) if raw else None
            # select() needs a real OS fd; mocked streams (tests, adapters) may lack
            # fileno() and use the blocking read instead.
            try:
                fd = stdout.fileno() if raw_read is not None and not _IS_WINDOWS else None
            except Exception:
                fd = None
            if not (isinstance(fd, int) and fd >= 0):
                fd = None
            if fd is not None:
                import select as _select
            idle_after_exit = 0
            while True:
                if fd is not None:
                    try:
                        ready, _, _ = _select.select([fd], [], [], 0.2)
                    except (ValueError, OSError):
                        break  # fd already closed
                    if not ready:
                        # Direct child gone and pipe idle ~200ms: a few more cycles for a
                        # buffered tail, then stop rather than wait forever on an orphaned
                        # grandchild's pipe.
                        if proc.poll() is not None:
                            # See #68915.
                            idle_after_exit += 1
                        if idle_after_exit >= 3:
                            break
                        continue
                chunk = _read_once()
                if chunk is None:
                    break  # true EOF — all writers closed
                if chunk:
                    _append_chunk(chunk)
                idle_after_exit = 0
        except Exception as e:
            logger.debug("Process stdout reader ended: %s", e)
        finally:
            self._finish_reader(
                session, decoder, _append_chunk, "Process",
                session.process.wait, lambda: session.process.returncode)

    def _finish_reader(self, session, decoder, append, label, wait, exit_code) -> None:
        """Reader-thread teardown: flush the decoder (a truncated multibyte tail becomes
        one U+FFFD instead of vanishing), reap the child (no zombies), record the exit.

        A process may close stdout long before it exits.  The reader owns a dedicated
        daemon thread, so it must keep waiting rather than publish a false completion
        and discard the only ``Popen`` handle that can reap the child.
        """
        with suppress(Exception):
            tail = decoder.decode(b"", final=True)
            if tail:
                append(tail)
        try:
            wait()
        except Exception as e:
            # A PTY child reaped by isalive() already has its exitstatus; only an
            # unknown status must stay tracked for later reconciliation.
            if exit_code() is None:
                logger.warning("%s wait failed; leaving process tracked: %s", label, e)
                return
            logger.warning("%s wait failed; recording known exit status: %s", label, e)
        self._finish_exited(session, exit_code())

    @staticmethod
    def _log_delta_command(quoted_log_path: str, offset: int) -> str:
        """Shell command that reads only the log bytes written since ``offset``
        (``cat``-ing the whole file every poll re-sends all output over docker/SSH).

        Prints one header line ``"<size> <offset>"`` then the bytes in [offset, size).
        The size is read first and the tail cut at that same size, so a growing file
        never sends a byte twice; a file that shrank was rotated/truncated, so the
        offset drops to 0 and the reader starts over. The window end is pulled back
        to a UTF-8 character boundary (the backend decodes each ``execute()`` result
        on its own, so a straddling multibyte char would become U+FFFD and break watch
        patterns at the seam): up to 3 trailing continuation bytes are held for the
        next poll and the header reports the trimmed size."""
        return (
            f"O={offset}; "
            f"S=$({{ wc -c < {quoted_log_path}; }} 2>/dev/null | tr -dc '0-9'); "
            f"S=${{S:-0}}; "
            f'if [ "$S" -lt "$O" ]; then O=0; fi; '
            # Scan back up to 3 continuation bytes (octal 200-277) to the lead byte; if
            # the lead's declared length (3xx=2, 34x-35x=3, 36x-37x=4) exceeds the bytes
            # present, trim to before it. Complete sequences and ASCII tails untouched.
            f'N=0; P=$S; while [ "$P" -gt "$O" ] && [ "$N" -lt 3 ]; do '
            f"B=$(tail -c +$P {quoted_log_path} 2>/dev/null | head -c 1 | od -An -to1 | tr -dc '0-9'); "
            f'case "$B" in 2[0-7][0-7]) P=$((P-1)); N=$((N+1));; *) break;; esac; done; '
            f'if [ "$N" -gt 0 ] || [ "$P" -eq "$S" ]; then '
            f"B=$(tail -c +$P {quoted_log_path} 2>/dev/null | head -c 1 | od -An -to1 | tr -dc '0-9'); "
            f'case "$B" in 3[0-3][0-7]) L=2;; 3[4-5][0-7]) L=3;; 3[6-7][0-7]) L=4;; *) L=1;; esac; '
            f'if [ "$L" -gt $((N+1)) ]; then S=$((P-1)); fi; fi; '
            f'echo "$S $O"; '
            f'if [ "$S" -gt "$O" ]; then '
            f"tail -c +$((O+1)) {quoted_log_path} 2>/dev/null | head -c $((S-O)); fi"
        )

    def _env_poller_loop(self, session: ProcessSession, env: Any, log_path: str, pid_path: str, exit_path: str):
        """Background thread: poll a sandbox log file for non-local backends."""
        q = shlex.quote
        # Byte offset already read from the log (bytes, not chars: the shell counts bytes).
        prev_output_bytes = 0
        while not session.exited:
            time.sleep(2)
            try:
                # Read only the bytes written since the last poll.
                raw = env.execute(self._log_delta_command(q(log_path), prev_output_bytes),
                                  timeout=10).get("output", "")
                header, _, delta = raw.partition("\n")
                try:
                    size_str, offset_str = header.split()
                    new_size = int(size_str)
                    used_offset = int(offset_str)
                except ValueError:
                    # No usable header (command failed, shell missing a tool): skip this
                    # poll rather than act on a half-read value.
                    new_size = None
                    used_offset = None
                    delta = ""
                if new_size is not None:
                    if used_offset < prev_output_bytes:
                        # Log rotated/truncated: what we hold no longer lines up. Restart.
                        with session._lock:
                            session.output_buffer = ""
                    prev_output_bytes = new_size
                if delta:
                    with session._lock:
                        session.output_buffer += delta
                        if len(session.output_buffer) > session.max_output_chars:
                            session.output_buffer = session.output_buffer[-session.max_output_chars:]
                    self._check_watch_patterns(session, delta)
                    self._emit_output(session, delta)

                check = env.execute(
                    f"kill -0 \"$(cat {q(pid_path)} 2>/dev/null)\" 2>/dev/null; echo $?", timeout=5)
                check_output = check.get("output", "").strip()
                if check_output and check_output.splitlines()[-1].strip() != "0":
                    # Exited -- read the exit code captured by the wrapper shell.
                    exit_str = env.execute(f"cat {q(exit_path)} 2>/dev/null", timeout=5).get("output", "").strip()
                    try:
                        exit_code = int(exit_str.splitlines()[-1].strip())
                    except (ValueError, IndexError):
                        exit_code = -1
                    session.exit_code = exit_code  # unlike mark_exited, a raced kill still takes this code
                    self._finish_exited(session, exit_code)
                    return
            except Exception:
                # Environment might be gone (sandbox reaped, etc.)
                session.exited, session.exit_code = True, -1
                session.completion_reason, session.termination_source = "lost", "backend_lost"
                self._move_to_finished(session)
                return

    def _pty_reader_loop(self, session: ProcessSession):
        """Background thread: read output from a PTY process."""
        pty = session._pty
        # Same split-multibyte handling as _reader_loop.
        # PTY reads can split a multibyte UTF-8 character across chunks just like pipe reads — hold partial
        # sequences until the rest arrives. (Ported from openclaw/openclaw#112325.)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        # Programs in a PTY can block waiting for replies to device-status / window-size /
        # cursor-position / DEC private-mode queries. Answer the bounded set and strip the
        # queries from captured output. POSIX only: Windows ConPTY is a real console host that
        # answers itself (and pywinpty yields str chunks, not bytes).
        responder = None
        if not _IS_WINDOWS:
            from tools.pty_query_responder import PtyQueryResponder
            responder = PtyQueryResponder(rows=30, cols=120)
        try:
            while pty.isalive():
                try:
                    chunk = pty.read(4096)
                    if chunk:
                        # ptyprocess returns bytes; pywinpty returns str
                        if responder is not None and isinstance(chunk, bytes):
                            chunk, replies = responder.process(chunk)
                            if replies:
                                try:
                                    pty.write(replies)
                                except Exception:
                                    logger.debug(
                                        "PTY query response write failed",
                                        exc_info=True,
                                    )
                        text = chunk if isinstance(chunk, str) else decoder.decode(chunk)
                        if text:
                            self._ingest_output(session, text)
                except Exception:  # EOFError included
                    break
        except Exception as e:
            logger.debug("PTY stdout reader ended: %s", e)
        if responder is not None:
            # A query prefix split across the final reads is plain output after all.
            tail = decoder.decode(responder.flush())
            if tail:
                self._ingest_output(session, tail)
        self._finish_reader(
            session, decoder, lambda t: self._ingest_output(session, t), "PTY",
            pty.wait, lambda: pty.exitstatus if hasattr(pty, 'exitstatus') else -1)

    def _ingest_output(self, session: ProcessSession, text: str) -> None:
        """Buffer a freshly-read chunk, then scan watch patterns and stream it live."""
        session.append_output(text)
        self._check_watch_patterns(session, text)
        self._emit_output(session, text)

    def _finish_exited(self, session: ProcessSession, exit_code) -> None:
        """Mark a reader-observed exit (a raced kill keeps its own code/reason) and finish."""
        session.mark_exited(exit_code)
        self._move_to_finished(session)

    def _move_to_finished(self, session: ProcessSession, *, blocking: bool = True) -> bool:
        """Move a session from running to finished.
        Idempotent: kill_process() and the reader thread can both call this; only
        the FIRST move enqueues the completion notification, so no duplicates.
        Returns True when this call is the one that persisted the session.

        Lock discipline (item 1.1): the durable receipt write is disk I/O, so it
        stays off the registry lock. ``session._finish_lock`` keeps what that lock
        used to guarantee, for this session only: one finisher at a time from
        claim to commit, so nobody publishes completion or writes a receipt while
        another write is still in flight. A finish that fails gives up its turn
        with the session still running, and the next status query completes it
        (``_refresh_detached_session``). Giving the turn up first rewrites a
        receipt that a kill made stale meanwhile (``_end_finish_turn``).

        Waiting for that turn is bounded, and ``blocking=False`` (status queries)
        waits for nothing: not for the turn, not for the registry lock. A finisher
        that does not get the turn returns False: the one at work owns the whole
        completion (receipt, notification, event). A query that finds the registry
        lock taken returns False too, and leaves the finish to the next query.
        """
        if not session._finish_lock.acquire(blocking):
            return False
        session._finish_started = True
        try:
            with self._finish_section(blocking) as held:
                was_running = held and session.id in self._running
                if was_running:
                    session.exited_at = time.time()
            if was_running:
                # Keep the session tracked until its result is durable. A finite
                # parent must not observe completion and exit during this write.
                # It snapshots the outcome as it stands; a kill landing after that
                # marks the receipt stale again.
                session._receipt_stale = False
                save_completed_result(session)
            if held:
                with self._finish_section(blocking) as held:
                    if held:
                        if was_running:
                            self._running.pop(session.id, None)
                        self._finished[session.id] = session
        finally:
            self._end_finish_turn(session)
        if not held:
            return False
        # Release the retained Popen/PTY handles now: otherwise every
        # finished-but-unpruned session keeps its stdout pipe (or PTY master)
        # FD open until FINISHED_TTL_SECONDS elapses, and heavy background
        # churn can exhaust the gateway's FD limit. On the reader-thread path
        # the pipe is already at EOF; on the kill/reconcile paths the reader
        # may still be draining — its next read raises on the closed stream
        # and the loop exits, dropping at most the unread tail of a process
        # that was just killed. poll()/wait()/read_log() serve from the
        # buffered ``output_buffer``, never from the pipe.
        # Deliberately OUTSIDE the lock, and non-wedging (item 1.2).
        self._release_finished_handles(session)
        self._write_checkpoint()
        if was_running and session.notify_on_complete:
            notification = {
                "type": "completion",
                "session_id": session.id,
                "session_key": session.session_key,
                "task_id": session.task_id,
                "owner_task_id": session.owner_task_id or session.task_id,
                "command": session.command,
                **({"handoff_note": session.handoff_note} if session.handoff_note else {}),
                **self._exit_fields(session),
                # A consumer that relays the output (a bot DM's reply) must know it is not whole.
                **_completion_output(session),
                # Stable producer identity across checkpoint recovery (unlike a
                # consumer-observed completion timestamp).
                "started_at": session.started_at,
            }
            _redact_process_result(notification)
            self.completion_queue.put(notification)
        session._completion_event.set()
        return was_running

    @contextmanager
    def _finish_section(self, blocking: bool):
        """The registry lock around one finish critical section (claim or commit). A blocking
        finisher waits out the mutation budget and raises :class:`RegistryLockTimeout`; a status
        query takes the lock only when it is free, and otherwise yields False."""
        if blocking:
            with self._lock:
                yield True
        elif self._lock.acquire(False):
            try:
                yield True
            finally:
                self._lock.release()
        else:
            yield False

    def _end_finish_turn(self, session: ProcessSession) -> None:
        """Give up ``session._finish_lock``, first rewriting a receipt that went stale while the
        turn was held (a kill that landed after the write snapshotted the outcome). Checked again
        once released, so a kill landing at that very moment is still written: by the next
        holder, or here when nobody else has taken the turn."""
        while True:
            try:
                if session._receipt_stale:
                    session._receipt_stale = False
                    save_completed_result(session)
            finally:
                session._finish_lock.release()
            if not session._receipt_stale or not session._finish_lock.acquire(False):
                return

    @staticmethod
    def _exit_fields(session: ProcessSession) -> dict:
        return {
            "exit_code": session.exit_code,
            "completion_reason": session.completion_reason,
            "termination_source": session.termination_source,
        }

    def _release_finished_handles(self, session: ProcessSession):
        """Close a finished session's OS handles (Popen pipes / PTY master).

        Best-effort and idempotent: the session may have no local Popen (env
        backends, detached recovery), or the handles may already be closed by
        the reader loop / kill path. Closing a Popen's stream objects does not
        kill anything — the child has already exited — it only releases the
        parent's pipe FDs, which is exactly the retained-resource leak.

        NON-WEDGING (item 1.2). ``TextIOWrapper.close()`` flushes and then takes
        the underlying ``BufferedReader``'s internal lock. A reader thread parked
        inside ``read1()`` — which is exactly what a grandchild holding the
        capture pipe's write end causes — owns that lock, so the close blocks for
        as long as the grandchild lives. Measured: a prune on that shape wedged
        24.61 s, and because the old prune ran under the registry lock it wedged
        every unrelated status query with it.

        The rule applied here: a close is only performed INLINE when no reader
        can be mid-read on the stream. When a reader thread is still alive the
        close is handed to a detached daemon releaser and this method returns
        immediately, so prune/finish always complete in bounded time. The
        deferred close lands by itself once the reader unblocks; until then the
        only cost is a retained FD, which is strictly what today's never-closed
        pipe costs anyway.
        """
        reader = session._reader_thread
        # The reader thread itself calls this on the normal completion path
        # (``_finish_reader`` -> ``_finish_exited`` -> ``_move_to_finished``).
        # It is demonstrably NOT parked inside ``read1()`` at that moment — it
        # is executing this line — so closing inline is safe and correct.
        # Without this check every ordinary completion would hand its close to a
        # detached thread, which is pure overhead and loses the inline-close
        # guarantee that FDs are released by the time the session is finished.
        reader_may_block = (
            reader is not None and reader.is_alive() and reader is not threading.current_thread())
        closers = []
        proc = session.process
        if proc is not None:
            for stream in (proc.stdout, proc.stderr, proc.stdin):
                if stream is not None and not getattr(stream, "closed", False):
                    closers.append(stream.close)
        if session._pty is not None:
            # ptyprocess/pywinpty close() is idempotent (``closed`` flag) and
            # closes the master fd exactly once; it raises only if the child
            # ignores SIGKILL, which we don't want to surface on the finish path.
            closers.append(session._pty.close)
        if not closers:
            return
        if not reader_may_block:
            # Nobody can be holding the buffer lock: closing inline cannot block.
            for close in closers:
                with suppress(Exception):  # a stdin flush can hit EPIPE
                    close()
            return
        self._defer_handle_release(session, closers)

    def _defer_handle_release(self, session: ProcessSession, closers) -> None:
        """Hand a potentially-blocking handle close to a detached daemon thread.

        Nothing ever joins this thread: the caller (prune / finish / kill) must
        stay bounded. Threads are capped so a host full of never-closing pipes
        cannot spawn an unbounded number of parked closers; over the cap the FD
        is simply retained until interpreter exit, which is the pre-existing
        behaviour for a pipe whose writer never closes.
        """
        with self._deferred_release_mutex:
            if session.id in self._deferred_releases:
                return  # already handed off; close() is idempotent anyway
            if len(self._deferred_releases) >= MAX_PROCESSES:
                logger.warning(
                    "Deferring handle release for %s skipped: %d closes already parked on "
                    "blocked pipes. The FD is retained until the reader unblocks.",
                    session.id, len(self._deferred_releases))
                return
            self._deferred_releases.add(session.id)

        def _release():
            try:
                for close in closers:
                    with suppress(Exception):
                        close()
            finally:
                with self._deferred_release_mutex:
                    self._deferred_releases.discard(session.id)

        threading.Thread(
            target=_release, daemon=True, name=f"proc-handle-release-{session.id}").start()

    # ----- Query Methods -----

    def is_completion_consumed(self, session_id: str) -> bool:
        """Check if a completion notification was already consumed via wait/log."""
        return session_id in self._completion_consumed

    def is_session_waiting(self, session_id: str) -> bool:
        """Whether a goal loop (``hermes_cli.goals`` wait barrier) should stay parked on
        this session: still running AND, with ``watch_patterns``, none matched yet (a
        long-lived watcher unblocks on its trigger, not on exit). Unknown/exited/
        already-fired sessions return False so a stale barrier can never wedge the loop."""
        snapshot = self._read_snapshot("is_session_waiting", running=True, finished=True)
        session = snapshot.get(session_id) if session_id else None
        if session is None:
            return False
        with suppress(Exception):
            self._refresh_detached_session(session)
        return not session.exited and not (
            session.watch_patterns and not session._watch_disabled and session._watch_hits > 0)

    def wait_for_pending_completions(
        self, task_id: Optional[str] = None, *, timeout: float | None = None, poll_interval: float = 1.0,
    ) -> dict:
        """Bounded linger for ``notify_on_complete`` background processes at one-shot exit.
        A one-shot CLI run (``hermes -q/-Q/-z``) exits when its turn ends; a background
        process it spawned still holds a stdout pipe owned by the dying parent and dies of
        SIGPIPE seconds later (Bot Mode handoff replies were the visible casualty). Only
        ``notify_on_complete`` processes carry a completion contract — servers/daemons/
        watchers aren't the parent's to wait for. ``task_id=None`` waits on every tracked
        process; ``timeout=None`` reads ``terminal.oneshot_completion_wait_seconds`` (``<= 0``
        disables). Each pass re-reconciles child state so an orphaned-pipe exit can't wedge
        the linger. Returns ``{"waited", "completed", "timed_out"}`` id lists.

        Bot Mode handoff REPLIES are the visible casualty (#90879): a recipient invoked as ``hermes -p <bot>
        chat -Q --query-file ...`` dispatches its reply via ``message_agent`` / ``bot_relay`` exactly this
        way, then exits, and the reply process is destroyed ~3s later. The sender waits forever for a reply
        that was already killed.
        See #17327.
        """
        if timeout is None:
            timeout = self._oneshot_completion_wait_seconds()
        result: dict = {"waited": [], "completed": [], "timed_out": []}
        # Bounded (item 1.1): `_finished` too — `_move_to_finished` pops a session from `_running` and
        # enqueues its completion only after releasing handles and writing the checkpoint. A parent whose
        # turn ends inside that window would otherwise see nothing pending, drain nothing and exit without
        # the follow-up turn.
        pending = [
            s for s in self._read_snapshot(
                "wait_for_pending_completions", running=True, finished=True).values()
            if s.notify_on_complete and not s._completion_event.is_set() and (task_id is None or s.task_id == task_id)
        ]
        if not pending or timeout <= 0:
            return result
        result["waited"] = [s.id for s in pending]
        logger.info(
            "One-shot exit lingering (bounded %ss) for %d notify_on_complete "
            "background process(es): %s",
            timeout, len(pending), ", ".join(s.id for s in pending))
        deadline = time.monotonic() + max(float(timeout), 0.0)
        interval = max(float(poll_interval), 0.05)
        try:
            from tools.interrupt import is_interrupted as _is_interrupted
        except Exception:
            _is_interrupted = lambda: False  # noqa: E731
        interrupted = False
        for session in pending:
            try:
                while not session._completion_event.is_set():
                    if interrupted or _is_interrupted():
                        interrupted = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    # Reconcile first so orphaned-pipe and detached exits fire the event.
                    with suppress(Exception):
                        # Reconcile first: catches direct-child exits whose reader is blocked on a pipe held
                        # open by a descendant (#17327) and detached/env sessions, so the event actually
                        # fires.
                        # Reconcile against real child state before reading session.exited. Guards against
                        # orphaned-pipe reader hangs (issue #17327).
                        # Reconcile against real child state — guards against orphaned- pipe reader hangs
                        # where the reader is blocked but the direct child has already exited (issue
                        # #17327).
                        self._reconcile_local_exit(session)
                        self._refresh_detached_session(session)
                    if session._completion_event.is_set():
                        break
                    session._completion_event.wait(min(remaining, interval))
            except KeyboardInterrupt:
                # Stop waiting, but never let the interrupt skip the caller's durable
                # teardown (session flush, end_session) that follows.
                interrupted = True
            result["completed" if session._completion_event.is_set() else "timed_out"].append(session.id)
        if result["timed_out"]:
            logger.warning(
                "One-shot exit linger timed out after %ss with %d background "
                "process(es) still running: %s — they may be killed when this "
                "process exits.",
                timeout, len(result["timed_out"]), ", ".join(result["timed_out"]))
        return result

    @staticmethod
    def _oneshot_completion_wait_seconds() -> float:
        """Linger (s) for one-shot exits with pending notify_on_complete processes; 0 disables."""
        return ProcessRegistry._config_seconds("oneshot_completion_wait_seconds", 600.0)

    def _drain_should_skip(self, session_id: str, *, skip_poll_observed: bool = True) -> bool:
        """Skip a completion the CLI agent already has this turn — consumed via wait/log
        or observed inline via poll(). Gateway/tui watchers check only
        ``is_completion_consumed`` so a read-only poll never suppresses their turn.

        Skips when the agent has either truly consumed the output (wait/log → ``_completion_consumed``) or
        observed the exit inline via poll() (``_poll_observed``). In both cases the CLI agent already has
        the result this turn, so injecting a [SYSTEM: ...] completion would be a duplicate (#8228).
        """
        return session_id in self._completion_consumed or (skip_poll_observed and session_id in self._poll_observed)

    @staticmethod
    def _surface_child_process_notifications() -> bool:
        """``delegation.surface_child_process_notifications``; False on any config
        error — never crash the drain loop."""
        try:
            return bool(ProcessRegistry._config_value("delegation", "surface_child_process_notifications", False))
        except Exception:
            return False

    @staticmethod
    def _owns_event(evt: dict, session_key: str, owns_event, is_async_delegation: bool) -> bool:
        """Routing verdict for one drained event (see drain_notifications); False = requeue."""
        evt_session_key = str(evt.get("session_key") or "")
        requires_positive_proof = is_async_delegation or bool(evt_session_key or evt.get("origin_ui_session_id"))
        if owns_event is not None and requires_positive_proof:
            try:
                return bool(owns_event(evt))
            except Exception:
                return False  # fail closed — never leak on a broken check
        if session_key and requires_positive_proof:
            return evt_session_key == session_key
        # Restored payloads from a previous process: an unfiltered drain cannot prove
        # ownership, so leave them for the owner.
        return not (is_async_delegation and evt.get("restored"))

    def drain_notifications(
        self, session_key: str = "", owns_event=None, *, skip_poll_observed: bool = True,
    ) -> "list[tuple[dict, str]]":
        """Pop all pending events and return ``(raw_event, formatted_text)`` pairs.
        Skips completions per ``_drain_should_skip`` (gateway/TUI pass
        ``skip_poll_observed=False``). Routing (``_owns_event``): async-delegation events
        always need ownership proof, ordinary events once they carry ``session_key`` or
        ``origin_ui_session_id``; ``owns_event(evt)`` (strongest; the TUI passes a
        compression-chain-aware check) consumes ONLY on True, ``session_key`` uses plain
        equality; non-owned events are re-queued for their owner. No filter consumes
        everything (legacy single-session) except restored delegation payloads (fail-closed)."""
        results: "list[tuple[dict, str]]" = []
        requeue: "list[dict]" = []
        # delegation.surface_child_process_notifications, read at most once per drain
        # and only when an sa- event shows up.
        surface_child: "bool | None" = None
        while not self.completion_queue.empty():
            try:
                evt = self.completion_queue.get_nowait()
            except Exception:
                break
            is_async_delegation = evt.get("type") == "async_delegation"
            if not self._owns_event(evt, session_key, owns_event, is_async_delegation):
                requeue.append(evt)
                continue
            # Routing happened first so a foreign session cannot drop the owner's
            # event via its own consumed/observed state.
            _evt_sid = evt.get("session_id", "")
            if evt.get("type") == "completion" and self._drain_should_skip(
                _evt_sid, skip_poll_observed=skip_poll_observed):
                continue
            # Subagent-owned process notifications are suppressed by default — the
            # child's delegation result is the deliverable. Judge ownership on
            # owner_task_id (RAW spawning id; task_id is the container key, collapsed
            # by _resolve_container_task_id). Dropped, NOT requeued: children never
            # drain, so a requeue would pin the event forever. 'async_delegation'
            # is the result itself and is NEVER suppressed.
            _evt_task_id = str(evt.get("owner_task_id") or evt.get("task_id") or "")
            if not is_async_delegation and _evt_task_id.startswith("sa-"):
                if surface_child is None:
                    surface_child = self._surface_child_process_notifications()
                if not surface_child:
                    logger.debug(
                        "Suppressed subagent-owned process notification "
                        "(delegation.surface_child_process_notifications=false): "
                        "type=%s session_id=%s task_id=%s",
                        evt.get("type", "completion"), _evt_sid, _evt_task_id)
                    continue
            if text := format_process_notification(evt):
                results.append((evt, text))
        for evt in requeue:
            self.completion_queue.put(evt)
        return results

    # Minimum suffix chars for prefix resolution; "p"/"proc_1" are too collision-prone.
    _MIN_PREFIX_CHARS = 4

    def get(self, session_id: str) -> Optional[ProcessSession]:
        """Session by full ID or unique prefix (``proc_4dae`` / bare ``4dae``, like git
        short hashes); ambiguous or too-short prefixes resolve to None, never a guess.

        Bounded (item 1.1): the registry read degrades to a snapshot lookup, and
        the retained-receipt disk read stays outside the lock.
        """
        if not isinstance(session_id, str) or not session_id:
            return None
        with self._locked_read("get") as held:
            if held:
                session = self._running.get(session_id) or self._finished.get(session_id)
            else:
                session = (self._copy_store(self._running).get(session_id)
                           or self._copy_store(self._finished).get(session_id))
        if session is None:
            session = load_completed_results(session_id).get(session_id)
        return self._refresh_detached_session(session if session is not None else self._resolve_prefix(session_id))

    def _resolve_prefix(self, session_id: str) -> Optional[ProcessSession]:
        """Resolve a unique session-ID prefix (a bare hex tail is normalized to
        ``proc_<tail>``); :meth:`get` tries exact first."""
        query = session_id.strip() if isinstance(session_id, str) else ""
        if not query:
            return None
        if not query.startswith("proc_"):
            query = f"proc_{query}"
        if len(query) - len("proc_") < self._MIN_PREFIX_CHARS:
            return None
        # Disk read first, deliberately outside the lock (item 1.1).
        matches = load_completed_results(query)
        for sid, s in self._read_snapshot(
                "_resolve_prefix", running=True, finished=True).items():
            if sid.startswith(query):
                matches[sid] = s
        return next(iter(matches.values())) if len(matches) == 1 else None

    def _reconcile_local_exit(self, session: "ProcessSession") -> None:
        """Reconcile ``session.exited`` against the real child state.
        The reader flips ``exited`` only at EOF; when the direct child has exited but a
        descendant (e.g. a daemon from ``hermes update``) holds the pipe open, poll()
        would report "running" forever. If ``Popen.poll()`` has an exit code, drain
        readable bytes non-blocking and flip ``exited``. No-op for env/PTY, exited and
        detached sessions.

        The reader thread (`_reader_loop`) sets `session.exited = True` only in its `finally` block, which
        runs when `stdout.read()` returns EOF. If the direct `Popen` child has exited but a descendant
        process (e.g. a daemon spawned by `hermes update` restarting the gateway) is still holding the
        stdout pipe open, the reader blocks forever and poll() keeps returning "running" indefinitely (issue
        #17327 — 74 polls over 7 minutes on Feishu).
        """
        if session is None or session.exited:
            return
        proc = getattr(session, "process", None)
        if proc is None:
            return
        try:
            rc = proc.poll()
        except Exception:
            return
        if rc is None:
            return  # Direct child still running — reader block is legitimate.
        # Best-effort non-blocking drain of whatever the reader hasn't consumed.
        stdout = getattr(proc, "stdout", None)
        if stdout is not None and not _IS_WINDOWS:
            try:
                import fcntl
                fd = stdout.fileno()
                flags = fcntl.fcntl(fd, fcntl.F_GETFL)
                fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
                try:
                    with suppress(BlockingIOError, OSError, ValueError):
                        chunk = stdout.read()
                        if chunk:
                            session.append_output(chunk if isinstance(chunk, str) else chunk.decode("utf-8", errors="replace"))
                finally:
                    with suppress(Exception):
                        fcntl.fcntl(fd, fcntl.F_SETFL, flags)
            except Exception as e:
                logger.debug("Non-blocking drain failed for %s: %s", session.id, e)
        with session._lock:
            session.mark_exited(rc)
        logger.info(
            "Reconciled session %s: direct child exited with code %s but reader "
            "was still blocked (orphaned pipe). Flipped to exited.",
            session.id, rc)
        self._move_to_finished(session, blocking=False)

    @staticmethod
    def _status_head(session: ProcessSession) -> dict:
        return {"session_id": session.id, "command": session.command, "status": "exited" if session.exited else "running"}

    def poll(self, session_id: str) -> dict:
        """Check status and get new output for a background process."""
        session = self.get(session_id)
        if session is None:
            return _not_found(session_id)
        self._reconcile_local_exit(session)  # orphaned-pipe reader guard
        with session._lock:
            output_preview = _output_tail(session, 1000)
        result = {
            **self._status_head(session), "pid": session.pid,
            "uptime_seconds": int(time.time() - session.started_at), "output_preview": output_preview}
        if session.exited:
            result.update(self._exit_fields(session))
            # Read-only: record in _poll_observed (CLI inline dedup) but NOT in
            # _completion_consumed, or a status check would suppress the watcher's
            # autonomous delivery turn. See __init__.
            self._poll_observed.add(session_id)
        if session.detached:
            result.update(detached=True, note="Process recovered after restart -- output history unavailable")
        return result

    def read_log(self, session_id: str, offset: int | None = None, limit: int = 200) -> dict:
        """Read the full output log with optional pagination by lines."""
        from tools.ansi_strip import strip_ansi

        session = self.get(session_id)
        if session is None:
            return _not_found(session_id)
        with session._lock:
            full_output = strip_ansi(session.output_buffer)
        lines = full_output.splitlines()
        total_lines = len(lines)
        # offset=None -> last N lines; an explicit offset=0 means the HEAD (don't
        # conflate the two via falsiness).
        # An explicit offset=0 means "start from the first line" — previously it was conflated with the
        # default and silently returned the TAIL instead of the head (same falsy-coercion class as the
        # wait() timeout guard; salvaged from PR #60004, credit @isheng-eqi).
        if offset is None and limit > 0:
            selected = lines[-limit:]
            observed_completion_output = bool(selected) or total_lines == 0
        else:
            offset = offset or 0
            selected = lines[offset:offset + limit]
            stop = slice(offset, offset + limit).indices(total_lines)[1]
            observed_completion_output = total_lines == 0 or (bool(selected) and stop == total_lines)
        result = {
            **self._status_head(session), "output": "\n".join(selected),
            "total_lines": total_lines, "showing": f"{len(selected)} lines"}
        if session.exited and observed_completion_output:
            self._completion_consumed.add(session_id)
        return result

    def wait(self, session_id: str, timeout: int = None) -> dict:
        """Block until the process exits, the timeout elapses, the user interrupts, or a
        mid-turn user message (steer/redirect → ``request_yield``) releases the wait.
        ``timeout`` defaults to (and is clamped by) TERMINAL_TIMEOUT. Returns a dict
        with status exited|timeout|interrupted|not_found|error and an output snapshot."""
        from tools.interrupt import consume_yield as _consume_yield, is_interrupted as _is_interrupted

        try:
            max_timeout = int(os.getenv("TERMINAL_TIMEOUT", "180"))
        except (ValueError, TypeError):
            max_timeout = 180
        # The schema says minimum=1 but not every caller enforces it; timeout=0 is
        # falsy and would silently fall through to the default wait.
        if timeout is not None and timeout <= 0:
            return {"status": "error", "error": f"timeout must be positive (got {timeout})"}
        timeout_note = None
        effective_timeout = timeout or max_timeout
        if timeout and timeout > max_timeout:
            effective_timeout = max_timeout
            timeout_note = f"Requested wait of {timeout}s was clamped to configured limit of {max_timeout}s"
        session = self.get(session_id)
        if session is None:
            return _not_found(session_id)
        deadline = time.monotonic() + effective_timeout
        while time.monotonic() < deadline:
            session = self._refresh_detached_session(session)
            if session is None:
                return _not_found(session_id)
            self._reconcile_local_exit(session)  # orphaned-pipe reader guard
            result = None
            if session.exited:
                self._completion_consumed.add(session_id)
                result = self._exit_snapshot(session, "exited")
            elif _is_interrupted():
                result = {
                    "status": "interrupted", "command": session.command, "output": _output_tail(session, 1000),
                    "note": "User sent a new message -- wait interrupted"}
            elif _consume_yield(threading.current_thread().ident):
                # A steer/redirect landed mid-turn: redirect() asks tool workers to YIELD so
                # the user's message is delivered instead of parked behind this wait. The
                # process is untouched and still notify-tracked; the model should read the
                # steer text and respond, not re-issue the wait (kimi-code#3697 class).
                result = {
                    "status": "interrupted", "command": session.command, "output": _output_tail(session, 1000),
                    "process_running": True,
                    "note": ("User sent a new message -- wait released; the process is still "
                             "running and you will be notified on exit. Respond to the user now.")}
            if result is not None:
                if timeout_note:
                    result["timeout_note"] = timeout_note
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            session._completion_event.wait(timeout=min(1.0, remaining))
        result = {
            "status": "timeout", "command": session.command, "output": _output_tail(session, 1000),
            # Not a failure — models re-issued identical waits after misreading this as an error.
            "process_running": True}
        base_note = (
            f"Wait window of {effective_timeout}s elapsed — the process is still running. This is not an error.")
        if session.started_at:
            base_note += f" Uptime: {int(time.time() - session.started_at)}s."
        base_note += (
            " notify_on_complete is set: you will be notified on exit — do more work instead of waiting again."
            if session.notify_on_complete else
            " Poll again later or use terminal(background=true, "
            "notify_on_complete=true) next time for automatic notification.")
        result["timeout_note"] = f"{timeout_note}. {base_note}" if timeout_note else base_note
        return result

    @staticmethod
    def _exit_snapshot(session: ProcessSession, status: str) -> dict:
        """Result dict for an exited session: exit metadata + the completion-sized output tail."""
        return {
            "status": status, "command": session.command,
            **ProcessRegistry._exit_fields(session), **_completion_output(session)}

    def kill_process(
        self, session_id: str, *, source: str = "process.kill", consume_output: bool = True,
    ) -> dict:
        """Kill a background process and return its output snapshot.
        ``consume_output`` is true for explicit tool/RPC kills (the caller sees the
        output). Bulk cleanup passes false so it doesn't suppress an autonomous
        completion notification — except abandoned-turn reaping (``kill_started_since``),
        which passes true so a killed abandoned process can't revive stopped work."""
        session = self.get(session_id)
        if session is None:
            return _not_found(session_id)
        if session.exited:
            # A double-forked descendant may still be alive in the systemd scope even
            # though the main process exited — stop the scope to reap survivors.
            # See #70716.
            # If the worker was spawned in its own systemd scope (#70716), stop the entire unit to reap any
            # double-forked descendants that were reparented inside the scope and survived the PID signal
            # above (reviewer gap #2). ``systemctl --user stop`` sends SIGTERM to every process in the
            # cgroup and escalates to SIGKILL after TimeoutStopSec. This is additive — the PID-based kill
            # above already handled the main process; this catches stragglers.
            if session.systemd_unit:
                _stop_systemd_unit(session.systemd_unit)
            with session._lock:
                result = self._exit_snapshot(session, "already_exited")
            # Only suppress the autonomous turn after its output is present in
            # the explicit kill result, matching wait/log consumption.
            if consume_output:
                self._completion_consumed.add(session_id)
            return result
        try:
            early = self._signal_kill(session, session_id, consume_output)
            if early is not None:
                return early
            # Additive to the PID kill: stopping the scope reaps double-forked
            # descendants reparented inside the cgroup.
            if session.systemd_unit:
                _stop_systemd_unit(session.systemd_unit)
            # Post-kill verification (#115490): the signals above can leave
            # survivors (SIGTERM-ignoring daemons, scope escapees). A kill that
            # leaves a live tree must not write a killed receipt or prune the
            # session — the survivors would become unmanageable. Keep the
            # session running so it stays listed and killable.
            with session._lock:
                signal_race_exited = session.exited
            # A reader that finalised the session mid-signal already proved
            # real exit; only a still-running session needs tree-death proof.
            survivors = [] if signal_race_exited else self._post_kill_survivors(session)
            if survivors:
                alive = ", ".join(map(str, survivors))
                logger.warning(
                    "Kill incomplete for %s: %d process(es) still alive (%s) — session kept running",
                    session.id, len(survivors), alive)
                return {
                    "status": "error",
                    "error": (
                        f"Kill incomplete: {len(survivors)} process(es) still alive "
                        f"({alive}); session running"),
                    "session_id": session.id, "survivors": survivors,
                    "process_running": True}
            # Capture output, mark consumed, THEN expose ``exited`` to watcher tasks —
            # closes the delayed-notification race without losing the transcript.
            with session._lock:
                output = _completion_output(session)
                consumed_here = consume_output and session_id not in self._completion_consumed
                if consumed_here:
                    self._completion_consumed.add(session_id)
                session.exited = True
                session.exit_code = -15  # SIGTERM
                session.completion_reason = "killed"
                session.termination_source = source
                # The reader thread can finalise the session while the signal path
                # blocks in the SIGKILL grace window, and its receipt write then
                # persists this kill as a plain ``exited``: whoever holds the finish
                # turn rewrites a stale receipt before letting go.
                session._receipt_stale = True
            incomplete = self._finish_kill(session)
            if incomplete:
                # Neither "killed" nor the output reaches the caller, so the completion
                # stays unconsumed and its notification is still delivered.
                if consumed_here:
                    self._completion_consumed.discard(session_id)
                logger.warning("Kill of %s signalled but not completed: %s", session.id, incomplete)
                return {"status": "error", "error": f"Kill not completed: {incomplete}", "session_id": session.id}
            self._write_checkpoint()
            return {
                "status": "killed", "session_id": session.id, "completion_reason": session.completion_reason,
                "termination_source": session.termination_source, **output}
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def _finish_kill(self, session: ProcessSession) -> str:
        """Finish a session this kill has just marked killed. Returns why the kill is not
        complete yet, or "" when it is.

        The kill marked the receipt stale along with its outcome, and the finish turn rewrites
        a stale receipt before it is given up. So a reader that finalised the session mid-signal
        never leaves "exited" behind, and a turn this kill cannot get within its budget is no
        reason to write unprotected: the finisher holding it writes the kill when it lets go.
        A registry-lock timeout leaves the session exited but running, for the next status query
        to finish.
        """
        try:
            if self._move_to_finished(session) or not session._receipt_stale:
                return ""
        except RegistryLockTimeout as exc:
            return str(exc)
        return (f"the finish turn of {session.id} is held by another finisher beyond "
                f"{session._finish_lock.default_timeout:.3f}s; it writes this kill into the receipt "
                "when it lets go")

    def _signal_kill(self, session: ProcessSession, session_id: str, consume_output: bool) -> Optional[dict]:
        """Deliver the kill via PTY, local Popen tree, sandbox exec or recovered host
        PID. Returns a final result dict when the kill cannot proceed (recycled/dead
        recovered PID, or no runtime handle), else None."""
        if session._pty:
            try:
                session._pty.terminate(force=True)
            except Exception:
                if session.pid:
                    os.kill(session.pid, signal.SIGTERM)
        elif session.process:
            # Tree kill: on Windows Popen.terminate() only kills the shell wrapper and
            # leaves Git Bash descendants behind; taskkill /T misses the ones whose parent
            # already exited, so a job-spawned command (spawn_local, a yielded foreground
            # command) is ended through its job.
            from hermes_cli.local_runtime.processes import end_command
            if not end_command(session.process, terminate=True):
                with session._lock:
                    exited_on_its_own = session.exited
                    result = self._exit_snapshot(session, "already_exited") if exited_on_its_own else None
                if result is not None:
                    # Its natural exit released the job first: the command ended on its own and what it
                    # backgrounded runs on by design. Report that, never a kill that did not happen.
                    if consume_output:
                        self._completion_consumed.add(session_id)
                    return result
                self._terminate_host_pid(session.process.pid, session.host_start_time)
        elif session.env_ref and session.pid:
            session.env_ref.execute(f"kill {session.pid} 2>/dev/null", timeout=5)
        elif session.detached and session.pid_scope == "host" and session.pid:
            # Identity check, not bare liveness: a gone/recycled PID means our
            # process exited — never tree-kill the stranger. Still stop an owned
            # scope: a daemonized descendant may survive the wrapper PID.
            # If this recovered session also carries an owned systemd scope, stop that scope before
            # returning: a daemonized descendant may still be alive there even though the wrapper PID exited
            # or was recycled across the gateway restart (#70716, teknium1 review).
            if not self._host_pid_is_ours(session.pid, session.host_start_time):
                if session.systemd_unit:
                    _stop_systemd_unit(session.systemd_unit)
                with session._lock:
                    session.exited = True
                    session.exit_code = None
                    output = _completion_output(session)
                if consume_output:
                    self._completion_consumed.add(session_id)
                self._move_to_finished(session)
                return {"status": "already_exited", "exit_code": session.exit_code, **output}
            self._terminate_host_pid(session.pid, session.host_start_time)
        else:
            return {
                # Reject non-positive timeouts — the schema declares minimum=1, but not every caller
                # enforces schemas before dispatch. timeout=0 is falsy, so without this guard it silently
                # fell through (`0 or max_timeout`) to the DEFAULT wait instead of erroring. Salvaged from
                # PR #60004 (credit @isheng-eqi).
                "status": "error",
                "error": "Recovered process cannot be killed after restart because "
                         "its original runtime handle is no longer available",
            }
        return None

    def _stdin_op(self, session_id: str, pty_op, pipe_op, ok: dict) -> dict:
        """Run a stdin operation on a running session — ``pty_op(pty)`` under PTY mode,
        else ``pipe_op(stdin)`` on the Popen pipe — and return *ok* on success."""
        session = self.get(session_id)
        if session is None:
            return _not_found(session_id)
        if session.exited:
            return {"status": "already_exited", "error": "Process has already finished"}
        try:
            if session._pty:
                pty_op(session._pty)
            elif not session.process or not session.process.stdin:
                return {"status": "error", "error": "Process stdin not available (non-local backend or stdin closed)"}
            else:
                pipe_op(session.process.stdin)
            return ok
        except Exception as e:
            return {"status": "error", "error": str(e)}

    def write_stdin(self, session_id: str, data: str) -> dict:
        """Send raw data to a running process's stdin (no newline appended)."""

        def via_pty(pty):
            # pywinpty expects str on Windows; ptyprocess expects bytes on POSIX.
            if _IS_WINDOWS:
                pty.write(data.decode("utf-8") if isinstance(data, bytes) else str(data))
            else:
                # surrogateescape: a PTY is a byte stream — round-trip the original
                # bytes instead of crashing on surrogate content.
                pty.write(data.encode("utf-8", "surrogateescape") if isinstance(data, str) else data)

        def via_pipe(stdin):
            stdin.write(data)
            stdin.flush()
        return self._stdin_op(session_id, via_pty, via_pipe, {"status": "ok", "bytes_written": len(data)})

    def submit_stdin(self, session_id: str, data: str = "") -> dict:
        """Send data + newline to stdin (like pressing Enter).
        On a Windows PTY, Enter is a carriage return: ConPTY treats ``\\r`` as
        end-of-line and a bare ``\\n`` through pywinpty is NOT a line terminator — the
        child's blocking line read (``readline()``, Go ``bufio.Scanner``) never returns
        and the process hangs looking healthy. ``\\r\\n`` gives it both; POSIX keeps ``\\n``."""
        session = self.get(session_id)
        return self.write_stdin(session_id, data + ("\r\n" if _IS_WINDOWS and session and session._pty else "\n"))

    def request_close_terminal(self, session_id: str) -> dict:
        """Ask the desktop GUI to close this process's read-only terminal tab. Does NOT
        kill the process — output keeps buffering and the tab can be reopened from the
        status stack. Errors when no UI close sink is wired."""
        if self.on_close is None:
            return {"status": "error", "error": "close_terminal is only available in the Hermes desktop app."}
        # The session may already be finished (or pruned) — the tab can still
        # linger and be closed, so a missing session is not an error here.
        try:
            self.on_close(self.get(session_id), session_id)
        except Exception as e:
            return {"status": "error", "error": str(e)}
        return {
            "status": "ok", "closed": session_id,
            "note": "Closed the read-only terminal tab. The process was not killed; "
                    "its output remains available and the user can reopen the tab "
                    "from the status stack."}

    def close_stdin(self, session_id: str) -> dict:
        """Close a running process's stdin / send EOF without killing the process."""
        session = self.get(session_id)
        msg = "EOF sent" if session is not None and session._pty else "stdin closed"
        return self._stdin_op(
            session_id, lambda pty: pty.sendeof(), lambda stdin: stdin.close(), {"status": "ok", "message": msg})

    def count_running(self) -> int:
        """O(1) running count for status-bar polling; dict ``len()`` is atomic, no lock."""
        return len(self._running)

    def list_sessions(self, task_id: str = None, session_key: str = None, *, include_retained: bool = False) -> list:
        """Running and recently-finished processes for ``task_id`` and/or ``session_key``;
        cross-task entries sharing the gateway session (a forgotten preview server
        blocking session reset) are flagged ``"session_scoped": true``.

        When ``task_id`` is given, processes for that task are included. When ``session_key`` is also given,
        session-scoped background processes (``background: true``) registered under that gateway session are
        surfaced too, even if they belong to a different task — so the agent can discover a forgotten
        preview server that is blocking session reset (#29177).
        """
        # Only an explicit tool query reads historical receipts. Status bars and
        # gateway liveness scans call this frequently and need the live registry.
        # NOTE (item 1.1): ``load_completed_results`` does disk I/O and MUST stay
        # outside the lock — it is the shape of blocking work that made a wedged
        # holder stall every other caller.
        sessions = load_completed_results() if include_retained else {}
        # Bounded: a wedged holder degrades this to an unlocked snapshot instead
        # of stalling the status query for the holder's whole lifetime.
        sessions.update(self._read_snapshot("list_sessions", running=True, finished=True))
        all_sessions = [self._refresh_detached_session(s) for s in sessions.values()]
        if task_id or session_key:
            all_sessions = [
                s for s in all_sessions
                if (task_id and s.task_id == task_id) or (session_key and s.session_key == session_key)
            ]
        result = []
        for s in all_sessions:
            # List-only refreshes must observe child exit even while descendants
            # keep the capture pipe open; retain the existing completion owner.
            self._reconcile_local_exit(s)
            entry = {
                "session_id": s.id,
                "command": s.command[:200],
                "cwd": s.cwd,
                "pid": s.pid,
                "owner_task_id": s.owner_task_id or s.task_id,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(s.started_at)),
                "uptime_seconds": int(time.time() - s.started_at),
                "status": "exited" if s.exited else "running",
                "output_preview": s.output_buffer[-200:] if s.output_buffer else "",
            }
            # Flag processes surfaced only because they share the gateway session (not the current task) —
            # these are the long-lived background processes a user may have forgotten about (#29177).
            if task_id and session_key and s.task_id != task_id and s.session_key == session_key:
                entry["session_scoped"] = True
            # Trigger metadata for goal-loop judges (a watcher may never exit).
            if s.watch_patterns and not s._watch_disabled:
                entry.update(watch_patterns=list(s.watch_patterns), watch_hit=s._watch_hits > 0)
            if s.notify_on_complete:
                entry["notify_on_complete"] = True
            if s.exited:
                entry["exit_code"] = s.exit_code
                entry["exited_at"] = s.exited_at
                entry["completion_reason"] = s.completion_reason
            if s.detached:
                entry["detached"] = True
            result.append(entry)
        return result

    # ----- Session/Task Queries (for gateway integration) -----

    def _any_running(self, predicate) -> bool:
        """True if any still-running session satisfies *predicate*, after refreshing
        detached sessions so a finished-but-unreaped process reads as inactive.

        Bounded (item 1.1): both passes take a snapshot rather than holding the
        lock. ``_refresh_detached_session`` probes the OS for liveness — blocking
        work that must never run inside the critical section.

        FAIL-SAFE DEGRADE. This is the liveness gate behind scale-to-zero
        (``has_any_active``), session pruning (``has_active_for_session``) and
        sandbox teardown (``has_active_processes``). A stale ``False`` would let
        the caller suspend/prune/tear down while background work is live and
        LOSE that work, so when either snapshot is degraded we answer True
        ("something may still be running") instead of reporting a snapshot we
        know could be missing rows. We deliberately do not raise
        :class:`RegistryLockTimeout` here: ``gateway/run_shutdown`` suppresses
        exceptions from this probe and continues, which would read as "idle" —
        fail-open, the exact regression being avoided. The cost of a safe True
        is one skipped dormancy/prune cycle; the next tick re-checks.
        """
        sessions_map, degraded_pre = self._snapshot_with_degrade("_any_running.pre")
        if degraded_pre:
            logger.warning(
                "Registry lock busy beyond its %.3fs budget during a liveness check; "
                "answering 'active' (fail-safe) so no caller tears down live background work.",
                REGISTRY_LOCK_TIMEOUT_SECONDS)
            return True
        for session in list(sessions_map.values()):
            self._refresh_detached_session(session)
        post, degraded_post = self._snapshot_with_degrade("_any_running.post")
        if degraded_post:
            logger.warning(
                "Registry lock busy beyond its %.3fs budget during a liveness re-check; "
                "answering 'active' (fail-safe).", REGISTRY_LOCK_TIMEOUT_SECONDS)
            return True
        return any(not s.exited and predicate(s) for s in post.values())

    def has_active_processes(self, task_id: str) -> bool:
        """Whether any process for ``task_id`` is still running."""
        return self._any_running(lambda s: s.task_id == task_id)

    def running_owned_by(self, owner_task_id: str) -> List[ProcessSession]:
        """Running processes whose RAW spawning owner is ``owner_task_id``.

        Bounded (item 1.1): answers from a snapshot, so a wedged holder cannot
        stall an owner's teardown accounting.
        """
        return [
            s for s in self._read_snapshot("running_owned_by").values()
            if s.owner_task_id == owner_task_id and not s.exited]

    def unread_completions_owned_by(self, owner_task_id: str) -> List[ProcessSession]:
        """Exited ``notify_on_complete`` processes of ``owner_task_id`` whose result nobody read (no wait/log/poll).
        A child's completion notice is suppressed in the parent, so an unread exit is otherwise lost silently."""
        finished = self._read_snapshot(
            "unread_completions_owned_by", running=False, finished=True)
        consumed, observed = self._completion_consumed, self._poll_observed
        return [s for s in finished.values()
                if s.owner_task_id == owner_task_id and s.notify_on_complete
                and s.id not in consumed and s.id not in observed]

    def transfer_ownership(self, session_id: str, *, from_owner: str, to_owner: str, to_task_id: str,
                           to_session_key: str, note: str = "") -> Optional[ProcessSession]:
        """Move a RUNNING process from one owner to another under the registry lock. Ownership is the ``owner_task_id``
        field: completion notices are stamped from it at exit time and teardown kills by it, so flipping it here is the
        whole transfer. Returns the session, or None when it is unknown, already exited, or not owned by ``from_owner``
        (the caller must not report a transfer that did not happen)."""
        session = self.get(session_id)
        with self._lock:
            if session is None or session.exited or session.owner_task_id != from_owner:
                return None
            session.owner_task_id = to_owner
            session.task_id = to_task_id
            session.session_key = to_session_key
            session.handoff_note = note
            return session

    def has_active_for_session(self, session_key: str, max_active_age: Optional[float] = None) -> bool:
        """Active processes for a gateway session key. Processes older than
        ``max_active_age`` seconds are ignored as stale so a forgotten ``http.server``
        can't freeze session idle/daily reset forever; ``None`` keeps legacy behaviour
        (any running process blocks)."""
        now = time.time()
        return self._any_running(
            lambda s: s.session_key == session_key
            and (max_active_age is None or (now - s.started_at) < max_active_age))

    def has_any_active(self) -> bool:
        """Whether ANY background process is running — scale-to-zero must not
        suspend a gateway with live background work or the process is lost."""
        return self._any_running(lambda s: True)

    def snapshot_running_ids(self, task_id: str) -> frozenset[str]:
        """Running IDs owned by ``task_id`` — a turn-boundary marker: on timeout
        only processes absent from the starting snapshot belong to the abandoned
        turn; older ones intentionally span turns and must survive.

        Bounded (item 1.1), FAIL-SAFE DEGRADE. The baseline is an EXCLUSION set,
        so a STALE snapshot that is MISSING a long-lived session makes that
        session look like it started this turn and ``kill_started_since`` would
        kill work that legitimately spans turns. A degraded baseline is
        therefore tagged with :data:`_DEGRADED_BASELINE` and
        ``kill_started_since`` refuses to kill anything when it sees the tag.
        (A stale-but-LARGER baseline is harmless — it only spares a process.)
        """
        running, degraded = self._snapshot_with_degrade("snapshot_running_ids")
        ids = {s.id for s in running.values() if s.task_id == task_id and not s.exited}
        if degraded:
            logger.warning(
                "Registry lock busy beyond its %.3fs budget while taking a turn-boundary "
                "baseline; marking it degraded so turn-timeout cleanup will not kill "
                "processes it cannot prove belong to this turn.", REGISTRY_LOCK_TIMEOUT_SECONDS)
            ids.add(self._DEGRADED_BASELINE)
        return frozenset(ids)

    def kill_started_since(self, task_id: str, baseline_ids, *, source: str) -> int:
        """Kill ``task_id`` processes created after ``baseline_ids``. Output is
        consumed so an abandoned turn can't enqueue a follow-up reviving work the
        timeout deliberately stopped.

        FAIL-SAFE (item 1.1): a baseline carrying :data:`_DEGRADED_BASELINE` was
        taken from a stale snapshot and may be missing sessions that predate the
        turn, so killing "everything not in it" could destroy work that
        deliberately spans turns. In that case kill nothing and say so — the
        processes remain visible and killable explicitly.
        """
        baseline = frozenset(baseline_ids or ())
        if self._DEGRADED_BASELINE in baseline:
            logger.warning(
                "Skipping turn-timeout cleanup for %s (source=%s): the turn-boundary baseline "
                "was taken from a degraded registry snapshot, so processes spanning turns "
                "cannot be distinguished from this turn's. Nothing was killed.", task_id, source)
            return 0
        return self.kill_all(task_id, exclude_ids=baseline, source=source, consume_output=True)

    def kill_all(
        self, task_id: Optional[str] = None, *, exclude_ids: frozenset = frozenset(),
        source: str = "kill_all", consume_output: bool = False) -> int:
        """Kill all running processes, optionally filtered by task_id. Returns count killed.

        Bounded (item 1.1): the target list comes from a snapshot and every kill
        happens OUTSIDE the lock — ``kill_process`` signals processes and waits
        on grace windows, which must never run in a critical section.
        """
        targets = [
            s for s in self._read_snapshot("kill_all").values()
            if (task_id is None or s.task_id == task_id) and s.id not in exclude_ids and not s.exited
        ]
        return sum(
            self.kill_process(s.id, source=source, consume_output=consume_output).get("status")
            in {"killed", "already_exited"}
            for s in targets)

    # ----- Cleanup / Pruning -----

    def _prune_if_needed(self):
        """Drop expired finished sessions, then the oldest survivor while over
        MAX_PROCESSES. Must hold _lock.

        NON-WEDGING (item 1.2). This used to call ``_release_finished_handles``
        inline, under ``_lock``, and that method closed the Popen pipes
        synchronously. A dropped session whose grandchild still held the capture
        pipe's write end parked the close inside the reader's buffer lock, so an
        unrelated new spawn's prune wedged ~24.6 s AND held the registry lock
        for the whole wedge, stalling every status query behind it (the 1.1
        symptom with a 1.2 cause).

        The fix is in ``_release_finished_handles``, which is now bounded: it
        closes inline only when no reader thread can be mid-read, and otherwise
        hands the close to a detached daemon releaser and returns at once. This
        loop therefore stays a pure in-memory critical section with a
        bounded, non-blocking release per dropped session. Callers hold
        ``_lock``, so nothing here may acquire it or wait on anything.
        """
        now = time.time()
        expired = [sid for sid, s in self._finished.items() if (now - s.started_at) > FINISHED_TTL_SECONDS]
        over_cap = len(self._running) + len(self._finished) - len(expired) >= MAX_PROCESSES
        if over_cap and (survivors := [sid for sid in self._finished if sid not in expired]):
            expired.append(min(survivors, key=lambda sid: self._finished[sid].started_at))
        for sid in expired:
            # Belt-and-suspenders handle release: sessions normally arrive in
            # _finished via _move_to_finished(), which already released their
            # Popen/PTY handles — but any session inserted into _finished
            # directly (defensive paths, historical checkpoints) would
            # otherwise carry its OS handles to the grave unreleased. The
            # release is idempotent, so double-closing is safe, and it is
            # bounded (never a synchronous close behind a parked reader).
            with suppress(Exception):
                self._release_finished_handles(self._finished[sid])
            del self._finished[sid]
        # Belt-and-suspenders against module-lifetime growth: forget consumed /
        # poll-observed marks for any session no longer tracked at all.
        tracked = self._running.keys() | self._finished.keys()
        self._completion_consumed &= tracked
        self._poll_observed &= tracked

    # ----- Owner-scoped descendant containment and reap (items 1.3 / 1.5) -----
    #
    # THE DEFECT. A tracked session's direct child is a login shell. The real
    # work (a dev server, ``http.server``, a browser-harness daemon, a
    # ``claude -p`` worker) is a grandchild, frequently backgrounded so the
    # shell exits immediately. Once the shell is gone the kernel re-parents the
    # grandchild and no parent link leads back to it, so an owner that exits —
    # gracefully, by respawn, or abruptly — left the whole subtree running. The
    # red run proved exactly this: captured descendants survived owner exit.
    #
    # THE FIX. While a session is tracked, the registry samples the live
    # descendant set under its root and records each process's PID **plus its
    # start-time fingerprint**. That observation is the ownership evidence: it
    # was taken while the process was provably below a process the registry
    # itself spawned. The reap then signals only those recorded identities,
    # re-validating the fingerprint immediately before each signal.
    #
    # WHAT THIS DELIBERATELY DOES NOT DO:
    #   * no image-name matching (never ``python.exe`` / ``node.exe`` /
    #     ``claude`` / a browser),
    #   * no port matching (ports 8973/8974 were evidence, never a kill rule),
    #   * no host census — only recorded identities are ever considered,
    #   * no scheduled-task / service / autostart interaction. An
    #     independently scheduled claudetriad gateway or relay dashboard is not
    #     a registry descendant, is never recorded, and therefore can never be
    #     selected. It is excluded by ownership, not by an allowlist.
    #   * no durability. Nothing here persists a record of interrupted work;
    #     that is Track 2 item 2.4.

    @staticmethod
    def _sample_root_descendants(pid: int) -> Dict[int, Optional[int]]:
        """Live descendants of ``pid`` as {pid: start_time_fingerprint}.

        Best-effort and read-only: a process that disappears mid-walk is simply
        absent. Uses psutil's parent-link walk — the SAME mechanism as
        ``_live_descendants`` — so it can only ever see processes genuinely
        below our own spawned root.
        """
        observed: Dict[int, Optional[int]] = {}
        try:
            import psutil
            children = psutil.Process(pid).children(recursive=True)
        except Exception:
            return observed
        for child in children:
            if not ProcessRegistry._proc_alive(child):
                continue
            try:
                # psutil's create_time() is seconds-float; the registry's
                # fingerprint unit is centiseconds (gateway.status), so convert
                # identically rather than mixing units across comparisons.
                fingerprint = int(round(child.create_time() * 100))
            except Exception:
                fingerprint = None
            observed[child.pid] = fingerprint
        return observed

    def _sample_session_descendants(self, session: ProcessSession) -> None:
        """Record newly-observed descendants of one tracked session.

        Entries accumulate and are never pruned while the session is tracked: a
        re-parented grandchild stops being reachable the instant its parent
        exits, so forgetting it would forget precisely the processes this item
        exists to contain. Recording is additive, so repeated samples are
        idempotent.
        """
        if session.pid_scope != "host" or not session.pid:
            return
        for pid, fingerprint in self._sample_root_descendants(session.pid).items():
            if pid == os.getpid():
                continue  # never record ourselves
            previous = session.owned_descendants.get(pid, "absent")
            if previous == "absent" or (previous is None and fingerprint is not None):
                session.owned_descendants[pid] = fingerprint

    def _descendant_sampler_loop(self) -> None:
        """Daemon thread: keep every tracked session's owned-descendant identity
        set current. Pure observation — it never signals anything."""
        while not self._sampler_stop.is_set():
            try:
                now = time.monotonic()
                for session in self._read_snapshot("descendant_sampler").values():
                    if session.exited or session.pid_scope != "host" or not session.pid:
                        continue
                    age = max(time.time() - session.started_at, 0.0)
                    interval = (
                        OWNED_DESCENDANT_FAST_SAMPLE_INTERVAL_SECONDS
                        if age <= OWNED_DESCENDANT_FAST_SAMPLE_WINDOW_SECONDS
                        else OWNED_DESCENDANT_SAMPLE_INTERVAL_SECONDS)
                    if now - session._descendants_sampled_at < interval:
                        continue
                    session._descendants_sampled_at = now
                    with suppress(Exception):
                        self._sample_session_descendants(session)
            except Exception as exc:  # never let the sampler die on one bad tick
                logger.debug("Descendant sampler tick failed: %s", exc)
            self._sampler_stop.wait(_DESCENDANT_SAMPLER_TICK_SECONDS)

    def _ensure_descendant_sampler(self) -> None:
        """Start the descendant sampler once per registry (idempotent, bounded).

        Called off-lock from ``_track_started``. Uses its own mutex so it can
        never interact with the registry lock.
        """
        with self._sampler_mutex:
            if self._sampler_thread is not None and self._sampler_thread.is_alive():
                return
            self._sampler_stop.clear()
            self._sampler_thread = threading.Thread(
                target=self._descendant_sampler_loop, daemon=True,
                name="proc-descendant-sampler")
            self._sampler_thread.start()
        _install_exit_reap_hook()

    def owned_processes(self, owner_task_id: Optional[str] = None) -> List[OwnedProcess]:
        """Every process this registry can PROVE it owns, newest observation first.

        Public (Track 2 interface). ``owner_task_id=None`` means "everything this
        registry owns" — the backend-exit case. Includes each tracked session's
        root PID and every descendant identity observed below it, each carrying
        the start-time fingerprint captured at observation time.

        Read-only and bounded: it answers from a registry snapshot and performs
        no signalling and no process-table census beyond the identities already
        recorded. Ownership is never inferred from an image name or a port.
        """
        owned: List[OwnedProcess] = []
        sessions = self._read_snapshot("owned_processes", running=True, finished=True).values()
        for session in sessions:
            if owner_task_id is not None and (session.owner_task_id or session.task_id) != owner_task_id:
                continue
            if session.pid_scope != "host":
                continue  # sandbox PIDs are meaningless on this host
            owner = session.owner_task_id or session.task_id
            if session.pid:
                owned.append(OwnedProcess(
                    pid=session.pid, start_time=session.host_start_time,
                    session_id=session.id, owner_task_id=owner, role="root"))
            for pid, fingerprint in list(session.owned_descendants.items()):
                owned.append(OwnedProcess(
                    pid=pid, start_time=fingerprint, session_id=session.id,
                    owner_task_id=owner, role="descendant"))
        return owned

    def _terminate_owned(self, target: OwnedProcess) -> str:
        """Signal ONE owned process after re-validating its identity.

        Returns ``"terminated"``, ``"already_gone"`` or ``"refused"``.
        ``"refused"`` covers both a start-time mismatch (the PID was recycled
        onto an unrelated process) and a recorded entry with no fingerprint at
        all — identity we cannot re-verify is never signalled. A leaked orphan
        is strictly better than killing a stranger.
        """
        if target.pid == os.getpid():
            return "refused"
        if target.start_time is None:
            logger.warning(
                "Refusing to reap pid %d (session %s): no creation fingerprint was "
                "recorded, so PID reuse cannot be ruled out.", target.pid, target.session_id)
            return "refused"
        identity, proc = self._owned_identity_probe(target)
        if identity == "gone":
            return "already_gone"
        if identity == "mismatch":
            logger.warning(
                "Refusing to reap pid %d (session %s, %s): start-time mismatch against the "
                "recorded fingerprint — the PID was recycled onto an unrelated process.",
                target.pid, target.session_id, target.role)
            return "refused"
        # Signal the handle the re-validation just fingerprinted. Re-fetching
        # ``psutil.Process(pid)`` here would open a second window in which the
        # PID could be recycled between the check and the signal; using the
        # validated handle keeps check-then-signal on one object. A root was
        # validated via gateway.status (no psutil handle), so it gets one here.
        try:
            if proc is None:
                import psutil
                proc = psutil.Process(target.pid)
            proc.terminate()
        except Exception:
            return "already_gone"
        deadline = time.monotonic() + _OWNED_DESCENDANT_TERM_GRACE_SECONDS
        while time.monotonic() < deadline and self._proc_alive(proc):
            time.sleep(0.05)
        if self._proc_alive(proc):
            with suppress(Exception):
                proc.kill()
        return "terminated"

    def _owned_identity_state(self, target: OwnedProcess) -> str:
        """``"ours"`` | ``"mismatch"`` | ``"gone"`` for one recorded identity."""
        return self._owned_identity_probe(target)[0]

    def _owned_identity_probe(self, target: OwnedProcess) -> tuple:
        """``(state, proc)`` for one recorded identity: state is ``"ours"`` |
        ``"mismatch"`` | ``"gone"``, and ``proc`` is the ``psutil.Process``
        handle the state was derived from (``None`` for a root, which is
        validated through ``gateway.status`` instead, and ``None`` whenever the
        state is not ``"ours"``).

        Returning the handle lets the caller signal the SAME object it just
        fingerprinted instead of re-fetching the PID, which would reopen the
        PID-reuse window between validation and signal.

        Each fingerprint is re-read with the SAME reader that recorded it, so
        units can never be compared across readers: a root's fingerprint came
        from ``gateway.status.get_process_start_time`` (``/proc`` ticks on
        Linux, psutil centiseconds elsewhere) while a descendant's came from
        psutil directly. Mixing them would make every Linux root look recycled.
        """
        if target.start_time is None:
            return "mismatch", None
        if target.role == "root":
            if not self._is_host_pid_alive(target.pid):
                return "gone", None
            ours = self._safe_host_start_time(target.pid) == target.start_time
            return ("ours" if ours else "mismatch"), None
        try:
            import psutil
            proc = psutil.Process(target.pid)
            if not self._proc_alive(proc):
                return "gone", None
            live = int(round(proc.create_time() * 100))
        except Exception:
            return "gone", None
        # 1-centisecond tolerance absorbs float rounding only; PID reuse differs
        # by whole seconds at minimum, so it cannot slip through.
        if abs(live - int(target.start_time)) <= 1:
            return "ours", proc
        return "mismatch", None

    def reap_owner_descendants(
        self, owner_task_id: Optional[str] = None, *,
        budget_seconds: float = OWNER_REAP_BUDGET_SECONDS,
    ) -> OwnerReapReport:
        """Terminate every process this registry PROVES it owns for ``owner_task_id``.

        **This is the documented backend entry point for owner-scoped cleanup
        (Track 1 items 1.3/1.5). Track 2 calls this; nothing else in the tree
        needs to know how containment is recorded.** See
        ``docs/PROCESS-REGISTRY-OWNER-REAP.md`` for the full caller contract.

        Caller contract
        ---------------
        * ``owner_task_id=None`` reaps everything this registry owns — the
          backend-exit / app-quit case. A concrete id reaps one owner's work.
        * Safe to call from any thread, more than once, and from a process-exit
          hook. Concurrent calls serialize on an internal mutex (never the
          registry lock) and the second one simply finds nothing left.
        * Returns an :class:`OwnerReapReport`; it does not raise for a partial
          result. ``timed_out`` + ``survivors`` report what the budget could
          not finish.
        * Bounded by ``budget_seconds`` (default
          :data:`OWNER_REAP_BUDGET_SECONDS`). No unbounded wait, no blocking
          pipe read, and the registry lock is never held while signalling.

        Ownership semantics
        -------------------
        A process is reaped only if the registry recorded its identity (PID +
        creation fingerprint) while it was provably at or below a root this
        registry spawned. Each identity is re-validated immediately before the
        signal; a mismatch or a missing fingerprint is REFUSED, not killed.

        What it will NOT do
        -------------------
        * No image-name matching and no port matching, ever.
        * No host census: processes it never recorded are invisible to it.
        * No interaction with scheduled tasks, services or autostart entries.
          Independently scheduled claudetriad gateway / relay-dashboard
          processes are not registry descendants, so they are never candidates.
        * No durability: nothing is persisted, and no interrupted-work record is
          written. Recording interrupted work is Track 2 item 2.4 — a caller
          that needs a record must write it BEFORE calling this.
        """
        begun = time.monotonic()
        budget = max(float(budget_seconds), 0.0)
        with self._owner_reap_mutex:
            targets = self.owned_processes(owner_task_id)
            # Descendants first: terminating a root can re-parent a grandchild
            # mid-reap, and a recorded descendant stays reapable either way.
            targets.sort(key=lambda t: 0 if t.role == "descendant" else 1)
            terminated: List[OwnedProcess] = []
            refused: List[OwnedProcess] = []
            survivors: List[OwnedProcess] = []
            seen: set = set()
            deadline = begun + budget
            budget_expired = False
            for target in targets:
                if target.pid in seen:
                    continue
                seen.add(target.pid)
                if time.monotonic() >= deadline:
                    budget_expired = True
                    survivors.append(target)
                    continue
                outcome = self._terminate_owned(target)
                if outcome == "terminated":
                    terminated.append(target)
                elif outcome == "refused":
                    refused.append(target)
            # Final liveness pass for anything we signalled, within the budget.
            for target in terminated:
                if time.monotonic() >= deadline:
                    budget_expired = True
                    break
                if self._owned_identity_state(target) == "ours":
                    survivors.append(target)
        elapsed = time.monotonic() - begun
        report = OwnerReapReport(
            owner_task_id=owner_task_id or "", session_ids=tuple(sorted({t.session_id for t in targets})),
            terminated=tuple(terminated), refused_identity_mismatch=tuple(refused),
            survivors=tuple(survivors), elapsed_seconds=elapsed, budget_seconds=budget,
            # ``timed_out`` means the BUDGET ran out, which is distinct from a
            # survivor that outlived SIGKILL inside the budget. Both are visible:
            # ``survivors`` names what is still alive either way.
            timed_out=budget_expired)
        if terminated or refused or survivors:
            logger.info(
                "Owner-scoped reap (%s): %d terminated, %d refused on identity, %d survivors in %.2fs",
                owner_task_id or "<all owners>", len(terminated), len(refused),
                len(survivors), elapsed)
        return report

    def stop_descendant_sampler(self) -> None:
        """Stop this registry's descendant sampler (idempotent, bounded).

        Public so a test or a shutting-down backend can quiesce the thread
        without waiting on it. Already-recorded identities stay reapable.
        """
        self._sampler_stop.set()
        with self._sampler_mutex:
            thread = self._sampler_thread
            self._sampler_thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=_DESCENDANT_SAMPLER_TICK_SECONDS * 20)


def reap_owner_descendants(
    owner_task_id: Optional[str] = None, *, budget_seconds: float = OWNER_REAP_BUDGET_SECONDS,
) -> OwnerReapReport:
    """Module-level owner-scoped reap on the process-global registry.

    **The documented entry point for Track 2** (backend exit/respawn and the
    app-quit caller): ``from tools.process_registry import reap_owner_descendants``
    then ``reap_owner_descendants()``. It forwards to
    :meth:`ProcessRegistry.reap_owner_descendants` on the module singleton —
    same contract, same bounds, same refusals. See
    ``docs/PROCESS-REGISTRY-OWNER-REAP.md``.
    """
    return process_registry.reap_owner_descendants(owner_task_id, budget_seconds=budget_seconds)


def owned_processes(owner_task_id: Optional[str] = None) -> List[OwnedProcess]:
    """Read-only owned-process inventory for the process-global registry.

    Public (Track 2 interface): lets a caller log or record what is about to be
    reaped BEFORE calling :func:`reap_owner_descendants`. Signals nothing.
    """
    return process_registry.owned_processes(owner_task_id)


def _reap_all_owners_at_exit() -> None:
    """``atexit`` hook: reap what this interpreter still owns (item 1.5).

    This is the guarantee that does NOT depend on a caller remembering to clean
    up — an orderly backend exit or app quit runs it even when no shutdown path
    called the registry. It cannot cover an abrupt kill of this interpreter (no
    Python runs then); the Windows job object created at spawn time is what
    covers that case, and the explicit Track 2 caller covers graceful quit.

    Deliberately quiet and bounded: exceptions are swallowed (an exit hook must
    never raise) and the per-registry budget caps total time.
    """
    for registry in list(_LIVE_REGISTRIES):
        with suppress(Exception):
            registry.stop_descendant_sampler()
        with suppress(Exception):
            registry.reap_owner_descendants()


def _install_exit_reap_hook() -> None:
    """Register :func:`_reap_all_owners_at_exit` once per interpreter."""
    global _EXIT_REAP_HOOK_INSTALLED
    with _EXIT_REAP_HOOK_MUTEX:
        if _EXIT_REAP_HOOK_INSTALLED:
            return
        atexit.register(_reap_all_owners_at_exit)
        _EXIT_REAP_HOOK_INSTALLED = True



process_registry = ProcessRegistry()


# --- the "process_manage" tool schema + handler -----------------------------------
from tools.registry import registry, tool_error

PROCESS_SCHEMA = {
    "name": "process_manage",
    # The enum names the verbs; the description keeps only non-obvious semantics
    # (write-vs-submit is the one real trap: a lone \n on a Windows PTY is not Enter).
    # See #95681.
    "description": (
        "Poll, wait on, or kill background terminal processes (from "
        "terminal(background=true)). "
        "Completed results remain retrievable by session_id when resuming their owning conversation "
        "(up to 7 days, newest 64 results per profile; rolling output tail). "
        "poll: status + new output. log: full output, paged. wait: block "
        "until exit or timeout (partial output on timeout). write vs "
        "submit: submit appends Enter — use it to answer prompts; write "
        "sends raw bytes, no newline. close: EOF stdin. kill: terminate. "
        "handoff (subagents only): transfer a running process you started to your parent agent, which then "
        "receives its completion; `data` = one sentence on its purpose. Subagent-owned processes are otherwise "
        "killed when the subagent finishes and their notifications never reach the parent."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "poll", "log", "wait", "kill", "write", "submit", "close", "handoff"]
            },
            "session_id": {
                "type": "string",
                "description": "From terminal background output; any unique prefix works ('4dae' for proc_4dae56ca81f6). Required except for 'list'."
            },
            "data": {
                "type": "string",
                "description": "Stdin text for write/submit; purpose sentence for handoff."
            },
            "timeout": {
                "type": "integer",
                "description": "Max seconds for 'wait'.",
                "minimum": 1
            },
            "offset": {
                "type": "integer",
                "description": "Log line offset (default: last 200)."
            },
            "limit": {
                "type": "integer",
                "description": "Max log lines.",
                "minimum": 1
            }
        },
        "required": ["action"]
    }
}


def _redact_process_result(result: dict) -> dict:
    """Redact secrets from background-process output before it reaches the model,
    session.db and CLI, mirroring the foreground ``terminal`` redaction so the two
    surfaces can't diverge. Respects ``security.redact_secrets``; ``redact_terminal_output``
    picks ``code_file`` from the recorded command. The command itself is redacted too.

    The command string itself is also redacted in case it carried an inline credential. See #43025.
    """
    if not isinstance(result, dict):
        return result
    from agent.redact import redact_sensitive_text, redact_terminal_output

    command = result.get("command") or ""
    for key in ("output", "output_preview"):
        if isinstance(value := result.get(key), str) and value:
            result[key] = redact_terminal_output(value, command)
    if isinstance(command, str) and command:
        result["command"] = redact_sensitive_text(command, code_file=True)
    return result


def _list_processes(task_id) -> dict:
    # Also surface session-scoped background processes (e.g. a forgotten preview
    # server): they share the gateway session_key and can block session reset.
    session_key = ""
    with suppress(Exception):
        # See #29177.
        from tools.approval_context import get_current_session_key
        session_key = get_current_session_key(default="") or ""
    return {"processes": [
        _redact_process_result(p)
        for p in process_registry.list_sessions(
            task_id=task_id, session_key=session_key or None, include_retained=True)]}


# action -> (handler(session_id, args) -> dict, redact output?). Output-bearing
# actions are redacted; stdin actions return only status.
_SESSION_ACTIONS = {
    "poll": (lambda sid, a: process_registry.poll(sid), True),
    "log": (lambda sid, a: process_registry.read_log(sid, offset=a.get("offset"), limit=a.get("limit", 200)), True),
    "wait": (lambda sid, a: process_registry.wait(sid, timeout=a.get("timeout")), True),
    "kill": (lambda sid, a: process_registry.kill_process(sid), True),
    "write": (lambda sid, a: process_registry.write_stdin(sid, str(a.get("data", ""))), False),
    "submit": (lambda sid, a: process_registry.submit_stdin(sid, str(a.get("data", ""))), False),
    "close": (lambda sid, a: process_registry.close_stdin(sid), False),
}


def _handoff_process(session_id: str, args: dict, task_id: Optional[str]) -> dict:
    """Subagent-only: transfer a running background process to the parent agent so its completion is delivered THERE
    (child-owned process notices are suppressed and child teardown kills what it owns). Validated against the live spawn
    tree: the caller must be a registered child and must own the process; anything else is an error, never a silent
    no-op, so a PID mentioned in prose can't masquerade as a transfer."""
    from tools.delegate_tool_registry import _active_subagents, _active_subagents_lock
    from tools.terminal_tool import _resolve_container_task_id
    with _active_subagents_lock:
        record = _active_subagents.get(str(task_id or ""))
    child = record.get("agent") if record else None
    parent_ref = getattr(child, "_delegate_parent_ref", None)
    parent = parent_ref() if callable(parent_ref) else None
    if parent is None:
        return {"error": "handoff is only available to a running subagent with a live parent; you are not one."}
    parent_owner = str(getattr(parent, "_current_task_id", "") or getattr(parent, "session_id", "") or "")
    if not parent_owner:
        return {"error": "parent has no process owner id yet; retry after the parent's turn has started."}
    handed = getattr(child, "_handed_off_processes", None)
    if handed is None:
        handed = child._handed_off_processes = []
    if len(handed) >= _MAX_HANDOFFS_PER_CHILD:
        return {"error": f"handoff cap reached ({_MAX_HANDOFFS_PER_CHILD} per subagent); wait on or kill the rest yourself."}
    note = str(args.get("data") or "").strip()
    if not note:
        return {"error": "handoff requires `data`: one sentence saying what the process is for and what the parent should do with its result."}
    session = process_registry.transfer_ownership(
        session_id, from_owner=str(task_id or ""), to_owner=parent_owner,
        to_task_id=_resolve_container_task_id(parent_owner),
        to_session_key=str(getattr(parent, "session_id", "") or ""), note=note)
    if session is None:
        return {"error": f"cannot hand off {session_id}: not a running process you own (already exited? read its result "
                         "with poll/log and report it instead)."}
    handed.append({"session_id": session.id, "command": session.command, "note": note})
    return {"status": "handed_off", "session_id": session.id, "command": session.command,
            "note": "Your parent now owns this process and will receive its completion; you will not. Mention the handoff "
                    "in your final answer."}


_MAX_HANDOFFS_PER_CHILD = 3


def _handle_process(args, **kw):
    action = args.get("action", "")
    # Coerce to string — some models send session_id as an integer
    session_id = str(args.get("session_id", "")) if args.get("session_id") is not None else ""
    if action == "list":
        return json.dumps(_list_processes(kw.get("task_id")), ensure_ascii=False)
    if action == "handoff":
        if not session_id:
            return tool_error("session_id is required for handoff")
        return json.dumps(_handoff_process(session_id, args, kw.get("task_id")), ensure_ascii=False)
    if action in _SESSION_ACTIONS:
        if not session_id:
            return tool_error(f"session_id is required for {action}")
        handler, redact = _SESSION_ACTIONS[action]
        result = handler(session_id, args)
        return json.dumps(_redact_process_result(result) if redact else result, ensure_ascii=False)
    return tool_error(f"Unknown process action: {action}. Use: list, poll, log, wait, kill, write, submit, close, handoff")


registry.register(
    name="process_manage",
    toolset="terminal",
    schema=PROCESS_SCHEMA,
    handler=_handle_process,
    emoji="⚙️",
)


# ---- BEGIN PLUGIN-COMPAT (revert-scheduled; see COMPAT_MANIFEST.md) ----
# Names external plugins imported from this module before the Sep 2026 decomposition.
# Internal code MUST NOT use these (scripts/check_compat_pointers.py fails CI if it does).
# The whole block is removed by reverting the commit that added it.

MAX_ACTIVE_PROCESS_AGE = 86400  # 24h default — see session_reset.bg_process_max_age_hours (#29177)
# ---- END PLUGIN-COMPAT ----
