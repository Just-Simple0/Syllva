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
    parser.add_argument("shell", type=Path, nargs="?")
    parser.add_argument("core_onedir", type=Path, nargs="?")
    parser.add_argument("--assembled-app", type=Path, help="optional existing local unsigned fixed-model candidate")
    parser.add_argument("--mlx-model", type=Path, help="already provisioned exact Buzz snapshot")
    parser.add_argument("--synthetic-wav", type=Path, help="test-owned short spoken 16 kHz mono PCM WAV")
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("Apple Silicon macOS required")
    if args.assembled_app is not None:
        if args.shell or args.core_onedir or not args.mlx_model:
            parser.error("--assembled-app requires only the fixed-model test fixtures")
    elif not (args.shell and args.core_onedir):
        parser.error("provide shell and core_onedir, or --assembled-app")
    if bool(args.mlx_model) != bool(args.synthetic_wav):
        parser.error("supply both --mlx-model and --synthetic-wav, or neither")
    # A caller accidentally passing the ordinary (non-transcription) Core must fail.
    with tempfile.TemporaryDirectory(prefix="syllva-bundle-smoke-") as temporary:
        root = Path(temporary).resolve()
        for name in ("home", "data", "diagnostic-home", "diagnostic-data"):
            (root / name).mkdir(mode=0o700)
        if args.assembled_app is not None:
            src = args.assembled_app
            try:
                info = plistlib.loads((src / "Contents/Info.plist").read_bytes())
            except (OSError, ValueError, plistlib.InvalidFileException):
                raise SystemExit("invalid local candidate plist") from None
            if (src.name != "Syllva.app" or info.get("CFBundleIdentifier") != "app.syllva.desktop.candidate"
                    or info.get("SyllvaLocalUnsignedCandidate") is not True):
                raise SystemExit("expected the local unsigned Syllva candidate .app")
            shutil.copytree(src, root / "Syllva.app", symlinks=True)
            exe = root / "Syllva.app/Contents/MacOS/syllva-shell"
        else:
            exe = assemble(root, args.shell, args.core_onedir)
        bundled_core = exe.parent / "syllva-core" / "syllva-core"
        require_arm64(exe, "release Shell")
        require_arm64(bundled_core, "transcription Core")
        env = {"HOME": str(root / "home"), "SYLLVA_DATA_DIR": str(root / "data"),
               "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin",
               "SYLLVA_CORE_BIN": str(root / "deliberately-missing-development-override")}
        diagnostic_env = {**env, "HOME": str(root / "diagnostic-home"),
                          "SYLLVA_DATA_DIR": str(root / "diagnostic-data")}
        mode, timeout = "--bundle-smoke", 100
        expected = "unsigned release Shell: bundled Core ready, relay authenticated, model setup and clear verified, clean shutdown"
        if args.mlx_model:
            from syllva.buzz_manifest import DIRECTORY_NAME, FILES

            try:
                subprocess.run([bundled_core, "--self-check-mlx"], check=True, env=diagnostic_env,
                               cwd=root, capture_output=True, timeout=120)
            except (OSError, subprocess.SubprocessError):
                raise SystemExit("relocated MLX Core GPU diagnostic failed") from None
            target = root / "staged-models" / DIRECTORY_NAME
            target.parent.mkdir(mode=0o700)
            target.mkdir(mode=0o700)
            # A sibling belongs to neither this revision nor this removal.
            (target.parent / "unrelated-fixture").write_bytes(b"preserve")
            for name, size, _ in FILES:
                src = args.mlx_model / name
                if src.is_symlink() or not src.is_file() or src.stat().st_size != size:
                    raise SystemExit("missing fixed model fixture")
                shutil.copyfile(src, target / name)
            if args.synthetic_wav.is_symlink() or not args.synthetic_wav.is_file() or not 44 < args.synthetic_wav.stat().st_size <= 4 * 1024**2:
                raise SystemExit("short test-owned WAV required")
            shutil.copyfile(args.synthetic_wav, root / "fixture.wav")
            mode, timeout = "--bundle-smoke-mlx", 240
            expected = "unsigned release Shell: fixed MLX settings, offline GPU preview and confirmed removal preserving draft, clean shutdown"
        else:
            try:
                subprocess.run([bundled_core, "--self-check-transcription"], check=True, env=diagnostic_env,
                               capture_output=True, timeout=120)
            except (OSError, subprocess.SubprocessError):
                raise SystemExit("relocated transcription Core diagnostic failed") from None
        with subprocess.Popen([exe, mode], env=env, cwd=root, start_new_session=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as smoke:
            try:
                stdout, _ = smoke.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                terminate_group(smoke.pid)
                smoke.communicate(timeout=10)
                raise SystemExit("release Shell smoke timed out") from None
            if smoke.returncode or stdout.strip() != expected:
                terminate_group(smoke.pid)
                raise SystemExit("release Shell smoke did not verify completion")
            if args.mlx_model:
                cache = root / "home/Library/Application Support/Syllva Runtime/speech-models"
                if sorted(p.name for p in cache.iterdir()) != ["unrelated-fixture"] or (cache / "unrelated-fixture").read_bytes() != b"preserve":
                    raise SystemExit("managed model was not completely removed or a sibling was changed")
            print(expected)


if __name__ == "__main__":
    main()
