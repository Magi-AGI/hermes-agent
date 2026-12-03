"""Cron's unattended MCP discovery must run with interactive OAuth suppressed.

NEVER EXECUTED. Authored in a static, no-execution pass (stamp 20261126T210000Z, lane B session
271005c4-57b5-42de-aa97-6cd1e533d97f), then amended statically after review (stamp 20261126T213500Z:
the first test now asserts its parent context is interactive before the call). It has not been run,
collected, imported or compiled, so every expected outcome below is a prediction, not a measurement.

Why cron needs it
-----------------
A cron tick is unattended. Nobody watches its output, nobody can complete a browser OAuth flow, and on
Windows a DEVNULL stdin can still pass ``isatty`` (the reason the gateway gives at
``gateway/run.py:1884-1887``). Every other unattended discovery call site already runs with
interactive OAuth suppressed:

- ``hermes_cli/mcp_startup.py:166-173`` (``_discover_mcp_tools_without_interactive_oauth``), which
  falls back to ``nullcontext`` when ``tools.mcp_oauth`` cannot be imported;
- ``gateway/run.py:1889-1892`` (``_discover_gateway_mcp_tools``), pinned by
  ``tests/gateway/test_gateway_mcp_oauth_unattended.py``, whose shape the first test below mirrors.

Cron does not. The reserved call site is ``cron/scheduler.py:1796``, the bare
``_mcp_tools = discover_mcp_tools()`` inside ``_init_cron_mcp_tools`` (def at ``:1786``), whose sole
caller is the job setup at ``:2399``. Suppression belongs at this call site, not inside discovery,
because ``discover_mcp_tools`` also serves attended callers such as the CLI's explicit
``/reload-mcp`` (``hermes_cli/cli_info_mixin.py:931``). ``tests/cron/test_scheduler_mcp_init.py``
only checks that ``no_agent`` jobs skip discovery. The reservation itself is NOT implemented here:
it would run that one call inside ``suppress_interactive_oauth()``, with the same optional-import
fallback as the CLI precedent.

Precedence (``tools/mcp_oauth.py:373-387``): suppression > forced > ``mcp.interactive_oauth`` >
console check. ``force_interactive_oauth()`` and ``suppress_interactive_oauth()``
(``tools/mcp_oauth.py:403-421``) each set one ContextVar and restore it on exit
(``tools/mcp_dashboard_oauth.py:21-28``).

The two tests
-------------
1. ``test_cron_mcp_discovery_suppresses_interactive_oauth`` is the RED, expected to FAIL until the
   reservation lands. It calls the reserved call site inside ``force_interactive_oauth()``. Today
   nothing at ``:1796`` suppresses that, so ``_is_interactive()`` returns True inside discovery
   (``tools/mcp_oauth.py:383-384``) and the assertion fails. With the wrap, suppression wins
   (``:381-382``) and it passes. Because of the forced parent it cannot pass by accident on a
   non-console pytest stdin. Suppression is checked before forced, so a context that arrived
   already suppressed would report False too; the test therefore asserts, inside the forced block
   and before the call, that ``_is_interactive()`` is True. Inherited suppression then fails as a
   precondition instead of passing, so a False from discovery can only come from cron's own call.
   It also pins the console check to True, modelling the most exposed host, so a weaker fix that
   only drops the forced flag still fails, provided the test home's config does not refuse
   unattended OAuth (an unset key allows it, ``tools/mcp_oauth.py:356-357``).
2. ``test_cron_mcp_discovery_cached_token_path_still_succeeds`` is the CONTROL for Codex review point
   CX:30, expected to PASS today AND after the reservation lands. Suppression may only stop a sign-in
   prompt from opening. A server whose token is already cached needs no prompt, so its discovery must
   still complete and be reported. The stub stands in for that server at the scheduler seam: it
   returns tools without consulting interactivity. It does not exercise a real OAuth provider. The
   rule that keeps such a server working when nothing is interactive is
   ``tools/mcp_oauth_manager.py:316-319``: a non-interactive build refuses only when no tokens are
   cached.

Test mechanics
--------------
- Discovery is patched where production reads it: ``_init_cron_mcp_tools`` imports
  ``discover_mcp_tools`` from ``tools.mcp_tool_discovery`` at call time (``cron/scheduler.py:1795``).
- The stubs only record. No assertion runs inside them, because ``_init_cron_mcp_tools`` turns
  any exception into a logged warning (``:1789``, ``:1799-1800``).
- ``tests/cron/conftest.py``'s autouse fixtures pin ``HERMES_MODEL`` (``:48-52``) and reset the
  gateway session ContextVars in ``gateway.session_context._VAR_MAP`` (``:55-72``). Neither touches
  the OAuth ContextVars, and neither test depends on them.
- No ``no_isolate`` marker. Both context managers are token-scoped and ``monkeypatch`` undoes every
  patch, so nothing outlives a test. The call is synchronous, so no thread hop is involved. The same
  reasoning is recorded at ``tests/tools/test_mcp_background_oauth.py:141-143``.
"""

