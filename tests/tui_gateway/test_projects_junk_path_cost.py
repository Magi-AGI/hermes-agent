"""S4/B10: the project-tree junk path must not re-stat the world on every call.

`_is_repo_junk` and `_is_session_cwd_junk` run per repo AND per session, on every tree
build, for every open window. Before memoization each call cost 8 `os.path.realpath`
round-trips, of which only one depended on the argument; on Windows that is 8 filesystem
round-trips per repo per window.

These tests pin BOTH halves of the fix:
  * the cost (how many realpath calls a warm call may make), and
  * the correctness the memo must not break. It is keyed per Hermes home (profile-scoped RPCs
    switch `get_hermes_home()` mid-process) and per current drive (Windows resolves `os.sep`,
    `/home` and `/Users` against it), and its entries expire, because a home re-pointed under
    the same string is invisible to any key.
"""

from __future__ import annotations

import os
import time

import pytest

from hermes_constants import reset_hermes_home_override, set_hermes_home_override
import tui_gateway.server as server


@pytest.fixture(autouse=True)
def _clean_junk_memos():
    """Each test starts and ends with cold memos, so order cannot mask a bug.

    Tolerates the helper being absent so that on a pre-fix tree these tests fail on the
    behaviour they actually assert (the realpath cost), not on a missing attribute.
    """
    invalidate = getattr(server, "_invalidate_junk_memos", lambda: None)
    invalidate()
    yield
    invalidate()


@pytest.fixture
def frozen_clock(monkeypatch):
    """Drive the memo clock (as test_slash_fuzzy.py does): a stalled runner can never expire an
    entry mid-test, and a test that needs time to pass advances ``now[0]`` itself."""
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    return now


