"""GUI-opener guard 1: environment-level opener suppression for child processes.

Item 1 of the NO-UNEXPECTED-GUI directive (triad control artifact, stamp 20261127T140427Z):
no browser, app, file viewer or GUI window may open on the owner's machine unless the owner
asked for that exact action in that turn. Net-new local work, not an upstream backport:
upstream has no central env-level opener guard (directive section 5).

SCOPE -- A REDUCTION, NOT A SANDBOX (directive 6.5)
    Env suppression reduces *accidental* opener paths in child processes. It does NOT stop a
    direct executable invocation -- ``start``, ``explorer.exe``, ``cmd /c start``,
    ``rundll32 url.dll,...``, PowerShell ``Start-Process``, a bare ``.exe`` launch. Those stay
    tier-2 risk, governed by agent discipline plus approval (guard 2,
    ``tools/gui_open_request.py``), never by env. Nor does it reach ``webbrowser`` calls made
    inside the Hermes process itself: it only shapes the mapping handed to a child.

WHAT A GUARDED MAPPING CARRIES (always a NEW mapping; the input is never mutated)
    ``npm_config_browser=false``: npm's ``lib/utils/open-url.js`` reads
        ``npm.config.get('browser')`` and, when it is ``false``, prints the URL and returns
        BEFORE ANY SPAWN; ``npm help`` routes through the same ``openUrl`` (directive 6.1).
    ``help.format=man``, APPENDED as a ``GIT_CONFIG_KEY_n``/``GIT_CONFIG_VALUE_n`` pair above
        the inherited ``GIT_CONFIG_COUNT``. Inherited pairs are preserved, never overwritten
        (directive 6.4). With no ``man`` binary (this host), ``git help <x>`` and
        ``git <cmd> --help`` then fail as a text error: safe-fail, no window (directive 6.2).
    ``BROWSER`` / ``GH_BROWSER``: ONLY for a caller-supplied shim that passes
        :func:`assess_shim` -- see the hazard below.

LOAD-BEARING HAZARD -- BROWSER SHIM FALL-THROUGH (directive 6.3)
    Python's ``webbrowser`` tries ``BROWSER`` (an ``os.pathsep``-separated list) AHEAD of the
    platform defaults, and the Windows default (``WindowsDefault``, i.e. ``os.startfile``)
    REMAINS in the try-order behind it; ``webbrowser.open()`` returns on the first controller
    that reports success. A shim that exists and exits 0 stops the chain. A shim that is
    MISSING, NON-EXECUTABLE or EXITS NON-ZERO FALLS THROUGH TO THE REAL DEFAULT BROWSER AND A
    WINDOW OPENS. Shim correctness is load-bearing, not belt-and-braces, so here:
      * no shim -> ``BROWSER``/``GH_BROWSER`` stay exactly as inherited and the
        python-webbrowser and gh paths are reported ``UNCOVERED``, never silently "fine";
      * a shim failing any check is REJECTED and neither variable is written: an
        unresolvable ``BROWSER`` entry is a fall-through, not a guard;
      * sentinels (``none``, ``false``, ``true``, ``0``) are never written: ``webbrowser``
        treats them as command names that resolve -- or not -- depending on PATH;
      * the shim is never executed here, so exit-0 is NOT validated, and the probe is
        point-in-time: a shim removed after probing falls through.
    Unverified: import-vs-first-call timing of ``BROWSER`` registration on this interpreter
    (it matters only when ``os.environ`` is mutated in-process, never for a child started
    with a guarded mapping); whether ``GH_BROWSER`` survives Windows path quoting / handler
    rejection in ``gh`` (both directive 6.3); and whether a console-subsystem shim started by
    a process without a console flashes a new console window (build the shim GUI-subsystem).

LOG LINES -- WHAT THIS CAN AND CANNOT PRODUCE (directive 6.1, 6.2)
    npm: npm returns BEFORE spawning, so the suppressed URL never reaches a
        ``BROWSER``/``GH_BROWSER`` shim and NO SHIM LOG LINE IS PRODUCED FOR NPM. The
        suppression is silent by design; logging it would need wrapper-side instrumentation.
    git help: the web/html path produces NO URL AND NO LOG LINE reachable by env settings, so
        this guard cannot claim coverage of it beyond the reroute; observing it would need
        guard-side instrumentation. ``help.format`` is unset on this host, so git's compiled-in
        default governs, and that default was NOT confirmed by execution (``git help`` is the
        embargoed command). ``help.format=man`` with no ``man`` binary fails as a text error
        (safe-fail, no window); ``info`` is a terminal program, not a GUI, and is absent here.
    Hence "all four opener paths produce a log line" is NOT achievable from env settings
    alone, and nothing here claims it. Only shim-routed paths (python ``webbrowser``; ``gh``,
    unverified) can ever yield a log line, and the shim -- not this module -- would write it.

DELIBERATELY NOT SET
    ``GIT_MAN_VIEWER``: not verified against git's official option list (directive 6.2), so
    it is needs-verification, not a guard. ``man.viewer`` is multi-valued: an appended value
    cannot reset an inherited GUI viewer (konqueror, woman/emacs), so none is attempted.

PRESENCE-ONLY DIAGNOSTICS
    Nothing here prints, logs or reports an env value, inherited or written, and
    :class:`GuardResult` keeps its mapping out of ``repr``. Inherited ``GIT_CONFIG_VALUE_n``
    can carry credentials (``hermes_cli/git_credentials.py`` appends an ``Authorization``
    extraheader through exactly this channel).
"""

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace

