"""Grant gate for ``internal_relay.allow_session_injection`` (lane M, item OA2-Q) -- RED.

Contract: ``E:/GitHub/Magi-AGI/_hermes-hardening-audit-20261123/CONTRACT-LANE-M-M1-SECURITY-20261126.md``
clauses G-1 .. G-8 (PROPOSED, unratified). Coordinator ruling R-58 governs the value rule:
ALLOW iff ``failure is None`` AND the read value ``is True``; every other value, shape or failure
DENIES. R-58 supersedes every earlier "presence, not truthiness" instruction.

Declared API (additive to ``tools/bot_live_delivery.py``; absent at base ``786120ffcd``):

    session_injection_allowed(cfg, failure) -> bool            # G-2: pure decision, never logs
    read_session_injection_allowed(*, profile_home) -> bool    # G-3: the single read boundary

``read_session_injection_allowed`` takes the OWNER's profile home (A-3). It denies, without reading
anything, when that home is missing or is not the profile scope bound on the calling thread
(``hermes_constants.hermes_home_key``). Otherwise it makes exactly ONE argument-less call to
``hermes_cli.config.load_config_with_status``, resolved at call time, and denies if that call
raises. This changes design v2's no-argument reader (contract G-3 says why); R-53's accessor
ruling is unchanged and ``hermes_cli/config.py`` is not edited.

Red-first, expected state at base (a PREDICTION -- lane M has never run a test):
- every test that imports a declared name fails on ImportError until D1 lands;
- ``test_the_shipped_default_is_declared_exactly_false`` fails earlier, by assertion on the real
  ``DEFAULT_CONFIG``, until the G-1 declaration lands. A key-only hunk therefore cannot turn this
  file green, and a hunk shipping ``True`` cannot pass it.
No test here asserts how many values it checks (the wrong-type list has 19 entries; documents
that say 20 are wrong -- contract section 9).
"""
import copy
import logging

import pytest


def _cfg(value, *, present=True, section=True):
    if not section:
        return {"other": {}}
    inner = {"allow_session_injection": value} if present else {}
    return {"internal_relay": inner}


def _ambient_home():
    """The profile scope bound for this test: tests/conftest.py points HERMES_HOME at a temp dir."""
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def test_absent_key_and_absent_section_deny(tmp_path):
    """R-58: absent ⇒ DENY. Default-deny is the shipped behaviour, not an error."""
    from tools.bot_live_delivery import session_injection_allowed

    assert session_injection_allowed(_cfg(None, present=False), None) is False
    assert session_injection_allowed(_cfg(None, section=False), None) is False
    assert session_injection_allowed({}, None) is False


def test_the_shipped_default_is_declared_exactly_false():
    """G-1 + R-58: DEFAULT_CONFIG declares the key, its shipped value is exactly ``False``, and that
    value denies. Reads the REAL ``DEFAULT_CONFIG`` (F-20/F-57: the earlier version only passed a
    literal False). The declaration is asserted BEFORE the gate is imported, so at base this test
    fails on the missing declaration rather than on the missing function."""
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    section = DEFAULT_CONFIG.get("internal_relay")
    assert isinstance(section, dict), "G-1: internal_relay must be declared in DEFAULT_CONFIG"
    assert "allow_session_injection" in section, "G-1: the key must be declared, not merely read"
    assert section["allow_session_injection"] is False, "G-1: the shipped default must be exactly False"

    from tools.bot_live_delivery import session_injection_allowed

    assert session_injection_allowed({"internal_relay": copy.deepcopy(section)}, None) is False


@pytest.mark.parametrize("value", [
    "true", "True", "TRUE", "false", "yes", "1", "",
    1, 0, -1, 1.0, 2,
    None, [], {}, [True], {"allow": True}, ("True",), set(),
])
def test_only_an_exact_boolean_true_enables_the_gate(value):
    """R-58: no bool(raw), no presence check, no equality that admits integer 1."""
    from tools.bot_live_delivery import session_injection_allowed

    result = session_injection_allowed(_cfg(value), None)
    assert result is False, f"{value!r} must DENY under `is True` semantics"
    assert isinstance(result, bool), "the gate must return a real bool, never a truthy proxy"


