"""Acceptance coverage for the `--vitest-node` adapter in scripts/run_tests_isolated.py.

Recovery `h24-recovery-s2s3q7` Track 2 item 2.1, round R12. These tests map to AC-1..AC-10 of
`r10-adapter-patch-proposal.md` §7, restricted to the part of each criterion that is decidable
inside the Python process: the adapter's argv/cwd contract, its pre-spawn refusals, the exit-code
and banner semantics, and the one-spawn/one-wait shape.

WHAT THIS FILE DOES NOT AND CANNOT COVER (stated here so no reader mistakes its scope):
- No vitest, node or JS/TS is started. Every test replaces `rti._Job` with a recorder, so the
  delegate argv is asserted but never executed. Consequently the AC-1 pass/fail counts, the AC-3
  descendant process sampling (node.exe, forks.js, esbuild.exe), the AC-7 "no window appeared"
  observation and the whole of AC-10 (esbuild optional-dependency viability) are OUT OF SCOPE here.
  They are resolvable only by the granted V1/V2/Run B invocations, never by this file.
- AUTHORED, NOT YET EXECUTED. At the time of writing, this file had never been collected, imported
  or run, by anyone; execution was queued and not issued. No assertion below is an observation.

MALFORMED / EMPTY OPTION NAMES (round R13). `-=w`, `--=w` and tokens of the same empty-option-name
shape are asserted to be REFUSED: the guard fails closed on a malformed/empty option name. The R12
version of this file pinned the earlier pass-through with a characterization test; R13 inverted that
test. What vitest itself would do with these tokens is UNOBSERVED, because no Node/Vitest execution
of the adapter has ever been authorized. See `_MALFORMED_EMPTY_NAME_TOKENS` below.
"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "run_tests_isolated", Path(__file__).resolve().parents[2] / "scripts" / "run_tests_isolated.py")
rti = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rti)

# MALFORMED / EMPTY OPTION NAMES. Since R13 the guard in run_tests_isolated.py has a fourth arm (D4)
# that fails closed on a malformed/empty option name: a token that starts with "-" and whose name is
# empty once its leading dashes are stripped and it is cut at the first "=" and at the first ".".
# Every token in the constant below has that shape; the rejection test asserts each one is refused.
#
# Why D4 exists (HISTORICAL: the behaviour BEFORE R13, NOT the current behaviour): the first three
# arms let these spellings through. For `-=w` (3 chars, lstrip("-") == "=w", so 1 leading dash):
#   arm 1: "-=w".split("=")[0] -> "-"            ; "-" is not in _VITEST_DENY            -> False
#   arm 2: 1 not in (0, 2) is True, but "=w".split("=")[0] is "" -> any(()) is False     -> False
#   arm 3: 1 == 2 is False                                                               -> False
# and for `--=w` (4 chars, 2 leading dashes):
#   arm 1: "--=w".split("=")[0] -> "--"          ; "--" is not in _VITEST_DENY           -> False
#   arm 2: 2 not in (0, 2) is False                                                      -> False
#   arm 3: 2 == 2 is True, but "-" + "" is "-"   ; "-" is not in _VITEST_DENY            -> False
# so, before R13, neither token was refused and both were forwarded verbatim to the delegate argv.
# R12 pinned that pass-through with a characterization test; R13 added D4 and inverted that test.
#
# WHAT IS NOT KNOWN: what vitest itself would do with these tokens is UNOBSERVED, because no
# Node/Vitest execution of the adapter has ever been authorized. It is NOT asserted anywhere in this
# file: the rejection test asserts ONLY the Python guard's own behaviour.
_MALFORMED_EMPTY_NAME_TOKENS = ("-=w", "--=w", "---=w", "--=", "--.w")


class _FakeProc:
    """Stands in for rti._Proc: records the wait, and never owns a real process."""

    def __init__(self, rc=0, raises=None):
        self._rc, self._raises, self.waits, self.timeouts = rc, raises, 0, []

    def wait(self, timeout=None):
        self.waits += 1
        self.timeouts.append(timeout)
        if self._raises is not None:
            raise self._raises
        return self._rc


class _Recorder:
    """Replacement for rti._Job: captures (argv, env, cwd) per spawn; spawns nothing.

    `constructions` counts `rti._Job()` calls, so a refusal test can prove the job was never even
    constructed rather than only that nothing was spawned (Codex R12 non-blocking note).
    """

    def __init__(self, rc=0, raises=None):
        self.rc, self.raises, self.spawns, self.procs, self.closes = rc, raises, [], [], 0
        self.constructions = 0

    def __call__(self):  # rti._Job() -> this instance, so one run sees one job
        self.constructions += 1
        return self

    def spawn(self, argv, env, cwd):
        self.spawns.append((list(argv), dict(env), cwd))
        proc = _FakeProc(self.rc, self.raises)
        self.procs.append(proc)
        return proc

    def close(self):
        self.closes += 1


def _fake_job(monkeypatch, rc=0, raises=None):
    recorder = _Recorder(rc=rc, raises=raises)
    monkeypatch.setattr(rti, "_Job", recorder)
    return recorder


def _adapter_repo(tmp_path, monkeypatch, *, with_entry=True, with_config=True):
    """A throwaway checkout that satisfies the adapter's existence checks.

    Returns (repo, node) where `node` is an absolute existing file standing in for node.exe. It is
    never executed: every test that reaches the spawn replaces the job with a _Recorder.

    The stand-in is deliberately NOT named `node.exe`: the adapter's own fixed refusal text at
    run_tests_isolated.py:323 contains the words "existing node.exe", so a stand-in with that
    basename would collide with the message and make the D1 "never echoes the supplied path" check
    fail unconditionally rather than test anything (both R12 reviewers caught this).
    """
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    desktop = repo / "apps" / "desktop"
    desktop.mkdir(parents=True)
    if with_entry:
        entry = repo / "node_modules" / "vitest"
        entry.mkdir(parents=True)
        (entry / "vitest.mjs").write_text("#!/usr/bin/env node\nimport './dist/cli.js'\n", encoding="utf-8")
    if with_config:
        (desktop / "vitest.config.ts").write_text("export default {}\n", encoding="utf-8")
    (repo / ".gitignore").write_text("node_modules/\n__pycache__/\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    node = tmp_path / "supplied-stand-in.exe"
    node.write_bytes(b"not a real binary; existence is all the adapter checks")
    monkeypatch.setattr(rti, "REPO", repo)
    monkeypatch.setattr(rti, "LIVE_ROOT", tmp_path / "live")
    return repo, node


def _argv(node, *tokens, timeout=None):
    argv = ["run_tests_isolated.py"]
    if timeout is not None:
        argv += ["--timeout", str(timeout)]
    return argv + ["--vitest-node", str(node), "--", *tokens]


_GREEN_ARGS = ("--project", "ui", "--reporter=verbose", "--retry=0", "--maxWorkers=1",
               "src/lib/lru-cache.test.ts")


# --------------------------------------------------------------------------------------------- AC-1
@pytest.mark.windows_only
def test_vitest_mode_delegates_to_the_pinned_entry_with_run_hardcoded(tmp_path, monkeypatch, capsys):
    """AC-1 / AC-8 (adapter half): the child argv, cwd and provenance banner.

    The pass/fail counts of AC-1 are NOT covered: nothing is executed here.
    """
    repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=0)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS, timeout=900))
    rc = rti.main()
    (argv, env, cwd), = job.spawns
    entry = repo / "node_modules" / "vitest" / "vitest.mjs"
    assert argv == [str(node), str(entry), "run", *_GREEN_ARGS]
    assert argv[2] == "run"  # single pass, hard-coded: never watch mode
    assert cwd == str(repo / "apps" / "desktop")
    err = capsys.readouterr().err
    assert f"[isolated-run] delegate: vitest node={node} entry={entry} cwd={repo / 'apps' / 'desktop'}" in err
    assert (rc, job.closes) == (0, 1)
    # AC-8: the child's user-level caches are redirected into the sandbox, not the real home.
    assert not Path(env["LOCALAPPDATA"]).is_relative_to(repo)
    assert Path(env["USERPROFILE"]) == Path(env["HOME"]) and env["PYTHONHASHSEED"] == "0"
    assert "NODE_OPTIONS" not in env and "NODE_PATH" not in env


@pytest.mark.windows_only
def test_omitting_the_flag_still_spawns_the_pytest_runner_unchanged(tmp_path, monkeypatch):
    """AC-1 regression half: without --vitest-node the delegate is today's pytest statement."""
    repo, _ = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=0)
    monkeypatch.setattr(sys, "argv", ["run_tests_isolated.py", "--timeout", "900", "--", "-j", "1"])
    rti.main()
    (argv, _env, cwd), = job.spawns
    assert argv == [sys.executable, str(repo / "scripts" / "run_tests_parallel.py"), "-j", "1"]
    assert cwd == str(repo)


