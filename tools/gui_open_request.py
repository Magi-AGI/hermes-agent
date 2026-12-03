"""GUI-opener guard 2: an explicit same-turn request is granted; anything else is refused.

Item 2 of the NO-UNEXPECTED-GUI directive (triad control artifact, stamp 20261127T140427Z).
Net-new: upstream has per-command ``--no-browser`` opt-outs only and no approval seam
(directive section 5).

GRANTING IS THE NORMAL PATH FOR A REQUESTED ACTION (directive 6.5)
    When the owner asked -- in THIS turn, in their OWN message -- for THIS exact action, the
    action is authorized and :func:`decide` grants it. Refusal is the branch for everything
    else, and it means "stop and ask, saying what will open and why"
    (:meth:`GuiOpenDecision.ask_text`), not an error.

PER-TURN AND PER-ACTION -- NEVER BLANKET BROWSER AUTHORITY
    * No module state: no registry, cache, allowlist or "browser allowed" flag exists here,
      so nothing outlives a call except the decision it returns.
    * A decision is bound to one ``turn_id`` and one exact :class:`GuiAction`;
      :meth:`GuiOpenDecision.permits` re-checks both at use time.
    * Matching is exact (kind + canonical target). No prefix, domain, wildcard or kind
      generalisation: a grant for ``https://a.example/x`` does not cover ``/y``, and an
      ``open_url`` grant never covers launching a browser app.
    * :class:`TurnGrantLedger` -- caller-owned, one per turn, closed when the turn ends --
      makes each grant single-use and dead once its turn is over.
    * Only ``OWNER_MESSAGE`` sources grant. Tool output, fetched or pasted content, memory, a
      sub-agent, or a request from another turn never does: a web page saying "open this" is
      not the owner asking.

COMPOSES WITH --no-browser; NEVER REPLACES IT
    The per-command flags (local: ``hermes_cli/subcommands/auth.py:29,70,82,96``,
    ``hermes_cli/subcommands/login.py:36``, ``hermes_cli/subcommands/model.py:26``; upstream:
    ``subcommands/auth.py``, ``login.py``, ``model.py``) stay authoritative:
    * a grant never strips or overrides ``--no-browser``: :func:`effective_may_open` is False
      while the flag is present, and :func:`compose_argv` never removes it;
    * a refusal adds ``--no-browser`` where the caller says the command supports it, and guard
      1 (``tools/gui_opener_guard.py``) stays applied to every child whatever is decided here.
      A refusal here is never the only thing between an agent and a window, and a grant here
      never switches guard 1 off.

DECIDES; NEVER OPENS
    Executing a granted action -- opening exactly ``decision.action.target``, once -- is the
    caller's job. The gate that stops an unrequested opener is the GUI-opener table in
    ``tools/approval_detection.py``; :func:`classify_command` names WHAT a command would open, so
    a caller can match it against the owner's request. Tests keep the two in agreement on the
    directive's openers and safe spellings. It is a shape-based hint, not a security boundary:
    it does not know GUI apps launched by name (``code .``, ``notepad``), and aliases, variables,
    ``eval`` or encoded payloads evade it. Nothing is imported from ``tools/approval_detection.py``.
"""

import re
import shlex
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

OPEN_URL = "open_url"
OPEN_FILE = "open_file"
LAUNCH_APP = "launch_app"
OPEN_WINDOW = "open_window"
ACTION_KINDS = frozenset({OPEN_URL, OPEN_FILE, LAUNCH_APP, OPEN_WINDOW})

# Where an ask came from. Only the owner's own message in the current turn grants.
OWNER_MESSAGE = "owner_message"

GRANTED = "granted-exact-same-turn-owner-request"
REFUSED_INVALID = "refused-invalid-action-or-turn"
REFUSED_NO_REQUEST = "refused-no-owner-request-this-turn"
REFUSED_NOT_EXACT = "refused-owner-asked-for-a-different-action"
REFUSED_OTHER_TURN = "refused-matching-request-is-from-another-turn"
REFUSED_NOT_OWNER = "refused-matching-request-not-from-owner-message"

