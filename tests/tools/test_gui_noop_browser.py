"""NO-UNEXPECTED-GUI guard 1: the no-op browser shim, its existence + launchability gate
(``tools/gui_noop_browser.py``), and the CPython ``webbrowser`` behaviour the shim's shape relies on.

Every test runs under one of two safeguards:

* ``gui_tripwires`` (the shim and gate tests) replaces, for the test body only, each Python-level
  entry point that opens a window or starts a process: ``os.startfile``, ``os.system``,
  ``os.spawn*``, ``os.exec*``, ``os.posix_spawn*``, ``webbrowser.open``/``open_new``/
  ``open_new_tab``, ``GenericBrowser.open``, ``BackgroundBrowser`` and ``WindowsDefault`` (classes
  and ``open``). ``subprocess.Popen`` admits exactly two invocations -- this interpreter running
  ``_CHILD_BOOTSTRAP``, and this interpreter handed the probe flag and a 32-hex nonce, which it
  rejects -- and refuses everything else before a process starts. Each call is recorded; every test
  asserts none fired, except the refusal test, which asserts exactly the one refusal it provokes
  and uses only invocations that would be harmless if they did start. Replacements are checked by
  identity, never by calling a fallback;
* ``fake_popen`` (the ``webbrowser`` contract tests) fakes the stdlib module's own spawn routes,
  ``subprocess.Popen`` and ``os.startfile``, so no process starts through them.

Not intercepted: native calls that bypass those entry points (``ctypes`` ShellExecuteW,
``_winapi.CreateProcess``, ``_posixsubprocess``). The shim module imports only ``os`` and ``sys``
at module level, its program path (``main``/``run``) calls only ``os.write`` and ``os._exit``, and
its gate starts processes only through ``bounded_probe_run``. Child processes of the shim tests run ``_CHILD_BOOTSTRAP``, which turns the
same Python entry points into a hard ``os._exit(TRIPPED)`` before the shim runs.

The host platform is passed as data except in the one ``windows_only`` test. No test reads or
mutates the process environment; child processes inherit it and print no value.
"""

import os
import re
import secrets
import subprocess
import sys
import webbrowser
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import _subprocess_compat
from hermes_cli._subprocess_compat import windows_hide_flags
from tools import gui_noop_browser as shim
from tools import gui_opener_guard as guard

REPO_ROOT = Path(__file__).resolve().parents[2]
SECRET = "s3cr3t-T0KEN-not-real-4b1d"  # stands in for a token inside a target; it must never be logged
URL = f"https://example.com/callback?code={SECRET}"
TRIPPED = 97  # the child bootstrap's exit status when any GUI fallback was reached
HOST_SHIM_PATH = ("C:/hermes/venv/Scripts/hermes-noop-browser.exe" if os.name == "nt"
                  else "/opt/hermes/venv/bin/hermes-noop-browser")
SHIM_PATHS = pytest.mark.parametrize(("is_windows", "path"), [
    (True, "C:/hermes/venv/Scripts/hermes-noop-browser.exe"),
    (False, "/opt/hermes/venv/bin/hermes-noop-browser")], ids=["windows", "posix"])
_LINE = re.compile(re.escape(shim._LOG_PREFIX) + r" count=(?:[0-9]{1,3}|1000\+) classes=([a-z0-9/,-]+)\n")

# Every argv shape the shim must survive with status 0. The very long argument stays far below
# Windows' 32767-character command-line limit, so the parent can always start the child.
ARGV_SHAPES = {
    "no-args": [],
    "empty-string": [""],
    "flag-like": ["--version"],
    "probe-flag-alone": [shim.PROBE_FLAG],
    "probe-with-invalid-nonce": [shim.PROBE_FLAG, SECRET],
    "url-with-secrets": [f"https://user:{SECRET}@{SECRET}.example/{SECRET}?t={SECRET}#{SECRET}"],
    "windows-path": [f"C:\\Users\\someone\\{SECRET}.html"],
    "very-long": [URL + "x" * 16000],
    "many": [f"{URL}&n={i}" for i in range(64)],
    "non-ascii": [f"https://例え.テスト/{SECRET}?q=ü😀", f"Ünïcødé {SECRET} 😀"],
    "over-1000-args": ["x"] * 1200,
}

