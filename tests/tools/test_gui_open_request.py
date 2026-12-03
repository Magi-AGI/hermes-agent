"""Guard 2 of the NO-UNEXPECTED-GUI directive: explicit same-turn requests.

Covers ``tools/gui_open_request.py``: the grant/refuse decision, its per-turn and per-action
binding, composition with ``--no-browser``, and ``classify_command``. Pure logic: nothing here
opens, launches or spawns anything -- classification only reads command strings.
"""

import pytest

from tools import gui_open_request as req
from tools.gui_open_request import GuiAction, OwnerRequest, TurnGrantLedger, decide

URL = GuiAction(req.OPEN_URL, "https://example.com/report")


def _ask(turn="t1", action=URL, source=req.OWNER_MESSAGE) -> OwnerRequest:
    return OwnerRequest(turn_id=turn, action=action, source=source)


def _granted(turn="t1"):
    return decide(URL, turn_id=turn, owner_requests=[_ask(turn=turn)])


def test_an_exact_same_turn_owner_request_is_granted():
    decision = _granted()
    assert decision.granted
    assert decision.reason == req.GRANTED


@pytest.mark.parametrize("requests,reason", [
    ([], req.REFUSED_NO_REQUEST),
    ([_ask(turn="t0")], req.REFUSED_OTHER_TURN),
    ([_ask(source="tool_output")], req.REFUSED_NOT_OWNER),
    ([_ask(action=GuiAction(req.OPEN_URL, "https://example.com/other"))], req.REFUSED_NOT_EXACT),
    ([_ask(action=GuiAction(req.LAUNCH_APP, "https://example.com/report"))], req.REFUSED_NOT_EXACT),
], ids=["no-request", "other-turn", "not-the-owner", "other-url", "other-kind"])
def test_anything_but_an_exact_same_turn_owner_request_is_refused(requests, reason):
    decision = decide(URL, turn_id="t1", owner_requests=requests)
    assert not decision.granted
    assert decision.reason == reason


@pytest.mark.parametrize("proposed,turn", [
    (GuiAction("download_file", "https://example.com/report"), "t1"),
    (GuiAction(req.OPEN_URL, "   "), "t1"),
    (URL, ""),
], ids=["unknown-kind", "blank-target", "no-turn"])
def test_an_invalid_action_or_turn_is_refused_even_when_requested(proposed, turn):
    decision = decide(proposed, turn_id=turn, owner_requests=[_ask(turn=turn, action=proposed)])
    assert not decision.granted
    assert decision.reason == req.REFUSED_INVALID


def test_url_spellings_that_cannot_change_what_opens_still_match():
    asked = _ask(action=GuiAction(req.OPEN_URL, "HTTPS://Example.COM"))
    assert decide(GuiAction(req.OPEN_URL, "https://example.com/"), turn_id="t1", owner_requests=[asked]).granted


def test_url_path_case_is_significant():
    asked = _ask(action=GuiAction(req.OPEN_URL, "https://example.com/Report"))
    assert not decide(URL, turn_id="t1", owner_requests=[asked]).granted


def test_a_grant_is_bound_to_its_turn_and_its_exact_action():
    decision = _granted()
    assert decision.permits("t1", URL)
    assert not decision.permits("t2", URL)
    assert not decision.permits("t1", GuiAction(req.OPEN_URL, "https://example.com/other"))


def test_a_grant_never_carries_into_a_later_turn():
    _granted("t1")
    assert not decide(URL, turn_id="t2", owner_requests=[_ask(turn="t1")]).granted


def test_the_ledger_redeems_a_grant_once_and_never_after_close():
    decision = _granted()
    ledger = TurnGrantLedger("t1")
    assert ledger.redeem(decision, URL) is True
    assert ledger.redeem(decision, URL) is False
    closed = TurnGrantLedger("t1")
    closed.close()
    assert closed.redeem(decision, URL) is False


