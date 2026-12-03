#!/usr/bin/env python3
"""Deploy gate 0b.1 - refuse a deploy whose desktop bundle was never re-packed.

The 2026-11-02 B8 incident shipped a stale renderer: ``apps/desktop/**`` had moved on
since the last ``npm run pack``, the deploy procedure skipped the re-pack, and the
installed ``app.asar`` still carried the previous build. Nothing in the tree detected
it, so this script is the gate.

Build identity
--------------
The only artifact that records *what was packed* is the desktop build stamp written by
``apps/desktop/scripts/write-build-stamp.mjs`` to ``apps/desktop/build/install-stamp.json``
(``schemaVersion``/``commit``/``branch``/``builtAt``/``dirty``/``source``), shipped inside
the packaged app through electron-builder's ``extraResources`` entry
(``apps/desktop/package.json``). The stamp path is always passed explicitly with
``--stamp``: this script never guesses an install location and never reads a live
install (that is 0b.4, blocked on L-5).

Verdicts
--------
``EXIT_OK``              the stamped build still matches the watched trees - deploy may proceed.
``EXIT_PACK_REQUIRED``   a watched tree moved since the stamped build - re-pack first.
``EXIT_INDETERMINATE``   the build identity is unusable, or a watched file is untracked - refuse,
                         do not guess.

The third verdict is the point of the design. A deploy gate has two degenerate shapes
that are both worse than having no gate: one that fires on every deploy (an operator
switches it off within a week), and one that passes when it cannot tell (the exact trap
``hermes_cli/main_desktop.py``'s macOS-only ``_app_asar_hash`` sets - see
``scripts/verify_installed_app_asar.py``). So "cannot establish what was packed" is a
refusal, never a pass, and only changes that actually enter the Electron bundle count.

Usage
-----
    python scripts/check_pack_required.py --repo . --stamp apps/desktop/build/install-stamp.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_PACK_REQUIRED = 1
EXIT_INDETERMINATE = 2

# Bumped in lockstep with write-build-stamp.mjs's STAMP_SCHEMA_VERSION. A stamp this
# gate cannot parse is not a build identity, so an unknown version fails closed rather
# than being read on a guess.
STAMP_SCHEMA_VERSION = 1

# write-build-stamp.mjs's isFallbackCommit(): an all-zero commit means "no git identity
# could be resolved" (ZIP extract, no HEAD). It names no tree, so it proves nothing.
_FALLBACK_COMMIT = re.compile(r"^0{7,40}$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")

# Trees whose contents end up inside the packaged bundle, and therefore require a
# re-pack when they move:
#   apps/desktop/  the Electron app itself (renderer, main process, build scripts).
#   apps/shared/   a `file:../shared` dependency of apps/desktop/package.json, so it is
#                  installed into node_modules and packed into app.asar with it.
# Everything else (hermes_cli/, tools/, docs/, web/) is shipped by a different artifact
# or not shipped at all; including it would make the gate fire on every backend-only
# deploy, which is how gates get disabled. `web/` in particular is the dashboard SPA:
# it is built and delivered as its own artifact, so it is deliberately not watched here.
WATCHED_PREFIXES = ("apps/desktop/", "apps/shared/")

# The npm workspace manifests choose the dependency versions the bundle is built from, so a
# lockfile-only bump changes the packed app without touching either tree. The fork's own
# build hash counts both (hermes_cli/main_web_build.py `_source_tree_files`).
WATCHED_ROOT_FILES = ("package.json", "package-lock.json")

# Local, tiny git invocations. An explicit bound so a wedged git surfaces as a refusal
# instead of hanging a deploy.
GIT_TIMEOUT_SECONDS = 60


class _Unusable(Exception):
    """The build identity or the checkout cannot be established. Fail closed."""


def _git_env() -> dict:
    """Environment for git calls that must act on ``--repo`` and nothing else.

    Every inherited ``GIT_*`` is dropped. ``GIT_DIR``/``GIT_WORK_TREE`` override ``-C`` and
    ``GIT_INDEX_FILE`` swaps in the caller's index, and git hooks export them, so a gate
    invoked from a hook would otherwise silently inspect something other than the checkout
    it was pointed at.

    ``GIT_OPTIONAL_LOCKS=0`` keeps the gate read-only: ``git status`` otherwise rewrites the
    index with refreshed stat data, and one killed at the timeout leaves an ``index.lock``
    behind in the checkout.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL,
            env=_git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except OSError as exc:  # git absent or not executable
        raise _Unusable(f"cannot run git in {repo}: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise _Unusable(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_SECONDS}s in {repo}") from exc
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise _Unusable(f"git {' '.join(args)} failed in {repo}: {detail[0] if detail else 'no output'}")
    return completed