NPM_BROWSER_KEY = "npm_config_browser"
NPM_VIEWER_KEY = "npm_config_viewer"
GIT_COUNT_KEY = "GIT_CONFIG_COUNT"
GIT_PARAMETERS_KEY = "GIT_CONFIG_PARAMETERS"
BROWSER_KEY = "BROWSER"
GH_BROWSER_KEY = "GH_BROWSER"

# help.format is single-valued and later command-scope pairs override earlier ones, so a pair
# appended ABOVE every inherited pair wins over an inherited help.format.
GUARD_GIT_PAIRS: tuple[tuple[str, str], ...] = (("help.format", "man"),)

SHIM_OK = "ok"
SHIM_NOT_SUPPLIED = "not-supplied"
SHIM_UNSAFE_CHARS = "unsafe-characters"
SHIM_NOT_ABSOLUTE = "not-absolute"
SHIM_MISSING = "missing"
SHIM_NOT_FILE = "not-a-regular-file"
SHIM_NOT_EXECUTABLE = "not-executable"

GIT_APPENDED = "appended"
GIT_ALREADY_EFFECTIVE = "already-effective"
GIT_SKIPPED_MALFORMED = "skipped-malformed-inherited-count"
GIT_SKIPPED_AMBIGUOUS = "skipped-ambiguous-inherited-count"
GIT_SKIPPED_SLOT_TAKEN = "skipped-append-slot-occupied"

# Coverage per opener path, each code naming its log-line limit (see the module docstring).
COVERED_SILENT = "suppressed-silent-no-log-line"
COVERED_REROUTED = "rerouted-to-man-no-url-no-log-line"
COVERED_SHIM = "shim-routed-log-line-only-if-the-shim-writes-one"
COVERED_SHIM_UNVERIFIED = "shim-routed-unverified"
UNCOVERED = "uncovered"
NOT_COVERED_TIER2 = "not-covered-tier2-direct-launch"
NOT_COVERED_IN_PROCESS = "not-covered-in-process"

NOTE_GIT_PARAMETERS = "git-config-parameters-present-git-c-overrides-env-pairs"
NOTE_GIT_INCOMPLETE = "inherited-git-pairs-incomplete-git-errors-before-ours-apply"
NOTE_NPM_VIEWER = "npm-viewer-inherited-npm-help-may-bypass-open-url"
NOTE_BROWSER_KEPT = "inherited-browser-kept-unguarded"

