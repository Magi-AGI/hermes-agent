"""Track 0b.1 — the deploy gate that refuses a deploy whose desktop bundle was never packed.

Reproduces the 2026-11-02 B8 incident: a deploy shipped a stale renderer because the
procedure skipped ``npm run pack`` after ``apps/desktop/**`` had changed. Nothing in either
tree detects that today (no pack-required guard exists in ``scripts/``), so the gate has to
be a new script: ``scripts/check_pack_required.py``.

The guard's build identity is the desktop build stamp that ``apps/desktop/scripts/
write-build-stamp.mjs`` already writes to ``apps/desktop/build/install-stamp.json``
(``schemaVersion``/``commit``/``branch``/``builtAt``/``dirty``/``source``) and that
electron-builder ships via ``extraResources``. The stamp path is always passed explicitly —
these tests never read a live install (0b.4 / L-5 is blocked and stays unread).

Three invariants, because a deploy gate has two degenerate failure modes that are both worse
than having no gate at all:
  * it must FAIL when the desktop tree moved since the stamped build (the actual defect);
  * it must PASS when it did not (an always-red gate gets disabled by the first operator);
  * it must FAIL CLOSED when the build identity is unusable (an always-green gate is the
    exact trap ``_app_asar_hash``'s macOS-only path set for 0b.2).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_pack_required.py"

STAMP_SCHEMA_VERSION = 1
# write-build-stamp.mjs emits this placeholder when no git commit can be resolved.
FALLBACK_COMMIT = "0" * 40
# Fixture git calls are local and tiny; bound them so a wedged git cannot hang the run.
GIT_TIMEOUT_SECONDS = 60


def _load():
    """Import the guard by path (``scripts/`` is not a package).

    Failing here with a legible message is the pre-fix red state for 0b.1: the guard does
    not exist yet.
    """
    if not SCRIPT.is_file():
        raise AssertionError(
            f"deploy gate missing: {SCRIPT} does not exist — 0b.1 pack-required guard is unimplemented"
        )
    spec = importlib.util.spec_from_file_location("check_pack_required", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_env(scratch: Path) -> dict:
    """A hermetic git environment: no inherited GIT_*, no user/system config, no prompting."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CONFIG_GLOBAL"] = str(scratch / "absent-global-gitconfig")
    env["GIT_CONFIG_SYSTEM"] = str(scratch / "absent-system-gitconfig")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(repo: Path, *args: str) -> str:
    assert shutil.which("git"), "git is required: the guard reads history to decide pack-required"
    completed = subprocess.run(
        [
            "git",
            "-c", "user.name=Lane C",
            "-c", "user.email=lane-c@example.invalid",
            "-c", "commit.gpgsign=false",
            "-C", str(repo),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        env=_git_env(repo.parent),
        # Explicit bound: a wedged git must surface as a timeout, not hang the isolated run.
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return completed.stdout.strip()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo_with_desktop(tmp_path: Path) -> Path:
    """A synthetic checkout shaped like this one: a desktop app tree plus unrelated trees."""
    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _write(repo / "apps" / "desktop" / "package.json", '{"name": "hermes"}\n')
    _write(repo / "apps" / "desktop" / "src" / "app.tsx", "export const App = 1\n")
    _write(repo / "docs" / "notes.md", "unrelated\n")
    _write(repo / "hermes_cli" / "main.py", "VALUE = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    return repo


def _stamp(path: Path, commit: str, *, dirty: bool = False, branch: str | None = "main") -> Path:
    payload = {
        "schemaVersion": STAMP_SCHEMA_VERSION,
        "commit": commit,
        "branch": branch,
        "builtAt": "2026-11-24T00:00:00.000Z",
        "dirty": dirty,
        "source": "local",
    }
    _write(path, json.dumps(payload, indent=2) + "\n")
    return path


def test_desktop_change_since_the_stamped_build_fails_the_gate(tmp_path):
    """Committed AND uncommitted desktop drift must both block the deploy.

    B8 shipped from a tree that had moved on from the packed build; whether that move was
    committed is irrelevant to the renderer that ends up installed.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    built_at = _git(repo, "rev-parse", "HEAD")
    stamp = _stamp(tmp_path / "install-stamp.json", built_at)

    # 1. a committed renderer change after the stamped build
    _write(repo / "apps" / "desktop" / "src" / "app.tsx", "export const App = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "renderer change")

    committed_rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert committed_rc == mod.EXIT_PACK_REQUIRED, (
        f"committed apps/desktop drift since {built_at[:12]} must require a pack, got exit {committed_rc}"
    )

    # 2. an uncommitted renderer edit on top of a stamp taken from the new HEAD
    repacked = _stamp(tmp_path / "install-stamp-2.json", _git(repo, "rev-parse", "HEAD"))
    _write(repo / "apps" / "desktop" / "src" / "app.tsx", "export const App = 3\n")

    uncommitted_rc = mod.main(["--repo", str(repo), "--stamp", str(repacked)])
    assert uncommitted_rc == mod.EXIT_PACK_REQUIRED, (
        f"uncommitted apps/desktop drift must require a pack, got exit {uncommitted_rc}"
    )


def test_unrelated_change_since_the_stamped_build_passes_the_gate(tmp_path):
    """A gate that fires on every deploy is a gate that gets switched off.

    Python and docs changes do not enter the Electron bundle, so they must not demand a
    re-pack.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))

    _write(repo / "hermes_cli" / "main.py", "VALUE = 2\n")
    _write(repo / "docs" / "notes.md", "still unrelated\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "backend change")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert rc == 0, f"non-desktop changes must not require a pack, got exit {rc}"
    assert mod.EXIT_PACK_REQUIRED != 0, "the pack-required verdict must be a failing exit code"


def test_unusable_build_identity_fails_closed(tmp_path):
    """Three ways the build identity can be unusable; none may produce a green gate.

    A guard that cannot establish what was packed must refuse the deploy, not wave it
    through — that silent-pass shape is exactly what makes a deploy gate worse than none.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    assert mod.EXIT_INDETERMINATE != 0, "fail-closed must not be a success exit code"

    missing = mod.main(["--repo", str(repo), "--stamp", str(tmp_path / "nope" / "install-stamp.json")])
    assert missing == mod.EXIT_INDETERMINATE, f"absent stamp must fail closed, got exit {missing}"

    fallback = _stamp(tmp_path / "fallback.json", FALLBACK_COMMIT, branch="main")
    fallback_rc = mod.main(["--repo", str(repo), "--stamp", str(fallback)])
    assert fallback_rc == mod.EXIT_INDETERMINATE, (
        f"write-build-stamp.mjs's all-zero placeholder commit is not a build identity, got exit {fallback_rc}"
    )

    unknown = _stamp(tmp_path / "unknown.json", "d" * 40)
    unknown_rc = mod.main(["--repo", str(repo), "--stamp", str(unknown)])
    assert unknown_rc == mod.EXIT_INDETERMINATE, (
        f"a stamped commit absent from this checkout must fail closed, got exit {unknown_rc}"
    )

    dirty = _stamp(tmp_path / "dirty.json", _git(repo, "rev-parse", "HEAD"), dirty=True)
    dirty_rc = mod.main(["--repo", str(repo), "--stamp", str(dirty)])
    assert dirty_rc == mod.EXIT_INDETERMINATE, (
        f"a dirty build stamp cannot prove what was packed, got exit {dirty_rc}"
    )


_ABSENT = object()


def _restamp(stamp: Path, **changes: object) -> Path:
    """Overwrite fields of a stamp ``_stamp`` wrote; ``_ABSENT`` drops the key."""
    payload = json.loads(stamp.read_text(encoding="utf-8"))
    for key, value in changes.items():
        if value is _ABSENT:
            payload.pop(key)
        else:
            payload[key] = value
    _write(stamp, json.dumps(payload, indent=2) + "\n")
    return stamp


def _printed(capsys) -> str:
    """The gate's report with whitespace collapsed, so a phrase may wrap across printed lines."""
    return " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize(
    ("dirty", "label"),
    [(_ABSENT, "missing"), (None, "null"), ("true", '"true"')],
    ids=["missing", "null", "string"],
)
def test_a_dirty_flag_that_is_not_a_boolean_fails_closed(tmp_path, dirty, label):
    """Only an explicit ``false`` says the pack came from a clean tree.

    Any other shape is a stamp the gate did not understand, and reading it as "not dirty" is
    the silent pass this gate exists to refuse.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    _restamp(stamp, dirty=dirty)

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert rc == mod.EXIT_INDETERMINATE, f"dirty={label} must be refused, got exit {rc}"


def test_a_ci_stamp_says_pack_time_edits_were_not_recorded(tmp_path, capsys):
    """A ``ci`` stamp's ``dirty: false`` was never measured.

    ``write-build-stamp.mjs`` hard-codes it whenever ``GITHUB_SHA`` is set, and ``install.ps1``
    seeds that variable for local builds. Refusing would block every installer build, so the
    gate may pass one, but not while implying the pack came from a clean tree.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    _restamp(stamp, source="ci")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    out = _printed(capsys)
    assert rc == mod.EXIT_OK, f"a ci stamp with no drift must pass, got exit {rc}"
    assert "pack-time edits were not recorded" in out, (
        f"a ci stamp must say pack-time edits were not recorded, output was only: {out}"
    )


@pytest.mark.parametrize("manifest", ["package.json", "package-lock.json"])
def test_root_manifest_drift_fails_the_gate(tmp_path, manifest):
    """The workspace manifests pick the dependencies the renderer bundles.

    A lockfile-only bump changes the packed app without touching ``apps/desktop/**``. The fork's
    own build hash already counts both files (``hermes_cli/main_web_build.py``).
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    for name in ("package.json", "package-lock.json"):
        _write(repo / name, '{"name": "workspace", "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "workspace manifests")
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))

    _write(repo / manifest, '{"name": "workspace", "version": "1.0.10"}\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "dependency bump")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert rc == mod.EXIT_PACK_REQUIRED, f"{manifest}: root manifest drift, got exit {rc}"


@pytest.mark.parametrize(
    "watched",
    ["apps/desktop/public/logo.txt", "apps/shared/src/tokens.txt"],
    ids=["apps_desktop", "apps_shared"],
)
def test_a_watched_file_moved_out_of_the_tree_fails_the_gate(tmp_path, watched):
    """Leaving the bundle is drift too.

    ``git diff --name-only`` folds a rename into its new path, so the old, watched path is never
    listed while rename detection is on.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    source = repo / watched
    _write(source, "bundled payload\n" * 8)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "bundled asset")
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))

    _git(repo, "mv", watched, f"docs/{source.name}")
    _git(repo, "commit", "-m", "move it out")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert rc == mod.EXIT_PACK_REQUIRED, f"{watched}: watched file moved out, got exit {rc}"


