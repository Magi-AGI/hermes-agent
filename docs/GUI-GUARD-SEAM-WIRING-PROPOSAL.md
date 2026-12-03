# GUI guard seam wiring — R2 wired (round 5), R1 wired (round 6)

> **Status (round 6): both child-env seams are wired in this worktree; neither is test-verified.**
>
> - **R2** (`tools/environments/local.py::_make_run_env`) was wired in round 5. **R1**
>   (`tools/process_registry.py::ProcessRegistry._spawn_env`) was wired in round 6, under the
>   coordinator's reservation of that single hunk to Lane G. §3 and §4 show the as-applied code.
> - Lane G's changes to pre-existing files are the GUI-opener pattern table in
>   `tools/approval_detection.py` (§6) and these two seams. Nothing is committed or deployed.
> - The supervisor ran the three round-3 test files once under `G-GUIGUARD-RED-01`: 186 passed,
>   0 failed. That run predates both seams; the seam tests and the wired code have never run.
>
> Context: NO-UNEXPECTED-GUI directive, stamp `20261127T140427Z`, §5–§7. The guards are
> `tools/gui_opener_guard.py` (guard 1) and `tools/gui_open_request.py` (guard 2). Base
> `786120ffcd163ee34c4c3c7ac8b23d21e6ae5c8a`.

## 1. Decision

| Seam | Path it covers | Owner / status | Action this round |
|---|---|---|---|
| **R2** — `tools/environments/local.py::_make_run_env` (line 676) | Foreground local commands, plus the `tools/file_operations_search.py:341` search subprocesses | No lane reservation found: this is the coordinator's approved, uncontested terminal child-env integration | **Wired in round 5** (`local.py:681-690` after the round-6 change). As applied: §3 |
| **R1** — `tools/process_registry.py::ProcessRegistry._spawn_env` (line 1071) | Background local children, pipe and PTY | Lane A's file. In round 6 the coordinator reserved this single `_spawn_env` hunk to Lane G; the rest of the file stays Lane A's preserved work | **Wired in round 6** (`process_registry.py:1076-1083`). As applied: §4 |
| Named seams A (`tools/terminal_tool.py:606/608`) and B (`tools/terminal_tool_background.py:96`) | — | Superseded by the foreground findings (coordinator, round 2) | Diffs removed so they cannot be applied by mistake |

**Why A and B were superseded:**

- **Seam A writes the process-global `os.environ`.** It runs once per process, and it is skipped
  under a terminal scope or a `HERMES_HOME` override.
- **Seam B's line 96 carries a sandbox backend object.** No host env mapping exists there.
- **Foreground local commands reach neither seam.**

**Why R2 was held back until round 5** (historical; superseded when the coordinator authorized the
wiring):

1. **Red-first.** Wiring before any red run leaves the integration with no red→green evidence.
2. **Blast radius.** `_make_run_env` runs on every foreground terminal command. Wiring in a
   module that has never been imported means any import-time or runtime error in it breaks all
   terminal commands in this worktree.
3. **No pure-unit seam test exists.** Both seams read `os.environ`, and pure-unit tests may not
   read or mutate the process environment. Seam acceptance therefore needs a separately scoped
   test.
4. **Expected status.** The coordinator's expected status for the environment guard is "not
   integrated".

Guard 1's unit tests then ran green under `G-GUIGUARD-RED-01` (supervisor-reported), and the
coordinator authorized R2 in round 5 and the single R1 hunk in round 6.

**What wiring would deliver, per opener path.** This is the same honest table that
`suppression_delta` reports at runtime.

| Opener path | After wiring | Log line? |
|---|---|---|
| npm open-url (`npm help <x>`, `npm docs`, …) | Suppressed: npm prints the URL and spawns nothing | **No.** Silent by design (§6.1). Needs wrapper-side instrumentation |
| `git help <x>` / `git <cmd> --help` | Rerouted to `help.format=man`. That is a window-free text error only if there is no `-w`/`--web` flag, no `git -c help.format=…` override, no GUI `man.viewer`, no differing snapshot value, and no `man` binary (true on this host per directive §6.2; not probed) | **No.** No URL (§6.2). Needs guard-side instrumentation. Neither the default `help.format` nor these prerequisites were confirmed by execution |
| Python `webbrowser` in a child | **Uncovered** until a validated shim is configured. None is configured | Only via the shim, once one exists |
| `gh` | **Uncovered** until there is a shim, and unverified after that (§6.3) | Only via the shim (unverified) |
| Direct launch (`start`, `explorer.exe`, `cmd /c start`, `.exe`) | Not covered by env: tier 2. Flagged for approval by the pattern table (§6) | No |
| Hermes's own in-process `webbrowser.open()` | Not covered by any child-env seam | No |

