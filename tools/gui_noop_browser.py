"""No-op browser for guarded child processes: the ``BROWSER`` / ``GH_BROWSER`` target of guard 1.

NO-UNEXPECTED-GUI directive, guard 1 (``tools/gui_opener_guard.py``). Started where a browser would
be, this program opens nothing and spawns nothing; it writes one redacted line to stderr when stderr
is connected, and its exit status is 0. It is not the launch notice (``docs/GUI-LAUNCH-NOTICE-SPEC.md``
is a separate, undelivered requirement) and it carries no session attribution.

WHY A PLAIN PATH THAT EXITS 0 (CPython ``webbrowser``, read on the lane interpreter, 3.11.15)
    A ``BROWSER`` entry is registered as ``GenericBrowser(entry)`` at the FRONT of the try-order, with
    the platform default -- on Windows ``WindowsDefault``, i.e. ``os.startfile`` -- still behind it,
    and ``webbrowser.open()`` stops at the first controller that reports success
    (``register_standard_browsers``, ``open``). ``GenericBrowser.open`` waits and reports success
    only for exit status 0, so any other status, or a failure to start, falls through and a real
    window opens. ``get()`` turns an entry containing ``%s`` into a shell-split command line -- a
    ``BackgroundBrowser`` when its last token is ``&``, which counts a quick exit-0 child as a
    failure -- and ``_synthesize`` copies a registered controller whose name equals the entry's
    basename. Hence: a plain absolute path with no ``%s``, no ``&`` and no whitespace (the guard's
    shim alphabet rejects all three), under a basename no stdlib browser is registered as.

WHY AN .EXE FROM [project.gui-scripts]
    ``webbrowser`` starts the entry with a plain ``Popen``, no shell. On Windows a ``.py`` does not
    start that way (a fall-through), and a ``.cmd``/``.bat`` runs under ``cmd.exe``, which re-parses
    the URL: ``&``, ``|``, ``^`` and ``%`` in a query string become commands. So the shim is the
    launcher the installer generates for :func:`run` from ``pyproject.toml``: a native ``.exe``,
    GUI-subsystem so it never allocates a console window when its caller has none. The .exe exists
    only where an install step generated it, in that interpreter's scripts directory; nothing in this
    module performs one.

EXIT STATUS
    :func:`main` swallows every exception, ``BaseException`` included, and writes with ``os.write``
    so nothing is left buffered. :func:`run` ends with ``os._exit(0)``, so interpreter shutdown
    cannot change the status (a failed stdio flush at exit turns it into 120). Out of reach: a
    launcher or interpreter that fails before :func:`run` starts, a failing import (for example an
    editable install whose source tree lacks this module), a command line too long for the OS, a
    write to a pipe nobody drains (it blocks instead of failing), or external termination. Those
    exit non-zero, hang or fall through, which is why :func:`verify_shim` launches the real ``.exe``
    before its path may go into any child's ``BROWSER``, and why that verdict is only point-in-time.

REDACTION
    The stderr line is assembled only from constants in this module plus an argument count. Each
    argument is mapped to a name in :data:`TARGET_CLASSES` -- a scheme class and a host shape, never
    scheme or host text -- so no character, prefix, suffix, exact length or hash of any argument can
    reach the line. Metadata is bounded, not eliminated: the exact argument count below 1000 and the
    ordered classes of the first three arguments stay visible. The probe branch, reachable only with
    exactly two arguments, echoes its caller's 32-hex nonce to stdout. The line is a diagnostic, not a
    notice, and it is lost when stderr is not connected.

OWNER OPT-IN -- INTENDED COMPOSITION, NOT DELIVERED
    There is no allow mode: the shim reads no grant, flag, environment variable or file, so nothing a
    child, a web page or a config can set makes it open anything. The intended path for an owner's
    same-turn request: guard 2 (``tools/gui_open_request.py``) decides it, and a caller performs the
    granted open outside every child's ``BROWSER`` path -- an in-process open of exactly the granted
    target (guard 1 never reaches the Hermes process) or an approval-gated direct launcher, neither of
    which consults ``BROWSER`` -- so a grant never needs guard 1 switched off
    (``gui_open_request.py:33-36``). No such caller exists yet: guard 2 has no production consumer. A
    child command that opens ``$BROWSER`` itself (``python -m webbrowser``; ``gh browse`` too, if gh
    accepts the shim, which is unverified) stays suppressed by this shim even when the owner asked
    for that open; the authorized open has to be dispatched by the caller instead. Both seams now
    consult :func:`seam_shim_path`: wherever the launcher verifies, that suppression applies; where it
    does not (today's shared development venv), child behaviour is unchanged. The wiring grants
    nothing and reads no grant -- it can only ever suppress.
"""