@pytest.mark.parametrize("decision,ledger_turn", [
    (decide(URL, turn_id="t1", owner_requests=[_ask()]), "t2"),
    (decide(URL, turn_id="t1", owner_requests=[]), "t1"),
], ids=["grant-from-another-turn", "refusal"])
def test_the_ledger_rejects_foreign_grants_and_refusals(decision, ledger_turn):
    assert TurnGrantLedger(ledger_turn).redeem(decision, URL) is False


def test_a_grant_never_strips_or_overrides_no_browser():
    decision = _granted()
    argv = ["hermes", "auth", "add", "--no-browser"]
    assert req.compose_argv(argv, decision, supports_no_browser=True) == tuple(argv)
    assert req.effective_may_open(argv, decision) is False
    assert req.effective_may_open(["hermes", "auth", "add"], decision) is True


def test_a_refusal_adds_no_browser_only_where_supported_and_before_the_operand_marker():
    refused = decide(URL, turn_id="t1", owner_requests=[])
    assert req.compose_argv(["tool", "login", "--", "x"], refused, supports_no_browser=True) == (
        "tool", "login", "--no-browser", "--", "x")
    assert req.compose_argv(["tool", "login"], refused, supports_no_browser=False) == ("tool", "login")
    assert req.effective_may_open(["tool", "login"], refused) is False


def test_no_browser_after_the_operand_marker_is_an_operand():
    assert req.has_no_browser_flag(["tool", "--no-browser"]) is True
    assert req.has_no_browser_flag(["tool", "--", "--no-browser"]) is False


def test_a_refusal_says_what_would_open_and_to_ask():
    text = decide(URL, turn_id="t1", owner_requests=[]).ask_text()
    assert URL.target in text
    assert "ask" in text.lower()


@pytest.mark.parametrize("command,expected", [
    ("start https://example.com", GuiAction(req.OPEN_URL, "https://example.com")),
    ('start "" https://example.com', GuiAction(req.OPEN_URL, "https://example.com")),
    ("start notepad", GuiAction(req.LAUNCH_APP, "notepad")),
    ("explorer.exe .", GuiAction(req.OPEN_FILE, ".")),
    ("xdg-open report.pdf", GuiAction(req.OPEN_FILE, "report.pdf")),
    ("cmd /c start https://example.com", GuiAction(req.OPEN_URL, "https://example.com")),
    ('bash -c "xdg-open https://example.com"', GuiAction(req.OPEN_URL, "https://example.com")),
    ("python3 -m webbrowser https://example.com", GuiAction(req.OPEN_URL, "https://example.com")),
    ("rundll32 url.dll,FileProtocolHandler https://example.com", GuiAction(req.OPEN_URL, "https://example.com")),
])
def test_launchers_name_what_would_open(command, expected):
    assert req.classify_command(command) == expected


@pytest.mark.parametrize("command", [
    "git help commit", "git commit --help", "git --help commit", "git -C repo help log", "git help -w",
    "npm help install", "npm docs", "vite --open", "npm run dev -- --open", "ng serve -o", "jupyter lab",
    "gh pr view 12 --web", "gh browse", 'pwsh -c "start https://example.com"',
])
def test_indirect_openers_are_classified(command):
    assert req.classify_command(command) is not None


@pytest.mark.parametrize("command", [
    "npm install --help", "npx --help", "npm help", "npm docs --no-browser", "npm start",
    "git commit -h", "git help", "git help -a", "git --help",
    "jupyter lab --no-browser", "vite --open=false", "nmap --open 10.0.0.1",
    "gh pr view 12", "gh browse --no-browser", "gh run list -w ci.yml",
    "echo start the server", "cat ./start.sh", "python -m pytest tests/tools",
])
def test_safe_spellings_are_not_classified(command):
    assert req.classify_command(command) is None


def test_a_classified_launch_is_granted_only_for_the_url_the_owner_asked_for():
    asked = _ask(action=GuiAction(req.OPEN_URL, "https://example.com/report"))
    requested = req.classify_command("start https://example.com/report")
    other = req.classify_command("start https://example.com/other")
    assert decide(requested, turn_id="t1", owner_requests=[asked]).granted
    assert not decide(other, turn_id="t1", owner_requests=[asked]).granted