# One target per class, each carrying SECRET wherever a leak would show it.
CLASSIFIED = [
    ("", "empty"),
    ("   ", "empty"),
    (f"words {SECRET}", "text"),
    (f"http://localhost:3000/{SECRET}", "http/loopback"),
    (f"https://127.0.0.1:8443/?t={SECRET}", "https/loopback"),
    (f"https://[::1]/{SECRET}", "https/loopback"),
    (f"https://[2001:db8::1]/{SECRET}", "https/ipv6-literal"),
    (f"http://192.0.2.7/{SECRET}", "http/ipv4-literal"),
    (f"https://user:{SECRET}@{SECRET}.example/#{SECRET}", "https/dns-name"),
    (f"ftp://{SECRET}.example/", "ftp/dns-name"),
    (f"https:{SECRET}", "https/no-host"),
    (f"file:///C:/{SECRET}.html", "file-url"),
    (f"mailto:{SECRET}@example.com", "mailto"),
    (f"{SECRET}://example.com", "other-scheme"),
    (f"C:\\Users\\{SECRET}\\a.html", "windows-path"),
    (f"/tmp/{SECRET}.html", "posix-path"),
    (f"\\\\{SECRET}\\share\\a.html", "network-path"),
    (f"https://例え.テスト/{SECRET}", "https/dns-name"),
    (f"ü{SECRET}://example.com", "text"),
]


def _is_probe_form(argv: list[str]) -> bool:
    return len(argv) == 2 and argv[0] == shim.PROBE_FLAG


def _assert_redacted(line: str) -> None:
    match = _LINE.fullmatch(line)
    assert match is not None, "the shim's stderr line keeps its fixed shape"
    assert set(match.group(1).split(",")) <= shim.TARGET_CLASSES | {"more", "none"}
    assert SECRET not in line


# --- in-process tripwires ---------------------------------------------------------------------

def _harmless_popen(args, positional: tuple, kwargs: dict) -> bool:
    """The only real processes these tests may start: this interpreter running ``_CHILD_BOOTSTRAP``,
    or this interpreter handed the probe flag and a 32-hex nonce (it rejects the unknown option).
    No shell, no ``executable`` override, no extra positional arguments, no string command."""
    if positional or kwargs.get("shell") or kwargs.get("executable") is not None:
        return False
    if not isinstance(args, (list, tuple)) or len(args) < 3 or args[0] != sys.executable:
        return False
    if args[1] == "-c":
        return args[2] == _CHILD_BOOTSTRAP
    return len(args) == 3 and args[1] == shim.PROBE_FLAG and re.fullmatch(r"[0-9a-f]{32}", args[2]) is not None


class _Tripwires:
    """Recorders standing in for GUI fallbacks. ``fired`` names each one reached; ``patched`` keeps
    (owner, name, original) so a test can check each replacement by identity, never by calling it."""

    def __init__(self, monkeypatch):
        self.fired: list[str] = []
        self.patched: list[tuple[object, str, object]] = []
        self._monkeypatch = monkeypatch

    def replace(self, owner, name: str, replacement) -> None:
        self.patched.append((owner, name, getattr(owner, name, None)))
        self._monkeypatch.setattr(owner, name, replacement, raising=False)

    def recorder(self, label: str):
        def record(*args, **kwargs):
            self.fired.append(label)
            return False
        return record

    def recording_class(self, label: str, base: type) -> type:
        def init(instance, *args, **kwargs):
            self.fired.append(f"{label}()")
        return type(label, (base,), {"__init__": init, "open": self.recorder(f"{label}.open")})


@pytest.fixture
def gui_tripwires():
    """Every Python-level open/spawn entry point, replaced for the test body only (its own patch
    scope, undone before other fixtures tear down). Tests assert none fired."""
    with pytest.MonkeyPatch.context() as patcher:
        yield _install_tripwires(_Tripwires(patcher))