import os
import sys

# The [project.gui-scripts] name in pyproject.toml. No CPython webbrowser registers a browser under
# it, so _synthesize never swaps in a registered controller (on Windows, a BackgroundBrowser).
SHIM_BASENAME = "hermes-noop-browser"
PROBE_FLAG = "--hermes-noop-browser-probe"
PROBE_REPLY = "hermes-noop-browser-probe-ok"
PROBE_TIMEOUT_S = 15.0  # a cold interpreter start under on-access antivirus scanning takes seconds

GATE_VERIFIED = "verified"
GATE_NOT_STARTED = "probe-not-started"
GATE_NO_RESULT = "timed-out-or-unreadable"
GATE_NONZERO_EXIT = "nonzero-exit"
GATE_BAD_REPLY = "wrong-probe-reply"

_LOG_PREFIX = "hermes-noop-browser: browser open suppressed, target redacted:"
_MAX_CLASSIFIED = 3
_NONCE_CHARS = frozenset("0123456789abcdef")
_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_SCHEME_CHARS = _LETTERS | frozenset("0123456789+.-")
_SCHEMES = {"http": "http", "https": "https", "ftp": "ftp", "file": "file-url", "mailto": "mailto",
            "about": "about", "data": "data-url", "javascript": "javascript-url"}
_HOSTED = ("http", "https", "ftp")
_HOSTS = ("loopback", "ipv4-literal", "ipv6-literal", "dns-name", "no-host")
TARGET_CLASSES = frozenset(
    ["empty", "text", "network-path", "windows-path", "posix-path", "other-scheme"]
    + [kind for kind in _SCHEMES.values() if kind not in _HOSTED]
    + [f"{kind}/{host}" for kind in _HOSTED for host in _HOSTS])


def target_class(target: str) -> str:
    """The redacted class of one argument. Every return is a constant from :data:`TARGET_CLASSES`."""
    text = target.strip()
    if not text:
        return "empty"
    if text[:2] in ("\\\\", "//"):
        return "network-path"
    if len(text) > 2 and text[0] in _LETTERS and text[1] == ":" and text[2] in "\\/":
        return "windows-path"
    if text[0] == "/":
        return "posix-path"
    scheme, colon, rest = text.partition(":")
    if not colon or not scheme or scheme[0] not in _LETTERS or not _SCHEME_CHARS.issuperset(scheme):
        return "text"
    kind = _SCHEMES.get(scheme.lower(), "other-scheme")
    return f"{kind}/{_host_class(rest)}" if kind in _HOSTED else kind


def _host_class(rest: str) -> str:
    if not rest.startswith("//"):
        return "no-host"
    authority = rest[2:]
    for stop in "/\\?#":
        authority = authority.partition(stop)[0]
    host = authority.rpartition("@")[2].lower()  # userinfo is dropped unread
    if host.startswith("["):
        return "loopback" if host.startswith("[::1]") else "ipv6-literal"
    host = host.partition(":")[0]
    numeric = bool(host) and all(char in "0123456789." for char in host)
    if host == "localhost" or host.endswith(".localhost") or (numeric and host.startswith("127.")):
        return "loopback"
    if numeric:
        return "ipv4-literal"
    return "dns-name" if host else "no-host"


