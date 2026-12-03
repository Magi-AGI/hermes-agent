"""S4.5.4: cross-process single-flight authorize fence, fence v3 (RED; NEVER EXECUTED).

Item: S4.5.4 (PLAN-02-TRACKS-HOST-HARDENING.md:349), with the nine P1 corrections of
REVIEW-LANE-B-AUTHORIZE-FENCE-v1.md section 3 as fence v3 folds them in, in
DOC-B-V3-SLICE2-FENCE-V3-UNACCEPTED.md section 2 (an UNACCEPTED draft).

NEVER EXECUTED. This file was authored in a no-execution pass: it has not been run,
imported, collected or compiled. Every expectation below is a prediction, not an observation.

"At base" means this worktree as it stands: HEAD 786120ffcd plus this lane's uncommitted
change set (R-39 / R-75).

Why it is RED at base
---------------------
* ABSENCE reds, labelled "ABSENCE RED" in their failure text. The fence-v3 API does not exist.
  tools/mcp_oauth.py has only the refresh fence (acquire_refresh_fence :80-151,
  release_refresh_fence :154-165) and no acquire_authorize_fence. A Grep over *.py for
  authorize.lock, leader_election and adopt_sibling finds nothing. These reds prove absence
  and nothing more.
* BEHAVIOURAL reds:
  - L1-12. The redirect handler that build_provider_kwargs installs
    (tools/mcp_oauth_provider.py:629) opens a browser under an explicit login with no fence
    held, via tools/mcp_oauth.py:908 (worktree line).
  - L1-15. Once all five pinned ports are issued, _pick_cimd_port hands back an issued one
    (tools/mcp_oauth.py:1098, worktree line; base :1055).
  - L1-17b. Once AuthorizationByPeer exists, a parked follower is still re-woken by every
    discovery pass, because nothing arms _auth_park at runtime. The only write is the
    annotated initializer at tools/mcp_tool.py:382.
* Layer 2. Every child fails to import the fence API, so it counts zero leaders where it
  requires exactly one.

False-green exclusions built in
-------------------------------
* A missing symbol fails by AssertionError. There is no importorskip, no hasattr early
  return and no skip.
* Browser assertions cannot pass vacuously on a headless host. _can_open_browser is forced
  True (tools/mcp_oauth.py:462-468), and opens are observed through the autouse recorder
  (tests/conftest.py:812-839), consumed here as _neutralize_webbrowser.
* Nothing enters through discover_mcp_tools. Its cross-process lock
  (tools/mcp_tool_discovery.py:616-636, :668-693) would serialise the passes and hide
  contention. The park test calls _select_new_servers (:374-419) directly and counts wakes at
  _signal_reconnect without reviving the server.
* No assertion matches error text. Outcomes are counted by role and decision.
* No test writes _auth_park.
* Layer 2 binds nothing (no OAuth, no network, no browser, no port bind, no token). It
  therefore CANNOT satisfy PLAN-02:349's counts on its own: 1 announcement, 1 browser,
  1 token POST, N-1 adopters. Those belong to Layer 1 (L1-12) and a later integration red.
  A Layer-2 green may be cited for the fence primitive only.

Layer-1 cases NOT authored, with reasons (v2 section 16, V2:856-872)
--------------------------------------------------------------------
* L1-7 ("a refresh holder never acquires the authorize fence") and L1-9 ("no blocking lock
  or file read on an mcp-event-loop thread") are "never" guards. Nothing acquires the
  authorize fence at base, so both would pass vacuously. They are authored with the
  implementation, not as reds.
* L1-11's "uses utils.unlock_file" (symbol identity) would be a change detector. The
  behavioural half is authored: release never raises, and the lock is free afterwards.
* L1-12's "announce defaults to no browser" contradicts this lane's S4.5.7 positive control
  (tests/tools/test_mcp_background_oauth.py:188-200) and 47 direct call sites (B-BLK-04);
  v3 puts the deny default on build_provider_kwargs instead. L1-12's "entitlement runs
  before the offline-access wrap" needs provider integration, which waits on B-BLK-02.
* L1-15's "_oauth_port is gone", "a 6th distinct-server CIMD flow waits and reports",
  "the cached-CIMD claim requires the fence" and "no silent DCR fallback" wait on B-BLK-01
  (coordinator) and B-BLK-03. Only the scope-neutral negative that P1-B6 names is authored.
* L1-16's GeneratorExit arm and "listener closed before release" need provider integration.

At-risk suites, which must stay green; this file edits none of them:
test_mcp_failure_classification.py, test_mcp_circuit_breaker.py, test_mcp_register_wakes_stale.py,
test_mcp_parked_probe_no_browser.py, test_mcp_discovery_cross_process.py, test_mcp_cimd.py,
test_mcp_interactive_oauth_config.py.

No case here is premised on port 59680, on leader election, on utils/files.py, on
credential_stamp existing in product code, or on the ephemeral callback reservation
(tools/mcp_oauth.py:240-274) being broken.
"""

import asyncio
import errno
import inspect
import json
import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
FENCE = "tools.mcp_oauth"
QUEUE = "tools.mcp_auth_queue"
LAYER2_N = 4        # the authored N. Lake's scale is a parameter here, never a mitigation (PLAN-02:349).
PASSES = 5          # routine discovery passes per park check: one per agent build
_FAR = 10 ** 6      # pushes the parked self-probe out of range, so only discovery can wake a server