def _install_tripwires(wires: _Tripwires) -> _Tripwires:
    # os.startfile: WindowsDefault.open's ShellExecute -- the very window a shim fall-through opens.
    wires.replace(os, "startfile", wires.recorder("os.startfile"))
    # os.system, os.spawn*, os.exec*, os.posix_spawn*: process starts that bypass subprocess.Popen.
    for name in sorted(n for n in dir(os) if n == "system" or n.startswith(("spawn", "exec", "posix_spawn"))):
        wires.replace(os, name, wires.recorder(f"os.{name}"))
    # webbrowser.open/open_new/open_new_tab: public entry points that walk the try-order to the default.
    for name in ("open", "open_new", "open_new_tab"):
        wires.replace(webbrowser, name, wires.recorder(f"webbrowser.{name}"))
    # GenericBrowser.open: the controller a plain-path BROWSER entry becomes -- the shim's real route.
    wires.replace(webbrowser.GenericBrowser, "open", wires.recorder("GenericBrowser.open"))
    # BackgroundBrowser.open: a "%s ... &" entry or a PATH-found browser; a quick exit 0 reads as failure.
    wires.replace(webbrowser.BackgroundBrowser, "open", wires.recorder("BackgroundBrowser.open"))
    # BackgroundBrowser (class): get() and registration construct it; doing so for our entry is the bug.
    wires.replace(webbrowser, "BackgroundBrowser",
                  wires.recording_class("BackgroundBrowser", webbrowser.BackgroundBrowser))
    if hasattr(webbrowser, "WindowsDefault"):  # defined on Windows only
        # WindowsDefault.open: os.startfile on the URL -- the real default browser behind the shim.
        wires.replace(webbrowser.WindowsDefault, "open", wires.recorder("WindowsDefault.open"))
        # WindowsDefault (class): get("windows-default") constructs it once the shim has failed.
        wires.replace(webbrowser, "WindowsDefault",
                      wires.recording_class("WindowsDefault", webbrowser.WindowsDefault))
    real_popen = subprocess.Popen

    class TripwirePopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            if not _harmless_popen(args, rest, kwargs):
                wires.fired.append("subprocess.Popen")
                raise OSError("tripwire: only this file's two harmless child processes may start")
            super().__init__(args, *rest, **kwargs)

    # subprocess.Popen (so run/call/check_output too): an allowlist, not a denylist -- any program,
    # shell, executable override or string command other than the two harmless children is refused.
    wires.replace(subprocess, "Popen", TripwirePopen)
    return wires


def test_every_listed_fallback_is_replaced_before_a_test_body_runs(gui_tripwires):
    # Identity only: calling a fallback to prove its tripwire would open a real window if one were missing.
    for owner, name, original in gui_tripwires.patched:
        assert getattr(owner, name, None) is not original, f"{name} is not tripwired"
    names = {name for _, name, _ in gui_tripwires.patched}
    assert {"startfile", "system", "spawnv", "execv", "open", "open_new", "open_new_tab",
            "BackgroundBrowser", "Popen"} <= names


# Each would be harmless even if it did start (this interpreter running a no-op, or rejecting an
# unknown option), so the refusal is exercised without risking a window if the allowlist were wrong.
# "shell" and "executable-override" carry otherwise-admissible probe arguments, so only that one
# property can be what refuses them.
_REFUSED_POPENS = {
    "other-script": ([sys.executable, "-c", "pass"], {}),
    "shell": ([sys.executable, shim.PROBE_FLAG, "0" * 32], {"shell": True}),
    "executable-override": ([sys.executable, shim.PROBE_FLAG, "0" * 32], {"executable": sys.executable}),
    "string-command": (f'"{sys.executable}" -c pass', {}),
    "probe-without-nonce": ([sys.executable, shim.PROBE_FLAG, "not-hex"], {}),
}