# --------------------------------------------------------------------------------------------- AC-2
@pytest.mark.windows_only
@pytest.mark.parametrize("child_rc", [1, 2, 7, 124, 130])
def test_a_nonzero_child_rc_is_returned_unchanged(tmp_path, monkeypatch, child_rc):
    """AC-2: vitest's own exit code survives; `rc or N` never overwrites a non-zero rc."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    _fake_job(monkeypatch, rc=child_rc)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS))
    assert rti.main() == child_rc


# --------------------------------------------------------------------------------------------- AC-3
@pytest.mark.windows_only
def test_a_timed_out_child_yields_124_and_closes_the_job(tmp_path, monkeypatch, capsys):
    """AC-3 (adapter half): the timeout banner, rc 124, and the job close that kills descendants.

    The descendant SAMPLING of AC-3 (node.exe / forks.js / esbuild.exe present mid-run, zero after)
    is NOT covered: it needs the granted V2 run against a real process tree.
    """
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, raises=subprocess.TimeoutExpired("vitest", 3.0))
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS, timeout=3))
    rc = rti.main()
    err = capsys.readouterr().err
    assert (rc, job.closes) == (124, 1)
    assert "[isolated-run] timeout after 3.0s; killing the job" in err
    assert job.procs[0].timeouts == [3.0]  # the runner --timeout bounds the child wait


# --------------------------------------------------------------------------------------------- AC-4
@pytest.mark.windows_only
@pytest.mark.parametrize(("tokens", "with_entry", "with_config", "absolute_node", "stat_raises"), [
    (_GREEN_ARGS, True, True, False, None),   # relative NODE_EXE: no PATH lookup is attempted
    (_GREEN_ARGS, True, True, True, OSError),  # D1: a stat error must not escape as a traceback
    (_GREEN_ARGS, False, True, True, None),   # missing node_modules/vitest/vitest.mjs
    (_GREEN_ARGS, True, False, True, None),   # missing apps/desktop/vitest.config.ts
    (("--ui",), True, True, True, None),      # deny-list hit
], ids=["node-not-absolute", "node-stat-oserror", "no-entry", "no-config", "denied-option"])
def test_every_refusal_exits_2_before_any_sandbox_or_job_exists(
        tmp_path, monkeypatch, capsys, tokens, with_entry, with_config, absolute_node, stat_raises):
    """AC-4 / AC-9: refusals are exit 2, they precede the sandbox and job, and they echo no input."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch, with_entry=with_entry, with_config=with_config)
    job = _fake_job(monkeypatch, rc=0)
    made = []
    monkeypatch.setattr(rti.tempfile, "mkdtemp", lambda **kw: made.append(kw) or str(tmp_path))
    if stat_raises is not None:  # D1: Path.is_file() raising must be caught, not echoed
        monkeypatch.setattr(rti.Path, "is_file",
                            lambda self: (_ for _ in ()).throw(stat_raises(13, "denied", str(self))))
    supplied = str(node) if absolute_node else os.path.basename(str(node))
    monkeypatch.setattr(sys, "argv", ["run_tests_isolated.py", "--vitest-node", supplied, "--", *tokens])
    with pytest.raises(SystemExit) as exc:
        rti.main()
    err = capsys.readouterr().err
    assert exc.value.code == 2
    # Nothing was created: no sandbox, no job constructed, nothing spawned, nothing closed.
    assert (made, job.constructions, job.spawns, job.closes) == ([], 0, [], 0)
    # D1: a refusal never prints the supplied path. The stand-in's basename is distinct from every
    # word in the adapter's fixed messages, so this assertion is falsifiable rather than vacuous.
    assert supplied not in err and "supplied-stand-in" not in err


