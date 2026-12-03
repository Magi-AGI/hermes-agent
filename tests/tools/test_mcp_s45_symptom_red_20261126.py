"""S4.5.3 symptom RED: a same-size token rotation whose mtime does not move is served stale.

NEVER EXECUTED. This file was authored in a no-execution pass (stamp 20261126T140000Z, lane B session
271005c4-57b5-42de-aa97-6cd1e533d97f). It has not been run, imported, collected or compiled. Every
expectation below is a prediction.

Item
----
S4.5.3. PLAN-02-TRACKS-HOST-HARDENING.md:348 reads: "A same-size token rewrite in the same tick
invalidates the cache ... Fails today: bare .stat().st_mtime_ns at mcp_oauth_manager.py:352". The
symptom recorded there is "a rotated token served stale". The item belongs to the original S4.5
fault family, "MCP OAuth backoff + token-change" (PLAN-02:52).

Why it is RED today
-------------------
tools/mcp_oauth_manager.py is not one of the lane's modified files, so the base and working-tree
lines are the same.

MCPOAuthManager.invalidate_if_disk_changed compares ONLY st_mtime_ns: it reads the value at
tools/mcp_oauth_manager.py:352, and at :355-356 it returns False when that value equals the stored
one. Take a token rewritten in place at the same size whose mtime does not move, because the
rewrite landed in the same filesystem tick or a sync tool restored the mtime. It is reported
unchanged, provider._initialized stays True, and the provider keeps the superseded token.

This file reproduces that with an in-place rewrite followed by os.utime to restore the mtime, then
asserts that the detector reports the change.

Expected outcome
----------------
Only test_same_size_rotation_with_unmoved_mtime_is_detected is expected to FAIL. The other three are
CONTROLS, expected to PASS today and after any correct fix:
- an untouched file never reads as changed (the hot path calls the detector on every request,
  tools/mcp_oauth_manager.py:209-213);
- a missing token file reads as unchanged without raising (:353-354);
- a rotation that does move the mtime is still detected.

Separable by construction
-------------------------
This is a new file. It uses only base symbols: MCPOAuthManager, reset_manager_for_tests (:417),
get_or_build_provider and invalidate_if_disk_changed. It touches none of the deferred
work-in-progress: no authorize fence, no _auth_park, no credential_stamp, and nothing about
tools/mcp_tool_server_run.py:440.

The deferred work-in-progress already holds a red for the same symptom, in the working tree at
tests/tools/test_mcp_oauth_manager.py:1033-1086. It is not reused, for two reasons. It sits in a
deferred modified file. And its precondition, that utils.file_signature is unchanged across an
in-place rewrite (:1073-1074), only holds where st_ctime_ns is a creation time (NTFS). This file
asserts only size and mtime, which are exactly what the current detector compares, so it does not
depend on the host OS.

False-green exclusions
----------------------
- The provider is built with a fixed redirect_port, so no CIMD port is picked and no socket is bound
  at build time (tools/mcp_oauth.py:1112-1133 and :1195, working tree).
- The token file exists before the build, because a non-interactive build with no cached tokens
  raises (tools/mcp_oauth_manager.py:316-319).
- Every detector call in a test runs inside ONE event loop, since entry.lock is an asyncio.Lock (:40).
- No assertion matches log or error text.

At risk when the eventual fix lands (this pass does not touch them):
tests/tools/test_mcp_oauth_manager.py, and tests/tools/test_mcp_tool_401_handling.py (it exercises
handle_401/_recover_401, which calls the detector at :368).
"""

import asyncio
import json
import os

SERVER = "s453-red-srv"
URL = "https://mcp.s453red.example.invalid/mcp"
OAUTH_CFG = {"redirect_port": 49374}  # a fixed port: no CIMD pick and no socket bound at build time


def _body(access_token):
    return json.dumps({"access_token": access_token, "token_type": "Bearer"}).encode()