@pytest.mark.parametrize(("args", "kwargs"), list(_REFUSED_POPENS.values()), ids=list(_REFUSED_POPENS))
def test_the_popen_allowlist_refuses_every_other_invocation_before_it_starts(args, kwargs, gui_tripwires):
    with pytest.raises(OSError, match="tripwire"):
        subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=windows_hide_flags(), **kwargs)
    assert gui_tripwires.fired == ["subprocess.Popen"]


# --- the shim program -------------------------------------------------------------------------

@pytest.mark.parametrize(("target", "expected"), CLASSIFIED, ids=[cls for _, cls in CLASSIFIED])
def test_a_target_is_logged_only_as_a_fixed_class_name(target, expected, gui_tripwires):
    assert shim.target_class(target) == expected
    assert expected in shim.TARGET_CLASSES
    _assert_redacted(shim.redacted_line([target]))
    assert gui_tripwires.fired == []


@pytest.mark.parametrize("argv", list(ARGV_SHAPES.values()), ids=list(ARGV_SHAPES))
def test_main_returns_0_for_every_argv_shape_and_opens_nothing(argv, gui_tripwires, capfd):
    assert shim.main(argv) == 0
    out, err = capfd.readouterr()
    assert out == ""
    assert err == ("" if _is_probe_form(argv) else shim.redacted_line(argv))
    if err:
        _assert_redacted(err)
    assert gui_tripwires.fired == []


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit(3), MemoryError, BrokenPipeError(32, "closed")],
                         ids=["KeyboardInterrupt", "SystemExit", "MemoryError", "BrokenPipeError"])
@pytest.mark.parametrize("failing", ["os", "redacted_line"], ids=["os.write", "redacted_line"])
def test_main_returns_0_when_classifying_or_writing_raises(failing, error, monkeypatch, gui_tripwires):
    def explode(*args):
        raise error

    # "os" swaps only the shim's own os reference: the real os.write stays intact for every other caller.
    monkeypatch.setattr(shim, failing, SimpleNamespace(write=explode) if failing == "os" else explode)
    assert shim.main([URL]) == 0
    assert shim.main([shim.PROBE_FLAG, "0123456789abcdef0123456789abcdef"]) == 0
    assert gui_tripwires.fired == []


def test_the_probe_reply_needs_exactly_two_arguments_and_a_lowercase_32_hex_nonce(capfd, gui_tripwires):
    nonce = "0123456789abcdef0123456789abcdef"
    assert shim.main([shim.PROBE_FLAG, nonce]) == 0
    assert capfd.readouterr() == (f"{shim.PROBE_REPLY} {nonce}\n", "")
    for argv in ([shim.PROBE_FLAG, nonce.upper()], [shim.PROBE_FLAG, nonce[:-1]], [shim.PROBE_FLAG, nonce, "x"]):
        assert shim.main(argv) == 0
        out, _ = capfd.readouterr()
        assert out == ""
    assert gui_tripwires.fired == []


# Runs in the child BEFORE the shim: each Python-level open/spawn entry point becomes a hard exit with
# TRIPPED, which the shim's own `except BaseException` cannot swallow. Native calls are not covered;
# the shim makes none.
_CHILD_BOOTSTRAP = f"""
import os, runpy, subprocess, sys, webbrowser
def tripped(*args, **kwargs):
    os._exit({TRIPPED})
os.startfile = os.system = subprocess.Popen = tripped
for name in [n for n in dir(os) if n.startswith(("spawn", "exec", "posix_spawn"))]:
    setattr(os, name, tripped)
for name in ("open", "open_new", "open_new_tab", "get"):
    setattr(webbrowser, name, tripped)
for cls in (webbrowser.GenericBrowser, webbrowser.BackgroundBrowser, getattr(webbrowser, "WindowsDefault", None)):
    if cls is not None:
        cls.open = tripped
sys.argv = ["{shim.SHIM_BASENAME}", *sys.argv[1:]]
sys.path.insert(0, {str(REPO_ROOT)!r})  # this checkout's tools/, even under PYTHONSAFEPATH
runpy.run_module("tools.gui_noop_browser", run_name="__main__")
"""


