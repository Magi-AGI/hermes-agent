# Deploy runbook - Hermes Desktop (Windows)

Track 0b.3. The ordered sequence for deploying a desktop build to this host, with the two
deploy gates from track 0b wired into it.

**This runbook describes a deploy; reading or writing it is not one.** Nothing here runs
automatically. Every step is executed by hand, in order, by whoever holds the deploy
authorization.

## Scope and preconditions

- **There is no partial deploy.** No subset of a hardening wave ships on its own. A single
  lane being green is not deployable: every P1 and P2 track must be green, track 0b must be
  green, and Lake must authorize the deploy explicitly.
- **The gates are advisory to nobody.** A non-zero exit from either gate stops the deploy.
  Re-pack or re-install and re-run the gate; do not pass it a different argument until it
  exits 0.
- **Quit the desktop app before the install step.** A running Hermes holds the installed
  `app.asar` open, so the replacement silently does not happen (`main_desktop.py` reports
  the bundle as running rather than refreshing it).
- Both gates take their paths as arguments. Neither discovers an install location, and
  neither reads a live install on its own initiative.
- **Separate-folder deploys only; the root runbook's route is not verified here.** Step 3
  packs before step 5 quits Hermes, which is safe only when the checkout you pack in does
  not contain the installed app. The root `DEPLOY-RUNBOOK.md`, unchanged by this correction,
  builds in place: its §3 checks the candidate out into the install directory and rebuilds
  the desktop there, or skips that rebuild when its §0 diff shows no desktop change. Either
  way step 7 has no separately built tree to compare against, so a desktop bundle deployed
  by that route is INDETERMINATE (unverified) under this runbook, never clean.

### Exit codes of the two gates

| Code | `check_pack_required.py` | `verify_installed_app_asar.py` |
|---|---|---|
| 0 | no watched tree moved since the stamped build | installed digest == built digest |
| 1 | PACK REQUIRED - re-pack before deploying | VERIFY FAILED - the install is stale |
| 2 | INDETERMINATE - build identity unusable | INDETERMINATE - an archive is unreadable |

Exit 2 is a refusal, not a warning. A gate that cannot establish what was packed does not
get to wave a deploy through.

## Ordered deploy steps

1. Confirm the deploy authorization: every P1/P2 track green, track 0b green, and Lake's
   explicit go-ahead on record. Without all three, stop here.
2. Record the deploy's starting state: `git -C <checkout> rev-parse HEAD`, the branch name,
   and `git status --porcelain` output. Keep it with the deploy notes - it is what a later
   investigation compares against.
3. Build and pack the desktop app from the checkout being deployed, which must not contain the installed app:
   `cd apps/desktop && npm run pack`. This runs `write-build-stamp.mjs`, which writes the
   build identity to `apps/desktop/build/install-stamp.json`, then produces the packed
   output under `apps/desktop/release/`.
   If the pack exits non-zero, stop: the stamp is rewritten when the build starts, so step 4
   could pass although nothing was packed.
4. Run the pack-required gate against that stamp:
   `python scripts/check_pack_required.py --repo . --stamp apps/desktop/build/install-stamp.json`.
   Exit 1 means the tree moved after the pack - go back to step 3. Exit 2 means the stamp
   does not describe a usable build identity (dirty tree, placeholder commit, or a commit
   this checkout does not have); fix the cause and re-pack.
   An exit 0 that prints "The stamp's source is ..." means the tree's cleanliness at pack
   time was not measured (a `ci` source means `GITHUB_SHA` was set in the packing shell):
   treat it as exit 2, clear `GITHUB_SHA`, and re-pack.
5. Quit Hermes Desktop completely, including any backend it spawned, and confirm no desktop
   process is still holding the install directory.
6. Install the packed build over the existing install, using the normal install path for
   this host. Do not hand-copy individual files into the install tree.
7. Run the installed-vs-built gate:
   `python scripts/verify_installed_app_asar.py --installed <install root> --built apps/desktop/release/win-unpacked`.
   On Windows the install root is the directory containing `resources\app.asar`. Exit 1
   means the install did not take - repeat step 6. Exit 2 means an archive could not be
   read; resolve that before continuing, because an unreadable archive proves nothing.
8. Relaunch Hermes Desktop and confirm the app reaches a usable window with the expected
   version, that the renderer is the one just built, and that the backend starts.
   Step 7 does not compare `resources/app.asar.unpacked/`, which the packaged app prefers to
   serve its renderer from: if you cannot confirm the renderer, the deploy is INDETERMINATE.
9. Run `hermes doctor` and resolve anything it reports. Only then record the result: CLEAN
   only if, in this run, the step 3 pack completed, step 4 exited 0 without the source note,
   step 7 exited 0, and step 8 confirmed the renderer. Anything else - a gate that exited 2
   or was not run, missing provenance, an unconfirmed renderer - is INDETERMINATE
   (unverified), never clean. A passing `hermes doctor` or a working window does not prove
   the installed bundle is fresh.

`hermes doctor` is last on purpose. It is the end-to-end check of a deploy that has already
completed: run earlier, it reports the state of the *previous* install and gives false
confidence about the one being deployed.

## Known gap - install-stamp probe (0b.4)

Item 0b.4 would verify the deployed build against the `install-stamp.json` that ships
inside the installed app through electron-builder's `extraResources` entry. It is
**BLOCKED** on L-5: answering it requires one read of the live install directory to learn
whether that stamp is written on this install at all, and that read is not authorized.

Per L-5's reversible default, **no stamp-based verifier is built**. Step 7 therefore
compares built-vs-installed `app.asar` digests only. When L-5 is granted, 0b.4 adds a
stamp check beside that digest comparison; it does not replace it.