_INT_MAX = 2**31 - 1  # git refuses a GIT_CONFIG_COUNT above INT_MAX
_ASCII_DIGITS = re.compile(r"[0-9]+")  # not str.isdigit(): it accepts digits strtoul() rejects
# Canonical decimal index, at most 10 digits: git names pairs with %d, so KEY_01 is not pair 1.
_PAIR_NAME = re.compile(r"GIT_CONFIG_(KEY|VALUE)_(0|[1-9][0-9]{0,9})")
_WIN_DRIVE_ABS = re.compile(r"[A-Za-z]:[\\/]")
# Shim paths outside these alphabets are rejected, not quoted-and-hoped: no whitespace, quotes,
# "%", shell metacharacters or BROWSER list separators (";" on Windows, ":" on POSIX).
# Load-bearing, not incidental (CPython webbrowser; see tools/gui_noop_browser.py): without "%s",
# "&" or whitespace a BROWSER entry stays a plain GenericBrowser, which waits and treats exit 0 as
# success. get() shell-splits an entry holding "%s" (POSIX shlex drops Windows backslashes) and makes
# "%s ... &" a BackgroundBrowser (a quick exit-0 child reads as failure); _synthesize keys on the
# first whitespace token. Each of those falls through to the real browser. Do not widen.
_SHIM_CHARS_WINDOWS = re.compile(r"[A-Za-z0-9_.+~:/\\-]+")
_SHIM_CHARS_POSIX = re.compile(r"[A-Za-z0-9_.+~/-]+")
_PRESENCE_NAMES = (BROWSER_KEY, GH_BROWSER_KEY, NPM_BROWSER_KEY, NPM_VIEWER_KEY,
                   GIT_COUNT_KEY, GIT_PARAMETERS_KEY)


@dataclass(frozen=True)
class ShimProbe:
    """Filesystem facts about a candidate shim, gathered by :func:`probe_shim` -- never by the
    pure core. ``x_ok`` is ``os.access(path, os.X_OK)``, which means nothing on Windows;
    :func:`assess_shim` applies a suffix rule there instead."""

    path: str
    exists: bool
    is_file: bool
    x_ok: bool


@dataclass(frozen=True)
class GuardResult:
    """One guard pass. ``env`` is kept out of ``repr`` and comparison so logging a result can
    never dump an environment; every other field holds names and status codes only."""

    env: dict[str, str] = field(repr=False, compare=False)
    written: tuple[str, ...]
    git: str
    shim: str
    coverage: tuple[tuple[str, str], ...]
    notes: tuple[str, ...]
    inherited: tuple[tuple[str, str], ...]


def suppress_openers(env: Mapping[str, str], *, shim: ShimProbe | None = None,
                     is_windows: bool | None = None) -> GuardResult:
    """*env* plus opener suppression, as a NEW full mapping in ``.env``. Pass the environment
    the child will actually see -- base and overlays already merged -- because the
    ``GIT_CONFIG_COUNT`` append is exact only against that merged view."""
    result = suppression_delta(env, shim=shim, is_windows=is_windows)
    guarded = dict(env)
    guarded.update(result.env)
    return replace(result, env=guarded)


def suppression_delta(env: Mapping[str, str], *, shim: ShimProbe | None = None,
                      is_windows: bool | None = None) -> GuardResult:
    """Only the keys to write (in ``.env``) for a child of *env* to get opener suppression --
    for overlay seams whose overlay is merged onto a base later; pass the merged view as
    *env*. Every existing case-spelling of a written key is overwritten and nothing is
    deleted, so that later merge cannot leave a disagreeing spelling behind. Pure: reads only
    its arguments (plus ``os.name`` when *is_windows* is None)."""
    windows = _windows(is_windows)
    delta: dict[str, str] = {}
    notes: list[str] = []
    # npm is assumed to read npm_config_* case-insensitively (NOT verified in this pass), so
    # every spelling is set on every platform; that is harmless if it does not.
    _write(delta, env, NPM_BROWSER_KEY, "false", fold=True)
    if _spellings(env, NPM_VIEWER_KEY, fold=True):
        notes.append(NOTE_NPM_VIEWER)
    git = _append_git_pairs(delta, env, windows, notes)
    if _spellings(env, GIT_PARAMETERS_KEY, fold=windows):
        notes.append(NOTE_GIT_PARAMETERS)
    verdict = assess_shim(shim, is_windows=windows)
    if verdict == SHIM_OK:
        _write(delta, env, BROWSER_KEY, shim.path, fold=windows)
        # gh is assumed to split GH_BROWSER shell-style, which eats backslashes; Windows takes
        # forward slashes. Unverified (directive 6.3), hence COVERED_SHIM_UNVERIFIED below.
        _write(delta, env, GH_BROWSER_KEY, shim.path.replace("\\", "/"), fold=windows)
    elif any(_spellings(env, name, fold=windows) for name in (BROWSER_KEY, GH_BROWSER_KEY)):
        notes.append(NOTE_BROWSER_KEPT)
    shimmed = verdict == SHIM_OK
    rerouted = git in (GIT_APPENDED, GIT_ALREADY_EFFECTIVE)
    coverage = (
        ("npm-open-url", COVERED_SILENT),
        ("git-help", COVERED_REROUTED if rerouted else UNCOVERED),
        ("python-webbrowser", COVERED_SHIM if shimmed else UNCOVERED),
        ("gh-browser", COVERED_SHIM_UNVERIFIED if shimmed else UNCOVERED),
        ("direct-launch", NOT_COVERED_TIER2),
        ("in-process-webbrowser", NOT_COVERED_IN_PROCESS),
    )
    inherited = tuple(presence(env, _PRESENCE_NAMES, is_windows=windows).items())
    return GuardResult(env=delta, written=tuple(sorted(delta)), git=git, shim=verdict,
                       coverage=coverage, notes=tuple(notes), inherited=inherited)