def test_an_untracked_watched_file_names_a_remedy_that_clears_it(tmp_path, capsys):
    """No commit describes an untracked file, so re-packing can never clear this refusal.

    "Re-pack and try again" would send the operator round in circles; the gate has to name the
    file and say to commit or remove it.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    _write(repo / "apps" / "desktop" / "src" / "panel.tsx", "export const Panel = 1\n")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    out = _printed(capsys)
    assert rc == mod.EXIT_INDETERMINATE, (
        f"an untracked watched file needs a remedy besides re-packing, got exit {rc}"
    )
    assert "apps/desktop/src/panel.tsx" in out, f"the untracked path must be named, output was: {out}"
    assert "commit or remove" in out, f"the remedy must be named, output was: {out}"


def test_an_uncommitted_edit_is_told_to_commit_or_revert(tmp_path, capsys):
    """Re-packing alone does not clear an uncommitted edit, so the refusal must say what does."""
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    _write(repo / "apps" / "desktop" / "src" / "app.tsx", "export const App = 2\n")

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    out = _printed(capsys)
    assert rc == mod.EXIT_PACK_REQUIRED, f"an uncommitted edit still requires a pack, got exit {rc}"
    assert "commit or revert" in out, f"the refusal must say commit or revert, output ended: {out[-70:]!r}"


def test_an_inherited_git_index_file_does_not_reach_git(tmp_path, monkeypatch):
    """The gate must read the checkout it was pointed at, not its caller's index.

    Git exports ``GIT_INDEX_FILE`` to hooks. ``_git`` above already drops it for the fixture's own
    calls, but the guard reads ``os.environ``, so the poison goes there.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "absent-index"))

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    assert rc == mod.EXIT_OK, f"inherited index reached git, got exit {rc}"


def test_the_gate_does_not_write_the_index_it_inspects(tmp_path):
    """A gate run against a live checkout is read-only.

    ``git status`` refreshes stale stat data and rewrites the index unless optional locks are off,
    and one killed mid-refresh leaves an ``index.lock`` behind. Only the file's mtime moves here,
    so the verdict must not change either.
    """
    mod = _load()
    repo = _repo_with_desktop(tmp_path)
    touched = repo / "apps" / "desktop" / "src" / "touched.ts"
    # Bytes, not text: LF on every host, so no line-ending conversion can read as an edit.
    touched.write_bytes(b"export const touched = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "one more source file")
    stamp = _stamp(tmp_path / "install-stamp.json", _git(repo, "rev-parse", "HEAD"))
    os.utime(touched, (1_600_000_000, 1_600_000_000))
    index = repo / ".git" / "index"
    before = hashlib.sha256(index.read_bytes()).hexdigest()

    rc = mod.main(["--repo", str(repo), "--stamp", str(stamp)])
    after = hashlib.sha256(index.read_bytes()).hexdigest()
    assert after == before, f"gate rewrote the index: {before} -> {after}"
    assert rc == mod.EXIT_OK, f"an mtime-only change is not drift, got exit {rc}"