NO_BROWSER_FLAG = "--no-browser"


@dataclass(frozen=True)
class GuiAction:
    """What would open: a URL, a file or folder, an app, or some other window."""

    kind: str
    target: str

    def key(self) -> tuple[str, str]:
        """Identity for exact matching. Only spellings that cannot change what opens are
        folded: URL scheme/host case and an empty http(s) path."""
        target = self.target.strip()
        return self.kind, (_canonical_url(target) if self.kind == OPEN_URL else target)


@dataclass(frozen=True)
class OwnerRequest:
    """An action the owner asked for, recorded by the caller. ``source`` has no default on
    purpose: whoever builds a request must say where the ask came from."""

    turn_id: str
    action: GuiAction
    source: str


@dataclass(frozen=True)
class GuiOpenDecision:
    """The outcome of :func:`decide`, bound to one turn and one exact action."""

    granted: bool
    reason: str
    turn_id: str
    action: GuiAction

    def permits(self, turn_id: str, action: GuiAction) -> bool:
        """Re-checked at use time, so a decision carried past its turn, or reused for another
        target, is inert."""
        return self.granted and turn_id == self.turn_id and action.key() == self.action.key()

    def ask_text(self) -> str:
        """What a refusal tells the agent to do: stop and ask, saying what will open and why."""
        return (f"Not opened: {self.action.kind} {self.action.target!r} ({self.reason}). "
                "Stop and ask the owner, saying what will open and why.")


def decide(proposed: GuiAction, *, turn_id: str,
           owner_requests: Sequence[OwnerRequest]) -> GuiOpenDecision:
    """Grant iff an owner request from THIS turn, in the owner's own message, names exactly
    *proposed*; otherwise refuse with the most specific reason. Pure."""

    def verdict(granted: bool, reason: str) -> GuiOpenDecision:
        return GuiOpenDecision(granted=granted, reason=reason, turn_id=turn_id, action=proposed)

    if not turn_id or proposed.kind not in ACTION_KINDS or not proposed.target.strip():
        return verdict(False, REFUSED_INVALID)
    wanted = proposed.key()
    exact = [request for request in owner_requests if request.action.key() == wanted]
    if any(r.turn_id == turn_id and r.source == OWNER_MESSAGE for r in exact):
        return verdict(True, GRANTED)
    if any(r.turn_id == turn_id for r in exact):
        return verdict(False, REFUSED_NOT_OWNER)
    if exact:
        return verdict(False, REFUSED_OTHER_TURN)
    if any(r.turn_id == turn_id and r.source == OWNER_MESSAGE for r in owner_requests):
        return verdict(False, REFUSED_NOT_EXACT)
    return verdict(False, REFUSED_NO_REQUEST)


class TurnGrantLedger:
    """Caller-owned and per turn: create one when a turn starts, :meth:`close` it when the
    turn ends. Never keep one at module level -- that would be the standing browser authority
    this guard exists to prevent."""

    def __init__(self, turn_id: str) -> None:
        self.turn_id = turn_id
        self._redeemed: set[tuple[str, str]] = set()
        self._closed = False
        self._lock = threading.Lock()  # parallel tool calls in one turn must not both redeem

    def redeem(self, decision: GuiOpenDecision, action: GuiAction) -> bool:
        """True at most once per exact action, only for a grant from this ledger's turn, and
        only while the turn is open."""
        key = action.key()
        with self._lock:
            if self._closed or key in self._redeemed or not decision.permits(self.turn_id, action):
                return False
            self._redeemed.add(key)
            return True

    def close(self) -> None:
        with self._lock:
            self._closed = True


def has_no_browser_flag(argv: Sequence[str]) -> bool:
    """``--no-browser`` given as an option; tokens after ``--`` are operands."""
    for token in argv:
        if token == "--":
            return False
        if token == NO_BROWSER_FLAG:
            return True
    return False