def assess_shim(probe: ShimProbe | None, *, is_windows: bool) -> str:
    """``SHIM_OK`` or the first failed check. OK means the shim can be *started* from any child
    cwd; whether it then exits 0 is unknowable without running it, which this never does."""
    if probe is None:
        return SHIM_NOT_SUPPLIED
    path = probe.path
    if not (_SHIM_CHARS_WINDOWS if is_windows else _SHIM_CHARS_POSIX).fullmatch(path):
        return SHIM_UNSAFE_CHARS
    # Drive- or root-absolute only: a relative path resolves against the child's cwd and a UNC
    # path against the network; either can vanish, and vanishing is a fall-through.
    if not (_WIN_DRIVE_ABS.match(path) if is_windows else path.startswith("/")):
        return SHIM_NOT_ABSOLUTE
    if is_windows and path.count(":") != 1:  # the drive colon only: no alternate data streams
        return SHIM_UNSAFE_CHARS
    if not probe.exists:
        return SHIM_MISSING
    if not probe.is_file:
        return SHIM_NOT_FILE
    # webbrowser starts a BROWSER entry with a plain Popen, no shell: on Windows only an .exe
    # starts reliably that way; elsewhere the execute bit decides.
    startable = path.lower().endswith(".exe") if is_windows else probe.x_ok
    return SHIM_OK if startable else SHIM_NOT_EXECUTABLE


def probe_shim(path: str) -> ShimProbe:
    """Stat *path* for :func:`assess_shim`. Reads the filesystem; executes nothing."""
    return ShimProbe(path=path, exists=os.path.exists(path), is_file=os.path.isfile(path),
                     x_ok=os.access(path, os.X_OK))


def presence(env: Mapping[str, str], names: Iterable[str], *,
             is_windows: bool | None = None) -> dict[str, str]:
    """``name -> "SET" | "UNSET"``: the only diagnostic shape this module produces."""
    windows = _windows(is_windows)
    return {name: "SET" if _spellings(env, name, fold=windows or name.startswith("npm_config_"))
            else "UNSET" for name in names}


def guarded_child_env(base: Mapping[str, str] | None = None, *,
                      shim_path: str | None = None) -> dict[str, str]:
    """Convenience over :func:`suppress_openers`; *base* defaults to ``os.environ``. A
    *shim_path* must be a Hermes-owned executable fixed in code, never read from a writable
    ``.env``: ``BROWSER`` and the ``GIT_CONFIG_`` family sit on that writer's denylist as
    execution / config-injection names (``hermes_cli/config.py:270-309``)."""
    probe = probe_shim(shim_path) if shim_path else None
    return suppress_openers(os.environ if base is None else base, shim=probe).env


def guarded_overlay(overlay: Mapping[str, str] | None, *, base: Mapping[str, str] | None = None,
                    shim_path: str | None = None) -> dict[str, str]:
    """For overlay seams: a NEW overlay = *overlay* + the delta computed against
    ``base | overlay`` (*base* defaults to ``os.environ``). Computing it against the overlay
    alone would miss an inherited ``GIT_CONFIG_COUNT`` and overwrite its pairs. *overlay* is
    never mutated: at ``_spawn()`` it is ``LocalEnvironment.env``, reused by later commands."""
    layer = dict(overlay or {})
    effective = dict(os.environ if base is None else base)
    effective.update(layer)
    probe = probe_shim(shim_path) if shim_path else None
    layer.update(suppression_delta(effective, shim=probe).env)
    return layer


def _windows(is_windows: bool | None) -> bool:
    return os.name == "nt" if is_windows is None else is_windows