@pytest.mark.windows_only
def test_containment_codes_replace_only_a_zero_child_rc(tmp_path, monkeypatch, capsys):
    """AC-4 / AC-5: a checkout write turns a green vitest run into rc 5 and names the path."""
    repo, node = _adapter_repo(tmp_path, monkeypatch)
    recorder = _Recorder(rc=0)
    original_spawn = recorder.spawn

    def _spawn_and_write(argv, env, cwd):
        (repo / "coverage-report.html").write_text("stray\n", encoding="utf-8")
        return original_spawn(argv, env, cwd)

    recorder.spawn = _spawn_and_write
    monkeypatch.setattr(rti, "_Job", recorder)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS))
    rc = rti.main()
    err = capsys.readouterr().err
    assert (rc, "CHECKOUT WRITE" in err, "coverage-report.html" in err) == (5, True, True)


# --------------------------------------------------------------------------------------------- AC-5
@pytest.mark.windows_only
def test_a_clean_vitest_run_prints_the_clean_containment_line(tmp_path, monkeypatch, capsys):
    """AC-5 / AC-9: with no leak and no checkout write, only the clean diagnostic appears."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    _fake_job(monkeypatch, rc=0)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS))
    rc = rti.main()
    err = capsys.readouterr().err
    assert rc == 0
    assert "job closed, all child processes terminated" in err
    assert not any(b in err for b in ("LIVE-LOG LEAK", "CHECKOUT WRITE", "INCONCLUSIVE", "timeout after"))


# --------------------------------------------------------------------------------------------- AC-6
@pytest.mark.windows_only
@pytest.mark.parametrize("child_rc", [0, 1])
def test_there_is_exactly_one_spawn_and_one_wait_whatever_the_outcome(tmp_path, monkeypatch, child_rc):
    """AC-6: no retry loop exists; a red child is never re-run."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=child_rc)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS))
    rti.main()
    assert (len(job.spawns), [p.waits for p in job.procs]) == (1, [1])