def _v3(module, *names):
    """Return the named fence-v3 symbols, or fail with an ABSENCE RED (an AssertionError, never a skip)."""
    import importlib

    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        raise AssertionError(
            f"ABSENCE RED: {module} does not exist yet; fence v3 (DOC-B-V3-SLICE2 section 2.4) "
            "introduces it. This red proves absence only.") from None
    missing = [name for name in names if not hasattr(mod, name)]
    if missing:
        raise AssertionError(
            f"ABSENCE RED: {module} has no {', '.join(missing)} yet; fence v3 (DOC-B-V3-SLICE2 "
            "section 2.4) introduces it. This red proves absence only.")
    found = [getattr(mod, name) for name in names]
    return found[0] if len(found) == 1 else found


def _token(tmp_path, name="srv"):
    """A token path in a token directory that exists. The token file itself is never needed for the fence."""
    path = tmp_path / "mcp-tokens" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _record(epoch, *, phase="starting", outcome=None, deadline_wall=None, reason_class=None):
    """A complete record with exactly V2's ten keys (V2:481-493), at schema version 1."""
    now = time.time()
    return {
        "schema_version": 1,
        "server_name": "srv",
        "epoch": epoch,
        "holder_pid": os.getpid(),
        "started_at_wall": now,
        "deadline_wall": now + 60 if deadline_wall is None else deadline_wall,
        "phase": phase,
        "outcome": outcome,
        "reason_class": reason_class,
        "callback_port": None,
    }


def _host_lock_primitive():
    """The host's own byte-range lock call and its contention errno. The host OS is never faked."""
    if os.name == "nt":
        import msvcrt

        return msvcrt, "locking", errno.EACCES
    import fcntl

    return fcntl, "flock", errno.EWOULDBLOCK


# ── Layer 1: in-process, deterministic ───────────────────────────────────────────────────────────


def test_l1_01_contention_yields_a_follower_not_an_error(tmp_path):
    """L1-1: acquire, contend, release. Contention yields a follower (None), never an exception."""
    acquire, release = _v3(FENCE, "acquire_authorize_fence", "release_authorize_fence")
    token = _token(tmp_path)
    leader = acquire(token)
    assert isinstance(leader, int), "an uncontended single attempt must lead"
    try:
        assert acquire(token) is None, "contention must yield a follower (None), not an error"
    finally:
        release(leader)
    again = acquire(token)
    assert isinstance(again, int), "after release the fence must be acquirable again"
    release(again)


def test_l1_02_stamp_moved_under_the_lock_is_adopted(tmp_path):
    """L1-2: a stamp that moved between the pre-flight read and the read under the lock means a peer
    finished during acquisition. The result is ADOPTED, whatever the record says (V2:150, :173)."""
    acquire, release, decide, write = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "decide_under_fence",
        "write_authorize_record")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    try:
        write(token, _record("e2", phase="failed", outcome="unavailable"))
        assert decide(token, stamp0=("s", 1), stamp_now=("s", 2), epoch="e2", explicit=False) == "adopted"
    finally:
        release(fd)


def test_l1_03_stale_record_from_an_older_epoch_is_overwritten_by_the_new_leader(tmp_path):
    """L1-3: a crashed holder left a record from an older epoch and the lock is free. The new leader
    leads, and its hold overwrites that record (V2:831)."""
    acquire, release, decide, write, read, hold_cls = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "decide_under_fence",
        "write_authorize_record", "read_authorize_record", "AuthorizeHold")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    handed_over = False
    try:
        write(token, _record("old-epoch", phase="announced"))
        same = ("s", 1)
        assert decide(token, stamp0=same, stamp_now=same, epoch="new-epoch", explicit=False) == "lead"
        hold = hold_cls(token, fd, server_name="srv", epoch="new-epoch", deadline_wall=time.time() + 60)
        handed_over = True

        async def lead():
            async with hold:
                return read(token)

        during = asyncio.run(lead())
    finally:
        if not handed_over:
            release(fd)
    assert isinstance(during, dict), during
    assert during["epoch"] == "new-epoch" and during["phase"] == "starting"


def test_l1_04_corrupt_or_unknown_record_is_unknown_never_free(tmp_path):
    """L1-4: an absent record reads as None. Corrupt JSON, an unknown schema_version, an extra key or a
    non-object reads as "unknown", and an "unknown" record never counts as free (V2:832)."""
    acquire, release, decide, read, record_path_of = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "decide_under_fence",
        "read_authorize_record", "_authorize_record_path")
    token = _token(tmp_path)
    assert read(token) is None, "no record file must read as absent (None)"
    record_file = record_path_of(token)
    bodies = (
        "{not json",
        json.dumps({**_record("e4"), "schema_version": 99}),
        json.dumps({**_record("e4"), "surprise": 1}),
        json.dumps([1, 2]),
    )
    for body in bodies:
        record_file.write_text(body, encoding="utf-8")
        assert read(token) == "unknown", f"must read as unknown: {body[:40]!r}"
    fd = acquire(token)
    assert isinstance(fd, int)
    try:
        same = ("s", 1)
        assert decide(token, stamp0=same, stamp_now=same, epoch="e4", explicit=False) == "unavailable"
    finally:
        release(fd)