def test_integer_one_is_not_true():
    """R-58, stated separately because ``1 == True`` is the exact trap being fenced."""
    from tools.bot_live_delivery import session_injection_allowed

    assert session_injection_allowed(_cfg(1), None) is False
    assert session_injection_allowed(_cfg(True), None) is True


@pytest.mark.parametrize("malformed", [
    {"internal_relay": []},
    {"internal_relay": "allow"},
    {"internal_relay": True},
    {"internal_relay": 7},
    {"internal_relay": None},
    {"internal_relay": [{"allow_session_injection": True}]},
    [],
    "internal_relay",
    None,
    7,
])
def test_malformed_shapes_deny_without_raising(malformed):
    """R-58 / G-4: validate mapping shapes before nested access; malformed must deny, not raise.
    R-53(b)'s literal ``(cfg or {}).get("internal_relay", {}).get(...)`` raises on several of these
    rows (F-13), so it cannot be the implementation."""
    from tools.bot_live_delivery import session_injection_allowed

    assert session_injection_allowed(malformed, None) is False


@pytest.mark.parametrize("kind", ["read", "parse"])
def test_read_or_parse_failure_denies_even_when_the_value_says_true(kind):
    """R-58: ``failure is not None`` ⇒ DENY. Never treat last-known-good or defaults as the grant."""
    from hermes_cli.config import ConfigReadFailure
    from tools.bot_live_delivery import session_injection_allowed

    failure = ConfigReadFailure(f"config.yaml could not be used ({kind})", kind)
    assert failure.kind == kind
    assert session_injection_allowed(_cfg(True), failure) is False
    assert session_injection_allowed(_cfg(False), failure) is False


@pytest.mark.parametrize("which", [
    "non-empty text", "empty text", "empty read failure", "empty parse failure", "zero", "False",
])
def test_any_non_none_failure_denies_including_falsy_sentinels(which):
    """G-2 clause (a): DENY iff ``failure is not None`` -- never ``if failure:``. The falsy rows kill
    the truthiness mutant that the earlier, non-empty-only sentinels could not (F-14, F-51)."""
    from hermes_cli.config import ConfigReadFailure
    from tools.bot_live_delivery import session_injection_allowed

    failure = {
        "non-empty text": "config.yaml has a formatting error",
        "empty text": "",
        "empty read failure": ConfigReadFailure("", "read"),
        "empty parse failure": ConfigReadFailure("", "parse"),
        "zero": 0,
        "False": False,
    }[which]
    assert failure is not None
    assert session_injection_allowed(_cfg(True), failure) is False


def test_explicit_true_allows_the_flag_half_only():
    """R-58: True enables the flag; it is NECESSARY, NOT SUFFICIENT (see the owner tests below)."""
    from tools.bot_live_delivery import session_injection_allowed

    assert session_injection_allowed(_cfg(True), None) is True


def test_the_gate_never_mutates_the_cached_config():
    """R-58 / G-5: no setdefault, no write-back, no re-binding of a nested section. (F-55: the old
    final assertion here was a tautology; the identity check below is what equality misses.)"""
    from tools.bot_live_delivery import session_injection_allowed

    for cfg in ({}, _cfg(None, present=False), _cfg(True), {"internal_relay": []}):
        before = copy.deepcopy(cfg)
        section = cfg.get("internal_relay")
        session_injection_allowed(cfg, None)
        assert cfg == before, "the gate must not add, default or rewrite any key"
        assert cfg.get("internal_relay") is section, "the gate must not replace the nested section"