def redacted_line(args: list[str]) -> str:
    """The one stderr line: constants and an argument count only (see REDACTION above)."""
    classes = [target_class(arg) for arg in args[:_MAX_CLASSIFIED]]
    if len(args) > _MAX_CLASSIFIED:
        classes.append("more")
    count = str(len(args)) if len(args) < 1000 else "1000+"
    return f"{_LOG_PREFIX} count={count} classes={','.join(classes) or 'none'}\n"


def main(argv: list[str] | None = None) -> int:
    """Open nothing; answer the gate's probe or write the redacted line; return 0 -- always."""
    try:
        args = sys.argv[1:] if argv is None else list(argv)
        if len(args) == 2 and args[0] == PROBE_FLAG:
            # webbrowser's GenericBrowser passes exactly one argument, so its opens never take this
            # branch; gh's argument shape is unverified, like all GH_BROWSER compatibility.
            if len(args[1]) == 32 and _NONCE_CHARS.issuperset(args[1]):
                os.write(1, f"{PROBE_REPLY} {args[1]}\n".encode("ascii"))
        else:
            os.write(2, redacted_line(args).encode("ascii"))
    except BaseException:  # nothing may change the status: non-zero falls through to a real browser
        pass
    return 0


def run() -> None:
    """Entry point of the generated launcher."""
    try:
        main()
    finally:
        os._exit(0)  # skip interpreter shutdown: no atexit hook or failed flush can change the status


def default_shim_path() -> str:
    """Where the installer writes the launcher: this interpreter's scripts directory. Fixed in code,
    never read from config or ``.env`` (``gui_opener_guard.py:254-257``)."""
    import sysconfig

    return os.path.join(sysconfig.get_path("scripts"), SHIM_BASENAME + (".exe" if os.name == "nt" else ""))


def verify_shim(path: str, *, is_windows: bool | None = None) -> str:
    """``GATE_VERIFIED`` or the first failed check: the existence AND launchability gate that must
    pass before *path* goes into any child's ``BROWSER``.

    Existence first, by the guard's own static checks (``assess_shim``: shim alphabet, absolute,
    exists, regular file, ``.exe`` on Windows or the execute bit elsewhere). Nothing is launched
    unless all of them pass. Then ONE launch of *path* itself with :data:`PROBE_FLAG` and a fresh
    nonce, through ``bounded_probe_run`` (no shell, hidden console, bounded wait, tree-kill on
    timeout). Verified only on exit 0 AND a reply carrying that nonce. The nonce ties the reply to
    this launch; it does not authenticate who owns the file or prove that the program is harmless.

    The verdict is point-in-time AND context-specific. The probe runs with this process's inherited
    environment and working directory, not a sanitized child's, and a shim or interpreter changed
    afterwards falls through again. The probe executes the file at *path* once, so *path* must be the
    Hermes-owned launcher (:func:`default_shim_path`)."""
    from tools.gui_opener_guard import SHIM_OK, assess_shim, probe_shim

    windows = os.name == "nt" if is_windows is None else is_windows
    static = assess_shim(probe_shim(path), is_windows=windows)
    if static != SHIM_OK:
        return static
    try:
        import secrets

        from hermes_cli._subprocess_compat import bounded_probe_run

        nonce = secrets.token_hex(16)
        result = bounded_probe_run([path, PROBE_FLAG, nonce], timeout=PROBE_TIMEOUT_S,
                                   raise_on_spawn_failure=True)
    except Exception:  # the probe never started (its runner, its nonce or the spawn failed): a verdict
        return GATE_NOT_STARTED
    if result is None:
        return GATE_NO_RESULT
    if result.returncode != 0:
        return GATE_NONZERO_EXIT
    return GATE_VERIFIED if (result.stdout or "").strip() == f"{PROBE_REPLY} {nonce}" else GATE_BAD_REPLY


