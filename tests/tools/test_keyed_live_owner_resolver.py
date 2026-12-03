"""Keyed owner resolution is title-independent and must not widen the default path (item OA2-Q).

Contract: E:/GitHub/Magi-AGI/_hermes-hardening-audit-20261123/CONTRACT-LANE-M-M1-SECURITY-20261126.md
clauses K-1..K-9 (PROPOSED, unratified):

    find_live_owner_for_session(profile_home, *, session_key) -> dict | None

Red-first for T-1..T-4 of DESIGN-LANE-M-INTERNAL-OWNER-QUEUE (audit dir
_hermes-hardening-audit-20261123). T-1..T-3 fail at base because
``find_live_owner_for_session`` does not exist; T-4 is a regression fence over the two
existing resolvers and must pass before and after. Imports stay inside the test bodies
(the convention in this directory) so T-4 still collects and passes while the keyed
resolver is absent.

The four tests after T-4 pin the fail-closed clauses design v2 stated but never tested: an
unusable key never falls back to the title lookup (K-2), a missing home is not created (K-3),
two registry entries for one session are ambiguous (K-5), and a failing tip lookup propagates
(K-7). They also fail at base on the absent name. Nothing in this file has been executed.
"""
import pytest


def _profile_home(root, name):
    home = root / name
    home.mkdir(parents=True, exist_ok=True)
    return home


def _bot_chat_owner(home, *, title, metadata, session_id="chat"):
    """Create one stored session with ``title`` and hold a live lease over it."""
    from hermes_state import SessionDB
    from hermes_cli.active_sessions import try_acquire_active_session

    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id=session_id, source="cli")
    db.set_session_title(session_id, title)
    lease, refusal = try_acquire_active_session(session_id=session_id, surface="desktop",
                                                config={}, registry_home=home,
                                                metadata=metadata)
    assert refusal is None
    return db, lease


def test_keyed_pin_cannot_be_redeemed_against_a_foreign_profile_home(tmp_path):
    """T-1: a keyed pin carries its own home; the mailbox fence refuses a cross-home delivery."""
    from tools import bot_live_delivery as mailbox

    home_a = _profile_home(tmp_path, "home_a")
    home_b = _profile_home(tmp_path, "home_b")
    meta = dict(live_session_id="live-a", bot_live_delivery_consumer=True)
    db, lease = _bot_chat_owner(home_a, title="Notes, not Bot Chat", metadata=meta)
    try:
        owner = mailbox.find_live_owner_for_session(home_a, session_key="chat")
        assert owner is not None, "keyed resolver must resolve its own live session"
        assert owner["profile_home"] == str(home_a.resolve())
        with pytest.raises(ValueError, match="owner belongs to a different profile home"):
            mailbox.deliver_to_live_owner(home_b, owner, "cross-home", delivery_id="a" * 32)
    finally:
        lease.release()
        db.close()


@pytest.mark.parametrize("advertised", [True, False, None, "true", "True", 1, [True], {}])
def test_keyed_resolver_honours_the_capability_gate_by_identity(tmp_path, advertised):
    """T-2: only ``bot_live_delivery_consumer is True`` may resolve; a truthy value must not pass."""
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    meta = dict(live_session_id="live")
    if advertised is not None:
        meta["bot_live_delivery_consumer"] = advertised
    db, lease = _bot_chat_owner(home, title="Bot Chat", metadata=meta)
    try:
        owner = mailbox.find_live_owner_for_session(home, session_key="chat")
        if advertised is True:
            assert owner is not None
            assert owner["lease_id"] == lease.lease_id
            assert owner["live_session_id"] == "live"
        else:
            assert owner is None, f"{advertised!r} must not satisfy the `is True` capability gate"
    finally:
        lease.release()
        db.close()


def test_keyed_resolver_is_title_independent_and_agrees_with_the_title_path(tmp_path):
    """T-3: resolves a non-Bot-Chat title, and a Bot-Chat session keyed-resolves to the same pin."""
    from tools import bot_live_delivery as mailbox

    meta = dict(live_session_id="live", bot_live_delivery_consumer=True)

    untitled = _profile_home(tmp_path, "untitled")
    db, lease = _bot_chat_owner(untitled, title="Project Planning", metadata=meta)
    try:
        # The title path cannot see this session at all; the keyed path must.
        assert mailbox.find_canonical_owner(untitled) is None
        assert mailbox.find_canonical_live_owner(untitled) is None
        keyed = mailbox.find_live_owner_for_session(untitled, session_key="chat")
        assert keyed is not None
        assert set(keyed) == {"profile_home", "session_id", "lease_id", "live_session_id"}
        assert keyed["session_id"] == "chat"
        assert keyed["lease_id"] == lease.lease_id
    finally:
        lease.release()
        db.close()

    titled = _profile_home(tmp_path, "titled")
    db, lease = _bot_chat_owner(titled, title="Bot Chat", metadata=meta)
    try:
        by_title = mailbox.find_canonical_live_owner(titled)
        by_key = mailbox.find_live_owner_for_session(titled, session_key="chat")
        assert by_title is not None
        assert by_key == by_title, "the two resolvers must agree on the four-key pin (INV-3)"
    finally:
        lease.release()
        db.close()