**So the env guard is not a general GUI-opener defense** (corrected in round 7). It neutralizes
only npm's open-url path and plain `git help`. Python `webbrowser` and `gh` are uncovered by
design, because neither seam passes a shim. Direct launches and Hermes's own in-process opens are
untouched.

"All four opener paths produce a log line" is **not achievable from env settings alone**. Nothing
here claims it.

## 2. What the seams are (read at base)

| Seam | Location | What `env` is | Lifecycle |
|---|---|---|---|
| A (superseded) | `_ensure_terminal_env_bridged()`, `tools/terminal_tool.py:563-608`. Calls at 606 and 608 | `env=None`, so `apply_terminal_config_to_env` resolves `target = os.environ` (`hermes_cli/config.py:2379`): the **process-global** environment | Returns early under a terminal scope (589-590) and under a `HERMES_HOME` override (594-595). Latched once per process (596-599) |
| B (superseded) | `_spawn()`, `tools/terminal_tool_background.py:89-96` | Line 96: a backend environment **object**. Lines 93–95: `env.env` overlay or `None` | `spawn_via_env` (`tools/process_registry.py:1221-1238`) runs `env.execute(...)` in the sandbox. The local branch reaches R1 |
| R1 | `ProcessRegistry._spawn_env`, `tools/process_registry.py:1070-1076` | The final sanitized dict: `_sanitize_subprocess_env(os.environ, env_vars)` plus `PYTHONUNBUFFERED` | Called for pipe (1151) and PTY (1103) spawns. The PTY path then sets defaults for `GIT_PAGER`/`PAGER` (1108-1109) |
| R2 | `_make_run_env`, `tools/environments/local.py:676-682` | The final scrubbed dict, rebuilt from `os.environ.copy()` on every spawn | Called by `LocalEnvironment._run_bash` (948) for every foreground command and the login snapshot |

## 3. R2 — foreground (as applied in round 5; restore line removed in round 6)

As applied at `tools/environments/local.py:681-690`, replacing the original two-line `return`.
Transcribed from Read output, not command output; the supervisor holds the verified `git diff`.

```python
    run_env = _scrubbed_env([(dict(strip_launch_profile_env(os.environ.copy()) | env), True)], frozenset(),
                            lambda p: _prepend_git_bash_dirs(_append_missing_sane_path_entries(p)))
    # NO-UNEXPECTED-GUI: suppress indirect GUI openers on the built env (never os.environ). The guard
    # writes only its own opener-control keys, and they win; a guard failure must never break the command.
    try:
        from tools.gui_opener_guard import guarded_child_env
        return guarded_child_env(run_env)
    except Exception:
        logger.warning("GUI opener guard failed; terminal child env left unguarded", exc_info=True)
        return run_env
```

Round 5 also had a caller-wins restore line,
`guarded.update((key, run_env[key]) for key in env if key in run_env)`. Round 6 removed it; see the
notes after §4.

## 4. R1 — background (as applied in round 6, under the coordinator's single-hunk reservation)

As applied inside `ProcessRegistry._spawn_env` at `tools/process_registry.py:1076-1083`, replacing
the original `return env`. The first two lines are the unchanged existing lines, shown for
placement. Transcribed from Read output, not command output.

```python
        env = _sanitize_subprocess_env(os.environ, env_vars)
        env["PYTHONUNBUFFERED"] = "1"
        # NO-UNEXPECTED-GUI: same guard as local.py::_make_run_env, on the built env (never os.environ);
        # it writes only its own opener-control keys. A guard failure must never break a background spawn.
        try:
            from tools.gui_opener_guard import guarded_child_env
            return guarded_child_env(env)
        except Exception:
            logger.warning("GUI opener guard failed; background child env left unguarded", exc_info=True)
            return env
```

The round-3 proposals for both seams were a bare `return guarded_child_env(...)`. The as-applied
form puts the function-scope import inside `try/except`, so a guard failure leaves the env
unguarded instead of breaking the spawn.

**Notes on both:**

- **They act on the final mapping, after sanitization.** So the `GIT_CONFIG_COUNT` append is
  exact, and no later step strips the guard's keys.
