"""A43: every settings cache keys on file CONTENT, not just metadata.

On Windows a same-size in-place edit inside the mtime tick (or with the mtime restored) keeps
``(mtime_ns, size, ino, ctime_ns)``: ino and ctime (creation time there) are stable across an
in-place rewrite. Live example: ``model.context_length: 32768 -> 65536`` (same byte length) edited
while Hermes ran stayed stale. The tests force the equal-metadata case with ``os.utime`` and assert
through the real loaders against a temp HERMES_HOME; on POSIX (where ctime moves) they still hold.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from hermes_cli import config as config_mod
from utils import file_signature


def _rewrite_in_place_keeping_metadata(path: Path, data: bytes) -> None:
    """Same-size in-place rewrite with the original mtime restored (what a Windows editor inside one
    timer tick looks like to stat)."""
    before = path.stat()
    assert len(data) == before.st_size, "the scenario needs a same-size edit"
    with path.open("r+b") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.read_bytes() == data


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    config_mod._LOAD_CONFIG_CACHE.clear()
    config_mod._RAW_CONFIG_CACHE.clear()
    yield home
    config_mod._LOAD_CONFIG_CACHE.clear()
    config_mod._RAW_CONFIG_CACHE.clear()


def test_every_config_loader_sees_a_same_size_same_mtime_edit(home):
    from hermes_cli.config_effective import _EFFECTIVE_CACHE, load_user_config_effective

    _EFFECTIVE_CACHE.clear()
    cfg = home / "config.yaml"
    cfg.write_bytes(b"model:\n  context_length: 32768\n")
    loaders = {
        "load_config": lambda: config_mod.load_config()["model"]["context_length"],
        "load_config_readonly": lambda: config_mod.load_config_readonly()["model"]["context_length"],
        "load_config_with_status": lambda: config_mod.load_config_with_status()[0]["model"]["context_length"],
        "read_raw_config": lambda: config_mod.read_raw_config()["model"]["context_length"],
        "read_raw_config_readonly": lambda: config_mod.read_raw_config_readonly()["model"]["context_length"],
        "load_user_config_effective": lambda: load_user_config_effective()["model"]["context_length"],
    }
    assert {name: read() for name, read in loaders.items()} == dict.fromkeys(loaders, 32768)
    metadata = file_signature(cfg.stat())

    _rewrite_in_place_keeping_metadata(cfg, b"model:\n  context_length: 65536\n")

    stale = {name: value for name, read in loaders.items() if (value := read()) != 65536}
    assert not stale, f"served stale after a same-size edit (metadata unchanged: {file_signature(cfg.stat()) == metadata})"
    assert config_mod.load_config_with_status()[1] is None


def test_managed_config_same_size_edit_is_seen(home, tmp_path, monkeypatch):
    from hermes_cli import managed_scope

    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    managed_scope.invalidate_managed_cache()
    (home / "config.yaml").write_text("agent:\n  max_turns: 7\n", encoding="utf-8")
    policy = managed / "config.yaml"
    policy.write_bytes(b"approvals:\n  deny: []  \n")
    assert config_mod.load_config_readonly()["approvals"]["deny"] == []

    _rewrite_in_place_keeping_metadata(policy, b"approvals:\n  deny: [rm]\n")

    assert managed_scope.load_managed_config()["approvals"]["deny"] == ["rm"]
    assert config_mod.load_config_readonly()["approvals"]["deny"] == ["rm"]


def test_side_caches_of_config_and_env_see_a_same_size_edit(home):
    from agent import secret_scope, skill_utils
    from gateway.run_profile_reconcile import profile_serve_signature

    skill_utils._raw_config_cache_clear()
    secret_scope.invalidate_env_file_cache()
    cfg, env = home / "config.yaml", home / ".env"
    cfg.write_bytes(b"skills:\n  create_dir: aaaa\n")
    env.write_bytes(b"OPENROUTER_API_KEY=sk-or-FAKE-1111\n")
    assert skill_utils._skills_cfg_get("create_dir") == "aaaa"
    assert secret_scope.load_env_file(env)["OPENROUTER_API_KEY"] == "sk-or-FAKE-1111"
    served = profile_serve_signature(home)

    _rewrite_in_place_keeping_metadata(cfg, b"skills:\n  create_dir: bbbb\n")
    _rewrite_in_place_keeping_metadata(env, b"OPENROUTER_API_KEY=sk-or-FAKE-2222\n")  # same-length rotation

    assert skill_utils._skills_cfg_get("create_dir") == "bbbb"
    assert secret_scope.load_env_file(env)["OPENROUTER_API_KEY"] == "sk-or-FAKE-2222"
    assert profile_serve_signature(home) != served, "gateway rescan must see the edited profile"


def test_same_size_fix_of_a_broken_config_ends_the_failure(home):
    cfg = home / "config.yaml"
    good_a, broken, good_b = b"agent:\n  max_turns: 11\n", b"agent:\n  max_turns: [1\n", b"agent:\n  max_turns: 22\n"
    assert len(good_a) == len(broken) == len(good_b)
    cfg.write_bytes(good_a)
    assert config_mod.load_config_with_status() == (config_mod.load_config_readonly(), None)

    _rewrite_in_place_keeping_metadata(cfg, broken)
    value, failure = config_mod.load_config_with_status()
    assert failure and value["agent"]["max_turns"] == 11  # last-known-good, reported as a failed read
    assert config_mod.get_active_config_parse_failure()

    _rewrite_in_place_keeping_metadata(cfg, good_b)
    value, failure = config_mod.load_config_with_status()
    assert failure is None and value["agent"]["max_turns"] == 22
    assert config_mod.get_active_config_parse_failure() is None


def test_unchanged_file_stays_a_cache_hit_without_reparsing(home, monkeypatch):
    cfg = home / "config.yaml"
    cfg.write_text("".join(f"section_{i}:\n  key: value_{i}\n" for i in range(200)), encoding="utf-8")
    first = config_mod.load_config_readonly()
    raw_first = config_mod.read_raw_config_readonly()
    parses = []
    real = config_mod.fast_safe_load
    monkeypatch.setattr(config_mod, "fast_safe_load", lambda text: parses.append(1) or real(text))

    started = time.perf_counter()
    for _ in range(200):
        assert config_mod.load_config_readonly() is first  # identity invariant: the cached object
        assert config_mod.read_raw_config_readonly() is raw_first
    elapsed = time.perf_counter() - started

    assert parses == [], "an unchanged file must not be re-parsed"
    assert elapsed < 2.0, f"400 cached reads took {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# S4.5.3 / ruling F-B4 — the two cache-version helpers live in root ``utils``
#
# Lane B / Track S4.5. Ruling F-B4: ``file_cache_version`` and ``mtime_is_racy``
# are appended to the EXISTING ``utils`` module; ``utils`` is NOT converted into
# a package and the planned ``utils/files.py`` is superseded. Upstream carries
# them at ``utils/files.py:43`` (``mtime_is_racy``) and ``:78``
# (``file_cache_version``); both are absent from this fork tree-wide
# (``git grep -c file_cache_version`` and ``mtime_is_racy`` → 0 hits).
#
# Why the fork needs them. The closest existing primitive is
# ``utils.file_signature`` (utils.py:137), whose own docstring already states
# the limit this file's A43 tests exercise for config: "Metadata alone is NOT
# enough for a cache of settings" (utils.py:146-148). Settings caches were given
# ``content_signature``/``file_content_signature`` (utils.py:153, :161) as the
# cure, which ALWAYS read and hash the file. The MCP token watch needs the third
# shape: a key that is cheap once the file has settled but content-exact while a
# write could still be hiding inside the timestamp tick, plus an
# ``always_digest`` mode for a signature that is stored now and compared much
# later (tools/mcp_oauth_manager.py:39 ``last_mtime_ns``, read at :352).
#
# Granularity, on this host: NTFS. Its FILETIME last-write stamp has 100 ns
# representation but is updated lazily — Windows does not flush a kept-open
# file's last-write time on every write (documented as up to 1 hour), and
# FAT/exFAT volumes quantise to 2 s. So two distinct contents sharing one mtime
# is routine here, which is why the window is judged in time rather than assumed
# away. ``file_signature``'s extra fields do not rescue it on Windows: ``st_ino``
# is stable across an in-place rewrite and ``st_ctime_ns`` is the CREATION time
# (utils.py:143-144), so a same-size in-place edit keeps all four fields.
#
# Isolated: tmp_path only, no clock patching beyond a pure arithmetic check, no
# network, no sleeping.


def test_utils_exposes_mtime_is_racy_for_the_coarse_timestamp_window():
    """``utils.mtime_is_racy`` — RED today: the symbol does not exist.

    A stat signature taken within the window cannot rule out a write that
    landed in the same filesystem timestamp tick, so it must not be trusted as
    "nothing changed since" (git's racily-clean index rule).
    """
    import utils

    assert hasattr(utils, "mtime_is_racy"), (
        "utils.mtime_is_racy is absent at this commit (upstream utils/files.py:43); "
        "ruling F-B4 appends it to the EXISTING utils module, not to a utils package")
    assert hasattr(utils, "RACY_MTIME_WINDOW_NS"), (
        "the window constant must be named so a caller can reason about it")

    now_ns = time.time_ns()
    assert utils.mtime_is_racy(now_ns) is True, (
        "a stat taken right now cannot rule out a same-tick write after it")
    settled = now_ns - (utils.RACY_MTIME_WINDOW_NS + 1_000_000_000)
    assert utils.mtime_is_racy(settled) is False, (
        "a long-settled mtime must not keep paying for a digest forever")


def test_utils_file_cache_version_sees_a_same_size_same_mtime_rewrite(tmp_path):
    """``utils.file_cache_version`` — RED today: the symbol does not exist.

    The guarantee the MCP token watch needs: two different contents that share
    mtime, size, inode and ctime must produce DIFFERENT versions. ``always_digest``
    must hold that for a signature stored now and compared much later, which is
    exactly ``_ProviderEntry.last_mtime_ns``'s role
    (tools/mcp_oauth_manager.py:39, compared at :352-355).
    """
    import utils

    assert hasattr(utils, "file_cache_version"), (
        "utils.file_cache_version is absent at this commit (upstream "
        "utils/files.py:78); it is the content-exact cache key "
        "tools/mcp_oauth_manager.py:352 must adopt per ruling F-B4")

    target = tmp_path / "tokens.json"
    old = b'{"access_token": "AAAA", "token_type": "Bearer"}\n'
    new = b'{"access_token": "BBBB", "token_type": "Bearer"}\n'
    assert len(old) == len(new), "the scenario needs a same-size rewrite"
    target.write_bytes(old)

    before_sig = file_signature(target.stat())
    before_version = utils.file_cache_version(target, always_digest=True)

    _rewrite_in_place_keeping_metadata(target, new)

    assert file_signature(target.stat()) == before_sig, (
        "precondition: stat metadata cannot see this rewrite (utils.py:145-148)")
    assert utils.file_cache_version(target, always_digest=True) != before_version, (
        "a same-size, same-mtime rewrite produced an identical cache version; a "
        "rotated token would be served stale")

    # An unchanged file must keep a STABLE always_digest version, or the caller
    # turns into a change detector that tears down a healthy MCP session on
    # every request.
    stable = utils.file_cache_version(target, always_digest=True)
    assert utils.file_cache_version(target, always_digest=True) == stable

    # A supplied stat_result must be honoured (the caller already paid for it on
    # the hot path) and must not force a second stat syscall's worth of drift.
    st = target.stat()
    assert utils.file_cache_version(target, st, always_digest=True) == stable


def test_utils_file_cache_version_default_mode_settles_to_metadata_only(tmp_path):
    """RED today (symbol absent). Default mode: digest while racy, cheap once settled.

    The default is for a cache re-validated on every read, where a racily-stored
    entry costs one re-parse when the file settles. Hashing forever would make
    the MCP hot path pay a read per request, which items/S4.md flags as the
    "cheap token-change detection" ask's real cost.
    """
    import utils

    assert hasattr(utils, "file_cache_version")

    target = tmp_path / "fresh.json"
    target.write_bytes(b'{"access_token": "AAAA"}\n')

    fresh = utils.file_cache_version(target)
    assert len(fresh) == 5, "file_signature's four fields plus a digest slot"
    assert fresh[:4] == file_signature(target.stat())
    assert fresh[4] != "", (
        "a just-written file is inside the racy window and must carry a digest")

    # Backdate the mtime past the window: the file has settled, so the digest
    # slot empties and the key costs one stat again. No real sleeping.
    settled_ns = time.time_ns() - (utils.RACY_MTIME_WINDOW_NS + 1_000_000_000)
    os.utime(target, ns=(settled_ns, settled_ns))
    assert utils.file_cache_version(target)[4] == "", (
        "a settled file must not pay for a content read on every call")
