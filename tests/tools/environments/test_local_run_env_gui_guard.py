"""NO-UNEXPECTED-GUI seam R2: ``tools/environments/local.py::_make_run_env`` routes every foreground
terminal child env through the GUI-opener guard (``tools/gui_opener_guard.py``).

The real process environment is never read or mutated: this module's ``os`` reference, the
launch-profile strip and the scrubber are stubbed, so the "built env" is a literal dict and only the
seam's own composition runs -- the guard applied to the built env, caller values surviving except the
guard's own opener-control keys, and a failing or missing guard leaving the env unguarded. Nothing spawns:
the seam's shim gate (``tools.gui_noop_browser.seam_shim_path``) is stubbed for every test, so no test
stats, verifies or launches a launcher, whatever interpreter runs it.
"""

import sys
from types import SimpleNamespace

import pytest

from tools.environments import local as local_mod

INHERITED = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "1",
             "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat"}


@pytest.fixture
def built_env(monkeypatch):
    """``_make_run_env(env)`` builds ``INHERITED | env`` from literals only."""
    monkeypatch.setattr(local_mod, "os", SimpleNamespace(environ=dict(INHERITED)))
    monkeypatch.setattr(local_mod, "strip_launch_profile_env", lambda env: env)
    monkeypatch.setattr(local_mod, "_scrubbed_env", lambda parts, plugin_strip, fix_path: dict(parts[0][0]))


@pytest.fixture(autouse=True)
def no_verified_shim(monkeypatch):
    """The shim gate answers None (no launcher verified) unless a test says otherwise."""
    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", lambda: None)


def _git_pairs(env: dict) -> list[tuple[str, str]]:
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
            for i in range(int(env["GIT_CONFIG_COUNT"]))]


@pytest.mark.usefixtures("built_env")
def test_the_foreground_child_env_is_opener_suppressed_on_top_of_the_built_env():
    run_env = local_mod._make_run_env({})
    assert run_env["npm_config_browser"] == "false"
    assert _git_pairs(run_env) == [("core.pager", "cat"), ("help.format", "man")]
    assert run_env["PATH"] == "/usr/bin"


@pytest.mark.usefixtures("built_env")
def test_caller_values_survive_but_cannot_cancel_suppression():
    caller = {"npm_config_browser": "firefox", "TERM": "xterm"}
    run_env = local_mod._make_run_env(caller)
    assert run_env["TERM"] == "xterm"
    assert run_env["npm_config_browser"] == "false"
    assert _git_pairs(run_env) == [("core.pager", "cat"), ("help.format", "man")]
    assert caller == {"npm_config_browser": "firefox", "TERM": "xterm"}


@pytest.fixture
def seam_warnings(monkeypatch):
    """(message, args, kwargs) of each WARNING the seam logs. Non-empty only if its fallback branch
    really ran, so a deleted seam (which would also return the unguarded env) fails the tests below.
    args and kwargs are kept so a test can assert the record carries no traceback or exception text."""
    seen = []
    monkeypatch.setattr(local_mod, "logger",
                        SimpleNamespace(warning=lambda msg, *args, **kwargs: seen.append((msg, args, kwargs))))
    return seen


# Text an exception carries that must never reach a seam WARNING (it stands in for a path or an
# env-derived value in an exception message).
LEAKED = "C:/Users/someone/private?token=s3cr3t-in-exception-text"


def _assert_presence_only(records: list, leaked: str) -> None:
    """Each WARNING is a fixed message plus at most the exception's class name: no ``exc_info`` or other
    keyword (so no traceback), and none of the exception's own text."""
    assert records
    for message, args, kwargs in records:
        assert kwargs == {}
        assert all(isinstance(arg, str) and arg.isidentifier() for arg in args)
        assert leaked not in message % args


@pytest.mark.usefixtures("built_env")
def test_a_failing_guard_leaves_the_env_unguarded_instead_of_raising(monkeypatch, seam_warnings):
    def broken(*args, **kwargs):
        raise RuntimeError(LEAKED)

    monkeypatch.setattr("tools.gui_opener_guard.guarded_child_env", broken)
    assert local_mod._make_run_env({}) == INHERITED
    assert any("GUI opener guard failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, LEAKED)


@pytest.mark.usefixtures("built_env")
def test_a_missing_guard_module_leaves_the_env_unguarded_instead_of_raising(monkeypatch, seam_warnings):
    monkeypatch.setitem(sys.modules, "tools.gui_opener_guard", None)
    assert local_mod._make_run_env({}) == INHERITED
    assert any("GUI opener guard failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, "sys.modules")  # the ImportError's own text names sys.modules


@pytest.mark.usefixtures("built_env")
def test_the_seam_hands_the_guard_exactly_what_the_shim_gate_returns(monkeypatch):
    handed = []

    def guard(base, *, shim_path=None):
        handed.append(shim_path)
        return dict(base)

    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", lambda: "C:/verified/hermes-noop-browser.exe")
    monkeypatch.setattr("tools.gui_opener_guard.guarded_child_env", guard)
    local_mod._make_run_env({})
    assert handed == ["C:/verified/hermes-noop-browser.exe"]


@pytest.mark.usefixtures("built_env")
def test_a_failing_shim_gate_costs_no_npm_or_git_suppression(monkeypatch, seam_warnings):
    def gate_broken():
        raise RuntimeError(LEAKED)

    monkeypatch.setattr("tools.gui_noop_browser.seam_shim_path", gate_broken)
    run_env = local_mod._make_run_env({})
    assert run_env["npm_config_browser"] == "false"
    assert _git_pairs(run_env) == [("core.pager", "cat"), ("help.format", "man")]
    assert "BROWSER" not in run_env
    assert any("no-op browser gate failed" in message for message, _, _ in seam_warnings)
    _assert_presence_only(seam_warnings, LEAKED)