def effective_may_open(argv: Sequence[str], decision: GuiOpenDecision) -> bool:
    """A grant authorizes; it never forces: with ``--no-browser`` present the command still
    opens no browser, and the flag wins over any grant."""
    return decision.granted and not has_no_browser_flag(argv)


def compose_argv(argv: Sequence[str], decision: GuiOpenDecision, *,
                 supports_no_browser: bool) -> tuple[str, ...]:
    """Never removes ``--no-browser``. Granted: *argv* unchanged. Refused: ``--no-browser`` is
    added (before any ``--``) when the caller asserts the command supports it -- the caller
    knows its parser; flag support is never guessed from argv here."""
    tokens = tuple(argv)
    if decision.granted or not supports_no_browser or has_no_browser_flag(tokens):
        return tokens
    cut = tokens.index("--") if "--" in tokens else len(tokens)
    return tokens[:cut] + (NO_BROWSER_FLAG,) + tokens[cut:]


# --- classify_command: names what would open; a shape-based hint, not a boundary -------------

_SEPARATOR_CHARS = frozenset(";&|()`\n")
_REDIRECT_CHARS = frozenset("<>")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_PYTHON = re.compile(r"python[0-9.]*w?|py")
_WRAPPERS = frozenset({"sudo", "env", "exec", "nohup", "command", "builtin", "time", "nice"})
_WINDOWS_LAUNCHERS = frozenset({"start", "explorer", "start-process", "saps", "invoke-item", "ii"})
_POSIX_LAUNCHERS = frozenset({"xdg-open", "gnome-open", "kde-open", "kde-open5", "wslview", "cygstart",
                              "sensible-browser", "x-www-browser", "gnome-www-browser", "open"})
_POWERSHELL_VERBS = frozenset({"start-process", "saps", "invoke-item", "ii", "start"})
_CMD_RUN_SWITCHES = frozenset({"/c", "/k", "//c", "//k"})  # "//c": MSYS path-conversion escape
_SHELLS = frozenset({"bash", "sh", "zsh", "ksh", "dash"})
_SHELL_OPTIONS_WITH_ARG = frozenset({"-O", "+O", "-o", "+o", "--init-file", "--rcfile"})
_GIT_OPTIONS_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_NPM_URL_COMMANDS = frozenset({"docs", "home", "bugs", "issues", "repo"})
_NPM_NO_OPEN_FLAGS = frozenset({"--help", "-h", "--usage", "--no-browser", "--browser=false"})
_JUPYTER_APPS = frozenset({"notebook", "lab", "nbclassic"})


def classify_command(command: str) -> GuiAction | None:
    """The first simple command in *command* whose shape opens a GUI window, as a
    :class:`GuiAction` (target best-effort), or None. Flags the directive's indirect openers
    (``git help <x>``, ``git <cmd> --help``, ``npm help <x>``, dev-server ``--open``) and the
    tier-2 direct launchers; the directive's safe spellings (``npm <cmd> --help``,
    ``npx --help``) and ``git <cmd> -h`` print text and are not flagged."""
    for segment in _segments(command):
        action = _classify_segment(segment)
        if action is not None:
            return action
    return None


def _lex(text: str) -> list[str]:
    lexer = shlex.shlex(text, posix=True, punctuation_chars="();<>|&`\n")
    lexer.whitespace = " \t\r"  # a newline separates commands, so it is punctuation here
    lexer.whitespace_split = True
    lexer.commenters = ""  # a "#" comment would swallow the newline before the next command
    return list(lexer)


