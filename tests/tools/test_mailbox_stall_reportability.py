"""T-17: an orphaned delivery must stay queued AND be observable through a real function.

Red-first for T-17 of DESIGN-LANE-M-INTERNAL-OWNER-QUEUE (audit dir
_hermes-hardening-audit-20261123), authored under R-57, which requires T-17 to assert a
real reportability function rather than prose.

Declared contract for the read-only summary that ships with the grant reader (additive,
inside the exclusive Lane M grant on ``tools/bot_live_delivery.py``):

    summarize_mailbox_state(profile_home) -> dict

Required return shape, asserted below:

    {"queued": int, "claimed": int, "terminal": int, "unreadable": int,
     "oldest_queued_age_seconds": float | None, "stalled": [ {...}, ... ]}

Each ``stalled`` entry carries ``delivery_id``, ``status``, ``session_id``, ``lease_id``,
``live_session_id`` and ``age_seconds`` -- and never ``message`` or ``author``, because the
summary is an operator-visibility surface, not a content channel (D-7: read-only summary
function only; no new RPC, no new CLI surface, no new client-facing emitter).

RISK-1 is the case under test: the live owner's lease object is replaced, so no caller can
ever satisfy ``_matches`` for the queued ticket again. The ticket must remain ``queued``
(never silently dropped, never auto-failed) and must be reported as stalled.

Contract: E:/GitHub/Magi-AGI/_hermes-hardening-audit-20261123/CONTRACT-LANE-M-M1-SECURITY-20261126.md
clauses S-1..S-7 (PROPOSED, unratified). "Stalled" is now DEFINED (S-3, finding F-24): a pending
(queued or claimed) ticket is stalled iff the live registry snapshot of its own profile home has
NO entry carrying the ticket's pinned ``lease_id`` whose metadata repeats the pinned
``live_session_id`` and advertises ``bot_live_delivery_consumer is True`` -- no live advertised
owner can ever claim or settle it. A ticket pinned to such an owner is pending work, not a stall.
S-4: the registry is consulted only when at least one ticket is pending, so reporting on an
empty or missing mailbox touches nothing under the profile home (the registry lock creates
``runtime/``). The R-58 wrong-type warning no longer rides this function (contract G-8).
Nothing in this file has been executed.
"""
import time

import pytest