def test_reader_makes_exactly_one_observation_and_denies_on_failure(monkeypatch):
    """R-58 / G-3: one argument-less ``load_config_with_status()`` call; the pair comes from ONE read."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    calls = []

    def _observe_denied():
        calls.append("called")
        return (_cfg(True), config_module.ConfigReadFailure("unreadable", "read"))

    monkeypatch.setattr(config_module, "load_config_with_status", _observe_denied)
    assert read_session_injection_allowed(profile_home=_ambient_home()) is False
    assert len(calls) == 1, f"expected exactly ONE config observation, got {len(calls)}"


def test_reader_passes_no_arguments_to_the_accessor(monkeypatch):
    """R-53/R-58: ``load_config_with_status()`` takes no parameters; a kwarg would TypeError."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    seen = {}

    def _observe(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        return (_cfg(True), None)

    monkeypatch.setattr(config_module, "load_config_with_status", _observe)
    assert read_session_injection_allowed(profile_home=_ambient_home()) is True
    assert seen["args"] == () and seen["kwargs"] == {}


def test_reader_denies_on_a_clean_read_that_lacks_the_key(monkeypatch):
    """A clean read of a config without the key is distinguishable from a failure, and denies."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    monkeypatch.setattr(config_module, "load_config_with_status",
                        lambda: ({"cron": {"catch_up_missed": True}}, None))
    assert read_session_injection_allowed(profile_home=_ambient_home()) is False


def test_reader_does_not_mutate_the_observed_config(monkeypatch):
    """R-58: the accessor result is read-only (want_deepcopy=False); mutating it corrupts the cache."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    shared = {"internal_relay": {}}
    before = copy.deepcopy(shared)
    monkeypatch.setattr(config_module, "load_config_with_status", lambda: (shared, None))
    assert read_session_injection_allowed(profile_home=_ambient_home()) is False
    assert shared == before, "the process-wide cached config must come back untouched"


def test_reader_refuses_a_foreign_or_missing_home_without_reading(tmp_path, monkeypatch):
    """G-3 steps 1-2 / A-3: the grant is the OWNER's, read in the owner's own scope. A home that is
    not the scope bound on this thread denies WITHOUT an observation -- this closes the latent
    eager_build window where the poller is bound to the launch profile (F-11) -- and so does a
    missing home. The bound home reads exactly once."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    calls = []

    def _allowing():
        calls.append("called")
        return (_cfg(True), None)

    monkeypatch.setattr(config_module, "load_config_with_status", _allowing)
    foreign = tmp_path / "another-profile"
    foreign.mkdir()
    for refused in (None, "", foreign, str(foreign)):
        assert read_session_injection_allowed(profile_home=refused) is False, refused
    assert calls == [], "a refused home must not be read at all"

    assert read_session_injection_allowed(profile_home=_ambient_home()) is True
    assert len(calls) == 1


@pytest.mark.parametrize("error", [OSError, PermissionError, RuntimeError, ValueError, KeyError])
def test_reader_denies_when_the_accessor_raises(monkeypatch, error):
    """G-3 step 4: a raising accessor is a failed read and DENIES; it never propagates (F-22).
    A non-absent stat error escapes ``load_config_with_status`` (hermes_cli/config.py:2417-2425),
    which is why every in-tree caller wraps it."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    def _raising():
        raise error("config.yaml could not be observed")

    monkeypatch.setattr(config_module, "load_config_with_status", _raising)
    assert read_session_injection_allowed(profile_home=_ambient_home()) is False


def test_reader_warns_once_per_home_and_type_for_a_misconfigured_grant(monkeypatch, caplog):
    """G-8 (R-58: "a wrong-type value is a deny plus an operator-visible warning"). The READER logs
    one WARNING per (profile home, observed type) on ``tools.bot_live_delivery``, names the key and
    the type, never echoes the value, and stays quiet for absent / False / True (F-25). The poller
    calls it every 5 s, so a per-call warning would be a log storm."""
    import hermes_cli.config as config_module
    from tools.bot_live_delivery import read_session_injection_allowed

    observed = {}
    monkeypatch.setattr(config_module, "load_config_with_status", lambda: (observed["cfg"], None))
    caplog.set_level(logging.DEBUG, logger="tools.bot_live_delivery")
    home = _ambient_home()

    def _warnings():
        return [r for r in caplog.records
                if r.name == "tools.bot_live_delivery" and r.levelno >= logging.WARNING]

    for quiet in ({}, _cfg(False), _cfg(True)):
        observed["cfg"] = quiet
        read_session_injection_allowed(profile_home=home)
    assert _warnings() == [], "absent, False and True are not misconfigurations"

    value_that_must_not_be_logged = "yes-please\nFORGED LOG LINE"
    observed["cfg"] = _cfg(value_that_must_not_be_logged)
    assert read_session_injection_allowed(profile_home=home) is False
    assert read_session_injection_allowed(profile_home=home) is False
    first = _warnings()
    assert len(first) == 1, "one WARNING per (home, type), not one per poll"
    message = first[0].getMessage()
    assert "allow_session_injection" in message and "str" in message
    assert "yes-please" not in message and "FORGED" not in message, "name the type, never the value"

    observed["cfg"] = _cfg(1)
    assert read_session_injection_allowed(profile_home=home) is False
    observed["cfg"] = {"internal_relay": []}
    assert read_session_injection_allowed(profile_home=home) is False
    assert len(_warnings()) == 3, "a new type (int) and a malformed section each warn once"


_REAL_LOADER_CASES = [
    ("no config file", None, False),
    ("explicit true", "internal_relay:\n  allow_session_injection: true\n", True),
    ("explicit false", "internal_relay:\n  allow_session_injection: false\n", False),
    ("quoted true", 'internal_relay:\n  allow_session_injection: "true"\n', False),
    ("integer one", "internal_relay:\n  allow_session_injection: 1\n", False),
    ("empty value", "internal_relay:\n  allow_session_injection:\n", False),
    ("section is a list", "internal_relay: []\n", False),
    ("section is a bool", "internal_relay: true\n", False),
    ("other keys only", "cron:\n  catch_up_missed: true\n", False),
]


@pytest.mark.parametrize("label,text,expected", _REAL_LOADER_CASES,
                         ids=[case[0] for case in _REAL_LOADER_CASES])
def test_reader_obeys_the_real_loader_through_a_temp_config_yaml(label, text, expected):
    """G-3 + hermes_cli/AGENTS.md:98-103 (F-21): set the key in a temp config.yaml and assert the
    behaviour through the loader the consuming surface uses -- the UNPATCHED
    ``load_config_with_status`` over this test's own HERMES_HOME (tests/conftest.py)."""
    from tools.bot_live_delivery import read_session_injection_allowed

    home = _ambient_home()
    if text is not None:
        (home / "config.yaml").write_text(text, encoding="utf-8")
    assert read_session_injection_allowed(profile_home=home) is expected, label


def test_a_broken_config_after_a_granting_read_denies():
    """G-2 clause (a) through the real loader: once config.yaml stops parsing, the loader serves the
    last-known-good value WITH a failure (hermes_cli/config.py:2585-2590). That value said True, and
    it must still DENY -- the fallback the accessor exists to expose (A44)."""
    from tools.bot_live_delivery import read_session_injection_allowed

    home = _ambient_home()
    config_path = home / "config.yaml"
    config_path.write_text("internal_relay:\n  allow_session_injection: true\n", encoding="utf-8")
    assert read_session_injection_allowed(profile_home=home) is True
    config_path.write_text("internal_relay:\n  allow_session_injection: [true\n", encoding="utf-8")
    assert read_session_injection_allowed(profile_home=home) is False


def test_grant_is_necessary_but_not_sufficient_without_an_advertised_owner(tmp_path):
    """R-58: caller authorization and exact owner/lease checks remain independently required."""
    from hermes_state import SessionDB
    from hermes_cli.active_sessions import try_acquire_active_session
    from tools.bot_live_delivery import find_live_owner_for_session, session_injection_allowed

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id="chat", source="cli")
    db.set_session_title("chat", "Project Planning")
    # A live lease that never advertised itself as a delivery consumer.
    lease, refusal = try_acquire_active_session(
        session_id="chat", surface="desktop", config={}, registry_home=home,
        metadata=dict(live_session_id="live", bot_live_delivery_consumer=False))
    assert refusal is None
    try:
        assert session_injection_allowed(_cfg(True), None) is True
        assert find_live_owner_for_session(home, session_key="chat") is None, (
            "an allowed grant must not by itself produce a usable owner pin")
    finally:
        lease.release()
        db.close()


def test_explicit_true_with_a_valid_owner_satisfies_both_halves(tmp_path):
    """The allow case: grant True AND an advertised owner pin, each asserted separately."""
    from hermes_state import SessionDB
    from hermes_cli.active_sessions import try_acquire_active_session
    from tools.bot_live_delivery import find_live_owner_for_session, session_injection_allowed

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id="chat", source="cli")
    db.set_session_title("chat", "Project Planning")
    lease, refusal = try_acquire_active_session(
        session_id="chat", surface="desktop", config={}, registry_home=home,
        metadata=dict(live_session_id="live", bot_live_delivery_consumer=True))
    assert refusal is None
    try:
        assert session_injection_allowed(_cfg(True), None) is True
        owner = find_live_owner_for_session(home, session_key="chat")
        assert owner is not None and owner["lease_id"] == lease.lease_id
    finally:
        lease.release()
        db.close()