def test_keyed_resolver_normalizes_an_ancestor_key_to_the_compression_tip(tmp_path):
    """T-3 (lineage): an ancestor session key resolves to the live tip, never to the dead parent."""
    from hermes_state import SessionDB
    from hermes_cli.active_sessions import try_acquire_active_session, transfer_active_session
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    meta = dict(live_session_id="live", bot_live_delivery_consumer=True)
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id="chat", source="cli")
    db.set_session_title("chat", "Project Planning")
    lease, refusal = try_acquire_active_session(session_id="chat", surface="desktop", config={},
                                                registry_home=home, metadata=meta)
    assert refusal is None
    try:
        db.end_session("chat", "compression")
        db.create_session(session_id="tip", source="cli", parent_session_id="chat")
        assert transfer_active_session(lease, session_id="tip", metadata=meta)
        owner = mailbox.find_live_owner_for_session(home, session_key="chat")
        assert owner is not None
        assert owner["session_id"] == "tip"
    finally:
        lease.release()
        db.close()


@pytest.mark.parametrize("title,expect_owner", [("Bot Chat", True), ("Project Planning", False)])
def test_default_resolver_path_is_unchanged_when_no_target_is_supplied(tmp_path, title, expect_owner):
    """T-4: regression fence. The two existing resolvers keep their exact pre-slice behaviour.

    This test imports no new name and must pass both before and after D1 (INV-1).
    """
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    meta = dict(live_session_id="live", bot_live_delivery_consumer=True)
    db, lease = _bot_chat_owner(home, title=title, metadata=meta)
    try:
        entry = mailbox.find_canonical_owner(home)
        live = mailbox.find_canonical_live_owner(home)
        if expect_owner:
            assert entry is not None and entry["session_id"] == "chat"
            assert live == {"profile_home": str(home.resolve()), "session_id": "chat",
                            "lease_id": lease.lease_id, "live_session_id": "live"}
        else:
            assert entry is None, "the title path must stay title-bound"
            assert live is None
    finally:
        lease.release()
        db.close()


def test_default_live_resolver_still_requires_the_advertised_capability(tmp_path):
    """T-4 (gate half): the title path keeps refusing an unadvertised lease, unchanged."""
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    db, lease = _bot_chat_owner(home, title="Bot Chat",
                               metadata=dict(live_session_id="live",
                                             bot_live_delivery_consumer=False))
    try:
        assert mailbox.find_canonical_owner(home) is not None
        assert mailbox.find_canonical_live_owner(home) is None
    finally:
        lease.release()
        db.close()


def test_keyed_resolver_refuses_an_unusable_key_without_a_title_fallback(tmp_path):
    """K-2: only a non-empty ``str`` key resolves. Anything else is None -- never the global Bot
    Chat lookup, which is the fail-open addressing bug that made v2 reject a default-None key."""
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    meta = dict(live_session_id="live", bot_live_delivery_consumer=True)
    db, lease = _bot_chat_owner(home, title="Bot Chat", metadata=meta)
    try:
        assert mailbox.find_canonical_live_owner(home) is not None, "control: a Bot Chat owner exists"
        for unusable in ("", None, 0, b"chat", ["chat"]):
            assert mailbox.find_live_owner_for_session(home, session_key=unusable) is None, unusable
    finally:
        lease.release()
        db.close()


def test_keyed_resolver_fails_closed_when_the_registry_names_the_session_twice(tmp_path, monkeypatch):
    """K-5: two live registry entries for one session id are ambiguous -- None, never "pick the
    first". K-8 has the resolver look the snapshot up on ``hermes_cli.active_sessions`` at call
    time (the module's own lazy idiom), which is what lets this substitution reach it."""
    from hermes_state import SessionDB
    import hermes_cli.active_sessions as active_sessions
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id="chat", source="cli")
    db.close()

    def _entry(lease_id):
        return {"lease_id": lease_id, "session_id": "chat", "surface": "desktop", "pid": 4242,
                "metadata": {"live_session_id": "live", "bot_live_delivery_consumer": True}}

    monkeypatch.setattr(active_sessions, "active_session_registry_snapshot",
                        lambda registry_home=None, **kwargs: [_entry("lease-a"), _entry("lease-b")])
    assert mailbox.find_live_owner_for_session(home, session_key="chat") is None


def test_keyed_resolver_does_not_create_a_missing_profile_home(tmp_path):
    """K-3: a home without state.db resolves to None, and resolving it creates nothing
    (enumeration is a pure read; the registry lock would otherwise mkdir ``runtime/``)."""
    from tools import bot_live_delivery as mailbox

    missing = tmp_path / "never-created"
    assert mailbox.find_live_owner_for_session(missing, session_key="chat") is None
    assert not missing.exists()


def test_keyed_resolver_propagates_a_compression_tip_failure(tmp_path, monkeypatch):
    """K-7: a failing tip lookup reaches the caller's guarded poll. It is never swallowed into a
    permissive default or a silent None (design v2 section 2, step 6)."""
    from hermes_state import SessionDB
    from tools import bot_live_delivery as mailbox

    home = _profile_home(tmp_path, "home")
    db = SessionDB(db_path=home / "state.db")
    db.create_session(session_id="chat", source="cli")
    db.close()

    def _boom(self, session_id):
        raise RuntimeError("compression lineage unreadable")

    monkeypatch.setattr(SessionDB, "get_compression_tip", _boom)
    with pytest.raises(RuntimeError, match="compression lineage unreadable"):
        mailbox.find_live_owner_for_session(home, session_key="chat")
