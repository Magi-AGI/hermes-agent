"""Guard 1 of the NO-UNEXPECTED-GUI directive: env-level opener suppression.

Covers ``tools/gui_opener_guard.py`` with literal mappings only: no test reads or mutates the
process environment, executes a shim, spawns a process or opens anything -- the guard only
builds mappings. The host platform is passed as data (``is_windows=``), never faked.
"""

import pytest

from tools import gui_opener_guard as guard
from tools.gui_opener_guard import ShimProbe, suppress_openers, suppression_delta

# Stands in for a credential an inherited GIT_CONFIG_VALUE_n can carry; it must never surface.
SENTINEL = "sentinel-not-a-real-secret-7f3a"
BOTH_PLATFORMS = pytest.mark.parametrize("is_windows", [True, False], ids=["windows", "posix"])


def _git_pairs(env: dict) -> list[tuple[str, str]]:
    """The (key, value) pairs git applies from *env*, in index order."""
    return [(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
            for i in range(int(env["GIT_CONFIG_COUNT"]))]


@BOTH_PLATFORMS
def test_returns_a_new_mapping_and_never_mutates_the_input(is_windows):
    inherited = {"PATH": "/usr/bin", "GIT_CONFIG_COUNT": "1",
                 "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat"}
    snapshot = dict(inherited)
    result = suppress_openers(inherited, is_windows=is_windows)
    assert inherited == snapshot
    assert result.env is not inherited
    assert result.env["PATH"] == "/usr/bin"


@BOTH_PLATFORMS
def test_npm_browser_is_false_on_every_case_spelling(is_windows):
    inherited = {"NPM_CONFIG_BROWSER": "chrome", "npm_config_browser": "firefox"}
    env = suppress_openers(inherited, is_windows=is_windows).env
    assert {k: v for k, v in env.items() if k.lower() == "npm_config_browser"} == {
        "NPM_CONFIG_BROWSER": "false", "npm_config_browser": "false"}
    assert suppress_openers({}, is_windows=is_windows).env["npm_config_browser"] == "false"


@BOTH_PLATFORMS
def test_help_format_pair_is_appended_above_inherited_pairs(is_windows):
    inherited = {"GIT_CONFIG_COUNT": "2",
                 "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat",
                 "GIT_CONFIG_KEY_1": "http.https://example.com/.extraheader", "GIT_CONFIG_VALUE_1": SENTINEL}
    result = suppress_openers(inherited, is_windows=is_windows)
    assert result.git == guard.GIT_APPENDED
    assert _git_pairs(result.env) == [("core.pager", "cat"),
                                      ("http.https://example.com/.extraheader", SENTINEL),
                                      ("help.format", "man")]


@pytest.mark.parametrize("inherited", [{}, {"GIT_CONFIG_COUNT": ""}], ids=["unset", "empty"])
def test_unset_or_empty_count_starts_at_index_zero(inherited):
    assert _git_pairs(suppress_openers(inherited, is_windows=False).env) == [("help.format", "man")]


@pytest.mark.parametrize("raw", ["2x", "-1", " 2", "\uff12", "9" * 5000, "2147483648"],
                         ids=["suffix", "negative", "leading-space", "fullwidth-digit", "5000-digits",
                              "above-int-max"])
def test_malformed_inherited_count_leaves_every_git_variable_untouched(raw):
    inherited = {"GIT_CONFIG_COUNT": raw, "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat"}
    result = suppression_delta(inherited, is_windows=False)
    assert result.git == guard.GIT_SKIPPED_MALFORMED
    assert not [k for k in result.env if k.upper().startswith("GIT_CONFIG")]


def test_an_occupied_append_slot_is_never_overwritten():
    inherited = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat",
                 "GIT_CONFIG_KEY_1": "orphan.key"}
    result = suppression_delta(inherited, is_windows=False)
    assert result.git == guard.GIT_SKIPPED_SLOT_TAKEN
    assert not [k for k in result.env if k.upper().startswith("GIT_CONFIG")]


def test_reapplying_the_guard_does_not_append_a_second_pair():
    once = suppress_openers({}, is_windows=False).env
    twice = suppress_openers(once, is_windows=False)
    assert twice.git == guard.GIT_ALREADY_EFFECTIVE
    assert _git_pairs(twice.env) == [("help.format", "man")]


def test_an_inherited_help_format_is_overridden_by_the_later_appended_pair():
    inherited = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "help.format", "GIT_CONFIG_VALUE_0": "html"}
    assert _git_pairs(suppress_openers(inherited, is_windows=False).env) == [
        ("help.format", "html"), ("help.format", "man")]


@pytest.mark.parametrize("is_windows,expected", [(True, guard.GIT_SKIPPED_AMBIGUOUS),
                                                 (False, guard.GIT_APPENDED)], ids=["windows", "posix"])
def test_disagreeing_count_spellings_matter_only_where_names_fold(is_windows, expected):
    inherited = {"GIT_CONFIG_COUNT": "1", "git_config_count": "2",
                 "GIT_CONFIG_KEY_0": "a.b", "GIT_CONFIG_VALUE_0": "c"}
    assert suppression_delta(inherited, is_windows=is_windows).git == expected