- **They don't overlap.** R1 covers background spawns and R2 covers foreground ones. A foreground
  command later adopted into the background keeps the env it was spawned with.
- **Re-applying the guard is a no-op for the git pair.** It reports `already-effective`, and a
  unit test pins that.
- **R1 is narrower than editing the sanitizer.** It wraps `_spawn_env` rather than
  `_sanitize_subprocess_env`, which also feeds search workers, the computer-use driver and
  user-script runners (`tools/environments/local_env_policy.py:113-115`).
- **R2 caveat — the session snapshot.** `LocalEnvironment` re-sources a session snapshot inside
  bash. So a value the agent `export`s or `unset`s persists across later calls and can undo the
  guard from inside the shell. That is agent-discipline territory, like tier 2.
- **Opener-control keys win.** The guard's delta only ever contains its own keys:
  `npm_config_browser` spellings, `GIT_CONFIG_COUNT` plus a pair at a free index, and
  `BROWSER`/`GH_BROWSER` only with a validated shim, which neither seam passes. Every other caller
  value is untouched by construction. Round 5's restore line could only cancel suppression, so
  round 6 removed it. Callers that relied on browser-opening npm configuration, an exact unchanged
  `GIT_CONFIG_COUNT`, or an inherited `help.format` now see changed behaviour; that is intentional
  policy.
- **The round-2 `git apply --check` no longer applies.** It validated the round-3 proposal diffs.
  The as-applied code differs from them, so the supervisor's real `git diff` is the record.

## 5. Ordering and lifecycle concerns

1. **The guard runs after the sanitizer, never before.** Only then does it see the final merged
   mapping.
2. **The merged view is required for the `GIT_CONFIG_*` append.** Computed against anything less,
   an inherited count would be overwritten (directive §6.4). `guarded_overlay` exists for overlay
   seams and computes against `base | overlay`.
3. **Windows env names are case-insensitive** (the same rule as `hermes_cli/config.py:312-316`).
   The guard overwrites every case-spelling and deletes nothing, so merges stay consistent.
4. **`noninteractive_git_env`** (`hermes_cli/_subprocess_compat.py:311-371`) drops inherited
   `GIT_CONFIG_*` for internal plumbing, by design. Never layer the guard under it.
5. **`hermes_cli/git_credentials.py:161-164`** appends one pair after the inherited count, which
   is compatible with the guard's pairs. Its bare `int(...)` raises on a malformed count. That is
   pre-existing and out of G's scope.
6. **The `.env` writer denylist** covers `BROWSER` and the `GIT_CONFIG_` prefix
   (`hermes_cli/config.py:270-309`). A future shim path must be fixed in code.
7. **Non-local backends are uncovered.** Whether any plugin backend executes on the host is
   unknown.

## 6. Approval detection — the applied pattern table (approved slice)

**What was applied.** One contiguous, additive block in `tools/approval_detection.py`, between the
end of `DANGEROUS_PATTERNS` and its compilation. It adds 79 lines and changes or removes none.

- It defines `_GUI_OPENER_PATTERNS`, with six approval keys, one per opener family:
  - `git help` / `git <cmd> --help`
  - npm help/docs
  - dev servers (`--open`, `ng serve -o`, jupyter)
  - desktop openers (`start`, `open`, `xdg-open`, `explorer`, `cmd /c start`, `rundll32`,
    PowerShell `Start-Process` / `ii`)
  - Python `webbrowser` / `os.startfile`
  - `gh --web` / `browse`
- It ends with `DANGEROUS_PATTERNS += _GUI_OPENER_PATTERNS`.
- This supersedes the round-1 proposal to delegate to `classify_command`, which is removed from
  this doc.

**Design properties, established by reading:**

- **Appended last.** A command that existing rules already flag keeps its key and its stored
  approvals.
- **Ahead of carrier findings.** The structural `-c` / heredoc findings are reported only after
  the whole table. So a window opened inside `bash -c`, `python -c` or `powershell -Command`
  surfaces its GUI key, and a standing approval of the carrier key doesn't cover it.
- **No shared legacy alias.** Each rule's first-`\b` segment, which becomes its
  `_PATTERN_KEY_ALIASES` legacy key, is unique to the table. A stored pre-description approval of
  an unrelated rule therefore can't pre-approve a GUI key. A test pins this.
