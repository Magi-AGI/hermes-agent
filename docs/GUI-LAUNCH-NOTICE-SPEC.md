# GUI launch notices — bounded spec (NO-UNEXPECTED-GUI item 3)

> **Status: BOUNDED SPEC ONLY — backlog.** Nothing in this document is implemented, and this
> pass adds no code for it. Building any part of it needs a separate, explicit grant
> (NO-UNEXPECTED-GUI directive, stamp `20261127T140427Z`, §6.6 and §7).

## 1. Purpose

Tell the owner, **after the fact**, that a GUI window appeared while Hermes was working: when,
what kind, and — only where it can actually be known — which session, turn and command most
likely caused it. The output is an **advisory notice**. Nothing more.

Prevention is owned elsewhere and stays there:

- **Guard 1** — `tools/gui_opener_guard.py`: environment-level opener suppression for children.
- **Guard 2** — `tools/gui_open_request.py`: an owner's exact same-turn request is granted;
  anything else is refused (stop and ask).

## 2. Hard limits

These are part of the spec, not preferences. An implementation that crosses any of them is out
of spec.

1. **No prevention.** A notice never blocks, delays, cancels or gates anything.
2. **No process enumeration-and-kill.** No walking the process table. No named-process matching.
   No "find the browser and close it".
3. **No process signalling of any kind.** No kill or terminate, no `TerminateProcess`, no
   job-object termination, no POSIX signals (`SIGTERM`, `SIGKILL`, `SIGSTOP`, …), no console
   control events, no suspend or resume, no debugger attach.
4. **No window manipulation.** Never close, hide, minimise, move, focus, re-parent or send
   messages to a window.
5. **No content capture.** No screenshots, no reading window contents, no clipboard, no
   keystrokes. Window titles are **off by default**, because they carry document names and URLs.
6. **No remediation and no mid-turn interruption.** A notice is text, delivered with the turn's
   result.
7. **Observation is opt-in.** Steps 1, 2, 4 and 5 below need no OS observation at all. Step 3 is
   off by default. Turning it on is an explicit owner decision under its own grant.

## 3. Terms

| Term | Meaning |
|---|---|
| **Appeared** | A new visible top-level window was shown on the owner's interactive desktop. |
| **Intent record** | Hermes's own note that it was about to cause or permit an open: a guard-2 grant, or a command it ran that `classify_command` flagged. |
| **Attempt record** | A note written by a `BROWSER`/`GH_BROWSER` shim saying an open was routed to it. The open was suppressed, so **nothing appeared**. |
| **Appearance record** | A note from the opt-in observer (step 3) saying a window appeared. |
| **Attribution label** | Exactly one of: `granted` (matches a guard-2 grant in the same turn); `likely` (time-correlated with one opener-classified command in one session); `ambiguous` (several candidate sessions or commands); `unattributed` (no candidate). |

## 4. What can and cannot be attributed

This was worked out by reading the code and the directive, not by running anything.

| Event | Visible to notices? | Best possible attribution |
|---|---|---|
| Owner-requested open, granted by guard 2 | Yes: intent record (step 1) | `granted`, exact |
| Tier-2 direct launch that Hermes ran (`start`, `explorer`, `cmd /c start`, a bare `.exe`) | Intent record (step 1). The window itself only if step 3 is on | `likely` (by time). `granted` if a grant covers it |
| Python `webbrowser` in a child, with a valid shim | Attempt record from the shim (step 2). Nothing appeared | Session, via the `HERMES_SESSION_*` names already in the child env |
| `gh` browser launch, with a valid shim | Attempt record. **Unverified**: `GH_BROWSER` parsing is unverified (directive §6.3) | As above, unverified |
| npm open-url path (`npm help <x>`, `npm docs`, …) | **No.** npm returns before spawning, so the suppression is silent by design (§6.1) | None without wrapper-side instrumentation |
| `git help <x>` / `git <cmd> --help` | **No.** No URL and no log line (§6.2) | None without guard-side instrumentation |
| Hermes's own in-process `webbrowser.open()` (about 16 local call sites, e.g. `tools/mcp_oauth.py:865`) | Only if step 3 is on | `likely` by time, at best |
| Windows caused by other agents, apps or the owner on the same host | Only if step 3 is on | `unattributed` or `ambiguous`, never a guess |

**Launches that hand off** cannot be attributed by ownership. ShellExecute, `start` and
`explorer` usually pass the URL or path to a browser or shell process that is already running.
That process then owns the new window, so its owner never matches a process Hermes spawned. Time
correlation is the only signal left.

## 5. Bounded implementation path

The steps are in order. Each one stands on its own, and the work may stop after any step. The
narrowest surface that still delivers attribution is **steps 1, 2, 4 and 5**, which involve no
OS observation. Step 3 is the only way to see a window that actually appeared through a tier-2
path, and it stays opt-in.

**Step 1 — Intent ledger. No OS observation.**
Append one intent record when either of these happens:

- guard 2 returns a grant;
- an approval layer runs a command that `classify_command` flags.

The records go into a session-local, append-only notice log under the active profile's home.
Resolve that home with `get_hermes_home()`; never hardcode `~/.hermes`. Fields are in §6.

What this delivers: every granted or knowingly-run opener is attributed to its session, turn and
command. What it cannot do: detect anything that bypasses Hermes's own records.

**Step 2 — Shim attempt intake.**
This applies only once a `BROWSER`/`GH_BROWSER` shim exists. None does yet, and guard 1 reports
those paths `uncovered` without one.

- The shim appends an attempt record and exits 0.
- For the session id, it reads only the `HERMES_SESSION_*` names that Hermes already bridges into
  child envs (`tools/environments/local.py:216-232`, `gateway/session_context.py:66-69`). Which
  exact names that map contains was not enumerated in this pass.
