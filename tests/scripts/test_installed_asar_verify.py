"""Track 0b.2 + 0b.3 — verify the INSTALLED ``app.asar`` against the build, and lint the runbook.

0b.2. ``hermes_cli/main_desktop.py:1083`` resolves ``app_path / "Contents" / "Resources" /
"app.asar"`` — a macOS bundle layout — and returns ``None`` otherwise. Upstream has the same
shape (``upstream/main:hermes_cli/main_desktop.py:924``), so this is not fixed upstream. On a
Windows install the archive is ``resources/app.asar`` (electron-builder's layout; the fork's
own ``_renderer_bundle_dir`` already branches on it at ``main_desktop.py:61-64``). A deploy
gate built on that helper therefore gets ``None`` on Lake's host and **silently always
passes** — worse than no gate. Per the §4.2 reversible default this lane does NOT edit
``main_desktop.py``; the Windows-correct digest lives in the new
``scripts/verify_installed_app_asar.py``.

All install trees here are synthetic fixtures. No live install directory is read, no pack,
no build, no install, no ``hermes doctor`` invocation. (0b.4's live stamp read is L-5
blocked and is not performed; per L-5's reversible default no stamp-based verifier is built,
so the gate compares built-vs-installed digests only.)

0b.3. Runbook lint: ONE explicitly chosen deploy runbook artifact
(``docs/DEPLOY-RUNBOOK-desktop.md``) must exist and its top-level ordered step list must END
with ``hermes doctor``. That terminal-``doctor`` ORDER is the only authoritative requirement
(packet §3: "0b.3 ``hermes doctor``-last runbook"); the test names the one artifact it gates
rather than linting every file that happens to match a glob. Nothing in either tree sequences
doctor as a deploy step.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "verify_installed_app_asar.py"
# ONE explicitly chosen artifact, not a glob over every matching runbook.
RUNBOOK = REPO / "docs" / "DEPLOY-RUNBOOK-desktop.md"

# Both layouts an Electron app can present. The verifier takes the install root as DATA and
# probes the filesystem, so neither arm needs the interpreter to believe it is on another OS.
WINDOWS_LAYOUT = ("resources", "app.asar")
MACOS_LAYOUT = ("Contents", "Resources", "app.asar")

# Top-level only: no leading whitespace, so indented sublist items are not steps.
_ORDERED_STEP = re.compile(r"^(\d+)\.\s+(.*\S)\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")


def _load():
    """Import the verifier by path. Absent today: that is 0b.2's pre-fix red state."""
    if not SCRIPT.is_file():
        raise AssertionError(
            f"deploy gate missing: {SCRIPT} does not exist — 0b.2 installed-asar verifier is unimplemented"
        )
    spec = importlib.util.spec_from_file_location("verify_installed_app_asar", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_tree(root: Path, relparts: tuple[str, ...], payload: bytes) -> Path:
    """A synthetic install root carrying an ``app.asar`` at *relparts*."""
    asar = root.joinpath(*relparts)
    asar.parent.mkdir(parents=True, exist_ok=True)
    asar.write_bytes(payload)
    return asar


@pytest.mark.parametrize("relparts", [WINDOWS_LAYOUT, MACOS_LAYOUT], ids=["windows", "macos_bundle"])
def test_digest_is_returned_for_both_install_layouts(tmp_path, relparts):
    """The Windows arm is the defect; the macOS arm keeps the fix from regressing the other way."""
    mod = _load()
    payload = b"asar-bytes-" + b"x" * 4096
    root = tmp_path / "install"
    _install_tree(root, relparts, payload)

    digest = mod.app_asar_digest(root)
    assert digest == hashlib.sha256(payload).hexdigest(), (
        f"{'/'.join(relparts)} must hash to a digest, got {digest!r}"
    )


def test_missing_archive_fails_closed_instead_of_passing(tmp_path):
    """No archive found must be a refusal, never a pass — the macOS-only-path trap.

    ``_app_asar_hash`` returns ``None`` here, and a gate that treats ``None`` as "nothing to
    compare, carry on" is green on every Windows deploy forever.
    """
    mod = _load()
    assert mod.EXIT_VERIFY_FAILED != 0, "a failed verification must be a failing exit code"
    assert mod.EXIT_INDETERMINATE != 0, "fail-closed must not be a success exit code"

    empty = tmp_path / "install-without-asar"
    (empty / "resources").mkdir(parents=True)
    assert mod.app_asar_digest(empty) is None

    built = tmp_path / "built"
    _install_tree(built, WINDOWS_LAYOUT, b"built-bytes")

    rc = mod.main(["--installed", str(empty), "--built", str(built)])
    assert rc == mod.EXIT_INDETERMINATE, f"an unlocatable installed app.asar must fail closed, got exit {rc}"


def test_installed_digest_must_match_the_built_digest(tmp_path):
    """The deploy question itself: is what is installed what was built?"""
    mod = _load()
    built = tmp_path / "built"
    _install_tree(built, WINDOWS_LAYOUT, b"generation-two")

    stale = tmp_path / "installed-stale"
    _install_tree(stale, WINDOWS_LAYOUT, b"generation-one")
    stale_rc = mod.main(["--installed", str(stale), "--built", str(built)])
    assert stale_rc == mod.EXIT_VERIFY_FAILED, (
        f"a stale installed app.asar must fail the gate, got exit {stale_rc}"
    )

    current = tmp_path / "installed-current"
    _install_tree(current, WINDOWS_LAYOUT, b"generation-two")
    current_rc = mod.main(["--installed", str(current), "--built", str(built)])
    assert current_rc == 0, f"a matching installed app.asar must pass the gate, got exit {current_rc}"


def _ordered_steps(text: str) -> list[tuple[int, str]]:
    """The runbook's TOP-LEVEL ordered step list, in document order.

    Indented sublist items and anything inside a fenced code block are not steps: a sample
    command block or a nested checklist must not shift which step is last.
    """
    steps: list[tuple[int, str]] = []
    in_fence = False
    for line in text.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if match := _ORDERED_STEP.match(line):
            steps.append((int(match.group(1)), match.group(2)))
    return steps


def test_deploy_runbook_orders_hermes_doctor_last():
    """0b.3 — ``docs/DEPLOY-RUNBOOK-desktop.md`` must end its step list with ``hermes doctor``.

    The mandated requirement, and the only thing asserted here, is the ORDER: the top-level
    ordered deployment step list ENDS WITH ``hermes doctor``. Step count, numbering shape and
    whether doctor also appears earlier are NOT constrained — none of those are mandated, and
    asserting them would impose a local fixture convention as a product requirement.

    Red today: ``docs/DEPLOY-RUNBOOK-desktop.md`` does not exist in either tree, and nothing
    sequences doctor as a deploy step.
    """
    assert RUNBOOK.is_file(), (
        f"deploy runbook missing: {RUNBOOK} does not exist — 0b.3 `hermes doctor`-last "
        f"runbook is unimplemented"
    )

    steps = _ordered_steps(RUNBOOK.read_text(encoding="utf-8"))
    assert steps, f"{RUNBOOK.name} has no top-level ordered deploy step list"

    last_number, last_step = steps[-1]
    assert "hermes doctor" in last_step.lower(), (
        f"{RUNBOOK.name}: the final deploy step ({last_number}.) must be `hermes doctor`, "
        f"got: {last_step!r}"
    )


@pytest.mark.parametrize("built_subdir", ["", "resources"], ids=["same_root", "root_and_its_resources_dir"])
def test_an_archive_compared_with_itself_is_refused(tmp_path, built_subdir):
    """One file always equals itself, so this comparison says nothing about a deploy.

    The second arm reaches the same archive through the bare ``app.asar`` layout: the two roots
    differ, so comparing roots alone would miss it.
    """
    mod = _load()
    root = tmp_path / "win-unpacked"
    _install_tree(root, WINDOWS_LAYOUT, b"generation-one")

    rc = mod.main(["--installed", str(root), "--built", str(root / built_subdir)])
    assert rc == mod.EXIT_INDETERMINATE, f"same archive compared with itself, got exit {rc}"


def test_two_empty_archives_are_refused(tmp_path):
    """Two zero-byte files hash alike, so their equality proves nothing about what shipped."""
    mod = _load()
    installed, built = tmp_path / "installed", tmp_path / "built"
    for root in (installed, built):
        _install_tree(root, WINDOWS_LAYOUT, b"")

    rc = mod.main(["--installed", str(installed), "--built", str(built)])
    assert rc == mod.EXIT_INDETERMINATE, f"empty archives prove nothing, got exit {rc}"