def test_l1_05_overdue_leader_is_unavailable_and_the_lock_is_not_broken(tmp_path, _neutralize_webbrowser):
    """L1-5: a follower that saw contention reports an overdue holder as UNAVAILABLE and a live one as
    DEFERRED. It never breaks the holder's lock (V2:833) and opens no browser."""
    acquire, release, write, read, follower_outcome = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "write_authorize_record",
        "read_authorize_record", "follower_outcome")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    try:
        now = time.time()
        write(token, _record("e5", phase="awaiting_callback", deadline_wall=now - 1))
        assert follower_outcome(read(token), now_wall=now) == "unavailable"
        write(token, _record("e5", phase="awaiting_callback", deadline_wall=now + 300))
        assert follower_outcome(read(token), now_wall=now) == "deferred"
        assert follower_outcome(None, now_wall=now) == "deferred"
        assert follower_outcome("unknown", now_wall=now) == "unavailable"
        assert acquire(token) is None, "a follower must never break the holder's lock"
    finally:
        release(fd)
    assert _neutralize_webbrowser == [], "a follower outcome must open no browser"


def test_l1_06_fence_fails_closed_when_the_lock_file_cannot_be_created(tmp_path):
    """L1-6: no lock file means no proof of ownership, so the fence fails closed with
    AuthorizeFenceUnavailable (mirroring tools/mcp_oauth.py:116-121). It never returns None and
    never raises a bare OSError. The type belongs to the auth family, so run() parks it instead of
    retrying (tools/mcp_tool_errors.py:156-165, :480-485)."""
    acquire, unavailable = _v3(FENCE, "acquire_authorize_fence", "AuthorizeFenceUnavailable")
    from tools import mcp_tool_errors as errors

    blocker = tmp_path / "mcp-tokens"
    blocker.write_text("a file where the token directory should be", encoding="utf-8")
    with pytest.raises(unavailable):
        acquire(blocker / "srv.json")
    assert errors._is_auth_error(unavailable("probe"))
    assert errors._classify_mcp_failure(unavailable("probe")) == "permanent"