- The shim never dumps its environment. It logs the URL reduced to scheme and host only.

What this delivers: suppressed attempts on the python-`webbrowser` path, attributed to a session.
The `gh` path is unverified. It delivers nothing for npm (§6.1) or for `git help` (§6.2).

**Step 3 — Opt-in appearance observer. Windows first, off by default.**

- It is active only while a Hermes turn is running, and it stops when the turn ends.
- It observes top-level window *show* events, read-only. The candidate mechanism is an
  out-of-context WinEvent hook for object-show events, filtered to top-level windows. The
  fallback is a low-rate diff of the top-level window list. Neither touches any window or
  process.
- It records the timestamp and the window class.
- Only if Q3 allows it, it also records the image basename of the window's owning process, read
  through a query-limited handle to that one process. It never enumerates other processes and
  never walks the parent chain.
- It records no titles by default.

**Step 4 — Pure correlator.**
A pure function joins appearance records (step 3) with intent records (step 1) and attempt
records (step 2), and emits notices labelled as in §3.

- Ties across sessions resolve to `ambiguous`, never to a guess.
- An ownership match is allowed only as a set-membership check: the owning PID equals a PID that
  Hermes itself spawned and recorded (the process registry's `session.pid`). There is no
  ancestry walk.

**Step 5 — Surfacing.**

- Notices are appended to the owning session's turn report and session log.
- `unattributed` and `ambiguous` notices go to a host-level advisory log. Q6 decides whether any
  session also shows them.
- The text says what kind of window it was, when, the label, and — for `granted` and `likely` —
  the command or action. URLs are reduced to scheme and host, because query strings can carry
  OAuth codes and state.

**Step 6 — Validation, under its own grant.**

- Fixture tests cover the pure correlator only. They make no OS calls, and no test ever opens a
  window.
- Any live check of step 3 needs the owner to ask, in that turn, for a window to be opened and
  observed (directive §1). It never happens automatically.

## 6. Record fields

Shapes are shown as field lists, not code.

| Record | Fields |
|---|---|
| Intent | session id · turn id · timestamp · source (`grant` or `classified-command`) · action kind (`open_url`, `open_file`, `launch_app`, `open_window`) · target, redacted (URL → scheme + host; path → basename) · spawned PID, if Hermes knows it |
| Attempt (shim) | timestamp · session id from the child env, if present · opener path (`python-webbrowser` or `gh-browser`) · URL scheme + host |
| Appearance (opt-in) | timestamp · window class · owning image basename, only if Q3 allows · owning PID, used only for the set-membership check, never logged |
| Notice | timestamp · kind · label (`granted`, `likely`, `ambiguous`, `unattributed`) · session id and turn id, when attributed · the matching intent or attempt reference |

No record ever contains an environment value, a window title (by default), or a URL's path,
query or fragment.

## 7. Acceptance criteria

These are only the criteria that can actually be met.

- Every guard-2 grant in a turn yields exactly one intent record, and the turn report lists it.
- With observation off, no OS observation API is called. Verify this by fixture and by review.
- No record contains an environment value, a window title (by default), or a URL path or query.
- No code path in this feature calls a process-signalling, window-manipulating or
  process-enumerating API. Verify this with a review checklist.
- **Not** an acceptance criterion: "every opener path produces a notice", or "all opener paths
  produce a log line". npm's suppression is silent (§6.1). `git help` produces no URL and no log
  line (§6.2). A direct launch is seen only if step 3 is on. A launch that hands off is only ever
  time-correlated.

## 8. Open questions

- **Q1 — Launches that hand off.** For these, ownership never matches a PID Hermes spawned, so
  `likely` by time is the best possible label. Is time correlation good enough to show, or should
  these notices always read `unattributed`?
- **Q2 — WinEvent hook.** Is an out-of-context WinEvent hook acceptable under the "install no
  global handler" posture? It is a passive but system-wide registration, so it needs an explicit
  owner decision.
- **Q3 — Owning-process image name.** Is opening a query-limited handle to a window's owning
  process acceptable, or does it fall within the spirit of §6.6? A degraded mode that records the
  window class only works without it.
- **Q4 — Correlation window Δ.** A browser can take seconds to start cold. Too wide a window
  misattributes on a busy host running several lanes. It needs measuring under a grant.
- **Q5 — Concurrency.** This host runs several agent lanes, plus other agent CLIs, at the same
  time. An observer in one Hermes process sees windows caused by all of them, and attribution
  across processes cannot be solved without their cooperation. Should foreign windows be labelled
  `unattributed`, or left out of notices entirely?
- **Q6 — Where unattributed notices go.** Every active session (noisy), none (hidden), or a
  host-level log only?
- **Q7 — What counts as a window.** Dialogs, toasts and notifications, tray pop-ups, full-screen
  apps? UAC prompts appear on the secure desktop and cannot be observed at all.
- **Q8 — Retention.** How long are notice logs kept, how large may they grow, and is any
  redaction needed beyond scheme + host?
- **Q9 — Other platforms.** X11 can observe map events. Wayland deliberately cannot. macOS needs
  Accessibility permission. All are out of scope until asked for.
- **Q10 — In-process call sites.** Guard 1 cannot see Hermes's own `webbrowser.open()` call sites
  (e.g. `tools/mcp_oauth.py:865`, `hermes_cli/auth_codex_browser.py:137`,
  `hermes_cli/web_server_lifecycle.py:247`). Should step 1 record intents at those sites? Each
  one is a code edit outside this spec's surface.

## 9. Out of scope

- Any prevention, suppression or remediation.
- Any change to guard 1, guard 2, the approval layer, or any pre-existing file.
- Building the shim. Step 2 only assumes that one will exist.
