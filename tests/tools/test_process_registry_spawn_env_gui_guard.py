"""NO-UNEXPECTED-GUI seam R1: ``tools/process_registry.py::ProcessRegistry._spawn_env`` routes every
background local child env (pipe and PTY spawns) through the GUI-opener guard
(``tools/gui_opener_guard.py``), like seam R2 in ``tools/environments/local.py::_make_run_env``.

The real process environment is never read or mutated: the sanitizer ``_spawn_env`` calls is stubbed
to ignore its base argument (the live ``os.environ``) and return literal values, so only the seam's
own composition runs. Nothing is spawned and no registry state is touched: the seam's shim gate
(``tools.gui_noop_browser.seam_shim_path``) is stubbed for every test, so no test stats, verifies or
launches a launcher, whatever interpreter runs it.
"""

import sys
from types import SimpleNamespace

import pytest

from tools import process_registry as registry_mod
from tools.process_registry import ProcessRegistry

INHERITED = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "1",
             "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat"}


@pytest.fixture(autouse=True)
def literal_sanitizer(monkeypatch):
    """``_spawn_env``'s sanitizer returns ``INHERITED | env_vars``; its base argument is ignored."""
    monkeypatch.setattr(registry_mod, "_sanitize_subprocess_env",
                        lambda base_env, extra_env=None: {**INHERITED, **(extra_env or {})})


@pytest.fixture(autouse=True)
def no_verified_shim(monkeypatch):
    """The shim gate answers None (no launcher verified) unless a test says otherwise."""
    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", lambda: None)


def _git_pairs(env: dict) -> list[tuple[str, str]]:
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
            for i in range(int(env["GIT_CONFIG_COUNT"]))]


@pytest.mark.parametrize("env_vars", [None, {}], ids=["none", "empty"])
def test_the_background_child_env_is_opener_suppressed_and_keeps_pythonunbuffered(env_vars):
    env = ProcessRegistry._spawn_env(env_vars)
    assert env["npm_config_browser"] == "false"
    assert _git_pairs(env) == [("core.pager", "cat"), ("help.format", "man")]
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["PATH"] == "/usr/bin"


def test_caller_values_survive_but_cannot_cancel_suppression():
    env_vars = {"npm_config_browser": "firefox", "TERM": "xterm"}
    env = ProcessRegistry._spawn_env(env_vars)
    assert env["TERM"] == "xterm"
    assert env["npm_config_browser"] == "false"
    assert env_vars == {"npm_config_browser": "firefox", "TERM": "xterm"}


@pytest.fixture
def seam_warnings(monkeypatch):
    """(message, args, kwargs) of each WARNING the seam logs. Non-empty only if its fallback branch
    really ran, so a deleted seam (which would also return the unguarded env) fails the tests below.
    args and kwargs are kept so a test can assert the record carries no traceback or exception text."""
    seen = []
    monkeypatch.setattr(registry_mod, "logger",
                        SimpleNamespace(warning=lambda msg, *args, **kwargs: seen.append((msg, args, kwargs))))
    return seen


# Text an exception carries that must never reach a seam WARNING (it stands in for a path or an
# env-derived value in an exception message).
LEAKED = "/home/someone/private?token=s3cr3t-in-exception-text"


def _assert_presence_only(records: list, leaked: str) -> None:
    """Each WARNING is a fixed message plus at most the exception's class name: no ``exc_info`` or other
    keyword (so no traceback), and none of the exception's own text."""
    assert records
    for message, args, kwargs in records:
        assert kwargs == {}
        assert all(isinstance(arg, str) and arg.isidentifier() for arg in args)
        assert leaked not in message % args


def test_a_failing_guard_leaves_the_env_unguarded_instead_of_raising(monkeypatch, seam_warnings):
    def broken(*args, **kwargs):
        raise RuntimeError(LEAKED)

    monkeypatch.setattr("tools.gui_opener_guard.guarded_child_env", broken)
    assert ProcessRegistry._spawn_env({}) == {**INHERITED, "PYTHONUNBUFFERED": "1"}
    assert any("GUI opener guard failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, LEAKED)


def test_a_missing_guard_module_leaves_the_env_unguarded_instead_of_raising(monkeypatch, seam_warnings):
    monkeypatch.setitem(sys.modules, "tools.gui_opener_guard", None)
    assert ProcessRegistry._spawn_env({}) == {**INHERITED, "PYTHONUNBUFFERED": "1"}
    assert any("GUI opener guard failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, "sys.modules")  # the ImportError's own text names sys.modules


def test_the_seam_hands_the_guard_exactly_what_the_shim_gate_returns(monkeypatch):
    handed = []

    def guard(base, *, shim_path=None):
        handed.append(shim_path)
        return dict(base)

    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", lambda: "/opt/verified/hermes-noop-browser")
    monkeypatch.setattr("tools.gui_opener_guard.guarded_child_env", guard)
    ProcessRegistry._spawn_env({})
    assert handed == ["/opt/verified/hermes-noop-browser"]


def test_a_failing_shim_gate_costs_no_npm_or_git_suppression(monkeypatch, seam_warnings):
    def gate_broken():
        raise RuntimeError(LEAKED)

    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", gate_broken)
    env = ProcessRegistry._spawn_env({})
    assert env["npm_config_browser"] == "false"
    assert _git_pairs(env) == [("core.pager", "cat"), ("help.format", "man")]
    assert "BROWSER" not in env
    assert any("no-op browser gate failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, LEAKED)
