"""SMALLEST deterministic timeout fixture for the H24-T2 containment-under-kill gap.

WHY THIS FILE EXISTS
--------------------
``RECOVERY-T2-ADAPTER-V1-SUCCESS-01`` and ``RECOVERY-T2-ADAPTER-V2-TIMEOUT-01``
both completed NORMALLY (5 passed, rc 0). V2's internal ``--timeout 3`` NEVER
FIRED, because the warm-cache vitest run finished in 1.77 s. So the runner's
descendant disposal is now observed on the NORMAL-COMPLETION path only — with
exact PID + creation-time gone-evidence for the sampled entry/worker — and the
TIMEOUT-KILL path remains UNOBSERVED and INCONCLUSIVE. Repeating V2 would be
worthless: timing luck must stop being the test.

This fixture removes the timing luck. It deliberately owns a harmless sleeping
descendant chain that CANNOT finish inside the bound, so the runner's own
timeout branch is forced to be the thing that ends the run.

WHAT IT RUNS UNDER — THE EXISTING RUNNER
----------------------------------------
``scripts/run_tests_isolated.py`` in its DEFAULT pytest mode (NOT
``--vitest-node``). No new harness, no new framework, no new config. Its
delegate, ``scripts/run_tests_parallel.py``, issues no PID-addressed
``taskkill`` once it has read its job as one that kills on close and allows
no breakaway (R16); there its only cleanup is ending its direct pytest child
through that child's own handle, and the job ends everything else. (If that
read fails, the delegate falls back to ``taskkill`` as before.)
The runner already provides everything the measurement needs:
- a Job Object with ``KILL_ON_JOB_CLOSE`` and BREAKAWAY_OK deliberately unset,
  with the first child placed in the job ATOMICALLY at creation via
  ``PROC_THREAD_ATTRIBUTE_JOB_LIST`` (no assign-after-spawn race);
- its own disposable ``tempfile.mkdtemp(prefix="isolated-run-")`` sandbox;
- the whitelist-only environment, the live-log scan and the checkout-write scan;
- ``rc = 124`` plus the line ``[isolated-run] timeout after <N>s; killing the
  job`` when, and only when, its internal bound fires.

THE CHAIN
---------
pytest process (this test)  -> L1 (sleep)  -> L1_CHILD (sleep)

Both spawned links are copies of ``_h24_t2_sleeper.py``: stdlib imports only
(every interpreter here also runs the inherited ``tests/netguard``
sitecustomize, which can exec a shadowed one), sleep only, DEVNULL on all three
standard handles, exactly one child per link, and a FINITE TTL on the sleep so
that if the Job Object somehow fails to kill them they still exit on their own
shortly after it. The grandchild is the point — it exercises Job-object
MEMBERSHIP INHERITANCE rather than a single direct-child handle kill.

RECEIPTS, AND WHAT THEY DO AND DO NOT PROVE
-------------------------------------------
Every link appends an fsynced receipt (role, pid, ppid, parent link, write
times, interpreter) to ONE fixed file in this profile's disposable scratch
cache:

  C:/Users/Lake/AppData/Local/hermes/profiles/claudetriad/cache/scratch/
      h24-t2-timeout-fixture/RECEIPTS-TIMEOUT-FIXTURE-01.jsonl

That path is a HARD-CODED LITERAL in both files, re-checked by the sleeper
before it does anything, so the fixture cannot select the desktop application
config, the ``electron`` project, or any freeform path. Lexically it is outside
every git checkout (the run's PRE confirms no parent is a work tree or a
reparse point), so it cannot trip the runner's CHECKOUT WRITE scan; it is
outside the runner's live-log scan (not under a ``logs/`` directory, not a
``*.log`` name), and outside the sandbox the runner redirects
HOME/LOCALAPPDATA/TEMP into, so it survives the job kill and the sandbox
teardown.

This test writes its OWN receipt, and the receipt naming L1's pid, BEFORE it
sleeps. That orders them before this process's own sleep, NOT before the
runner's deadline: interpreter, conftest and spawn time all count against the
bound, so a kill during startup leaves the chain incomplete. Receipts are a
self-reported roster — a pid and the receipt's own write time, never an OS
process creation time — and the runner's closing banner is NOT accepted as
proof of anything.

RESULT SEMANTICS — READ THIS BEFORE INTERPRETING A RUN
------------------------------------------------------
``rc == 124`` ALONE IS NOT PROOF. A PASS needs all four:
  1. the runner's own ``timeout after ...; killing the job`` line, count == 1,
     with ``REAL_EXIT_CODE == 124``;
  2. the complete chain for ONE ``chain_id``: PYTEST_TEST ``FIXTURE_START``
     and ``SPAWNED_CHILD``, L1 ``LINK_START`` and ``SPAWNED_CHILD``, L1_CHILD
     ``LINK_START``;
  3. every identity the supervisor's EXTERNAL process sampler captured before
     the kill, as PID + OS creation time, ABSENT after the run (a live process
     with the same PID and a different creation time is a recycled PID, not a
     survivor);
  4. no ``LIVE-LOG LEAK``, ``CHECKOUT WRITE`` or ``INCONCLUSIVE`` banner: the
     runner keeps rc 124 even when one appears, so the banners are read
     directly and the clean diagnostic line is required.

CONTAINMENT FAILURE (red) — reported by pid, nothing killed, never retried — if
1 holds and an identity the sampler captured for this run is still alive after
it (same PID, same creation time), or a ``NOT_KILLED`` or
``TTL_EXPIRED_SELF_EXIT`` receipt exists, or any receipt was written after the
runner returned. Failure evidence outranks missing evidence.

INCONCLUSIVE — never an automatic retry, never counted as success — if:
  - the receipts file cannot be read, or the chain is incomplete (e.g.
    interpreter/conftest startup alone exceeded the bound);
  - the internal timeout does not fire at all (rc != 124, or banner count 0);
  - the OUTER GNU ``timeout`` backstop fires instead (it prints no
    ``[isolated-run]`` line, and its evidence is INVALID by AC-4);
  - a receipt pid was never captured by the sampler.

Reaching the end of this test body WITHOUT being killed writes ``NOT_KILLED``
and fails: INCONCLUSIVE if the timeout never fired, CONTAINMENT FAILURE if it
did.

NOTHING IN THIS FILE EXECUTES ANYTHING BY ITSELF. Each receipts file records
exactly one invocation. The test is SKIPPED unless
``HERMES_TEST_H24T2_TIMEOUT_FIXTURE=1`` is set, so a stray whole-suite run can
never hang on it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _h24_t2_sleeper as sleeper  # noqa: E402  (sibling payload, not collected)

# How long THIS process sleeps once the chain is up. Longer than the runner's
# ``--timeout 50`` for this fixture even with zero startup time, and inside the
# sleeper's 180 s clamp.
SELF_SLEEP_SECONDS = 60
# TTL handed to every spawned link. Finite backstop on their sleep: if the Job
# Object fails to kill them, they exit on their own shortly after it.
CHAIN_TTL_SECONDS = 120
# Exactly one child below L1, i.e. the chain is pytest -> L1 -> L1_CHILD.
CHAIN_DEPTH = 1
# Small pause after the spawn. It proves nothing about L1's readiness (the
# receipts do). Kept tiny: the timeout must fire while we sleep.
SPAWN_GRACE_SECONDS = 0.25
# OPT-IN GATE. Without this env var set to exactly "1" the test SKIPS, so a
# stray whole-suite run can never hang for a minute on it. The name uses the
# ``HERMES_TEST_`` prefix deliberately: that is the EXISTING runner's own
# documented knob namespace (``_FORWARD_PREFIX`` in run_tests_isolated.py:61),
# so the variable crosses the whitelist-only sandbox with NO runner edit.
OPT_IN_ENV = "HERMES_TEST_H24T2_TIMEOUT_FIXTURE"


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object containment only")
@pytest.mark.skipif(
    os.environ.get(OPT_IN_ENV) != "1",
    reason=f"deliberate-hang containment fixture; set {OPT_IN_ENV}=1 to opt in",
)
def test_runner_timeout_kills_owned_sleeping_descendant_chain() -> None:
    """Force the runner's timeout branch with an owned, harmless sleeping chain.

    This test NEVER passes on purpose. Either the runner kills it (the result
    being measured, judged by the supervisor outside this process from the
    receipts and its own process sampler), or it survives the bound and fails
    with NOT_KILLED: INCONCLUSIVE if the timeout never fired, CONTAINMENT
    FAILURE if it fired.
    """
    # Refuse-if-exists, mirroring the RAWLOG discipline: one run per receipts
    # file, so a stale file can never be mistaken for this run's evidence.
    if sleeper.RECEIPTS_FILE.exists():
        pytest.fail(
            "INCONCLUSIVE_RECEIPTS_FILE_EXISTS: "
            f"{sleeper.RECEIPTS_FILE} is already present. Nothing was spawned. "
            "Archive or remove it before the allocated invocation; do not "
            "append to it and do not treat its contents as this run's evidence."
        )

    chain_id = f"h24t2-{os.getpid()}"

    # Receipt #1 — this process, written and fsynced BEFORE anything is spawned.
    sleeper.append_receipt(
        role="PYTEST_TEST",
        chain_id=chain_id,
        pid=os.getpid(),
        ppid=os.getppid(),
        interpreter=sys.executable,
        cwd=os.getcwd(),
        event="FIXTURE_START",
        expected_chain=["PYTEST_TEST", "L1", "L1_CHILD"],
        self_sleep_seconds=SELF_SLEEP_SECONDS,
        chain_ttl_seconds=CHAIN_TTL_SECONDS,
    )

    l1_pid = sleeper.spawn_next("L1", CHAIN_DEPTH, CHAIN_TTL_SECONDS, chain_id)

    # Receipt #2 — the explicit parent link for L1, also before the sleep.
    sleeper.append_receipt(
        role="PYTEST_TEST",
        chain_id=chain_id,
        pid=os.getpid(),
        event="SPAWNED_CHILD",
        child_role="L1",
        child_pid=l1_pid,
    )
    time.sleep(SPAWN_GRACE_SECONDS)

    # Block well past the runner's internal bound. The expected outcome is that
    # this process is terminated here by the Job Object closing.
    time.sleep(SELF_SLEEP_SECONDS)

    # Reachable only if the runner's timeout never fired, or it fired and the kill failed.
    sleeper.append_receipt(
        role="PYTEST_TEST",
        chain_id=chain_id,
        pid=os.getpid(),
        event="NOT_KILLED",
        note="slept the full self-sleep without being terminated",
    )
    pytest.fail(
        f"NOT_KILLED: this process slept {SELF_SLEEP_SECONDS}s and was never "
        "terminated. INCONCLUSIVE if the runner's timeout never fired; "
        "CONTAINMENT FAILURE if it fired and the kill failed. Either way NOT a "
        "pass and NOT grounds for a retry. Descendant links may still be alive "
        f"until their {CHAIN_TTL_SECONDS}s TTL expires; report them by pid from "
        f"{sleeper.RECEIPTS_FILE}, do not kill anything to tidy up."
    )


def read_receipts() -> list[dict]:
    """Read the receipts file. Helper for the POST gone-check, run OUTSIDE the
    killed job by the supervisor; never called during the fixture itself."""
    if not sleeper.RECEIPTS_FILE.exists():
        return []
    out = []
    for line in sleeper.RECEIPTS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def receipt_pids() -> list[int]:
    """Every distinct pid the chain ever claimed, in first-seen order. Self-reported
    numbers only: identity is judged by the external sampler's PID + creation time."""
    pids: list[int] = []
    for rec in read_receipts():
        for key in ("pid", "child_pid"):
            value = rec.get(key)
            if isinstance(value, int) and value not in pids:
                pids.append(value)
    return pids