@pytest.mark.parametrize("injected", ["non_contention", "contention"])
def test_l1_06b_only_contention_errnos_make_a_follower(tmp_path, monkeypatch, injected):
    """L1-6 and B-BLK-06: the errno is read from __context__ (utils.py:85-88). A contention errno
    (tools/mcp_oauth.py:71-73) makes a follower; anything else fails closed at once instead of
    reading as contended. The test makes the host's own lock call fail; it does not fake the OS."""
    acquire, unavailable = _v3(FENCE, "acquire_authorize_fence", "AuthorizeFenceUnavailable")
    module, attr, contention_errno = _host_lock_primitive()
    code = errno.EIO if injected == "non_contention" else contention_errno

    def refuse(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    token = _token(tmp_path)
    monkeypatch.setattr(module, attr, refuse)
    if injected == "non_contention":
        with pytest.raises(unavailable):
            acquire(token)
    else:
        assert acquire(token) is None


def test_l1_08_acquire_makes_exactly_one_try_and_never_sleeps(tmp_path, monkeypatch):
    """L1-8 and P1-B1: a contended acquire is ONE non-blocking attempt with no sleep. utils.py:76-89
    sleeps only when the deadline has not yet passed."""
    acquire, release = _v3(FENCE, "acquire_authorize_fence", "release_authorize_fence")
    token = _token(tmp_path)
    leader = acquire(token)
    assert isinstance(leader, int)
    module, attr, _ = _host_lock_primitive()
    real = getattr(module, attr)
    attempts = []

    def counting(*args, **kwargs):
        attempts.append(args)
        return real(*args, **kwargs)

    def no_sleep(*_args, **_kwargs):
        raise AssertionError("the authorize acquire slept; it must make one attempt and return (P1-B1)")

    try:
        with monkeypatch.context() as patched:
            patched.setattr(module, attr, counting)
            patched.setattr(time, "sleep", no_sleep)
            result = acquire(token)
    finally:
        release(leader)
    assert result is None
    assert len(attempts) == 1, f"expected exactly one lock attempt, saw {len(attempts)}"


def test_l1_10_lock_is_opened_for_append_padded_and_its_parent_secured(tmp_path, monkeypatch):
    """L1-10 and P1-B2: the lock file is opened O_APPEND|O_CREAT (pad_lock_sentinel needs append,
    utils.py:92-101) and carries a one-byte sentinel while held. Its parent is created and secured
    the way the refresh fence does it (tools/mcp_oauth.py:111-114)."""
    acquire, release, lock_path_of = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "_authorize_lock_path")
    import hermes_constants
    from tools import mcp_oauth

    token = _token(tmp_path)
    lock = lock_path_of(token)
    flags_seen, secured, made = [], [], []
    real_open = os.open
    real_secure = mcp_oauth.secure_parent_dir
    real_mkdir = hermes_constants.mkdir_under_hermes_home

    def recording_open(path, flags, *args, **kwargs):
        if Path(os.fspath(path)).name == lock.name:
            flags_seen.append(flags)
        return real_open(path, flags, *args, **kwargs)

    def recording_secure(path):
        secured.append(Path(path))
        return real_secure(path)

    def recording_mkdir(path):
        made.append(Path(path))
        return real_mkdir(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", recording_open)
        patched.setattr(mcp_oauth, "secure_parent_dir", recording_secure)
        patched.setattr(hermes_constants, "mkdir_under_hermes_home", recording_mkdir)
        patched.setattr(mcp_oauth, "mkdir_under_hermes_home", recording_mkdir, raising=False)
        fd = acquire(token)
    try:
        assert isinstance(fd, int)
        assert flags_seen, "the authorize lock file was never opened through os.open"
        assert all(flags & os.O_APPEND for flags in flags_seen), "the lock file must be opened for append"
        assert all(flags & os.O_CREAT for flags in flags_seen)
        assert os.path.getsize(lock) == 1, "the lock file must carry its one-byte sentinel while held"
        assert any(path.name == lock.name for path in secured), "the parent must be secured via secure_parent_dir"
        assert any(path.resolve() == lock.parent.resolve() for path in made), (
            "the parent must be created via mkdir_under_hermes_home")
    finally:
        release(fd)


@pytest.mark.linux_only
def test_l1_10b_parent_directory_mode_is_0700(tmp_path):
    """L1-10, POSIX half: secure_parent_dir (hermes_constants.py:878) leaves the token directory at 0o700."""
    acquire, release = _v3(FENCE, "acquire_authorize_fence", "release_authorize_fence")
    token = _token(tmp_path)
    token.parent.chmod(0o755)
    fd = acquire(token)
    try:
        assert stat.S_IMODE(token.parent.stat().st_mode) == 0o700
    finally:
        release(fd)


def test_l1_11_release_never_raises_and_frees_the_lock(tmp_path):
    """L1-11: release never raises: not twice on the same descriptor (nothing is opened in between),
    and not on None. The lock is genuinely free afterwards."""
    acquire, release = _v3(FENCE, "acquire_authorize_fence", "release_authorize_fence")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    release(fd)
    release(fd)
    release(None)
    again = acquire(token)
    assert isinstance(again, int), "the lock must be free after release"
    release(again)


def test_l1_12_provider_handlers_deny_the_browser_by_default(tmp_path, monkeypatch, _neutralize_webbrowser):
    """L1-12 and P1-B3, tested at v3's seam: build_provider_kwargs (tools/mcp_oauth_provider.py:616-635).

    BEHAVIOURAL RED at base. The redirect handler that build_provider_kwargs installs
    (tools/mcp_oauth_provider.py:629) opens a browser under an explicit login with no fence held,
    through tools/mcp_oauth.py:908 (worktree line). v3 makes deny the default, through a keyword-only
    ``fence_held: bool = False``, and keeps entitlement out of ambient state.
    """
    from tools import mcp_oauth
    from tools.mcp_oauth import OAuthNonInteractiveError
    from tools.mcp_oauth_provider import build_provider_kwargs, prepare_oauth_config

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_oauth, "_can_open_browser", lambda: True)
    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    # A fixed redirect_port: no reservation and no bind at build time (tools/mcp_oauth.py:1195, worktree).
    cfg, storage = prepare_oauth_config("l112", "https://mcp.l112.example.invalid/mcp", {"redirect_port": 49371})
    url = "https://idp.l112.example.invalid/authorize?state=l112"

    async def announce(handler):
        with mcp_oauth.force_interactive_oauth():  # a user-present login: only entitlement may stop the browser
            try:
                await handler(url)
            except OAuthNonInteractiveError:
                return "denied"
        return "announced"

    default_kwargs = build_provider_kwargs(dict(cfg), storage, ssh_proxy_hint=False)
    outcome = asyncio.run(announce(default_kwargs["redirect_handler"]))
    assert _neutralize_webbrowser == [], (
        "BEHAVIOURAL RED: the default provider-built redirect handler opened a browser with no "
        f"authorize fence held ({_neutralize_webbrowser}); v3 denies by default")
    assert outcome == "denied"

    params = inspect.signature(build_provider_kwargs).parameters
    assert "fence_held" in params, "ABSENCE RED: build_provider_kwargs has no fence_held keyword yet"
    assert params["fence_held"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["fence_held"].default is False

    entitled = build_provider_kwargs(dict(cfg), storage, ssh_proxy_hint=False, fence_held=True)
    assert asyncio.run(announce(entitled["redirect_handler"])) == "announced"
    assert _neutralize_webbrowser == [url], "the entitled handler must open exactly one browser"

    later_default = build_provider_kwargs(dict(cfg), storage, ssh_proxy_hint=False)
    assert asyncio.run(announce(later_default["redirect_handler"])) == "denied", (
        "entitlement must not be ambient: an earlier entitled build must not entitle a later default build")
    assert _neutralize_webbrowser == [url]


def test_l1_13_record_key_set_mode_and_epoch(tmp_path, monkeypatch):
    """L1-13 and P1-B4: the record's key set equals the schema and carries no secret material. It is
    written with an explicit mode=0o600 (utils.py:483-486), and its epoch is a domain-separated
    re-hash, not the stamp."""
    write, read, keys, record_path_of = _v3(
        FENCE, "write_authorize_record", "read_authorize_record", "_AUTHORIZE_RECORD_KEYS",
        "_authorize_record_path")
    auth_epoch = _v3(QUEUE, "auth_epoch")
    from tools import mcp_oauth
    from utils import file_content_signature

    token = _token(tmp_path)
    token.write_text(json.dumps({"access_token": "SENTINEL-ACCESS-l113",
                                 "refresh_token": "SENTINEL-REFRESH-l113",
                                 "token_type": "Bearer"}), encoding="utf-8")
    stamp = file_content_signature(token)
    epoch = auth_epoch(stamp)
    assert isinstance(epoch, str) and len(epoch) == 16 and set(epoch) <= set("0123456789abcdef")
    assert epoch != repr(stamp) and stamp[-1].hex() not in epoch
    assert auth_epoch(None) == "absent"
    forbidden = {"access_token", "refresh_token", "id_token", "client_secret", "code", "code_verifier",
                 "code_challenge", "state", "authorization_url", "redirect_uri", "client_id"}
    assert not (set(keys) & forbidden), "the schema itself must not name secret material"

    modes = []
    real_write = mcp_oauth.atomic_json_write

    def recording(path, data, *args, **kwargs):
        if Path(path).name == record_path_of(token).name:
            modes.append(kwargs.get("mode"))
        return real_write(path, data, *args, **kwargs)

    monkeypatch.setattr(mcp_oauth, "atomic_json_write", recording)
    write(token, _record(epoch))
    raw = record_path_of(token).read_bytes()
    assert set(json.loads(raw)) == set(keys), "the written key set must equal the schema exactly"
    assert b"SENTINEL" not in raw and stamp[-1].hex().encode() not in raw
    assert modes == [0o600], f"the record must be written with an explicit mode=0o600, saw {modes}"
    assert isinstance(read(token), dict)

    good = _record(epoch)
    bad_records = (
        {**good, "access_token": "x"},
        {key: value for key, value in good.items() if key != "phase"},
        {**good, "reason_class": "https://idp.example.invalid/authorize?state=abc"},
    )
    for bad in bad_records:
        with pytest.raises(ValueError):
            write(token, bad)
    assert record_path_of(token).read_bytes() == raw, "a refused write must leave the record untouched"


def _manager_with_provider(tmp_path, monkeypatch, body):
    """A real MCPOAuthManager with a provider built over cached tokens. The fixed redirect_port means
    nothing is bound."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from tools.mcp_oauth_manager import MCPOAuthManager, reset_manager_for_tests

    reset_manager_for_tests()
    tokens = tmp_path / "mcp-tokens" / "srv.json"
    tokens.parent.mkdir(parents=True, exist_ok=True)
    tokens.write_bytes(body)
    manager = MCPOAuthManager()
    provider = manager.get_or_build_provider("srv", "https://example.com/mcp", {"redirect_port": 49372})
    assert provider is not None, "precondition: an OAuth provider must build over cached tokens"
    return manager, provider, tokens


def _force_reload_of(manager):
    force_reload = getattr(manager, "force_reload", None)
    if force_reload is None:
        raise AssertionError("ABSENCE RED: MCPOAuthManager.force_reload does not exist yet (V2:583-593, "
                             "fence v3 section 2.4). This red proves absence only.")
    return force_reload


def test_l1_14_force_reload_reloads_with_mtime_frozen(tmp_path, monkeypatch):
    """L1-14 and P1-B5: force_reload drops the in-memory token cache even when st_mtime_ns did not move.
    That is exactly the comparison invalidate_if_disk_changed makes (tools/mcp_oauth_manager.py:352-356)."""
    old = json.dumps({"access_token": "AAAA", "token_type": "Bearer"}).encode()
    new = json.dumps({"access_token": "BBBB", "token_type": "Bearer"}).encode()
    manager, provider, tokens = _manager_with_provider(tmp_path, monkeypatch, old)
    force_reload = _force_reload_of(manager)
    provider._initialized = True
    before = tokens.stat()
    tokens.write_bytes(new)
    os.utime(tokens, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert asyncio.run(force_reload("srv")) is True
    assert provider._initialized is False, "the provider must re-read tokens from disk on its next flow"


def test_l1_14b_force_reload_falls_back_to_evict(tmp_path, monkeypatch):
    """L1-14, fallback half: once the private ``_initialized`` has moved (V2:593, :626), force_reload
    evicts the in-process entry and keeps the persisted OAuth state (tools/mcp_oauth_manager.py:339-342)."""
    body = json.dumps({"access_token": "AAAA", "token_type": "Bearer"}).encode()
    manager, _provider, tokens = _manager_with_provider(tmp_path, monkeypatch, body)
    force_reload = _force_reload_of(manager)
    key = manager._key("srv")
    manager._entries[key].provider = object()  # stands in for a provider whose private _initialized moved
    assert asyncio.run(force_reload("srv")) is True
    assert key not in manager._entries, "the fallback must evict the in-process entry"
    assert tokens.exists(), "evict must preserve the persisted OAuth state"


def test_l1_15_pick_cimd_port_never_returns_an_issued_port(monkeypatch):
    """L1-15, narrowed to the scope-neutral negative that P1-B6 names (REVIEW:72).

    BEHAVIOURAL RED at base: when every pinned port is already issued, the wrap-return
    (tools/mcp_oauth.py:1098, worktree line; base :1055) hands one back. The test does not choose
    between None, waiting and raising; that waits on B-BLK-01 and B-BLK-03.
    """
    from tools import mcp_oauth

    monkeypatch.setattr(mcp_oauth, "_assigned_cimd_ports", [])
    monkeypatch.setattr(mcp_oauth, "_bind_reserved", lambda port: port)  # no real bind; every port "free"
    issued = [mcp_oauth._pick_cimd_port() for _ in mcp_oauth._CIMD_PORTS]
    assert sorted(issued) == sorted(mcp_oauth._CIMD_PORTS), "precondition: the walk issues each pinned port once"
    try:
        sixth = mcp_oauth._pick_cimd_port()
    except Exception:
        return  # an exhaustion signal is allowed by this red
    assert sixth is None or sixth not in issued, (
        f"BEHAVIOURAL RED: the sixth pick returned the already-issued port {sixth}")


def test_l1_16_cancelled_hold_releases_the_fence_and_records_abandoned(tmp_path, _neutralize_webbrowser):
    """L1-16 and P1-B7: a CancelledError inside the leader's hold writes the terminal record
    abandoned/cancelled, frees the lock and propagates. A second release through the owner is a
    no-op that never touches another holder's descriptor. No browser opens."""
    acquire, release, read, hold_cls = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "read_authorize_record", "AuthorizeHold")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)

    async def scenario():
        hold = hold_cls(token, fd, server_name="srv", epoch="e16", deadline_wall=time.time() + 300)
        entered = asyncio.Event()

        async def leader():
            async with hold:
                entered.set()
                await asyncio.sleep(3600)

        task = asyncio.ensure_future(leader())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return hold

    hold = asyncio.run(scenario())
    record = read(token)
    assert isinstance(record, dict), record
    assert record["phase"] == "abandoned" and record["outcome"] == "cancelled"
    successor = acquire(token)
    assert isinstance(successor, int), "the lock must be genuinely free after a cancelled hold"
    try:
        hold.release()
        assert acquire(token) is None, "a second owner release must not unlock another holder's descriptor"
    finally:
        release(successor)
    assert _neutralize_webbrowser == []