def _spellings(env: Mapping[str, str], name: str, *, fold: bool) -> tuple[str, ...]:
    """Keys in *env* that the child resolves as *name*: exact on POSIX, case-insensitive where
    the env block is (Windows; same rule as ``hermes_cli/config.py:312-316``)."""
    if not fold:
        return (name,) if name in env else ()
    upper = name.upper()
    return tuple(key for key in env if key.upper() == upper)


def _read(env: Mapping[str, str], name: str, *, fold: bool) -> tuple[bool, str | None]:
    """``(ambiguous, value)``: ambiguous when case-spellings disagree, because which one the
    child then sees is undefined. Values stay in memory; nothing reports them."""
    values = {env[key] for key in _spellings(env, name, fold=fold)}
    if len(values) > 1:
        return True, None
    return False, next(iter(values), None)


def _write(delta: dict[str, str], env: Mapping[str, str], name: str, value: str, *,
           fold: bool) -> None:
    # Overwrite EVERY existing spelling instead of delete-and-re-add: an overlay seam cannot
    # delete keys from the base it is merged onto later, but it can make all spellings agree.
    for key in _spellings(env, name, fold=fold) or (name,):
        delta[key] = value


def _parse_count(raw: str | None) -> int | None:
    """Inherited ``GIT_CONFIG_COUNT`` as an int, or None when malformed. Unset and empty are 0
    (git-config(1) documents an empty count as 0; not confirmed by execution here)."""
    if not raw:
        return 0
    if not _ASCII_DIGITS.fullmatch(raw):
        return None
    digits = raw.lstrip("0")
    if len(digits) > len(str(_INT_MAX)):  # bound before int(): never hit int()'s digit limit
        return None
    count = int(digits or "0")
    return count if count <= _INT_MAX else None


def _inherited_pairs(env: Mapping[str, str], *,
                     fold: bool) -> tuple[dict[int, str | None], dict[int, str | None]]:
    """Index -> value for each ``GIT_CONFIG_KEY_n`` / ``GIT_CONFIG_VALUE_n`` present, in one
    pass over *env* so an absurd inherited count cannot drive a loop. None marks disagreeing
    case-spellings: present, but unreadable."""
    found: dict[str, dict[int, set[str]]] = {"KEY": {}, "VALUE": {}}
    for name, value in env.items():
        match = _PAIR_NAME.fullmatch(name.upper() if fold else name)
        if match:
            found[match.group(1)].setdefault(int(match.group(2)), set()).add(value)

    def collapse(table: dict[int, set[str]]) -> dict[int, str | None]:
        return {index: next(iter(seen)) if len(seen) == 1 else None
                for index, seen in table.items()}

    return collapse(found["KEY"]), collapse(found["VALUE"])


def _append_git_pairs(delta: dict[str, str], env: Mapping[str, str], windows: bool,
                      notes: list[str]) -> str:
    ambiguous, raw = _read(env, GIT_COUNT_KEY, fold=windows)
    if ambiguous:
        return GIT_SKIPPED_AMBIGUOUS
    count = _parse_count(raw)
    if count is None:
        # Not repaired: rewriting a count git itself rejects would either discard the inherited
        # pairs or activate pairs the parent never applied. Left exactly as inherited.
        return GIT_SKIPPED_MALFORMED
    keys, values = _inherited_pairs(env, fold=windows)
    # count <= len(keys) first: it also bounds range(count) by the size of env.
    complete = count <= len(keys) and all(
        keys.get(i) is not None and values.get(i) is not None for i in range(count))
    effective: dict[str, str] = {}
    if complete:
        for i in range(count):  # a later pair overrides an earlier one for a single-valued key
            effective[keys[i].lower()] = values[i]
    else:
        notes.append(NOTE_GIT_INCOMPLETE)
    todo = [(key, value) for key, value in GUARD_GIT_PAIRS if effective.get(key.lower()) != value]
    if not todo:
        return GIT_ALREADY_EFFECTIVE
    if count + len(todo) > _INT_MAX:
        return GIT_SKIPPED_MALFORMED
    slots = range(count, count + len(todo))
    if any(i in keys or i in values for i in slots):
        return GIT_SKIPPED_SLOT_TAKEN  # never overwrite: orphan pairs sit where ours would go
    for i, (key, value) in zip(slots, todo):
        delta[f"GIT_CONFIG_KEY_{i}"] = key
        delta[f"GIT_CONFIG_VALUE_{i}"] = value
    _write(delta, env, GIT_COUNT_KEY, str(count + len(todo)), fold=windows)
    return GIT_APPENDED
