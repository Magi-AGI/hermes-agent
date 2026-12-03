"""R8: a server that legitimately lists ZERO tools (the Unity MCP bridge while the Unity Editor is
closed) is cached as an EMPTY entry, not deleted.

Why (Lake's install): 3 of 8 cached MCP servers are ``unity-*``. Each live connect spawns a
``relay_win.exe`` (~1.4 GiB commit), and relay accumulation has driven the machine to 98% commit.
Deleting the entry would make every startup live-connect them; an empty entry keeps the lazy
startup free while still preventing removed tools from being resurrected.

Contract:
1. a successful zero-tool list writes ``tools: []`` with the fingerprint (and the response's own
   hints, none here, so TTL-less);
2. the next lazy startup registers nothing and makes NO connection;
3. a later real connect, or a ``tools/list_changed`` refresh, publishes the real list and rewrites
   the entry.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import mcp.types as types
import pytest

import tools.mcp_tool as mcp
from tools import mcp_schema_cache as cache
from tools import mcp_tool_registration as registration
from tools.mcp_tool import MCPServerTask
from tools.registry import ToolRegistry

_NAME = "unity_editor_bridge"
_CFG = {"command": "unity-relay", "args": ["--stdio"], "lazy": True}
_STATE = ("_servers", "_server_connecting", "_server_connect_failures", "_server_connect_errors",
          "_server_connect_retry_after", "_server_scope_keys",
          "_lazy_server_configs", "_lazy_server_fingerprints", "_lazy_server_tool_names")


@pytest.fixture(autouse=True)
def _isolated_mcp_state():
    saved = {name: getattr(mcp, name).copy() for name in _STATE if hasattr(mcp, name)}
    for name in _STATE:
        if hasattr(mcp, name):
            getattr(mcp, name).clear()
    yield
    for name, value in saved.items():
        getattr(mcp, name).clear()
        getattr(mcp, name).update(value)


def _tool(name):
    return types.Tool.model_validate({"name": name, "description": name, "inputSchema": {"type": "object"}})


def _server(tools):
    server = MCPServerTask(_NAME)
    server._config = dict(_CFG)
    server._tools = list(tools)
    server._list_cache_meta = {}
    return server


def _lazy_startup(connect):
    """The real suppressed startup discovery -> register_mcp_servers lazy pass, with the network
    connect replaced by *connect* (it must not be reached for a cache hit)."""
    from hermes_cli import mcp_startup

    def _run_inline(factory, timeout=30):
        return asyncio.run(factory() if callable(factory) else factory)

    with (
        patch("tools.mcp_tool_config._load_mcp_config", return_value={_NAME: dict(_CFG)}),
        patch.object(mcp, "_ensure_mcp_sdk", return_value=True),
        patch("tools.mcp_tool_loop._ensure_mcp_loop"),
        patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=_run_inline),
        patch("tools.mcp_tool_discovery._discover_and_register_server", side_effect=connect),
    ):
        mcp_startup._discover_mcp_tools_without_interactive_oauth()


def test_zero_tool_server_is_cached_empty_and_lazy_startup_never_connects():
    with patch("tools.registry.registry", ToolRegistry()), \
            patch.object(registration, "_select_utility_schemas", return_value=[]):
        # A previously cached tool (the Editor was open last time).
        registration._register_server_tools(_NAME, _server([_tool("manage_scene")]), _CFG)
        fingerprint = cache.config_fingerprint(_CFG)
        assert [t["name"] for t in cache.get_cached_entry(_NAME, fingerprint)["tools"]] == ["manage_scene"]

        # Editor closed: a successful live list with zero tools.
        assert registration._register_server_tools(_NAME, _server([]), _CFG) == []
        entry = cache.get_cached_entry(_NAME, fingerprint)
        assert entry is not None, "the entry must be written empty, not deleted"
        assert entry["tools"] == [] and entry["fingerprint"] == fingerprint
        assert "ttl_ms" not in entry and "written_at" not in entry, "TTL-less: no hint in the response"

    # Next startup (a fresh process: new registry, empty connect bookkeeping): a lazy hit that
    # registers nothing and connects nothing.
    for name in _STATE:
        if hasattr(mcp, name):
            getattr(mcp, name).clear()
    connects = []

    async def must_not_connect(name, cfg):
        connects.append(name)
        raise AssertionError("an empty cached manifest must not trigger a live connect")

    with patch("tools.registry.registry", ToolRegistry()) as fresh:
        _lazy_startup(must_not_connect)
        assert connects == []
        assert fresh.get_tool_names_for_toolset(f"mcp-{_NAME}") == []


def test_later_real_connect_or_refresh_publishes_the_real_list():
    with patch("tools.registry.registry", ToolRegistry()) as reg, \
            patch.object(registration, "_select_utility_schemas", return_value=[]):
        fingerprint = cache.config_fingerprint(_CFG)
        server = _server([])
        server._registered_tool_names = registration._register_server_tools(_NAME, server, _CFG)
        assert cache.get_cached_entry(_NAME, fingerprint)["tools"] == []

        # Editor opened: the server announces tools/list_changed; the refresh publishes the list.
        async def listing(**_kwargs):
            return types.ListToolsResult.model_validate(
                {"tools": [_tool("manage_gameobject").model_dump(by_alias=True)], "ttlMs": 300_000})

        server.session = SimpleNamespace(list_tools=listing)
        server.initialize_result = SimpleNamespace(capabilities=SimpleNamespace(tools=object()))
        asyncio.run(server._refresh_tools())
        assert server._registered_tool_names == [f"mcp__{_NAME}__manage_gameobject"]
        assert reg.get_tool_names_for_toolset(f"mcp-{_NAME}") == [f"mcp__{_NAME}__manage_gameobject"]
        entry = cache.get_cached_entry(_NAME, fingerprint)
        assert [t["name"] for t in entry["tools"]] == ["manage_gameobject"]
        assert entry["ttl_ms"] == 300_000

        # A fresh real connect (initial registration path) publishes likewise.
        fresh = _server([_tool("manage_asset")])
        assert registration._register_server_tools(_NAME, fresh, _CFG)
        assert "manage_asset" in [t["name"] for t in cache.get_cached_entry(_NAME, fingerprint)["tools"]]


# ── S4.5.8 / S4.5.9 — application-backed liveness vs the zero-tool write-through ─────────────
#
# Lane B / Track S4.5, items S4.5.8 and S4.5.9 (Q10 "Unity liveness"; R-U.1 + R-U.2).
#
# R8 above is the GOOD half of the write-through: an empty entry is cheaper than a relay spawn
# and stops removed tools from resurrecting. The audit found its missing half. The docstring at
# ``tools/mcp_tool_registration.py:367-379`` states the rule unconditionally —
#
#     "The entry always mirrors the published list, INCLUDING an empty one: ``tools: []`` with
#      the fingerprint and that response's own hints."
#
# — so one ``tools/list`` taken while the Unity Editor was closed overwrote a 44-tool manifest
# with ``tools: []``, and under ``lazy: true`` nothing can repair it: ``_ensure_lazy_server_connected``
# (``tools/mcp_tool_discovery.py:223-247``) only fires on a real call to an ALREADY-REGISTERED
# tool, and zero tools were registered. That is the terminal state on Lake's install (three
# ``unity-*`` rows, 2 prompt utilities each, no domain tools).
#
# The designed fix is upstream ``eb5d735e9a`` ("Application-backed MCP servers: live endpoint per
# attempt, tools follow app liveness, errors and the tool catalog say why", NS-943 / #119050),
# which adds ``tools/mcp_liveness.py`` (+178) — ABSENT from this tree, verified by
# ``ls tools/mcp_liveness.py`` -> No such file. Both tests below therefore stub the ported seam
# (``tools.mcp_liveness.unavailable_details``) rather than import it: the defect under test is
# that production code never ASKS about app liveness, not that the module is missing.
#
# Fully offline: no Unity, no bridge file, no relay process, no socket, no sleep.
#
# Status: RED-UNVERIFIED (awaiting a coordinator test slot) — authored, never executed.


def _server_named(name, tools):
    """``_server`` for a server other than ``_NAME`` (the undeclared control case)."""
    server = MCPServerTask(name)
    server._config = dict(_CFG)
    server._tools = list(tools)
    server._list_cache_meta = {}
    return server


def _stub_liveness(monkeypatch, *, down, app_name="Unity Editor"):
    """Install the ``tools.mcp_liveness`` seam ``eb5d735e9a`` introduces, reporting the backing
    app of every server in *down* as not running. Returns ``(sentence, asked)`` where *asked*
    records which server names production code consulted.

    The stub mirrors upstream's return contract exactly:
    ``unavailable_details(name) -> (declaration, Status, sentence) | None`` with
    ``Status.state == "app_not_running"`` and ``retry == "after_user_action"``.
    """
    import sys
    from types import ModuleType

    sentence = f"{app_name} is not running. Start {app_name}, then try again."
    asked: list = []
    status = SimpleNamespace(
        state="app_not_running",
        retry="after_user_action",
        user_action=f"Start {app_name}, then try again.",
        availability=SimpleNamespace(state="available", version=None, path=None, offerable=True))
    decl = SimpleNamespace(name=app_name)

    def unavailable_details(server_name):
        asked.append(server_name)
        return (decl, status, sentence) if server_name in down else None

    module = ModuleType("tools.mcp_liveness")
    module.unavailable_details = unavailable_details
    module.status = lambda server_name: status if server_name in down else None
    monkeypatch.setitem(sys.modules, "tools.mcp_liveness", module)
    import tools as _tools_pkg
    monkeypatch.setattr(_tools_pkg, "mcp_liveness", module, raising=False)
    return sentence, asked


@pytest.mark.no_isolate
def test_zero_tool_publish_must_not_erase_the_manifest_of_a_known_down_app(monkeypatch):
    """S4.5.9: a ``tools: []`` response while the backing app is KNOWN DOWN must not overwrite a
    cached non-empty manifest.

    Red-first. ``_write_schema_cache`` (``tools/mcp_tool_registration.py:367-396``) builds its
    payload from ``_tools_payload(server, should_register)`` and hands it straight to
    ``write_cache_entry`` with no liveness consult anywhere on the path, so the 44-tool entry is
    replaced by ``[]`` and the final ``assert`` on the surviving names fails (observed: ``[]``).
    ``asked`` is also empty, pinning the structural cause: nothing asked whether the app was down.

    The second half keeps the fix honest: for a server with NO liveness declaration the R8
    behaviour above is unchanged (an empty entry is still written), so "never overwrite with an
    empty list" is not a passing implementation.
    """
    sentence, asked = _stub_liveness(monkeypatch, down={_NAME})
    fingerprint = cache.config_fingerprint(_CFG)
    real = [_tool(f"manage_{i:02d}") for i in range(44)]

    with patch("tools.registry.registry", ToolRegistry()), \
            patch.object(registration, "_select_utility_schemas", return_value=[]):
        # The Editor was open: the real 44-tool manifest is cached (Lake's qcellect row shows the
        # same shape — 44 tools — which is where the audit's "44 tools" figure comes from).
        registration._register_server_tools(_NAME, _server(real), _CFG)
        assert len(cache.get_cached_entry(_NAME, fingerprint)["tools"]) == 44

        # Editor closed. The relay still answers tools/list — successfully, with zero tools.
        registration._register_server_tools(_NAME, _server([]), _CFG)
        entry = cache.get_cached_entry(_NAME, fingerprint)

    assert entry is not None, "the entry must not be deleted (that would force a relay spawn)"
    assert [t["name"] for t in entry["tools"]] == [t.name for t in real], (
        "a tools:[] response from a known-down app must NOT overwrite the cached manifest; "
        f"the liveness state was {sentence!r}")
    assert _NAME in asked, (
        "_write_schema_cache must consult app liveness before mirroring an EMPTY list; "
        "tools/mcp_tool_registration.py:367-396 asks nothing")

    # Control: an undeclared server keeps R8 exactly as it is (empty entry, no relay at startup).
    plain = "plain_stdio_server"
    with patch("tools.registry.registry", ToolRegistry()), \
            patch.object(registration, "_select_utility_schemas", return_value=[]):
        registration._register_server_tools(plain, _server_named(plain, [_tool("do_thing")]), _CFG)
        registration._register_server_tools(plain, _server_named(plain, []), _CFG)
        plain_entry = cache.get_cached_entry(plain, cache.config_fingerprint(_CFG))
    assert plain_entry is not None and plain_entry["tools"] == [], (
        "R8 is unchanged for a server with no liveness declaration: the write-through refusal "
        "must be gated on known-down app liveness, not on emptiness alone")


@pytest.mark.no_isolate
def test_deferred_catalog_says_the_app_is_not_running_instead_of_hiding_the_server(monkeypatch):
    """S4.5.8 (catalog half): with the Editor closed the tool catalog must SAY "app not running",
    not present a silently empty tool surface.

    Red-first. ``build_catalog_listing_with_form`` (``tools/tool_search_catalog.py:236-286``)
    renders only the ``deferrable`` tool-defs it is handed and returns ``(None, "none")`` at
    ``:252-253`` when that list is empty — it has no notion of a server whose tools are gated by
    an unavailable app (upstream adds ``hidden_declared_sources()`` for exactly this). So the
    first assertion fails with ``form == "none"`` / ``text is None``: the catalog is silent, which
    is the observed Unity symptom.

    The ``plain_http`` control blocks the trivial fix "list every toolset whose check_fn is
    False" — only a server with a liveness declaration may be explained this way.
    """
    from tools.tool_search_catalog import build_catalog_listing_with_form

    sentence, asked = _stub_liveness(monkeypatch, down={_NAME})
    reg = ToolRegistry()
    # What Lake's registry actually holds for each unity-* server: the 2 prompt utilities that
    # survive the zero-tool row, both call-gated shut because the app is down.
    for owner, util in ((_NAME, "get_prompt"), (_NAME, "list_prompts"),
                        ("plain_http", "health_check")):
        tool_name = f"mcp__{owner}__{util}"
        reg.register(tool_name, f"mcp-{owner}",
                     {"name": tool_name, "description": util,
                      "parameters": {"type": "object", "properties": {}}},
                     lambda **_kw: "", check_fn=lambda: False, description=util)

    with patch("tools.registry.registry", reg):
        text, form = build_catalog_listing_with_form([])

    assert text is not None and form != "none", (
        "a declared server whose app is down must still appear in the deferred catalog with a "
        "reason; tool_search_catalog.py:252-253 returns ('none') and says nothing")
    assert _NAME in text, "the catalog must name the server whose tools are unavailable"
    assert sentence in text, (
        "the catalog must carry the liveness sentence verbatim (state + one user action), so the "
        "user is told to open Unity rather than shown an empty tool list")
    assert "plain_http" not in text, (
        "only a server with a liveness declaration is explained this way; an ordinary gated "
        "toolset must not be advertised as app-unavailable")
    assert _NAME in asked, "the catalog must consult tools.mcp_liveness for declared servers"