@pytest.mark.no_isolate
def test_l1_17_follower_outcome_ends_lazy_connect_on_the_existing_cooldown(tmp_path, monkeypatch):
    """L1-17 and P1-B8, lazy-connect half. A follower outcome ends the attempt once, clears
    _server_connecting and is charged to the EXISTING cooldown (tools/mcp_tool_discovery.py:46-52,
    :195-203, :236-238). There is no new timer and no retry loop.

    ABSENCE RED at base: AuthorizationByPeer does not exist. Once the type exists, this half
    passes through the existing mechanism and acts as a control; the red half is L1-17b.
    """
    by_peer = _v3(FENCE, "AuthorizationByPeer")
    from tools import mcp_tool
    from tools import mcp_tool_discovery as discovery
    from tools import mcp_tool_loop

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_tool, "_MCP_AVAILABLE", True)
    name = "l117-lazy"
    monkeypatch.setitem(mcp_tool._lazy_server_configs, name,
                        {"url": "https://mcp.l117.example.invalid/mcp", "auth": "oauth"})
    connects = []

    async def follower_connect(server_name, _config):
        connects.append(server_name)
        raise by_peer("deferred")

    monkeypatch.setattr(discovery, "_discover_and_register_server", follower_connect)
    monkeypatch.setattr(mcp_tool_loop, "_ensure_mcp_loop", lambda: None)
    monkeypatch.setattr(mcp_tool_loop, "_run_on_mcp_loop", lambda factory, timeout=30: asyncio.run(factory()))
    try:
        assert discovery._ensure_lazy_server_connected(name) is False
        assert discovery._ensure_lazy_server_connected(name) is False
        assert connects == [name], "the existing cooldown must hold off the second attempt"
        assert name not in mcp_tool._server_connecting
        assert discovery._connect_cooldown_active(name)
    finally:
        discovery._clear_connect_failure(name)
        mcp_tool._server_connect_errors.pop(name, None)
        mcp_tool._server_connecting.discard(name)


