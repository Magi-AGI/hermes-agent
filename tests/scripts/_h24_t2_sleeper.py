"""Harmless sleeping link in the H24-T2 timeout-containment descendant chain.

NOT a test and NOT a harness: pytest never collects this file (no ``test_``
prefix, leading underscore); the fixture in
``test_h24_t2_timeout_containment_fixture.py`` imports it for its fixed paths
and helpers. It exists only so that fixture can build a REAL
parent -> child -> grandchild chain out of stdlib imports (each link also runs
the inherited ``tests/netguard`` sitecustomize).

What one instance does, in order:
1. refuses to do anything at all unless its ``--receipts`` argument is exactly
   the one fixed, hard-coded receipts path below (no freeform path, no env
   lookup, no config file, no PATH lookup);
2. appends ONE identity receipt line (role, pid, ppid, start times, the
   interpreter that launched it) and fsyncs it, so the receipt exists on disk
   BEFORE the process does anything else;
3. if ``--depth`` is still > 0, spawns exactly ONE further copy of itself at
   ``depth-1`` with the SAME fixed receipts path, and appends a second receipt
   line recording that child's pid (the explicit parent link);
4. sleeps for ``--ttl`` seconds and exits 0.

Safety properties this file is responsible for:
- SLEEP ONLY. It never signals, kills, suspends, opens a window, touches the
  network, reads credentials, writes into the checkout, or execs anything other
  than one copy of itself under the SAME interpreter (``sys.executable``).
- FINITE TTL BACKSTOP ON THE SLEEP ONLY. ``--ttl`` is clamped to ``1..180``
  seconds, and it bounds the sleep, not the process: startup, the receipt
  writes and their fsyncs, and the spawn all fall outside it. If the runner's
  Job Object somehow fails to kill the chain, every link still exits on its
  own shortly after its TTL — and a link can outlive the fixture's own sleep.
- NO INHERITED PIPE HELD OPEN. Each spawned link gets DEVNULL for all three
  standard handles, so a survivor cannot hold the parent's stdout pipe open and
  masquerade as an unrelated hang.
- BOUNDED FAN-OUT. Exactly one child per link, depth clamped to ``0..2``.

Exit codes: 0 normal TTL expiry; 97 refused (bad receipts path / bad args).
A kill by the Job Object produces neither — the process simply disappears,
which is the whole point of the measurement.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# The ONE permitted receipts file. Fixed literal, deliberately NOT configurable:
# it lives in this profile's disposable scratch cache, lexically outside every
# git checkout, outside the runner's live-log scan (not under any ``logs/``
# directory and not a ``*.log`` name), and outside the sandbox the runner
# redirects HOME/LOCALAPPDATA/TEMP into. Nothing here can select the desktop
# application config, the electron project, or any freeform path.
RECEIPTS_DIR = Path(
    "C:/Users/Lake/AppData/Local/hermes/profiles/claudetriad/cache/scratch"
    "/h24-t2-timeout-fixture"
)
RECEIPTS_FILE = RECEIPTS_DIR / "RECEIPTS-TIMEOUT-FIXTURE-01.jsonl"

TTL_MIN, TTL_MAX = 1, 180
DEPTH_MIN, DEPTH_MAX = 0, 2
REFUSED = 97


def append_receipt(**fields) -> None:
    """Append one fsynced JSON receipt line. Earliest-possible durability."""
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "schema": "h24-t2-timeout-fixture-receipt/1",
        "wall_utc": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
        "wall_epoch": round(time.time(), 6),
        "monotonic": round(time.monotonic(), 6),
        **fields,
    }
    with open(RECEIPTS_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def spawn_next(role: str, depth: int, ttl: int, chain_id: str) -> int:
    """Spawn exactly ONE further link of the chain. Returns its pid."""
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--role", role,
        "--depth", str(depth),
        "--ttl", str(ttl),
        "--chain-id", chain_id,
        "--receipts", str(RECEIPTS_FILE),
    ]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(RECEIPTS_DIR),
    )
    return proc.pid


def main() -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--role", required=True)
    ap.add_argument("--depth", type=int, required=True)
    ap.add_argument("--ttl", type=int, required=True)
    ap.add_argument("--chain-id", required=True)
    ap.add_argument("--receipts", required=True)
    try:
        a = ap.parse_args()
    except SystemExit:
        return REFUSED

    # Fail closed on anything but the one fixed receipts path.
    if Path(a.receipts) != RECEIPTS_FILE:
        return REFUSED
    if not (DEPTH_MIN <= a.depth <= DEPTH_MAX):
        return REFUSED
    ttl = max(TTL_MIN, min(TTL_MAX, a.ttl))

    append_receipt(
        role=a.role,
        chain_id=a.chain_id,
        pid=os.getpid(),
        ppid=os.getppid(),
        depth_remaining=a.depth,
        ttl_seconds=ttl,
        interpreter=sys.executable,
        event="LINK_START",
    )

    if a.depth > 0:
        child_role = f"{a.role}_CHILD"
        child_pid = spawn_next(child_role, a.depth - 1, ttl, a.chain_id)
        append_receipt(
            role=a.role,
            chain_id=a.chain_id,
            pid=os.getpid(),
            ppid=os.getppid(),
            event="SPAWNED_CHILD",
            child_role=child_role,
            child_pid=child_pid,
        )

    time.sleep(ttl)
    append_receipt(
        role=a.role,
        chain_id=a.chain_id,
        pid=os.getpid(),
        event="TTL_EXPIRED_SELF_EXIT",
        note="NOT killed by the job; TTL backstop fired instead",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