def _run_shim_process(argv: list[str]) -> subprocess.CompletedProcess:
    """This interpreter running the shim module behind the bootstrap: harmless by construction."""
    return subprocess.run([sys.executable, "-c", _CHILD_BOOTSTRAP, *argv], cwd=REPO_ROOT,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                          creationflags=windows_hide_flags())


@pytest.mark.parametrize("argv", list(ARGV_SHAPES.values()), ids=list(ARGV_SHAPES))
def test_the_shim_process_exits_0_and_logs_only_redacted_classes(argv, gui_tripwires):
    result = _run_shim_process(argv)
    assert result.returncode == 0  # TRIPPED would mean the child reached a GUI fallback
    assert result.stdout == b""
    stderr = result.stderr.decode("ascii", "replace")
    assert SECRET not in stderr
    lines = [line for line in stderr.splitlines(keepends=True) if line.startswith(shim._LOG_PREFIX)]
    assert len(lines) == (0 if _is_probe_form(argv) else 1)
    for line in lines:
        _assert_redacted(line)
    assert gui_tripwires.fired == []


def test_the_probe_round_trip_through_a_real_shim_process(gui_tripwires):
    nonce = secrets.token_hex(16)
    result = _run_shim_process([shim.PROBE_FLAG, nonce])
    assert result.returncode == 0
    assert result.stdout.decode("ascii").strip() == f"{shim.PROBE_REPLY} {nonce}"
    assert gui_tripwires.fired == []


# --- the existence + launchability gate -------------------------------------------------------

class _FakeProbeRun:
    """Stands in for ``bounded_probe_run``: records each argv, answers as scripted, starts nothing."""

    def __init__(self, answer):
        self.answer = answer
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, timeout, raise_on_spawn_failure=False, **kwargs):
        self.calls.append(list(argv))
        return self.answer(list(argv))


def _completed(status: int, stdout: str):
    return lambda argv: subprocess.CompletedProcess(argv, status, stdout.replace("{nonce}", argv[2]), "")


def _spawn_fails(argv):
    raise FileNotFoundError("no launcher at this path")


_REPLY = f"{shim.PROBE_REPLY} {{nonce}}\n"
GATE_OUTCOMES = {
    "exit-0-with-nonce-reply": (_completed(0, _REPLY), shim.GATE_VERIFIED),
    "nonzero-exit-with-reply": (_completed(1, _REPLY), shim.GATE_NONZERO_EXIT),
    "exit-0-without-reply": (_completed(0, ""), shim.GATE_BAD_REPLY),
    "exit-0-other-nonce": (_completed(0, f"{shim.PROBE_REPLY} {'0' * 32}\n"), shim.GATE_BAD_REPLY),
    "timed-out": (lambda argv: None, shim.GATE_NO_RESULT),
    "spawn-failed": (_spawn_fails, shim.GATE_NOT_STARTED),
}

# (is_windows, path, (exists, is_file, x_ok), verdict): each fails a static check before any launch.
STATIC_FAILURES = {
    "relative": (True, "hermes/hermes-noop-browser.exe", (True, True, True), guard.SHIM_NOT_ABSOLUTE),
    "whitespace": (True, "C:/Program Files/hermes-noop-browser.exe", (True, True, True), guard.SHIM_UNSAFE_CHARS),
    "percent-s": (False, "/opt/hermes-noop-browser %s", (True, True, True), guard.SHIM_UNSAFE_CHARS),
    "ampersand": (False, "/opt/hermes-noop-browser&", (True, True, True), guard.SHIM_UNSAFE_CHARS),
    "missing": (True, "C:/hermes/hermes-noop-browser.exe", (False, False, False), guard.SHIM_MISSING),
    "directory": (False, "/opt/hermes/hermes-noop-browser", (True, False, True), guard.SHIM_NOT_FILE),
    "py-on-windows": (True, "C:/hermes/hermes_noop_browser.py", (True, True, True), guard.SHIM_NOT_EXECUTABLE),
    "no-execute-bit": (False, "/opt/hermes/hermes-noop-browser", (True, True, False), guard.SHIM_NOT_EXECUTABLE),
}