_L117_SERVER = "l117b-oauth-srv"
_L117_CONFIG = {"url": "https://mcp.l117b.example.invalid/mcp", "auth": "oauth"}


def _scripted_task(name, steps):
    """A real MCPServerTask whose transport runs one scripted step per connect attempt.

    The last step repeats if the task is revived beyond the script. Tool deregistration is a
    no-op, because no tools were ever registered.
    """
    from tools.mcp_tool import MCPServerTask

    class _ScriptedTask(MCPServerTask):
        def __init__(self, server_name):
            super().__init__(server_name)
            self.script_calls = 0

        def _deregister_tools(self):
            self._registered_tool_names = []

        async def _run_http(self, config):
            self.script_calls += 1
            step = steps[min(self.script_calls, len(steps)) - 1]
            return await step(self)

    return _ScriptedTask(name)


async def _until(predicate, what, timeout=10.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


async def _stop(task, run_task):
    task._shutdown_event.set()
    task._reconnect_event.set()
    try:
        await asyncio.wait_for(run_task, timeout=10)
    except asyncio.TimeoutError:
        run_task.cancel()


@pytest.mark.no_isolate
def test_l1_17b_follower_outcome_parks_without_a_discovery_wake(tmp_path, monkeypatch):
    """L1-17 and P1-B8, carrier half. A follower outcome reaches run() like any connect failure and
    parks. The existing _auth_park carrier then keeps routine discovery from re-nudging the server
    until the token file changes (tools/mcp_tool_discovery.py:413-418), and it wakes exactly once
    after the leader's write.

    BEHAVIOURAL RED once AuthorizationByPeer exists: nothing arms _auth_park at runtime (the only
    write is the annotated initializer at tools/mcp_tool.py:382), so every pass re-nudges.
    ABSENCE RED before that.
    """
    by_peer = _v3(FENCE, "AuthorizationByPeer")
    from tools import mcp_tool
    from tools import mcp_tool_discovery as discovery
    from tools import mcp_tool_loop
    from tools.mcp_oauth import _get_token_dir, _safe_filename

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_tool, "_MCP_AVAILABLE", True)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_INTERVAL", _FAR)
    monkeypatch.setattr(mcp_tool, "_PARKED_RETRY_MAX_INTERVAL", _FAR)
    token = _get_token_dir(tmp_path) / f"{_safe_filename(_L117_SERVER)}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text('{"access_token": "stale-l117b", "token_type": "Bearer"}', encoding="utf-8")
    wakes = []
    # Wakes are counted at the discovery boundary; the counter deliberately does NOT revive the task.
    monkeypatch.setattr(mcp_tool_loop, "_signal_reconnect", lambda server: wakes.append(server.name) or True)

    async def follower(_task):
        raise by_peer("deferred")

    async def scenario():
        task = _scripted_task(_L117_SERVER, [follower])
        mcp_tool._servers[_L117_SERVER] = task
        run_task = asyncio.ensure_future(task.run(dict(_L117_CONFIG)))
        try:
            await _until(lambda: task.script_calls >= 1 and task._was_parked, "the follower's park")
            for _ in range(PASSES):
                discovery._select_new_servers({_L117_SERVER: dict(_L117_CONFIG)})
            silenced = wakes.count(_L117_SERVER)
            token.write_text('{"access_token": "leader-wrote-l117b", "token_type": "Bearer"}', encoding="utf-8")
            discovery._select_new_servers({_L117_SERVER: dict(_L117_CONFIG)})
            return silenced, wakes.count(_L117_SERVER) - silenced
        finally:
            await _stop(task, run_task)

    try:
        silenced, after_change = asyncio.run(scenario())
    finally:
        mcp_tool._servers.pop(_L117_SERVER, None)
        mcp_tool._server_connecting.discard(_L117_SERVER)
    assert silenced == 0, (
        f"BEHAVIOURAL RED: a parked follower was re-nudged {silenced} time(s) in {PASSES} discovery passes "
        "with the credentials unchanged; the follower outcome must arm the existing _auth_park carrier")
    assert after_change == 1, "after the leader's token write the follower must be woken exactly once"