def verified_shim_path(path: str | None = None) -> str | None:
    """The only value a seam may pass as ``guarded_child_env(shim_path=...)``: *path* (default
    :func:`default_shim_path`) when :func:`verify_shim` returns ``GATE_VERIFIED``, else None. None
    keeps the guard's ``SHIM_NOT_SUPPLIED`` default -- ``BROWSER``/``GH_BROWSER`` untouched,
    python-webbrowser and gh reported UNCOVERED. Each call launches a process, so the seams reach this
    only through :func:`seam_shim_path`, which remembers the verdict per launcher signature."""
    candidate = path or default_shim_path()
    return candidate if verify_shim(candidate) == GATE_VERIFIED else None


# One lock and at most one remembered verdict, shared by both seams. The launcher path comes from this
# interpreter's scripts directory, never from a profile, so the verdict is process-wide by nature.
_SEAM_STATE: dict = {}


def seam_shim_path() -> str | None:
    """What both seams pass as ``guarded_child_env(shim_path=...)``: ``tools/environments/local.py::
    _make_run_env`` and ``tools/process_registry.py::ProcessRegistry._spawn_env``.

    Resolution: :func:`default_shim_path` -- the launcher in the scripts directory of the RUNNING
    interpreter, exactly where the installer writes ``[project.gui-scripts]``. Nothing comes from
    ``.env``, ``os.environ`` or config. Without a launcher there (today's shared development venv)
    this returns None after one failed ``os.stat``: no probe, no launch, and both seams stay as
    fail-open as before for ``BROWSER``/``GH_BROWSER``.

    Caching: an existing launcher goes through :func:`verified_shim_path` once per file signature (the
    launcher's path, device, file id, size and mtime, plus this module's size and mtime). That is the
    only route by which these two seams obtain a path; ``guarded_child_env`` itself accepts any
    ``shim_path`` and re-checks it statically, not by probe. A change to any signature field
    re-verifies, and otherwise the remembered verdict, positive or negative, is reused. A change that
    leaves every field equal -- an in-place edit keeping the size, with the mtime unchanged, restored
    or hidden by timestamp resolution -- is not detected. The signature is taken under the lock, so a
    reused verdict matches the file as stat-ed for this call. A launcher observed missing is never
    cached or handed on, and the guard stats the path again before it writes ``BROWSER``. Not
    detected: a launcher deleted or replaced after those stats and before a child runs it (the
    check-then-use window every probe has), a launcher whose file is unchanged but whose interpreter
    or dependencies broke, and a child whose own environment breaks that interpreter's startup. In
    those cases the shim fails in that child, and that child's open falls through to the real browser.

    Waiting: terminal commands do not each pay a probe launch, but some do wait. The first call per
    signature blocks while its probe runs (bounded by :data:`PROBE_TIMEOUT_S` plus cleanup), and
    callers arriving meanwhile wait for that one probe instead of starting their own."""
    lock = _SEAM_STATE.get("lock")
    if lock is None:
        import threading  # here, not at module level: the shim program itself never needs it

        lock = _SEAM_STATE.setdefault("lock", threading.Lock())  # once; racing first callers share it
    path = default_shim_path()
    with lock:
        try:
            launcher, module = os.stat(path), os.stat(__file__)
        except OSError:
            return None
        signature = (path, launcher.st_dev, launcher.st_ino, launcher.st_size, launcher.st_mtime_ns,
                     module.st_size, module.st_mtime_ns)
        cached = _SEAM_STATE.get("verdict")
        if cached is None or cached[0] != signature:
            cached = _SEAM_STATE["verdict"] = (signature, verified_shim_path(path))
        return cached[1]


if __name__ == "__main__":
    run()