@pytest.fixture
def statically_valid(monkeypatch):
    """Every path exists as a regular executable file, without touching the filesystem."""
    monkeypatch.setattr(guard, "probe_shim",
                        lambda path: guard.ShimProbe(path, exists=True, is_file=True, x_ok=True))


@pytest.mark.parametrize(("is_windows", "path", "facts", "verdict"), list(STATIC_FAILURES.values()),
                         ids=list(STATIC_FAILURES))
def test_a_shim_failing_any_static_check_is_rejected_and_never_launched(
        is_windows, path, facts, verdict, monkeypatch, gui_tripwires):
    exists, is_file, x_ok = facts
    monkeypatch.setattr(guard, "probe_shim",
                        lambda p: guard.ShimProbe(p, exists=exists, is_file=is_file, x_ok=x_ok))
    fake = _FakeProbeRun(lambda argv: pytest.fail("a statically rejected shim was launched"))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    assert shim.verify_shim(path, is_windows=is_windows) == verdict
    assert fake.calls == []
    assert gui_tripwires.fired == []


@SHIM_PATHS
@pytest.mark.parametrize("outcome", list(GATE_OUTCOMES))
def test_the_gate_launches_the_path_itself_once_and_verifies_only_exit_0_with_the_nonce_reply(
        outcome, is_windows, path, statically_valid, monkeypatch, gui_tripwires):
    answer, verdict = GATE_OUTCOMES[outcome]
    fake = _FakeProbeRun(answer)
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    assert shim.verify_shim(path, is_windows=is_windows) == verdict
    [argv] = fake.calls  # one launch: the shim's own path, the probe flag and a fresh nonce; no shell
    assert argv[:2] == [path, shim.PROBE_FLAG]
    assert re.fullmatch(r"[0-9a-f]{32}", argv[2])
    assert gui_tripwires.fired == []


def test_a_probe_that_cannot_be_prepared_is_a_verdict_not_an_exception(
        statically_valid, monkeypatch, gui_tripwires):
    def no_entropy(nbytes=None):
        raise OSError("no random source")

    fake = _FakeProbeRun(lambda argv: pytest.fail("the probe launched without a nonce"))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    monkeypatch.setattr(secrets, "token_hex", no_entropy)
    assert shim.verify_shim(HOST_SHIM_PATH) == shim.GATE_NOT_STARTED
    assert shim.verified_shim_path(HOST_SHIM_PATH) is None
    assert fake.calls == []
    assert gui_tripwires.fired == []


@pytest.mark.parametrize("outcome", list(GATE_OUTCOMES))
def test_only_a_verified_shim_path_is_handed_to_a_seam(outcome, statically_valid, monkeypatch, gui_tripwires):
    # None keeps the guard's SHIM_NOT_SUPPLIED default: no BROWSER/GH_BROWSER write, both paths UNCOVERED
    # (test_gui_opener_guard.py::test_an_unvalidated_shim_is_never_written_and_its_paths_stay_uncovered).
    answer, verdict = GATE_OUTCOMES[outcome]
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", _FakeProbeRun(answer))
    expected = HOST_SHIM_PATH if verdict == shim.GATE_VERIFIED else None
    assert shim.verified_shim_path(HOST_SHIM_PATH) == expected
    assert gui_tripwires.fired == []


def test_negative_control_a_missing_shim_is_not_launched_and_reaches_no_fallback(
        tmp_path, monkeypatch, gui_tripwires):
    fake = _FakeProbeRun(lambda argv: pytest.fail("a missing shim was launched"))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    missing = str(tmp_path / (shim.SHIM_BASENAME + (".exe" if os.name == "nt" else "")))
    assert shim.verified_shim_path(missing) is None
    assert fake.calls == []
    assert gui_tripwires.fired == []