# ── Fence-v3 additions: the reviewers' soundness objections (DOC-B-V3-SLICE2 section 2.3) ──────────


def test_v3_terminal_record_for_this_epoch_blocks_a_second_automatic_leader(tmp_path):
    """S-5 (per-epoch rule): after a terminal record for this epoch, no automatic second leader.
    Only an explicit login (forced or dashboard) may lead again, and a new epoch leads as normal."""
    acquire, release, decide, write = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "decide_under_fence",
        "write_authorize_record")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    try:
        write(token, _record("e-v3", phase="failed", outcome="unavailable", reason_class="oauthtokenerror"))
        same = ("s", 1)
        assert decide(token, stamp0=same, stamp_now=same, epoch="e-v3", explicit=False) == "unavailable"
        assert decide(token, stamp0=same, stamp_now=same, epoch="e-v3", explicit=True) == "lead"
        assert decide(token, stamp0=same, stamp_now=same, epoch="e-other", explicit=False) == "lead"
    finally:
        release(fd)


def test_v3_stale_in_progress_record_for_this_epoch_is_abandoned_not_led(tmp_path):
    """S-5 and S-6: a holder died mid-flow, so the lock is free while the record for this epoch is not
    terminal. A browser may already have opened for this epoch, so the decider must not lead
    automatically. It marks the record abandoned and reports unavailable."""
    acquire, release, decide, write, read = _v3(
        FENCE, "acquire_authorize_fence", "release_authorize_fence", "decide_under_fence",
        "write_authorize_record", "read_authorize_record")
    token = _token(tmp_path)
    fd = acquire(token)
    assert isinstance(fd, int)
    try:
        write(token, _record("e-crash", phase="awaiting_callback"))
        same = ("s", 1)
        assert decide(token, stamp0=same, stamp_now=same, epoch="e-crash", explicit=False) == "unavailable"
        record = read(token)
        assert isinstance(record, dict) and record["phase"] == "abandoned" and record["epoch"] == "e-crash"
    finally:
        release(fd)


def test_v3_ineligible_context_may_not_lead():
    """S-3 (eligibility before acquire): a suppressed background context may never try to lead. An
    explicit login may. The decision rests on the existing gates (tools/mcp_oauth.py:373-387, :457-459)."""
    eligible = _v3(FENCE, "authorize_eligible")
    from tools import mcp_oauth

    with mcp_oauth.suppress_interactive_oauth():
        assert eligible() is False
    with mcp_oauth.force_interactive_oauth():
        assert eligible() is True


# ── Layer 2: genuinely cross-process pure fence clients ─────────────────────────────────────────────