# --------------------------------------------------------------------------------------------- AC-7
@pytest.mark.windows_only
@pytest.mark.parametrize("token", [
    "--ui", "--open", "--browser", "--watch", "-w", "--inspect", "--inspect-brk", "--inspectBrk",
    "--api",                       # the deny tuple itself
    "--browser.headless", "--api.port=1234", "--watch=true", "--ui=false",  # dotted and =-valued
    "-wu", "-uw", "---w", "--w", "--w=true", "--w.foo",                     # clustered / alias forms
])
def test_every_gui_watch_or_debug_spelling_is_refused(tmp_path, monkeypatch, capsys, token):
    """AC-7: the NO-UNEXPECTED-GUI deny guard, including the clustered (D2) and `--w` (D3) arms."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=0)
    monkeypatch.setattr(sys, "argv", _argv(node, "--project", "ui", token))
    with pytest.raises(SystemExit) as exc:
        rti.main()
    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "refused in an isolated run: " + " ".join(rti._VITEST_DENY) in err
    assert job.spawns == []


@pytest.mark.windows_only
@pytest.mark.parametrize("token", ["--reporter=verbose", "--run", "--coverage", "--no-watch",
                                   "--config=x", "--project", "src/lib/lru-cache.test.ts"])
def test_options_that_are_not_denied_still_reach_the_delegate(tmp_path, monkeypatch, token):
    """AC-7 boundary: the guard is narrow; it must not refuse ordinary `vitest run` arguments."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=0)
    monkeypatch.setattr(sys, "argv", _argv(node, token))
    assert rti.main() == 0
    assert job.spawns[0][0][3:] == [token]


# ------------------------------- AC-7 malformed / empty option names: REFUSED (R13), see module docstring
@pytest.mark.windows_only
@pytest.mark.parametrize("token", _MALFORMED_EMPTY_NAME_TOKENS)
def test_malformed_empty_option_name_is_refused(tmp_path, monkeypatch, capsys, token):
    """`-=w`, `--=w` and the same empty-option-name shape are REFUSED before any sandbox or job.

    Inverted in R13 from the R12 characterization test
    `test_malformed_dash_equals_w_is_NOT_refused_today`, which pinned the earlier pass-through. The
    guard now fails closed on a malformed/empty option name (its D4 arm). Asserted: exit 2; no
    sandbox, no job constructed, nothing spawned or closed; the adapter's fixed refusal text; and no
    echo of the token or of the supplied NODE_EXE path.

    What vitest itself would do with these tokens is UNOBSERVED, because no Node/Vitest execution
    of the adapter has ever been authorized. Only the Python guard's own behaviour is asserted.
    """
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    job = _fake_job(monkeypatch, rc=0)
    made = []
    monkeypatch.setattr(rti.tempfile, "mkdtemp", lambda **kw: made.append(kw) or str(tmp_path))
    monkeypatch.setattr(sys, "argv", _argv(node, "--project", "ui", token))
    with pytest.raises(SystemExit) as exc:
        rti.main()
    err = capsys.readouterr().err
    assert exc.value.code == 2
    # Nothing was created: no sandbox, no job constructed, nothing spawned, nothing closed.
    assert (made, job.constructions, job.spawns, job.closes) == ([], 0, [], 0)
    # The adapter's fixed refusal text, with nothing supplied interpolated into it.
    assert "refused in an isolated run: " + " ".join(rti._VITEST_DENY) in err
    assert token not in err
    # No path echo. The stand-in's basename is not a substring of any fixed adapter text, so this
    # assertion is falsifiable rather than vacuous (see _adapter_repo).
    assert str(node) not in err and "supplied-stand-in" not in err


# --------------------------------------------------------------------------------------------- AC-9
@pytest.mark.windows_only
def test_an_inconclusive_diagnostic_does_not_mask_a_red_child(tmp_path, monkeypatch, capsys):
    """AC-9: the INCONCLUSIVE banner substitutes rc 4 only when the child's own rc was 0."""
    _repo, node = _adapter_repo(tmp_path, monkeypatch)
    _fake_job(monkeypatch, rc=1)
    monkeypatch.setattr(rti, "_untracked", lambda problems: problems.append("unreadable tree") or None)
    monkeypatch.setattr(sys, "argv", _argv(node, *_GREEN_ARGS))
    rc = rti.main()
    assert (rc, "INCONCLUSIVE diagnostic" in capsys.readouterr().err) == (1, True)