def test_negative_control_a_real_failing_launch_is_not_verified_and_reaches_no_fallback(
        monkeypatch, gui_tripwires):
    # This interpreter stands in for a broken shim: it rejects the probe flag as an unknown option and
    # exits non-zero. The static checks are passed through so the REAL bounded_probe_run launch is what
    # fails, whatever characters this interpreter's path holds; the allowlist admits this one probe.
    monkeypatch.setattr(guard, "assess_shim", lambda probe, *, is_windows: guard.SHIM_OK)
    assert shim.verify_shim(sys.executable) == shim.GATE_NONZERO_EXIT
    assert gui_tripwires.fired == []


# --- seam_shim_path: what both seams pass, verified once per launcher signature ----------------

@pytest.fixture
def seam_launcher(tmp_path, monkeypatch):
    """A real file where this interpreter's launcher would be. It is never executed: every test that
    uses it fakes bounded_probe_run. Static checks pass whatever characters tmp_path holds."""
    launcher = tmp_path / (shim.SHIM_BASENAME + (".exe" if os.name == "nt" else ""))
    launcher.write_bytes(b"stand-in launcher, never executed")
    monkeypatch.setattr(shim, "default_shim_path", lambda: str(launcher))
    monkeypatch.setattr(guard, "assess_shim", lambda probe, *, is_windows: guard.SHIM_OK)
    monkeypatch.setattr(shim, "_SEAM_STATE", {})
    return launcher


def test_without_a_launcher_the_seams_get_none_and_nothing_is_probed_or_cached(tmp_path, monkeypatch, gui_tripwires):
    fake = _FakeProbeRun(lambda argv: pytest.fail("a missing launcher was probed"))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    monkeypatch.setattr(shim, "default_shim_path", lambda: str(tmp_path / "absent" / shim.SHIM_BASENAME))
    monkeypatch.setattr(shim, "_SEAM_STATE", {})
    assert shim.seam_shim_path() is None
    assert shim.seam_shim_path() is None
    assert fake.calls == []
    assert "verdict" not in shim._SEAM_STATE
    assert gui_tripwires.fired == []


def test_a_verdict_is_reused_only_while_the_launcher_file_is_unchanged(seam_launcher, monkeypatch, gui_tripwires):
    fake = _FakeProbeRun(_completed(0, _REPLY))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    assert shim.seam_shim_path() == str(seam_launcher)
    assert shim.seam_shim_path() == str(seam_launcher)
    assert len(fake.calls) == 1  # one probe launch, then the remembered verdict
    seam_launcher.write_bytes(b"a different launcher of another size")
    assert shim.seam_shim_path() == str(seam_launcher)
    assert len(fake.calls) == 2  # a changed file is verified again
    seam_launcher.unlink()
    assert shim.seam_shim_path() is None  # gone after verification: never handed on
    assert len(fake.calls) == 2
    assert gui_tripwires.fired == []


def test_a_launcher_failing_the_gate_is_not_probed_again_until_it_changes(seam_launcher, monkeypatch, gui_tripwires):
    fake = _FakeProbeRun(_completed(1, ""))
    monkeypatch.setattr(_subprocess_compat, "bounded_probe_run", fake)
    assert shim.seam_shim_path() is None
    assert shim.seam_shim_path() is None
    assert len(fake.calls) == 1
    assert gui_tripwires.fired == []


# --- the CPython webbrowser contract the shim's shape relies on -------------------------------

# Captured at import time, before the autouse tests/conftest.py::_neutralize_webbrowser recorder
# replaces the module attribute for every test: the two dispatch tests below pin CPython's own get(),
# not the recorder. get() only constructs a controller; the recorder still owns open/open_new/
# open_new_tab, and fake_popen still fakes subprocess.Popen and os.startfile.
_STDLIB_WEBBROWSER_GET = webbrowser.get


class _ExitedProcess:
    """A child that has already exited with *status*: the quick exit a no-op shim makes."""

    def __init__(self, status: int):
        self.status = status

    def wait(self, timeout=None):
        return self.status

    def poll(self):
        return self.status