def _home(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return home


def _owner_dict(home, *, lease_id="lease", live_session_id="live", session_id="chat"):
    return dict(profile_home=str(home.resolve()), session_id=session_id,
                lease_id=lease_id, live_session_id=live_session_id)


def test_summary_reports_an_empty_mailbox_without_creating_one(tmp_path):
    """The reporter is read-only: it must not create the mailbox directory as a side effect."""
    from tools.bot_live_delivery import has_mailbox, summarize_mailbox_state

    home = _home(tmp_path)
    summary = summarize_mailbox_state(home)
    assert summary["queued"] == 0 and summary["claimed"] == 0
    assert summary["terminal"] == 0 and summary["unreadable"] == 0
    assert summary["oldest_queued_age_seconds"] is None
    assert summary["stalled"] == []
    assert has_mailbox(home) is False, "reporting must not materialise runtime/bot_live_delivery"
    assert not (home / "runtime").exists(), "S-4: no pending ticket, so the registry is not consulted"


def test_orphaned_ticket_stays_queued_and_is_reported_as_stalled(tmp_path):
    """RISK-1: a replaced lease object orphans the ticket; it stalls visibly, not silently."""
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    original = _owner_dict(home, lease_id="lease-1")
    queued = mailbox.deliver_to_live_owner(home, original, "stranded", delivery_id="a" * 32)
    assert queued["status"] == "queued"

    # The live owner is replaced: same session, brand-new lease and live id.
    replacement = _owner_dict(home, lease_id="lease-2", live_session_id="live-2")
    assert mailbox.claim_pending_delivery(home, replacement) is None, (
        "a replacement lease must not be able to claim the previous lease's ticket")

    # The ticket is still queued -- not dropped, not auto-failed.
    record = mailbox.read_delivery_result(home, "a" * 32)
    assert record is not None and record["status"] == "queued"

    summary = mailbox.summarize_mailbox_state(home)
    assert summary["queued"] == 1
    assert summary["claimed"] == 0
    assert summary["terminal"] == 0
    assert isinstance(summary["oldest_queued_age_seconds"], float)
    assert summary["oldest_queued_age_seconds"] >= 0.0

    assert len(summary["stalled"]) == 1
    entry = summary["stalled"][0]
    assert entry["delivery_id"] == "a" * 32
    assert entry["status"] == "queued"
    assert entry["session_id"] == "chat"
    assert entry["lease_id"] == "lease-1"
    assert entry["live_session_id"] == "live"
    assert isinstance(entry["age_seconds"], float)


def test_summary_never_discloses_message_or_author_content(tmp_path):
    """D-7: operator visibility is a summary, not a content channel."""
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    owner = _owner_dict(home)
    secret = "do-not-leak-this-payload"
    mailbox.deliver_to_live_owner(home, owner, secret, delivery_id="b" * 32,
                                  author={"id": "bot:coder", "name": "coder", "is_bot": True})
    summary = mailbox.summarize_mailbox_state(home)
    flattened = repr(summary)
    assert secret not in flattened
    assert "bot:coder" not in flattened
    for entry in summary["stalled"]:
        assert "message" not in entry and "author" not in entry


def test_claimed_and_terminal_tickets_are_counted_separately(tmp_path):
    """A claimed-but-unsettled ticket is a different operator condition from a queued one."""
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    owner = _owner_dict(home)
    mailbox.deliver_to_live_owner(home, owner, "one", delivery_id="c" * 32)
    mailbox.deliver_to_live_owner(home, owner, "two", delivery_id="d" * 32)
    claimed = mailbox.claim_pending_delivery(home, owner)
    assert claimed is not None
    mailbox.complete_delivery(home, claimed["delivery_id"], status="settled", reply="done")

    second = mailbox.claim_pending_delivery(home, owner)
    assert second is not None  # claimed, deliberately left unsettled

    summary = mailbox.summarize_mailbox_state(home)
    assert summary["queued"] == 0
    assert summary["claimed"] == 1
    assert summary["terminal"] == 1
    assert [e["delivery_id"] for e in summary["stalled"]] == [second["delivery_id"]]
    assert summary["stalled"][0]["status"] == "claimed"


def test_unreadable_ticket_is_counted_not_fatal(tmp_path):
    """A corrupt ticket must be reported as unreadable rather than wedging the summary."""
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    owner = _owner_dict(home)
    mailbox.deliver_to_live_owner(home, owner, "readable", delivery_id="e" * 32)
    root = home / "runtime" / mailbox.DELIVERY_DIR_NAME
    (root / f"{'1' * 32}.json").write_text("{not json", encoding="utf-8")
    (root / f"{'2' * 32}.json").write_bytes(b"\xff\xfe\x00garbage")

    summary = mailbox.summarize_mailbox_state(home)
    assert summary["queued"] == 1
    assert summary["unreadable"] == 2


def test_summary_is_pure_and_does_not_advance_any_ticket(tmp_path):
    """Reporting twice must be byte-stable on disk: no claim, no completion, no mutation."""
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    owner = _owner_dict(home)
    mailbox.deliver_to_live_owner(home, owner, "untouched", delivery_id="f" * 32)
    before = mailbox.read_delivery_result(home, "f" * 32)
    mailbox.summarize_mailbox_state(home)
    time.sleep(0.01)
    mailbox.summarize_mailbox_state(home)
    after = mailbox.read_delivery_result(home, "f" * 32)
    assert after == before, "the reporter must not advance or rewrite a ticket"


@pytest.mark.parametrize("missing_home", ["no-such-home", "nested/also-missing"])
def test_summary_on_a_nonexistent_home_denies_quietly(tmp_path, missing_home):
    """An absent profile home is an empty report, not an exception, and is never created (S-4)."""
    from tools.bot_live_delivery import summarize_mailbox_state

    target = tmp_path / missing_home
    summary = summarize_mailbox_state(target)
    assert summary["queued"] == 0 and summary["stalled"] == []
    assert not target.exists(), "reporting must never create a profile home"


def test_a_ticket_whose_pinned_owner_is_live_is_pending_but_not_stalled(tmp_path):
    """S-3 (F-24): a queued ticket pinned to a live, advertised lease is pending work, not a stall;
    an orphan beside it is a stall. This kills the "every pending ticket is stalled" reading that
    the tests above, on their own, would accept."""
    from hermes_cli.active_sessions import try_acquire_active_session
    from tools import bot_live_delivery as mailbox

    home = _home(tmp_path)
    lease, refusal = try_acquire_active_session(
        session_id="chat", surface="desktop", config={}, registry_home=home,
        metadata=dict(live_session_id="live", bot_live_delivery_consumer=True))
    assert refusal is None
    try:
        live_owner = _owner_dict(home, lease_id=lease.lease_id)
        mailbox.deliver_to_live_owner(home, live_owner, "deliverable", delivery_id="a" * 32)
        orphan = _owner_dict(home, lease_id="gone-lease")
        mailbox.deliver_to_live_owner(home, orphan, "stranded", delivery_id="b" * 32)

        summary = mailbox.summarize_mailbox_state(home)
        assert summary["queued"] == 2
        assert [entry["delivery_id"] for entry in summary["stalled"]] == ["b" * 32]
    finally:
        lease.release()