_FENCE_CLIENT = textwrap.dedent('''
    """Layer-2 pure fence client: no OAuth, no network, no browser, no port bind, no token."""
    import asyncio
    import json
    import os
    import sys
    import time
    from pathlib import Path

    repo_root, index, n_children, workdir = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4])
    sys.path.insert(0, repo_root)
    EPOCH = "layer2-epoch"
    result = {"index": index, "pid": os.getpid(), "role": None, "decision": None, "error": None}
    result_path = workdir / f"result-{index}.json"


    def finish(code):
        result_path.write_text(json.dumps(result), encoding="utf-8")
        sys.exit(code)


    try:
        from tools import mcp_oauth as fence
        acquire = fence.acquire_authorize_fence
        release = fence.release_authorize_fence
        decide = fence.decide_under_fence
        hold_cls = fence.AuthorizeHold
    except Exception as exc:  # the honest red at base: the fence-v3 API does not exist yet
        result["error"] = f"{type(exc).__name__}: {exc}"
        finish(3)

    token = workdir / "mcp-tokens" / "layer2.json"  # the fence is keyed on this path; no token file is written
    stamp_file = workdir / "outcome-stamp.txt"      # a dummy change counter standing in for the credential stamp


    def stamp():
        try:
            return stamp_file.read_text(encoding="utf-8")
        except OSError:
            return None


    (workdir / f"ready-{index}").write_text("1", encoding="utf-8")
    barrier_deadline = time.monotonic() + 30
    while not (workdir / "go").exists():
        if time.monotonic() > barrier_deadline:
            result["error"] = "barrier timed out"
            finish(4)
        time.sleep(0.001)

    stamp0 = stamp()
    fd = acquire(token)
    if fd is not None:
        result["role"] = "leader"
        result["decision"] = decide(token, stamp0=stamp0, stamp_now=stamp(), epoch=EPOCH, explicit=False)
        if result["decision"] == "lead":
            async def lead():
                async with hold_cls(token, fd, server_name="layer2", epoch=EPOCH, deadline_wall=time.time() + 60):
                    hold_deadline = time.monotonic() + 30
                    while len(list(workdir.glob("attempted-*"))) < n_children - 1:
                        if time.monotonic() > hold_deadline:
                            raise RuntimeError("the followers never attempted")
                        await asyncio.sleep(0.005)
                    stamp_file.write_text(f"written-by-{os.getpid()}", encoding="utf-8")

            try:
                asyncio.run(lead())
            except Exception as exc:
                result["error"] = f"{type(exc).__name__}: {exc}"
                finish(5)
        else:
            release(fd)
    else:
        result["role"] = "follower"
        (workdir / f"attempted-{index}").write_text("1", encoding="utf-8")
        wait_deadline = time.monotonic() + 30
        while time.monotonic() < wait_deadline:
            again = acquire(token)
            if again is not None:
                try:
                    result["decision"] = decide(token, stamp0=stamp0, stamp_now=stamp(), epoch=EPOCH, explicit=False)
                finally:
                    release(again)
                break
            time.sleep(0.005)
        else:
            result["error"] = "the holder never released"
            finish(6)
    finish(0)
''')


def _await_barrier(children, workdir, n_children, timeout=60.0):
    """Wait until every child is at the barrier, or until any child has exited (for example the import red)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = sum((workdir / f"ready-{index}").exists() for index in range(n_children))
        if ready == n_children or any(child.poll() is not None for child in children):
            return
        time.sleep(0.01)
    raise AssertionError("the Layer-2 children never reached the barrier")


def _read_result(workdir, index):
    path = workdir / f"result-{index}.json"
    if not path.exists():
        return {"index": index, "role": None, "decision": None,
                "error": "no result file (the child died before writing one)"}
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("n_children", [1, LAYER2_N], ids=["control-n1", f"n{LAYER2_N}"])
def test_layer2_pure_fence_clients(tmp_path, n_children):
    """Layer 2: real child processes contend for one fence after a file barrier. Every leader holds
    until every other child has attempted, so the contention is real, not accidental.

    The required outcome, counted at the fence and never by error text: exactly one leader, whose
    decision is "lead", and N-1 followers, each of which adopts the outcome ("adopted") through the
    dummy stamp the leader writes. N = 1 is the control: one leader and no followers.

    RED at base: every child fails importing the fence-v3 API, so zero leaders are counted.
    Children are written to tmp_path and run with sys.executable, in the shape of
    tests/tools/test_mcp_discovery_cross_process.py:42-138. Under scripts/run_tests_isolated.py
    they run inside its Windows Job Object (REVIEW:99).
    """
    script = tmp_path / "fence_client.py"
    script.write_text(_FENCE_CLIENT, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = os.environ.copy()
    env["HERMES_HOME"] = str(home)
    children = [
        subprocess.Popen(
            [sys.executable, str(script), str(_REPO_ROOT), str(index), str(n_children), str(tmp_path)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for index in range(n_children)
    ]
    outputs = []
    try:
        _await_barrier(children, tmp_path, n_children)
        (tmp_path / "go").write_text("1", encoding="utf-8")
        outputs = [child.communicate(timeout=90) for child in children]
    finally:
        (tmp_path / "go").touch(exist_ok=True)
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    results = [_read_result(tmp_path, index) for index in range(n_children)]
    errors = [result["error"] for result in results if result.get("error")]
    assert not errors, (
        f"ABSENCE RED at base (each child fails importing the fence-v3 API): {errors}; "
        f"stderr tails: {[output[1][-300:] for output in outputs]}")
    roles = [result["role"] for result in results]
    assert roles.count("leader") == 1, f"exactly one leader per (token_dir, safe_server_name), saw {roles}"
    assert roles.count("follower") == n_children - 1, roles
    leader = next(result for result in results if result["role"] == "leader")
    assert leader["decision"] == "lead"
    follower_decisions = [result["decision"] for result in results if result["role"] == "follower"]
    assert follower_decisions == ["adopted"] * (n_children - 1), follower_decisions