@pytest.mark.parametrize("probe,is_windows,verdict", [
    (None, True, guard.SHIM_NOT_SUPPLIED),
    (ShimProbe("C:/hermes/noop.exe", exists=False, is_file=False, x_ok=False), True, guard.SHIM_MISSING),
    (ShimProbe("noop.exe", exists=True, is_file=True, x_ok=True), True, guard.SHIM_NOT_ABSOLUTE),
    (ShimProbe("\\\\server\\share\\noop.exe", exists=True, is_file=True, x_ok=True), True,
     guard.SHIM_NOT_ABSOLUTE),
    (ShimProbe("C:/Program Files/noop.exe", exists=True, is_file=True, x_ok=True), True,
     guard.SHIM_UNSAFE_CHARS),
    (ShimProbe("C:/hermes/noop.cmd", exists=True, is_file=True, x_ok=True), True, guard.SHIM_NOT_EXECUTABLE),
    (ShimProbe("C:/hermes", exists=True, is_file=False, x_ok=True), True, guard.SHIM_NOT_FILE),
    (ShimProbe("/opt/hermes/noop:x", exists=True, is_file=True, x_ok=True), False, guard.SHIM_UNSAFE_CHARS),
    (ShimProbe("/opt/hermes/noop", exists=True, is_file=True, x_ok=False), False, guard.SHIM_NOT_EXECUTABLE),
], ids=["none", "missing", "relative", "unc", "space", "not-exe", "directory", "posix-colon",
        "posix-not-executable"])
def test_an_unvalidated_shim_is_never_written_and_its_paths_stay_uncovered(probe, is_windows, verdict):
    # A BROWSER entry that cannot start falls through to the real default browser, so an
    # unvalidated shim must leave BROWSER/GH_BROWSER alone and say the path is uncovered.
    result = suppression_delta({}, shim=probe, is_windows=is_windows)
    assert result.shim == verdict
    assert not [k for k in result.env if k.upper() in ("BROWSER", "GH_BROWSER")]
    coverage = dict(result.coverage)
    assert coverage["python-webbrowser"] == guard.UNCOVERED
    assert coverage["gh-browser"] == guard.UNCOVERED


def test_a_validated_shim_sets_native_browser_and_forward_slash_gh_browser():
    probe = ShimProbe("C:\\hermes\\bin\\noop.exe", exists=True, is_file=True, x_ok=True)
    result = suppression_delta({}, shim=probe, is_windows=True)
    assert result.shim == guard.SHIM_OK
    assert result.env["BROWSER"] == "C:\\hermes\\bin\\noop.exe"
    assert result.env["GH_BROWSER"] == "C:/hermes/bin/noop.exe"
    coverage = dict(result.coverage)
    assert coverage["python-webbrowser"] == guard.COVERED_SHIM
    assert coverage["gh-browser"] == guard.COVERED_SHIM_UNVERIFIED


def test_an_inherited_browser_without_a_shim_is_kept_and_reported():
    result = suppress_openers({"BROWSER": SENTINEL}, is_windows=False)
    assert result.env["BROWSER"] == SENTINEL
    assert "BROWSER" not in result.written
    assert guard.NOTE_BROWSER_KEPT in result.notes


def test_the_report_is_presence_only_and_claims_no_npm_or_git_log_line():
    inherited = {"BROWSER": SENTINEL, "GIT_CONFIG_PARAMETERS": SENTINEL, "npm_config_viewer": SENTINEL,
                 "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraheader", "GIT_CONFIG_VALUE_0": SENTINEL}
    result = suppress_openers(inherited, is_windows=False)
    report = repr(result) + repr((result.written, result.git, result.shim, result.coverage,
                                  result.notes, result.inherited))
    assert SENTINEL not in report
    assert set(dict(result.inherited).values()) <= {"SET", "UNSET"}
    assert {guard.NOTE_GIT_PARAMETERS, guard.NOTE_NPM_VIEWER, guard.NOTE_BROWSER_KEPT} <= set(result.notes)
    coverage = dict(result.coverage)
    assert coverage["npm-open-url"] == guard.COVERED_SILENT
    assert coverage["git-help"] == guard.COVERED_REROUTED
    assert coverage["direct-launch"] == guard.NOT_COVERED_TIER2
    assert coverage["in-process-webbrowser"] == guard.NOT_COVERED_IN_PROCESS
    # npm returns before any spawn and git help yields no URL: neither may claim a log line.
    assert "no-log-line" in coverage["npm-open-url"] and "no-log-line" in coverage["git-help"]


def test_the_overlay_delta_uses_the_merged_view_and_never_mutates_the_overlay():
    base = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.pager", "GIT_CONFIG_VALUE_0": "cat"}
    overlay = {"TERM": "xterm"}
    layer = guard.guarded_overlay(overlay, base=base)
    assert overlay == {"TERM": "xterm"}
    assert layer["TERM"] == "xterm"
    assert _git_pairs({**base, **layer}) == [("core.pager", "cat"), ("help.format", "man")]


def test_the_wrapper_with_an_explicit_base_returns_the_guarded_mapping():
    env = guard.guarded_child_env({"PATH": "/usr/bin"})
    assert env["PATH"] == "/usr/bin"
    assert env["npm_config_browser"] == "false"
    assert _git_pairs(env) == [("help.format", "man")]
