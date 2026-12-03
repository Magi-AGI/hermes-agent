"""scripts/run_tests_parallel.py issues no PID-addressed taskkill inside a job that reaps the tree.

scripts/run_tests_isolated.py creates this runner inside a Job Object that kills every member when
it closes and that no member can leave, so every pytest process, and everything it spawns, is the
job's to end. ``_kill_tree``'s ``taskkill /F /T /PID`` adds nothing there but the chance of reaching
outside the job: ``/T`` follows recorded parent PIDs, and a process left over from an earlier holder
of the same PID number records that same parent (Codex, Recovery R14 review; fixed in R16).
Outside such a job the tree kill is unchanged.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNNER_PATH = REPO_ROOT / "scripts" / "run_tests_parallel.py"
_ISOLATED_PATH = REPO_ROOT / "scripts" / "run_tests_isolated.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Child:
    """The part of a Popen that _kill_tree touches."""

    pid = 4242

    def __init__(self) -> None:
        self.kills = 0

    def kill(self) -> None:
        self.kills += 1


@pytest.mark.windows_only
def test_kill_tree_issues_taskkill_only_outside_a_job_that_reaps_the_tree(monkeypatch) -> None:
    runner = _load("run_tests_parallel", _RUNNER_PATH)
    taskkills: list[list[str]] = []
    fake = types.SimpleNamespace(
        run=lambda cmd, **_kwargs: taskkills.append(cmd),
        DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
    )
    monkeypatch.setattr(runner, "subprocess", fake)
    # KILL_ON_JOB_CLOSE alone is what run_tests_isolated.py sets; either breakaway flag, no
    # kill-on-close, or no job at all leaves descendants only the tree kill reaches.
    cases = ((0x2000, False), (0x2000 | 0x0800, True), (0x2000 | 0x1000, True), (0, True), (None, True))
    for flags, tree_kill in cases:
        taskkills.clear()
        child = _Child()
        # raising=False: on a runner without the query this still runs, and fails on behaviour.
        monkeypatch.setattr(runner, "_current_job_limit_flags", lambda flags=flags: flags, raising=False)
        runner._kill_tree(child)
        assert taskkills == ([["taskkill", "/F", "/T", "/PID", "4242"]] if tree_kill else []), flags
        assert child.kills == 1  # the direct child is always ended, through its own handle


@pytest.mark.windows_only
def test_a_process_created_in_the_isolated_runner_job_sees_a_job_that_reaps_the_tree(tmp_path: Path) -> None:
    """End to end against the real Job Object of scripts/run_tests_isolated.py, not a stand-in."""
    runner = _load("run_tests_parallel", _RUNNER_PATH)
    isolated = _load("run_tests_isolated", _ISOLATED_PATH)
    out = tmp_path / "flags.txt"
    probe = (
        "import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('rtp', {str(_RUNNER_PATH)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        f"open({str(out)!r}, 'w', encoding='utf-8').write(repr(mod._current_job_limit_flags()))\n"
    )
    job = isolated._Job()
    try:
        child = job.spawn([sys.executable, "-c", probe], env=dict(os.environ), cwd=str(tmp_path))
        assert child.wait(timeout=60) == 0
    finally:
        job.close()  # this test's own disposable job; it ends the probe if it is still running
    flags = out.read_text(encoding="utf-8")
    assert runner._job_reaps_tree(None if flags == "None" else int(flags)), flags
