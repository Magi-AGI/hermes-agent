#!/usr/bin/env python3
"""Deploy gate 0b.2 - verify the INSTALLED ``app.asar`` is the one that was built.

Why this is a new script and not a fix to ``main_desktop.py``
-------------------------------------------------------------
``hermes_cli/main_desktop.py``'s ``_app_asar_hash`` resolves
``<app>/Contents/Resources/app.asar`` - a macOS bundle layout - and returns ``None`` for
anything else. On a Windows electron-builder install the archive is
``<app>/resources/app.asar`` (the fork's own ``_renderer_bundle_dir`` already branches on
exactly that at ``main_desktop.py:61-64``). Upstream carries the same macOS-only shape, so
this is not fixed upstream.

A deploy gate built on that helper gets ``None`` on Lake's host, and a gate that reads
``None`` as "nothing to compare, carry on" is **green on every Windows deploy forever** -
strictly worse than having no gate. Per the plan's reversible default, track 0b does NOT
edit ``main_desktop.py`` (its ``:1081`` macOS bundle-swap path stays untouched); the
Windows-correct digest lives here instead.

What it compares
----------------
Both roots are passed in as data (``--installed``, ``--built``) and probed on the
filesystem, so the script needs no belief about which OS it is running on and never
guesses an install location. 0b.4's live install read is blocked on L-5 and is not
performed; per L-5's reversible default no stamp-based verifier is built, so this gate
compares built-vs-installed digests only.

Verdicts
--------
``EXIT_OK``              installed digest == built digest.
``EXIT_VERIFY_FAILED``   both archives found, digests differ - a stale install.
``EXIT_INDETERMINATE``   an archive could not be located or read, is empty, or is the same file
                         on both sides - refuse, never pass.

Usage
-----
    python scripts/verify_installed_app_asar.py \
        --installed "C:/Users/<me>/AppData/Local/Programs/Hermes" \
        --built apps/desktop/release/win-unpacked
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_VERIFY_FAILED = 1
EXIT_INDETERMINATE = 2

# Every layout an Electron install can present the archive in, most specific first.
#   ("resources", "app.asar")              electron-builder on Windows and Linux
#   ("Contents", "Resources", "app.asar")  a macOS .app bundle
#   ("app.asar",)                          the resources directory handed in directly
_ASAR_LAYOUTS: tuple[tuple[str, ...], ...] = (
    ("resources", "app.asar"),
    ("Contents", "Resources", "app.asar"),
    ("app.asar",),
)

_CHUNK = 1 << 16


def locate_app_asar(root: Path) -> Path | None:
    """The ``app.asar`` under *root*, or ``None`` when no known layout holds one."""
    for parts in _ASAR_LAYOUTS:
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def app_asar_digest(root: Path) -> str | None:
    """SHA-256 hex digest of the ``app.asar`` under *root*, or ``None``.

    ``None`` means "could not establish a digest" - no archive was found in any known
    layout, it could not be read, or it is empty (every empty file has the same digest, so
    two of them would match while proving nothing). Callers MUST treat that as a refusal,
    not as a pass: that conflation is the defect this script exists to avoid.
    """
    asar = locate_app_asar(root)
    if asar is None:
        return None
    digest = hashlib.sha256()
    size = 0
    try:
        with open(asar, "rb") as handle:
            for chunk in iter(lambda: handle.read(_CHUNK), b""):
                digest.update(chunk)
                size += len(chunk)
    except OSError:
        return None
    return digest.hexdigest() if size else None


def _same_file(first: Path, second: Path) -> bool:
    """True unless the two archives are provably different files.

    File identity, not path equality: two different roots can reach one archive (a root and
    its own ``resources`` directory, a junction, a hard link). An archive that cannot be
    stat'ed proves nothing, so it counts as the same one.
    """
    try:
        return first.samefile(second)
    except OSError:
        return True


def _searched(root: Path) -> str:
    return ", ".join("/".join(parts) for parts in _ASAR_LAYOUTS) + f" under {root}"


def main(argv: list[str] | None = None) -> int:
    """Run the verification and RETURN its exit code.

    Importable entry point: never calls ``sys.exit``, so tests and other callers get a
    value back. The ``sys.exit`` lives in the ``__main__`` block below.
    """
    parser = argparse.ArgumentParser(
        prog="verify_installed_app_asar.py",
        description="Verify an installed app.asar matches the built one (track 0b.2).",
    )
    parser.add_argument("--installed", required=True, help="root of the installed app")
    parser.add_argument("--built", required=True, help="root of the freshly built/packed app")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits on --help and on a usage error; main() must return a code
        # instead. A usage error is still a refusal, like every other non-zero verdict.
        return EXIT_OK if exc.code in (0, None) else EXIT_INDETERMINATE

    installed_root = Path(args.installed)
    built_root = Path(args.built)

    installed_asar = locate_app_asar(installed_root)
    built_asar = locate_app_asar(built_root)
    if installed_asar is not None and built_asar is not None and _same_file(installed_asar, built_asar):
        print(
            "VERIFY INDETERMINATE - refusing the deploy.\n"
            "  --installed and --built are not provably two different files:\n"
            f"    installed {installed_asar}\n"
            f"    built     {built_asar}\n"
            "  A file always equals itself, so this comparison proves nothing about the install.\n"
            "  Point --built at the packed output the install was made from."
        )
        return EXIT_INDETERMINATE

    built_digest = app_asar_digest(built_root)
    if built_digest is None:
        print(
            "VERIFY INDETERMINATE - refusing the deploy.\n"
            f"  no readable, non-empty app.asar for the BUILT app: searched {_searched(built_root)}\n"
            "  Run `npm run pack` in apps/desktop and point --built at the packed output."
        )
        return EXIT_INDETERMINATE

    installed_digest = app_asar_digest(installed_root)
    if installed_digest is None:
        print(
            "VERIFY INDETERMINATE - refusing the deploy.\n"
            f"  no readable, non-empty app.asar for the INSTALLED app: searched {_searched(installed_root)}\n"
            "  This is the macOS-only-path trap: an unlocatable archive is a refusal, never a\n"
            "  pass. Point --installed at the app's install root (on Windows the directory that\n"
            "  contains resources/app.asar)."
        )
        return EXIT_INDETERMINATE

    if installed_digest != built_digest:
        print(
            "VERIFY FAILED - the installed app.asar is not the one that was built.\n"
            f"  installed {installed_digest[:16]}  ({locate_app_asar(installed_root)})\n"
            f"  built     {built_digest[:16]}  ({locate_app_asar(built_root)})\n"
            "  The install still carries an older bundle; complete the install step, then\n"
            "  re-run this gate before continuing the deploy."
        )
        return EXIT_VERIFY_FAILED

    print(f"installed app.asar matches the built one (sha256 {installed_digest[:16]}).")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