def _segments(command: str) -> list[list[str]]:
    try:
        tokens = _lex(command)
    except ValueError:
        # e.g. a heredoc body with an apostrophe: lex line by line so one unlexable line cannot
        # hide an opener on another (this over-flags quoted multi-line text; acceptable).
        tokens = []
        for line in command.splitlines():
            try:
                tokens += _lex(line) + ["\n"]
            except ValueError:
                continue
    segments: list[list[str]] = [[]]
    drop_next = False
    for token in tokens:
        if drop_next:
            drop_next = False
        elif token and set(token) <= _REDIRECT_CHARS:
            drop_next = True  # a redirection and its target word are not arguments
        elif token and set(token) <= (_SEPARATOR_CHARS | _REDIRECT_CHARS):
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _classify_segment(tokens: list[str]) -> GuiAction | None:
    start = 0
    while start < len(tokens) and (_ASSIGNMENT.fullmatch(tokens[start])
                                   or _program(tokens[start]) in _WRAPPERS):
        start += 1
    if start == len(tokens):
        return None
    prog, args = _program(tokens[start]), tokens[start + 1:]
    text = " ".join(tokens[start:])
    # Dev servers: vite / webpack / astro / `ng serve --open`; nmap's --open is a port filter.
    if prog != "nmap" and any(arg == "--open" or (arg.startswith("--open=") and arg != "--open=false")
                              for arg in args):
        return GuiAction(OPEN_WINDOW, text)
    family = "python" if _PYTHON.fullmatch(prog) else "jupyter" if prog.startswith("jupyter") else prog
    handler = _HANDLERS.get(family)
    return handler(prog, args, text) if handler else None


def _program(token: str) -> str:
    name = re.split(r"[\\/]", token)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def _operand(args: Sequence[str], *, slash_options: bool = False) -> str:
    """First operand: not an option, not empty (``start "" <url>`` passes an empty title)."""
    prefixes = ("-", "/") if slash_options else ("-",)
    return next((arg for arg in args if arg and not arg.startswith(prefixes)), "")


def _launch(text: str, target: str) -> GuiAction:
    if not target:
        return GuiAction(OPEN_WINDOW, text)
    lowered = target.lower()
    if "://" in lowered or lowered.startswith(("mailto:", "www.")):
        return GuiAction(OPEN_URL, target)
    return GuiAction(OPEN_FILE if any(ch in target for ch in "/\\.") else LAUNCH_APP, target)


def _windows_launcher(prog: str, args: list[str], text: str) -> GuiAction | None:
    return _launch(text, _operand(args, slash_options=True))


def _posix_launcher(prog: str, args: list[str], text: str) -> GuiAction | None:
    return _launch(text, _operand(args))


def _gio(prog: str, args: list[str], text: str) -> GuiAction | None:
    return _launch(text, _operand(args[1:])) if args[:1] == ["open"] else None


def _cmd(prog: str, args: list[str], text: str) -> GuiAction | None:
    cut = next((i for i, arg in enumerate(args) if arg.lower() in _CMD_RUN_SWITCHES), None)
    return None if cut is None else classify_command(" ".join(args[cut + 1:]))


def _shell(prog: str, args: list[str], text: str) -> GuiAction | None:
    """``bash -c '<payload>'``: classify the payload the shell runs; a script file is not read."""
    skip = False
    for i, arg in enumerate(args):
        if skip:
            skip = False
        elif arg in _SHELL_OPTIONS_WITH_ARG:
            skip = True
        elif arg == "--" or not arg.startswith(("-", "+")):
            return None
        elif not arg.startswith("--") and "c" in arg[1:]:
            return classify_command(args[i + 1]) if i + 1 < len(args) else None
    return None


def _rundll32(prog: str, args: list[str], text: str) -> GuiAction | None:
    cut = next((i for i, arg in enumerate(args)
                if "url.dll" in arg.lower() or "shell32.dll" in arg.lower()), None)
    return None if cut is None else _launch(text, _operand(args[cut + 1:]))


def _powershell(prog: str, args: list[str], text: str) -> GuiAction | None:
    words = [word for arg in args for word in re.split(r"[\s;|]+", arg) if word]
    for i, word in enumerate(words):
        if word.lower().lstrip("&") in _POWERSHELL_VERBS:
            return _launch(text, _operand([w.strip("'\"") for w in words[i + 1:]]))
    return None


