"""GUI-opener approval detection (NO-UNEXPECTED-GUI directive, Lane G).

On Windows ``npm help <x>``, ``git help <x>`` and ``git <cmd> --help`` open the default browser,
and start/explorer/xdg-open/open/webbrowser open windows the user never asked for, so
``detect_dangerous_command`` must flag them and the existing approval gate stops and asks. The
directive's safe spellings (``npm <cmd> --help``, ``npx --help``, ``git <cmd> -h``,
``--no-browser``) and prose that merely mentions an opener stay unflagged. Pure classification
of command strings: nothing is executed. Platform-independent, like the Windows tier: a
Linux-hosted Hermes can drive a Windows box.
"""

import pytest

from tools import approval_detection
from tools.approval_detection import detect_dangerous_command


def _gui_keys() -> set[str]:
    # Read off the module so that, on a tree without the GUI table, each positive case fails on
    # its own assertion (red for the right reason) instead of the whole file failing at import.
    return {description for _, description in getattr(approval_detection, "_GUI_OPENER_PATTERNS", ())}


INDIRECT_OPENERS = [
    "git help commit", "git commit --help", "git --help commit", "git -C repo log --help", "git help -w",
    "cd repo && git push --help",
    "npm help install", "npm docs", "npm --prefix ./web home",
    "vite --open", "npm run dev -- --open", "ng serve -o", "jupyter lab",
    "gh pr view 12 --web", "gh browse",
]
DIRECT_LAUNCHERS = [
    "start https://example.com", 'start "" https://example.com', "start chrome https://example.com",
    "start .", "start notepad", "explorer.exe .", "explorer", "xdg-open https://example.com", "gio open .",
    "open -a Safari https://example.com", "wslview https://example.com",
    "cmd /c start https://example.com", 'cmd.exe /C "start https://example.com"',
    "cmd //c start https://example.com", "rundll32 url.dll,FileProtocolHandler https://example.com",
    "powershell -NoProfile -Command \"Start-Process 'https://example.com'\"", 'pwsh -c "ii ."',
    "Start-Process notepad",
    "python3 -m webbrowser https://example.com",
    "python -c \"import webbrowser; webbrowser.open('https://example.com')\"",
    "py -c \"import os; os.startfile('report.pdf')\"",
]
SAFE_SPELLINGS_AND_PROSE = [
    "npm install --help", "npx --help", "npm help", "npm start", "npm run docs", "npm docs --no-browser",
    "git commit -h", "git help", "git help -a", "git --help", "git log --oneline",
    "vite build", "vite --open=false", "jupyter lab --no-browser", "nmap --open 10.0.0.1",
    "code --open-url vscode://file/x", "gh pr view 12", "gh browse --no-browser", "gh run list -w ci.yml",
    "python -m pytest tests/tools", 'grep -rn "webbrowser.open(" tools/',
    "echo start the server", "cat ./start.sh", "./start.sh", "docker start web", "systemctl status nginx",
    "git commit -m 'run git help config, then start https://example.com'",
    "git commit -m 'document --open and --help flags'",
    "cat > notes.md <<'EOF'\nStart the server first.\nOpen questions are tracked below.\nEOF",
]


@pytest.mark.parametrize("command", INDIRECT_OPENERS + DIRECT_LAUNCHERS)
def test_gui_openers_are_flagged_with_a_gui_key(command):
    is_dangerous, key, _ = detect_dangerous_command(command)
    assert is_dangerous
    assert key in _gui_keys()


@pytest.mark.parametrize("command", SAFE_SPELLINGS_AND_PROSE)
def test_safe_spellings_and_prose_are_not_flagged(command):
    assert detect_dangerous_command(command) == (False, None, None)


def test_each_opener_family_gets_its_own_approval_key():
    # A session approval for one family must not cover another.
    one_per_family = ["git help commit", "npm help install", "vite --open", "xdg-open https://example.com",
                      "python3 -m webbrowser https://example.com", "gh browse"]
    keys = [detect_dangerous_command(command)[1] for command in one_per_family]
    assert len(set(keys)) == len(one_per_family)
    assert set(keys) <= _gui_keys()


@pytest.mark.parametrize("command", [
    'bash -c "xdg-open https://example.com"',
    "python -c \"import webbrowser; webbrowser.open('https://example.com')\"",
    'powershell -Command "Start-Process https://example.com"',
], ids=["bash-c", "python-c", "powershell-command"])
def test_the_gui_key_surfaces_ahead_of_the_shell_or_interpreter_carrier(command):
    # A standing approval of the generic -c carrier key must never cover a window opened inside it.
    assert detect_dangerous_command(command)[1] in _gui_keys()


def test_no_gui_key_shares_a_legacy_approval_alias_with_another_rule():
    # A shared alias would let an old stored approval of an unrelated rule pre-approve a GUI key.
    gui = _gui_keys()
    others = ({description for _, description in approval_detection.DANGEROUS_PATTERNS}
              | set(approval_detection._REMOVED_PATTERN_KEY_ALIASES)) - gui
    for key in gui:
        for alias in approval_detection._approval_key_aliases(key) - {key}:
            assert not approval_detection._approval_key_aliases(alias) & others, (key, alias)


@pytest.mark.parametrize("command", [
    "git help commit", "git commit --help", "npm help install", "vite --open", "start https://example.com",
    "explorer.exe .", "xdg-open https://example.com", "cmd /c start https://example.com",
    "python3 -m webbrowser https://example.com", "gh pr view 12 --web", "jupyter lab",
    'bash -c "xdg-open https://example.com"',
    "npm install --help", "npx --help", "git commit -h", "git help", "git --help",
    "jupyter lab --no-browser", "vite --open=false", "npm start", "gh run list -w ci.yml",
])
def test_detection_agrees_with_the_guard_two_classifier(command):
    from tools.gui_open_request import classify_command  # Lane G module; absent on the base tree

    flagged = detect_dangerous_command(command)[1] in _gui_keys()
    assert flagged == (classify_command(command) is not None)