def _manager_over(tmp_path, monkeypatch, body):
    """Build a real MCPOAuthManager with a provider over a cached token file.

    The file sits at the path the detector watches: <HERMES_HOME>/mcp-tokens/<server>.json.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from tools.mcp_oauth_manager import MCPOAuthManager, reset_manager_for_tests

    reset_manager_for_tests()
    token = tmp_path / "mcp-tokens" / f"{SERVER}.json"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_bytes(body)
    manager = MCPOAuthManager()
    provider = manager.get_or_build_provider(SERVER, URL, dict(OAUTH_CFG))
    assert provider is not None, "precondition: an OAuth provider must build over cached tokens"
    return manager, provider, token


def _rewrite_in_place_keeping_size_and_mtime(path, body):
    before = path.stat()
    with open(path, "r+b") as handle:
        handle.seek(0)
        handle.write(body)
        handle.truncate()
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert after.st_size == before.st_size, "precondition: the rotation keeps the file size"
    assert after.st_mtime_ns == before.st_mtime_ns, "precondition: the rotation does not move st_mtime_ns"


def test_same_size_rotation_with_unmoved_mtime_is_detected(tmp_path, monkeypatch):
    """RED today: the detector misses a same-size rotation whose mtime did not move (S4.5.3)."""
    old, new = _body("AAAA"), _body("BBBB")
    assert len(old) == len(new), "precondition: equal-length token bodies"
    manager, provider, token = _manager_over(tmp_path, monkeypatch, old)

    async def scenario():
        assert await manager.invalidate_if_disk_changed(SERVER) is True, "precondition: first observation"
        assert await manager.invalidate_if_disk_changed(SERVER) is False, "precondition: settled"
        provider._initialized = True
        _rewrite_in_place_keeping_size_and_mtime(token, new)
        return await manager.invalidate_if_disk_changed(SERVER)

    changed = asyncio.run(scenario())
    assert changed is True, (
        "RED (S4.5.3): a same-size token rotation whose mtime did not move was reported unchanged; "
        "tools/mcp_oauth_manager.py:352-356 compares only st_mtime_ns, so the provider keeps "
        "serving the superseded token")
    assert provider._initialized is False, "the provider must re-read the rotated token from disk"


def test_untouched_token_file_never_reads_as_changed(tmp_path, monkeypatch):
    """CONTROL, expected green today and after the fix.

    The hot path calls the detector on every request, so an untouched file must never read as changed.
    """
    manager, _provider, _token = _manager_over(tmp_path, monkeypatch, _body("AAAA"))

    async def scenario():
        first = await manager.invalidate_if_disk_changed(SERVER)
        later = []
        for _ in range(5):
            later.append(await manager.invalidate_if_disk_changed(SERVER))
        return first, later

    first, later = asyncio.run(scenario())
    assert first is True, "the first observation of a cached token file reports a change"
    assert later == [False] * 5, "an untouched token file must never read as changed"


def test_missing_token_file_reads_as_unchanged_without_raising(tmp_path, monkeypatch):
    """CONTROL, expected green today and after the fix.

    A missing token file reads as unchanged rather than raising (tools/mcp_oauth_manager.py:353-354).
    """
    manager, _provider, token = _manager_over(tmp_path, monkeypatch, _body("AAAA"))

    async def scenario():
        await manager.invalidate_if_disk_changed(SERVER)
        token.unlink()
        return await manager.invalidate_if_disk_changed(SERVER)

    assert asyncio.run(scenario()) is False, "a missing token file must read as unchanged, not raise"


def test_rotation_that_moves_mtime_is_detected(tmp_path, monkeypatch):
    """CONTROL, expected green today and after the fix: the existing positive path keeps working."""
    manager, provider, token = _manager_over(tmp_path, monkeypatch, _body("AAAA"))

    async def scenario():
        await manager.invalidate_if_disk_changed(SERVER)
        provider._initialized = True
        before = token.stat()
        token.write_bytes(_body("CCCC"))
        os.utime(token, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        return await manager.invalidate_if_disk_changed(SERVER)

    assert asyncio.run(scenario()) is True, "a rotation that moves the mtime must still be detected"
    assert provider._initialized is False
