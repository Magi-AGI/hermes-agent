# Owner-scoped process reap — Track 2 integration contract

**Module:** `tools/process_registry.py`
**Covers:** Track 1 hardening items 1.3 / 1.5 (Hermes-spawned background work outliving its owner)
**Audience:** Track 2, which owns the backend-exit / respawn caller and the app-quit caller.

> **STATUS: UNTESTED.** This lane shipped the implementation and this contract with **no
> test slot** — nothing here has been imported, collected or executed. The backend-level
> tests in `tests/tools/test_process_registry.py` and
> `tests/tools/test_process_registry_windows_live.py` were authored in parallel and have
> not been run against this code. Treat every behavioural claim below as *designed
> intent*, not verified behaviour, until a run exists.
>
> **Acceptance A-3 (abrupt-death containment) is NOT implemented in this lane.** See
> [Not covered](#not-covered-by-this-lane).

---

## The problem this solves

A tracked session's direct child is usually a login shell. The real work — a dev server,
`http.server`, a browser-harness daemon, a `claude -p` worker — is a *grandchild*, and is
frequently backgrounded so the shell exits within a few hundred milliseconds. Once the
shell is gone the kernel re-parents the grandchild and **no parent link leads back to it**,
so an owner that exits (gracefully, by respawn, or abruptly) left the whole subtree
running. The Wave 1 red run confirmed it: captured descendants survived owner exit.

The registry now **samples the live descendant set below each tracked root while the root
still exists** and records each process's PID **plus its creation-time fingerprint**. That
observation is the ownership evidence: it was taken while the process was provably at or
below a root this registry itself spawned. The reap signals only those recorded
identities.

---

## Public surface

### Module-level functions (the recommended entry point)

```python
from tools.process_registry import reap_owner_descendants, owned_processes

def reap_owner_descendants(
    owner_task_id: Optional[str] = None,
    *,
    budget_seconds: float = OWNER_REAP_BUDGET_SECONDS,   # 10.0
) -> OwnerReapReport: ...

def owned_processes(owner_task_id: Optional[str] = None) -> List[OwnedProcess]: ...
```

Both forward to the module singleton `process_registry`. **These two functions are the
only documented entry points this lane exposes.** Track 2 should not reach into the
sampler, the recorded dicts, or the registry lock.

### `ProcessRegistry` methods (same contract, for a non-singleton registry)

```python
registry.reap_owner_descendants(owner_task_id=None, *, budget_seconds=OWNER_REAP_BUDGET_SECONDS) -> OwnerReapReport
registry.owned_processes(owner_task_id=None) -> List[OwnedProcess]
registry.stop_descendant_sampler() -> None
```

`stop_descendant_sampler()` quiesces this registry's sampler thread. Idempotent and
bounded (it joins with a short timeout and never waits on the thread indefinitely).
Already-recorded identities stay reapable after stopping — stopping the sampler does not
discard evidence. Call it when a backend is shutting down and no longer wants background
observation; `reap_owner_descendants()` does **not** require it.

### Types

```python
class OwnedProcess(NamedTuple):
    pid: int
    start_time: Optional[int]   # creation fingerprint captured at observation time
    session_id: str
    owner_task_id: str
    role: str                   # "root" (the tracked child) | "descendant" (observed below it)

class OwnerReapReport(NamedTuple):
    owner_task_id: str
    session_ids: tuple                  # tuple[str, ...]
    terminated: tuple                   # tuple[OwnedProcess, ...] signalled by this call
    refused_identity_mismatch: tuple    # tuple[OwnedProcess, ...] PID reuse / no fingerprint
    survivors: tuple                    # tuple[OwnedProcess, ...] still alive at the deadline
    elapsed_seconds: float
    budget_seconds: float
    timed_out: bool                     # the BUDGET expired (not merely "a survivor exists")
```

`start_time` units differ by `role` **by design**, and are never compared across readers:
a `"root"` fingerprint comes from `gateway.status.get_process_start_time` (`/proc` ticks on
Linux, psutil centiseconds elsewhere) and a `"descendant"` fingerprint comes from psutil
(`create_time() * 100`). Re-validation always uses the same reader that recorded the value.
Do not compare, serialise-and-rematch, or arithmetic across the two.

### Exception

```python
class RegistryLockTimeout(RuntimeError): ...
```

Raised by registry **mutation** paths when the in-memory lock is not acquired inside
`REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS` (10.0) — never mutate registry state unprotected.
`reap_owner_descendants()` does **not** raise it: the reap reads from a bounded snapshot
and reports partial results instead.

### Constants

| Name | Default | Meaning |
|---|---|---|
| `OWNER_REAP_BUDGET_SECONDS` | `10.0` | Default total wall-clock budget for one reap |
| `OWNED_DESCENDANT_SAMPLE_INTERVAL_SECONDS` | `2.0` | Steady-state sampling cadence per root |
| `OWNED_DESCENDANT_FAST_SAMPLE_INTERVAL_SECONDS` | `0.1` | Cadence for a young root |
| `OWNED_DESCENDANT_FAST_SAMPLE_WINDOW_SECONDS` | `3.0` | How long a root counts as young |
| `REGISTRY_LOCK_TIMEOUT_SECONDS` | `0.25` | Query-path lock budget |
| `REGISTRY_MUTATION_LOCK_TIMEOUT_SECONDS` | `10.0` | Mutation-path lock budget |

---

## Calling semantics

* **`owner_task_id=None` reaps everything this registry owns.** This is the
  backend-exit / respawn and app-quit case. Pass a concrete id to reap one owner's work
  and leave sibling owners running.
* **Thread-safe.** Callable from any thread, including an `atexit` hook.
* **Re-entrant-safe / idempotent.** Concurrent and repeated calls serialise on an internal
  `_owner_reap_mutex`, which is **never** the registry lock, so a reap can never deadlock
  against a status query or a spawn. The second caller simply finds nothing left to kill.
* **Returns a report; does not raise on partial results.** `timed_out=True` means the
  budget expired; `survivors` names whatever was still alive at the deadline either way.
  There is no exception to catch for the normal failure modes.
* **Bounded by `budget_seconds`.** The budget covers target enumeration, every
  terminate→grace→kill escalation, and the final liveness pass. Descendants are signalled
  before roots, because terminating a root can re-parent a grandchild mid-reap.
* **No lock is held while signalling.** Target selection reads a bounded registry
  snapshot; all signalling happens off-lock.
* **Observation must have happened.** A descendant that was never sampled was never
  recorded and is therefore invisible to the reap. A root that lived for less than roughly
  one fast-sample interval may background a grandchild that is never observed — see
  [Known limitations](#known-limitations).

### Recommended Track 2 call shape

```python
from tools.process_registry import owned_processes, reap_owner_descendants

# 1. Durability is YOURS and must happen FIRST (see non-goals).
record_interrupted_work(owned_processes())      # Track 2 item 2.4

# 2. Then contain.
report = reap_owner_descendants(budget_seconds=10.0)
if report.timed_out or report.survivors:
    log.warning("owner reap incomplete: %s", report)
```

---

## Ownership rule (the safety property)

A process is reaped **only** if the registry recorded its identity — **PID + creation
fingerprint** — while it was provably at or below a root this registry spawned.

Immediately before each signal the identity is **re-validated**:

| Re-validation outcome | Action |
|---|---|
| PID alive **and** fingerprint matches | Signal it (`terminate`, then `kill` after a 1.5 s grace) |
| PID gone | Counted as `already_gone`; nothing signalled |
| Fingerprint **mismatch** (PID recycled) | **REFUSED** — reported in `refused_identity_mismatch`, never killed |
| No fingerprint was recorded at all | **REFUSED** — identity that cannot be re-verified is never signalled |
| PID is this interpreter | **REFUSED** |

The validated `psutil.Process` handle is carried straight from re-validation into the
signal, so no second PID lookup reopens a reuse window between check and kill.

**A leaked orphan is always preferred over killing a stranger.**

---

## NON-GOALS

Explicitly out of scope. If you find yourself wanting any of these, the answer is no —
they are the failure modes this design exists to avoid.

* **No image-name matching.** Never `python.exe`, `node.exe`, `claude`, `chrome`, or any
  other process name. Not as a primary rule, not as a fallback, not as a heuristic.
* **No port matching.** Ports (8973 / 8974 and friends) were *evidence* during the audit;
  they are never a kill rule.
* **No host census.** The reap never enumerates the host process table looking for
  candidates. Processes it never recorded do not exist to it.
* **No scheduled-task, service, or autostart interaction.** Independently scheduled
  `claudetriad` gateway and relay-dashboard processes are not registry descendants, are
  never recorded, and therefore can never be selected. **They are excluded by ownership,
  not by an allowlist** — there is no name or port exception list to maintain or
  mis-maintain.
* **No live host cleanup beyond recorded identities.** Nothing is "swept".
* **No durability.** Nothing in this lane persists a record of interrupted work, and the
  reap writes no record. **Track 2 must write any interrupted-work record BEFORE calling**
  (`owned_processes()` exists precisely so the record can be built first). Recovery and
  durability are Track 2 item 2.4.
* **No user-facing notification.** The reap logs; it does not notify.

---

## Not covered by this lane

* **Acceptance A-3 (abrupt-death containment) is NOT implemented.** The `atexit` hook
  installed here (`_install_exit_reap_hook` → `_reap_all_owners_at_exit`) runs only on an
  **orderly** interpreter exit. An abrupt kill of the backend (`SIGKILL`,
  `TerminateProcess`, a host crash) runs no Python, so nothing in this module can contain
  the subtree. Closing A-3 requires OS-level containment — a Windows job object with
  `KILL_ON_JOB_CLOSE` applied at spawn time — which lives in
  `hermes_cli/local_runtime/processes.py`. **That file was NOT touched by this lane**
  (pending reservation), so A-3 remains open.
* **Durability / recovery of interrupted work** — Track 2 item 2.4.
* **The app-quit caller (`main.ts`)** — Track 2.
* **`tools/delegate_tool_child_run.py`** — Track 2.
* **`active_sessions.py`** — out of scope by coordinator decision; this lane's lock work is
  confined to the in-memory lock in `tools/process_registry.py`.

---

## Known limitations

1. **Observation race on a very short-lived root.** A root that spawns a grandchild and
   exits in well under `OWNED_DESCENDANT_FAST_SAMPLE_INTERVAL_SECONDS` (0.1 s) may exit
   before any sample observes the grandchild, in which case the grandchild is never
   recorded and never reaped. The 0.1 s / 3 s fast window is a mitigation, not a proof.
   **Unverified** — it needs the live `spawn_local(... '&')` grandchild test to run.
2. **`atexit` reliability for the backend-exit scenario is unverified.** The hook is
   installed lazily, from `_ensure_descendant_sampler()`, i.e. the first time a session is
   tracked. If a backend exits via `os._exit()`, a signal handler that bypasses normal
   interpreter shutdown, or a hard kill, `atexit` does not fire. Track 2's explicit call is
   the primary path; the hook is a backstop.
3. **No fingerprint, no reap.** On a platform or permission context where the creation
   time cannot be read, the entry is recorded with `start_time=None` and the reap refuses
   it. This is intentional but means containment silently degrades to "leak" there rather
   than to "kill".
4. **Sampler cost.** One daemon thread per registry walks `psutil.children(recursive=True)`
   for each tracked host-scope root every 0.1 s during the first 3 s of that root's life,
   then every 2 s. Not measured under load.

---

## Degraded-read interaction (item 1.1)

The registry lock is bounded, so a wedged holder makes query paths answer from a
possibly-stale unlocked snapshot. Relevant to callers of this interface:

* `owned_processes()` is **informational** and may degrade — it can momentarily omit a
  session, so a reap taken during a degrade may miss a target. Re-calling the reap is safe
  and idempotent.
* Liveness **gates** (`has_any_active`, `has_active_for_session`, `has_active_processes`)
  are **fail-safe**: on degrade they answer `True` ("something may be running"), so
  scale-to-zero, session pruning and sandbox teardown never tear down over a stale `False`.
* `snapshot_running_ids()` tags a degraded turn-boundary baseline, and
  `kill_started_since()` then kills **nothing** rather than risk killing work that
  legitimately spans turns.