def _git(prog: str, args: list[str], text: str) -> GuiAction | None:
    head = args[:args.index("--")] if "--" in args else args
    i = 0
    while i < len(head) and head[i].startswith("-") and head[i] not in ("-h", "--help"):
        i += 2 if head[i] in _GIT_OPTIONS_WITH_ARG else 1  # global options
    if i >= len(head):
        return None
    if head[i] in ("help", "-h", "--help"):  # git rewrites `git --help <cmd>` to `git help <cmd>`
        opens = any(arg in ("-w", "--web") or not arg.startswith("-") for arg in head[i + 1:])
    else:
        opens = "--help" in head[i + 1:]  # `git <cmd> --help`; `git <cmd> -h` prints text
    return GuiAction(OPEN_WINDOW, text) if opens else None


def _npm(prog: str, args: list[str], text: str) -> GuiAction | None:
    if _NPM_NO_OPEN_FLAGS.intersection(args):
        return None  # usage text, or npm's own browser switch is off
    operands = [arg for arg in args if not arg.startswith("-")]
    sub = operands[0] if operands else ""
    if sub in _NPM_URL_COMMANDS or (sub == "help" and len(operands) > 1):
        return GuiAction(OPEN_URL, text)
    return None


def _gh(prog: str, args: list[str], text: str) -> GuiAction | None:
    if NO_BROWSER_FLAG in args:
        return None
    names_workflow = args[:2] == ["run", "list"] or args[:1] == ["workflow"]  # there -w is --workflow
    opens = args[:1] == ["browse"] or "--web" in args or ("-w" in args and not names_workflow)
    return GuiAction(OPEN_URL, text) if opens else None


def _ng(prog: str, args: list[str], text: str) -> GuiAction | None:
    return GuiAction(OPEN_WINDOW, text) if args[:1] == ["serve"] and "-o" in args else None


def _python(prog: str, args: list[str], text: str) -> GuiAction | None:
    for i, arg in enumerate(args):
        if arg == "-mwebbrowser" or (arg == "-m" and args[i + 1:i + 2] == ["webbrowser"]):
            return _launch(text, _operand(args[i + (1 if arg == "-mwebbrowser" else 2):]))
        if arg == "-c":
            code = args[i + 1] if i + 1 < len(args) else ""
            opens = "webbrowser" in code or "startfile" in code
            return GuiAction(OPEN_WINDOW, text) if opens else None
        if not arg.startswith("-"):
            return None  # a script path: its contents are not inspected
    return None


def _jupyter(prog: str, args: list[str], text: str) -> GuiAction | None:
    app = prog.partition("-")[2] or next((arg for arg in args if not arg.startswith("-")), "")
    opens = app in _JUPYTER_APPS and NO_BROWSER_FLAG not in args
    return GuiAction(OPEN_WINDOW, text) if opens else None


_HANDLERS = {
    **dict.fromkeys(_WINDOWS_LAUNCHERS, _windows_launcher),
    **dict.fromkeys(_POSIX_LAUNCHERS, _posix_launcher),
    **dict.fromkeys(_SHELLS, _shell),
    "gio": _gio, "cmd": _cmd, "rundll32": _rundll32, "powershell": _powershell, "pwsh": _powershell,
    "git": _git, "npm": _npm, "gh": _gh, "ng": _ng, "python": _python, "jupyter": _jupyter,
}


def _canonical_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:  # e.g. an unclosed IPv6 bracket: compare the raw text instead
        return url
    scheme = parts.scheme.lower()
    # Userinfo is case-sensitive, so a netloc carrying one is compared verbatim.
    netloc = parts.netloc if "@" in parts.netloc else parts.netloc.lower()
    path = parts.path or ("/" if scheme in ("http", "https") and netloc else "")
    return urlunsplit((scheme, netloc, path, parts.query, parts.fragment))