from __future__ import annotations

import logging


def test_cron_mcp_discovery_suppresses_interactive_oauth(monkeypatch):
    """RED until the reservation at ``cron/scheduler.py:1796`` lands."""
    from cron import scheduler
    from tools import mcp_oauth as _mcp_oauth
    from tools import mcp_tool_discovery as _mcp_discovery
    from tools.mcp_oauth import _is_interactive, force_interactive_oauth

    # The most exposed host has a real console. With this pinned, a fix that only drops the forced
    # flag (for example outside_login_context()) still reports True, unless the test home's config
    # refuses unattended OAuth (an unset key allows it, tools/mcp_oauth.py:356-357).
    monkeypatch.setattr(_mcp_oauth, "_stdin_is_console", lambda: True)
    seen: list = []

    def _record_interactivity(*_args, **_kwargs):
        seen.append(_is_interactive())
        return []

    monkeypatch.setattr(_mcp_discovery, "discover_mcp_tools", _record_interactivity)
    with force_interactive_oauth():  # even a "forced interactive" parent context must be overridden
        assert _is_interactive() is True, (
            "precondition: the parent context must be interactive before cron runs. It is not, so it "
            "arrived already suppressed (checked before forced, tools/mcp_oauth.py:381-384), and a "
            "False from discovery would not be cron's doing.")
        scheduler._init_cron_mcp_tools("cron-oauth-unattended")

    assert len(seen) == 1, "precondition: _init_cron_mcp_tools must call discover_mcp_tools exactly once"
    assert seen[0] is False, (
        "RED: cron's unattended MCP discovery ran with interactive OAuth allowed. "
        "cron/scheduler.py:1796 calls discover_mcp_tools() with no suppress_interactive_oauth() "
        "around it, so the forced-interactive parent context reached discovery and _is_interactive() "
        "returned True (tools/mcp_oauth.py:383-384). A cron tick could start a browser sign-in that "
        "nobody can complete.")


def test_cron_mcp_discovery_cached_token_path_still_succeeds(monkeypatch, caplog):
    """CONTROL: green today and after the reservation lands (Codex review point CX:30)."""
    from cron import scheduler
    from tools import mcp_tool_discovery as _mcp_discovery

    job_id = "cron-cached-token-control"  # no digits, so the only number in the report is the count
    cached_tools = ["mcp_cached_lookup", "mcp_cached_search", "mcp_cached_fetch"]
    calls: list = []

    def _cached_token_discovery(*args, **kwargs):
        calls.append((args, kwargs))
        return list(cached_tools)

    monkeypatch.setattr(_mcp_discovery, "discover_mcp_tools", _cached_token_discovery)
    with caplog.at_level(logging.INFO, logger=scheduler.logger.name):
        scheduler._init_cron_mcp_tools(job_id)

    assert len(calls) == 1, "discovery must run exactly once for the job"
    ours = [r for r in caplog.records if r.name == scheduler.logger.name]
    assert not [r for r in ours if r.levelno >= logging.WARNING], (
        "cached-token discovery fell into the non-fatal except branch "
        "(cron/scheduler.py:1799-1800) instead of completing")
    reports = [r.getMessage() for r in ours if r.levelno == logging.INFO and job_id in r.getMessage()]
    assert any(f" {len(cached_tools)} " in message for message in reports), (
        "the job did not report its cached-token MCP tools: the success log at "
        "cron/scheduler.py:1798 is missing")