@pytest.fixture
def fake_popen(monkeypatch):
    """The real webbrowser controllers run; only Popen is fake, so no process can start."""
    state = SimpleNamespace(spawned=[], status=0, error=None, startfile=[])

    def popen(cmdline, *args, **kwargs):
        state.spawned.append(list(cmdline))
        if state.error is not None:
            raise state.error
        return _ExitedProcess(state.status)

    monkeypatch.setattr(subprocess, "Popen", popen)
    # os.startfile: WindowsDefault's opener; no contract test may reach it.
    monkeypatch.setattr(os, "startfile", lambda *args, **kwargs: state.startfile.append(args), raising=False)
    return state


@pytest.mark.parametrize(("status", "error", "succeeds"), [
    (0, None, True), (1, None, False), (0, FileNotFoundError("shim missing"), False)],
    ids=["exit-0-stops-the-chain", "nonzero-falls-through", "missing-falls-through"])
def test_generic_browser_reports_success_only_for_exit_status_0(status, error, succeeds, fake_popen):
    fake_popen.status, fake_popen.error = status, error
    assert webbrowser.GenericBrowser(HOST_SHIM_PATH).open(URL) is succeeds
    # The URL arrives as ONE argument, so a real open never takes the shim's two-argument probe branch.
    assert fake_popen.spawned == [[HOST_SHIM_PATH, URL]]
    assert fake_popen.startfile == []


def test_background_browser_counts_a_quick_exit_0_as_failure(fake_popen):
    assert webbrowser.BackgroundBrowser(HOST_SHIM_PATH).open(URL) is False
    assert fake_popen.startfile == []


def test_percent_s_entries_are_shell_split_and_percent_s_ampersand_is_a_background_browser(
        monkeypatch, fake_popen):
    monkeypatch.setattr(webbrowser, "_tryorder", [])  # registration counts as done: get() reads no env
    assert type(_STDLIB_WEBBROWSER_GET("/opt/hermes-noop-browser %s &")) is webbrowser.BackgroundBrowser
    mangled = _STDLIB_WEBBROWSER_GET("C:\\hermes\\hermes-noop-browser.exe %s")
    assert type(mangled) is webbrowser.GenericBrowser
    assert mangled.name == "C:hermeshermes-noop-browser.exe"  # POSIX shlex dropped the backslashes
    assert (fake_popen.spawned, fake_popen.startfile) == ([], [])


class _OsView:
    """The real os module, except that ``environ`` is a literal mapping: the process env is never read."""

    def __init__(self, environ: dict[str, str]):
        self.environ = environ

    def __getattr__(self, name):
        return getattr(os, name)


@pytest.fixture
def register_browser_value(monkeypatch):
    """Run webbrowser's own registration against a literal BROWSER value, with nothing on PATH."""
    def register(value: str) -> list[str]:
        monkeypatch.setattr(webbrowser, "os", _OsView({"BROWSER": value}))
        monkeypatch.setattr(webbrowser, "shutil", SimpleNamespace(which=lambda *args, **kwargs: None))
        monkeypatch.setattr(webbrowser, "_tryorder", None)
        monkeypatch.setattr(webbrowser, "_browsers", {})
        webbrowser.register_standard_browsers()
        return list(webbrowser._tryorder)
    return register


def test_a_plain_path_browser_entry_is_tried_first_as_a_waiting_generic_browser(
        register_browser_value, fake_popen):
    order = register_browser_value(HOST_SHIM_PATH)
    assert order[0] == HOST_SHIM_PATH
    controller = _STDLIB_WEBBROWSER_GET(HOST_SHIM_PATH)
    assert type(controller) is webbrowser.GenericBrowser
    assert (controller.name, controller.args) == (HOST_SHIM_PATH, ["%s"])
    assert (fake_popen.spawned, fake_popen.startfile) == ([], [])


@pytest.mark.windows_only
def test_the_real_windows_default_browser_stays_behind_the_shim(register_browser_value, fake_popen):
    order = register_browser_value(HOST_SHIM_PATH)
    assert order.index(HOST_SHIM_PATH) < order.index("windows-default")
    assert (fake_popen.spawned, fake_popen.startfile) == ([], [])