- **Prose control, partial** (corrected in round 7). `start` and `open` count only before a
  launch-shaped operand, and quoted text is opaque to the `--open` / `--help` rules. The
  PowerShell-in-invocation and Python rules (`approval_detection.py:515-516`, `:522-523`) are not
  quote-aware, and GUI descriptions are absent from the quote-masked set (`:535`). So quoted prose,
  such as a commit message mentioning `python -m webbrowser`, can still prompt. That is a fail-safe
  false positive: an extra prompt, never a window.
- **Linear-time intent.** Atomic groups bound the git and PowerShell option runs, and the Python
  rule is `\A`-anchored. This is unmeasured.

**It cannot fully stand alone.** The table is a strict reduction compared with base: every newly
flagged command previously ran with no gate at all. But the forbidden companion changes are what
would make the approval semantics match directive §6.5, and none was made:

- **Persistence.** `tools/approval.py::_persist_choice` (`:380-392`) still lets a human pick
  `session` or `always` for a GUI key. `always` reaches the permanent allowlist, which is
  standing browser authority by explicit human choice.
- **Smart gate.** The smart/guardian gate (`:809-813`) can auto-approve a GUI finding. That is no
  worse than base.
- **Deny mode.** Deny mode (`:653-658`) blocks even an owner-requested same-turn open. That fails
  safe (no window), but contradicts "refusal is not the normal path".
- **Approval suggestions.** `hermes_cli/approvals_suggest.py::_UNSAFE_CLASS_PATTERNS` doesn't
  exclude GUI classes, so `hermes approvals suggest` may propose allowlisting one.
- **One key per command.** `check_all_command_guards` checks a single key per command. In a
  compound command, an approved GUI key can carry another dangerous part past the prompt when the
  GUI rule matches in an earlier detection variant. This is a pre-existing property shared by
  every pair of rules.

**Lane-B interaction.** `detect_dangerous_command` is also on unattended approval paths, so the
new findings change what those runs prompt for or block on.

## 7. Validation (round-3 plan, kept for history)

The three files below ran once under `G-GUIGUARD-RED-01`: 186 passed, 0 failed
(supervisor-reported). The two seam test files have never run. The current five-file request is
`review/VERIFICATION-REQUEST-R6-20261128T064200Z.md` in the lane directory, finalized in round 7. It
supersedes the command at the end of this section.

| File | Covers | Expected on base `786120f` | Expected in this worktree |
|---|---|---|---|
| `tests/tools/test_gui_opener_guard.py` | Guard 1: no mutation, npm spellings, git append / malformed / slot / idempotency / override, Windows-only count ambiguity, shim validation, presence-only report, overlay merge | RED: import error, module absent | GREEN if the code is right |
| `tests/tools/test_gui_open_request.py` | Guard 2: grant and refusal reasons, URL canonicalization, turn and action binding, ledger, `--no-browser` composition, `classify_command` | RED: import error, module absent | GREEN if the code is right |
| `tests/tools/test_approval_detection_gui_patterns.py` | The pattern table: openers flagged with a GUI key, safe spellings and prose unflagged, one key per family, precedence over carriers, legacy-alias uniqueness, agreement with `classify_command` | RED: positives fail their assertions, and the contract test fails to import `tools.gui_open_request` | GREEN if the code is right |

**Constraints the tests meet:**

- **Pure unit only.** No subprocess, browser, GUI, network, shim execution, `os.startfile` or
  `webbrowser` call.
- **Literal dicts only.** Env tests pass literal dicts and never read or mutate the process
  environment.
- **Host as data.** Host differences are passed as `is_windows=`, never by faking the OS.

**What the tests don't cover:**

- **The seams' integration.** Seam tests now exist with the environment stubbed:
  `tests/tools/environments/test_local_run_env_gui_guard.py` and
  `tests/tools/test_process_registry_spawn_env_gui_guard.py`. They exercise only the seam's
  composition; nothing tests a real spawn, and neither file has run.
- **Home-path folding.** `detect_dangerous_command` reads `HOME` / `HERMES_HOME` internally for
  this. That is pre-existing behaviour; the tests neither set nor print those variables.

**Historical round-3 command** (superseded; never run in this form). It names the root guide's
wrapper and only three files. RED-01 instead ran the Windows-specific isolated runner, and the
current request uses that runner with five files:

```
scripts/run_tests.sh tests/tools/test_gui_opener_guard.py tests/tools/test_gui_open_request.py tests/tools/test_approval_detection_gui_patterns.py -v
```

**Red evidence** (round-3 plan, never carried out) would come from running the same three files
with the Lane G source changes absent, restoring only the swapped files afterwards. RED-01 did not
run the base side.
