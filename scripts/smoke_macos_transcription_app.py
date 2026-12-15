"""Assemble and smoke-test a temporary unsigned Apple Silicon .app.

Run with the release Shell built with --features bundle-smoke and the opt-in
PyInstaller onedir Core. No app is installed, signed for distribution, or opened
through Finder; the executable drives the production Core resolver and relay.
"""
from __future__ import annotations

import argparse
import os
import platform
import plistlib
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path


def assemble(root: Path, shell: Path, core: Path) -> Path:
    contents = root / "Syllva.app" / "Contents"
    macos = contents / "MacOS"
    macos.mkdir(parents=True)
    exe = macos / "syllva-shell"
    shutil.copy2(shell, exe)
    shutil.copytree(core, macos / "syllva-core", symlinks=True)
    with (contents / "Info.plist").open("wb") as stream:
        plistlib.dump(
            {"CFBundleExecutable": exe.name, "CFBundleIdentifier": "app.syllva.desktop.smoke",
             "CFBundleName": "Syllva", "CFBundlePackageType": "APPL", "CFBundleVersion": "1"},
            stream,
        )
    return exe


def require_arm64(binary: Path, role: str) -> None:
    # Use a file operand before the flag; Apple lipo treats operands following
    # -verify_arch as architecture names, not input files.
    try:
        probe = subprocess.run(["/usr/bin/lipo", binary, "-archs"],
                               check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit(f"{role}: architecture probe failed") from None
    if b"arm64" not in probe.stdout.split():
        raise SystemExit(f"{role}: missing arm64 slice")


def terminate_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shell", type=Path)
    parser.add_argument("core_onedir", type=Path)
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("Apple Silicon macOS required")
    # A caller accidentally passing the ordinary (non-transcription) Core must fail.
    with tempfile.TemporaryDirectory(prefix="syllva-bundle-smoke-") as temporary:
        root = Path(temporary).resolve()
        for name in ("home", "data", "diagnostic-home", "diagnostic-data"):
            (root / name).mkdir(mode=0o700)
        exe = assemble(root, args.shell, args.core_onedir)
        bundled_core = exe.parent / "syllva-core" / "syllva-core"
        require_arm64(exe, "release Shell")
        require_arm64(bundled_core, "transcription Core")
        env = {"HOME": str(root / "home"), "SYLLVA_DATA_DIR": str(root / "data"),
               "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin",
               "SYLLVA_CORE_BIN": str(root / "deliberately-missing-development-override")}
        diagnostic_env = {**env, "HOME": str(root / "diagnostic-home"),
                          "SYLLVA_DATA_DIR": str(root / "diagnostic-data")}
        try:
            subprocess.run([bundled_core, "--self-check-transcription"], check=True, env=diagnostic_env,
                           capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            raise SystemExit("relocated transcription Core diagnostic failed") from None
        with subprocess.Popen([exe, "--bundle-smoke"], env=env, cwd=root, start_new_session=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as smoke:
            try:
                stdout, _ = smoke.communicate(timeout=100)
            except subprocess.TimeoutExpired:
                terminate_group(smoke.pid)
                smoke.communicate(timeout=10)
                raise SystemExit("release Shell smoke timed out") from None
            expected = "unsigned release Shell: bundled Core ready, relay authenticated, transcription disabled without model, clean shutdown"
            if smoke.returncode or stdout.strip() != expected:
                terminate_group(smoke.pid)
                raise SystemExit("release Shell smoke did not verify completion")
            print(expected)


if __name__ == "__main__":
    main()