class _RealpathCounter:
    """Count `os.path.realpath` calls without changing its behaviour."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        orig = os.path.realpath

        def counting(path, *a, **kw):
            self.calls.append(str(path))
            return orig(path, *a, **kw)

        monkeypatch.setattr(os.path, "realpath", counting)

    @property
    def count(self) -> int:
        return len(self.calls)


def _point_alias(link, target):
    """Point a real directory alias at ``target``: a junction on Windows (no privilege needed),
    a directory symlink elsewhere. Re-pointing removes only the alias, never its target."""
    if os.path.lexists(link):
        if os.name == "nt":
            os.rmdir(link)  # removes the junction itself, not the target's contents
        else:
            os.unlink(link)
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _dirs_on_two_drives(*paths) -> tuple[str, str] | None:
    """The first two existing directories among ``paths`` that sit on different drives."""
    by_drive: dict[str, str] = {}
    for path in paths:
        drive = os.path.splitdrive(os.path.abspath(path))[0].upper()
        if drive and os.path.isdir(path):
            by_drive.setdefault(drive, str(path))
    found = list(by_drive.values())
    return (found[0], found[1]) if len(found) >= 2 else None


def test_repeated_junk_checks_do_one_realpath_per_distinct_path(
        monkeypatch, tmp_path, frozen_clock):
    """The per-window hot path: N repos must cost ~N realpaths, not 8*N.

    This is the actual B10 finding. The first call may warm the memo; every later call
    must resolve only its own argument.
    """
    roots, cwds = [], []
    for i in range(12):
        for name, bucket in ((f"repo-{i}", roots), (f"cwd-{i}", cwds)):
            path = tmp_path / name
            path.mkdir()
            bucket.append(str(path))

    server._is_repo_junk(roots[0])  # warm the memos once, as a live backend would be

    counter = _RealpathCounter(monkeypatch)
    for root in roots:
        assert server._is_repo_junk(root) is False
    assert counter.count == len(roots), (
        f"expected 1 realpath per repo, got {counter.count} for {len(roots)} repos: "
        f"{counter.calls}")

    counter.calls.clear()
    for cwd in cwds:
        assert server._is_session_cwd_junk(cwd) is False
    assert counter.count == len(cwds), (
        f"expected 1 realpath per cwd, got {counter.count}: {counter.calls}")


def test_many_windows_rebuilding_the_tree_scale_linearly(monkeypatch, tmp_path, frozen_clock):
    """46 windows re-checking the same repos must not multiply the fixed cost 46 times."""
    roots = []
    for i in range(10):
        root = tmp_path / f"r{i}"
        root.mkdir()
        roots.append(str(root))

    server._is_repo_junk(roots[0])  # warm

    counter = _RealpathCounter(monkeypatch)
    windows = 46
    for _ in range(windows):
        for root in roots:
            server._is_repo_junk(root)

    # One per (window, repo) pair and nothing else: no set rebuild, no home re-resolve.
    assert counter.count == windows * len(roots), (
        f"expected {windows * len(roots)} realpaths, got {counter.count}")


def test_memo_is_keyed_per_hermes_home(tmp_path):
    """A memo that ignored the context-local Hermes home would misclassify after a switch.

    `get_hermes_home()` is a ContextVar override used by profile-scoped RPCs, so caching
    its realpath unconditionally would let profile A's home decide profile B's answers.
    """
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    for home in (home_a, home_b):
        home.mkdir()

    inside_a = home_a / "nested"
    inside_a.mkdir()

    token = set_hermes_home_override(home_a)
    try:
        assert server._is_repo_junk(str(inside_a)) is True, "under HERMES_HOME => junk"
    finally:
        reset_hermes_home_override(token)

    # Same path, different active home: it is now an ordinary workspace.
    token = set_hermes_home_override(home_b)
    try:
        assert server._is_repo_junk(str(inside_a)) is False, (
            "memo leaked the previous profile's Hermes home")
    finally:
        reset_hermes_home_override(token)

    # And back again, to prove neither answer is sticky.
    token = set_hermes_home_override(home_a)
    try:
        assert server._is_repo_junk(str(inside_a)) is True
    finally:
        reset_hermes_home_override(token)


def test_memo_is_keyed_per_user_home(monkeypatch, tmp_path):
    """Relocating ``~`` must change the non-workspace set, not read a stale one."""
    home_a = tmp_path / "users" / "a"
    home_b = tmp_path / "users" / "b"
    for home in (home_a, home_b):
        home.mkdir(parents=True)

    monkeypatch.setattr(os.path, "expanduser", lambda p: str(home_a) if p == "~" else p)
    assert os.path.normcase(os.path.realpath(str(home_a))) in server._non_workspace_dirs()

    monkeypatch.setattr(os.path, "expanduser", lambda p: str(home_b) if p == "~" else p)
    dirs = server._non_workspace_dirs()
    assert os.path.normcase(os.path.realpath(str(home_b))) in dirs
    assert os.path.normcase(os.path.realpath(str(home_a))) not in dirs, (
        "non-workspace set leaked the previous ~")


def test_non_workspace_dirs_result_cannot_be_mutated_by_a_caller():
    """The memo is shared, so a caller must not be able to poison it."""
    dirs = server._non_workspace_dirs()
    assert isinstance(dirs, frozenset)
    with pytest.raises(AttributeError):
        dirs.add("/anything")  # type: ignore[attr-defined]


def test_home_container_dirs_are_still_never_a_workspace():
    """The original guarantee (regression guard for the pre-existing contract)."""
    home = os.path.realpath(os.path.expanduser("~"))
    for path in (os.sep, home, os.path.dirname(home), "/home", "/Users"):
        assert server._is_session_cwd_junk(path), path
        assert server._is_repo_junk(path), path


def test_empty_paths_are_junk_without_touching_the_filesystem(monkeypatch):
    """The cheap early return must stay cheap and must not resolve anything."""
    counter = _RealpathCounter(monkeypatch)
    assert server._is_repo_junk("") is True
    assert server._is_session_cwd_junk("") is True
    assert counter.count == 0


@pytest.mark.windows_only
def test_root_and_posix_spellings_stay_junk_when_the_cwd_changes_drive(
        monkeypatch, tmp_path, frozen_clock):
    """Windows resolves `os.sep`, `/home` and `/Users` against the CURRENT drive, so a set
    resolved while the cwd sat on one drive must not answer on another. The clock is frozen,
    so only the memo key, not expiry, can make this pass."""
    pair = _dirs_on_two_drives(
        os.path.expanduser("~"), os.path.dirname(os.path.abspath(__file__)), tmp_path)
    if pair is None:
        pytest.skip("needs existing directories on two drive letters (home, checkout, tmp)")
    for cwd in (*pair, pair[0]):  # A -> B -> A: neither drive's answer may stick
        monkeypatch.chdir(cwd)
        for path in (os.sep, "/home", "/Users"):
            assert server._is_session_cwd_junk(path), (cwd, path)
            assert server._is_repo_junk(path), (cwd, path)


def test_a_re_pointed_home_is_honored_once_its_memo_expires(tmp_path, frozen_clock):
    """Same home STRING, new target: no key can see that, so entries must expire. A Hermes home
    that is a junction or symlink re-pointed under a live backend is recognised again after
    `_JUNK_MEMO_TTL_S`, not only after a restart."""
    old, new, link = tmp_path / "old-home", tmp_path / "new-home", tmp_path / "hermes-home"
    for target in (old, new):
        (target / "repo").mkdir(parents=True)
    _point_alias(link, old)

    token = set_hermes_home_override(link)
    try:
        assert server._is_repo_junk(str(old / "repo")) is True
        assert server._is_repo_junk(str(new / "repo")) is False

        _point_alias(link, new)
        # 0 for an unmemoized implementation, which is always fresh.
        frozen_clock[0] += getattr(server, "_JUNK_MEMO_TTL_S", 0.0)
        assert server._is_repo_junk(str(new / "repo")) is True, "memo kept the old target"
        assert server._is_repo_junk(str(old / "repo")) is False
    finally:
        reset_hermes_home_override(token)