def _nul_fields(payload: str) -> list[str]:
    return [field for field in payload.split("\0") if field]


def load_stamp(stamp_path: Path) -> dict:
    """Return the parsed build stamp, or raise ``_Unusable`` with the reason."""
    if not stamp_path.is_file():
        raise _Unusable(
            f"no desktop build stamp at {stamp_path} - nothing records which commit was packed"
        )
    try:
        payload = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _Unusable(f"build stamp {stamp_path} is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise _Unusable(f"build stamp {stamp_path} is not a JSON object")
    version = payload.get("schemaVersion")
    if version != STAMP_SCHEMA_VERSION:
        raise _Unusable(
            f"build stamp {stamp_path} declares schemaVersion {version!r}, this gate reads "
            f"{STAMP_SCHEMA_VERSION} - refusing to interpret it on a guess"
        )
    return payload


def stamped_commit(stamp: dict) -> str:
    """The commit the stamped build was packed from, or raise ``_Unusable``."""
    dirty = stamp.get("dirty")
    if dirty is True:
        raise _Unusable(
            "build stamp is marked dirty: the packed bundle was built from modified tracked "
            "files, so no commit describes what shipped - re-pack from a clean tree"
        )
    if dirty is not False:
        raise _Unusable(
            f"build stamp's dirty flag is {dirty!r}, not true or false, so it does not say whether "
            "the bundle was packed from a clean tree"
        )
    commit = stamp.get("commit")
    if not isinstance(commit, str) or not commit:
        raise _Unusable(f"build stamp carries no commit (got {commit!r})")
    commit = commit.strip().lower()
    if _FALLBACK_COMMIT.match(commit):
        raise _Unusable(
            "build stamp carries write-build-stamp.mjs's all-zero placeholder commit: the build "
            "had no resolvable git identity, so it names no tree to compare against"
        )
    if not _FULL_SHA.match(commit):
        raise _Unusable(f"build stamp commit {commit!r} is not a 40-character hex sha")
    return commit


def _require_commit_present(repo: Path, commit: str) -> None:
    present = _git(repo, "cat-file", "-e", f"{commit}^{{commit}}", check=False)
    if present.returncode != 0:
        raise _Unusable(
            f"stamped commit {commit[:12]} is not in {repo}: this checkout cannot say what "
            "changed since the packed build (wrong checkout, or history not fetched)"
        )


def committed_drift(repo: Path, commit: str) -> list[str]:
    """Watched paths that differ between the stamped commit's tree and HEAD.

    ``--no-renames``: with rename detection on, ``--name-only`` lists a moved file under its
    new path only, so a file leaving the watched trees would not be listed at all.
    """
    diff = _git(repo, "diff", "--name-only", "--no-renames", "-z", commit, "HEAD")
    return sorted(path for path in _nul_fields(diff.stdout) if _is_watched(path))


def worktree_drift(repo: Path) -> tuple[list[str], list[str]]:
    """Watched paths with uncommitted edits, then watched paths git does not track.

    Kept apart because the remedies differ. An edit can be committed or reverted and then
    re-packed. No commit describes an untracked file, so the gate cannot tell whether the
    packed bundle contains it. Build output (``apps/desktop/dist``, ``build``, ``release``)
    and ``node_modules`` are gitignored, so they never make this gate perpetually red.
    """
    status = _git(repo, "status", "--porcelain", "-z", "--untracked-files=normal")
    fields = _nul_fields(status.stdout)
    drifted: set[str] = set()
    untracked: set[str] = set()
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        code, path = record[:2], record[3:]
        if _is_watched(path):
            (untracked if code == "??" else drifted).add(path)
        # `-z` emits a rename/copy's ORIGINAL path as the following record. The R/C code
        # can sit in either column (a staged rename with a later worktree edit reads
        # "RM"), so check both rather than only the index column.
        if ("R" in code or "C" in code) and index < len(fields):
            original = fields[index]
            index += 1
            if _is_watched(original):
                drifted.add(original)
    return sorted(drifted), sorted(untracked)


def _is_watched(path: str) -> bool:
    normalised = path.replace("\\", "/")
    return normalised.startswith(WATCHED_PREFIXES) or normalised in WATCHED_ROOT_FILES


def _report(lines: list[str]) -> None:
    for line in lines:
        print(line)


def _listed(paths: list[str]) -> list[str]:
    shown = paths[:20]
    hidden = len(paths) - len(shown)
    return [f"  {path}" for path in shown] + ([f"  ... and {hidden} more"] if hidden else [])


def main(argv: list[str] | None = None) -> int:
    """Run the gate and RETURN its exit code.

    Importable entry point: it never calls ``sys.exit``, so tests and other callers get
    a value back. The ``sys.exit`` lives in the ``__main__`` block below.
    """
    parser = argparse.ArgumentParser(
        prog="check_pack_required.py",
        description="Refuse a deploy whose desktop bundle was never re-packed (track 0b.1).",
    )
    parser.add_argument("--repo", required=True, help="git checkout the deploy would ship from")
    parser.add_argument(
        "--stamp", required=True,
        help="path to the desktop build stamp (apps/desktop/build/install-stamp.json)",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits on --help and on a usage error; main() must return a code
        # instead. A usage error is still a refusal, like every other non-zero verdict.
        return EXIT_OK if exc.code in (0, None) else EXIT_INDETERMINATE

    repo = Path(args.repo).resolve()
    stamp_path = Path(args.stamp)

    try:
        if not repo.is_dir():
            raise _Unusable(f"--repo {repo} is not a directory")
        _git(repo, "rev-parse", "--git-dir")
        stamp = load_stamp(stamp_path)
        commit = stamped_commit(stamp)
        _require_commit_present(repo, commit)
        committed = committed_drift(repo, commit)
        uncommitted, untracked = worktree_drift(repo)
    except _Unusable as exc:
        _report([
            "PACK CHECK INDETERMINATE - refusing the deploy.",
            f"  {exc}",
            "  A gate that cannot establish what was packed must refuse, not wave the deploy",
            "  through. Re-run `npm run pack` in apps/desktop and point --stamp at the stamp it",
            "  writes, or point --repo at the checkout that build came from.",
        ])
        return EXIT_INDETERMINATE

    if untracked:
        _report([
            "PACK CHECK INDETERMINATE - refusing the deploy.",
            f"  {len(untracked)} watched path(s) are not tracked by git:",
            *_listed(untracked),
            "  No commit describes an untracked file, so the gate cannot tell whether the packed",
            "  bundle contains it, and re-packing alone never clears this: commit or remove it,",
            "  then run `npm run pack` in apps/desktop and re-run this gate.",
        ])
        return EXIT_INDETERMINATE

    drifted = sorted(set(committed) | set(uncommitted))
    if drifted:
        _report([
            f"PACK REQUIRED - {len(drifted)} watched path(s) changed since the stamped build "
            f"{commit[:12]} ({stamp.get('builtAt', 'unknown build time')}).",
            *_listed(drifted),
            *([
                "  Some are uncommitted edits. Re-packing alone does not clear those: commit or revert",
                "  them first.",
            ] if uncommitted else []),
            "  The installed app.asar predates these changes (2026-11-02 B8 shipped a stale",
            "  renderer this way). Run `npm run pack` in apps/desktop, then re-run this gate.",
        ])
        return EXIT_PACK_REQUIRED

    lines = [
        f"pack check OK - no change to {', '.join(WATCHED_PREFIXES + WATCHED_ROOT_FILES)} since the "
        f"stamped build {commit[:12]}.",
    ]
    if stamp.get("source") != "local":
        # write-build-stamp.mjs measures `dirty` only for a local build; for ci it is hard-coded.
        lines.append(
            f"  The stamp's source is {stamp.get('source')!r}, so its dirty flag is not a measurement: "
            "pack-time edits were not recorded."
        )
    _report(lines)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
