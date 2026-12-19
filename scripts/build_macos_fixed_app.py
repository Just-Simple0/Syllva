"""Stage an unsigned standard-layout fixed-model app for inspection; never install or publish."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

from scripts import build_macos_fixed_candidate as qa

from syllva.buzz_manifest import DIRECTORY_NAME, FILES, REVISION
from syllva.stt_mlx import BUNDLE_MARKER

APP_ID = "app.syllva.desktop"
GUI_TEST_ID = "app.syllva.desktop.layoutqa"
CORE_ID = "app.syllva.desktop.core"
HELPER = Path("Contents/Helpers/SyllvaCore.app")
HELPER_BIN = HELPER / "Contents/MacOS/syllva-core"
SHELL_BIN = Path("Contents/MacOS/syllva-shell")
RELATIVE_RUNPATH = "@executable_path/../Frameworks"
METAL_RESOURCE = Path("mlx/lib/mlx.metallib")
FORBIDDEN_PAYLOADS = qa.PROHIBITED_ASSETS | {".db", ".flac", ".aiff", ".ogg", ".p12", ".pfx"}
LOAD_DYLIB = re.compile(r"(?m)^\s*cmd LC_(?:LOAD|LOAD_WEAK|REEXPORT|LAZY_LOAD|LOAD_UPWARD)_DYLIB\s*$")


def native_file(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(4) in qa.MACHO_MAGIC


def validate_tree(root: Path) -> None:
    """Refuse foreign symlinks, special files, and existing model payloads."""
    for path in root.rglob("*"):
        mode = path.lstat().st_mode
        if path.name == DIRECTORY_NAME or path.suffix.lower() in FORBIDDEN_PAYLOADS:
            raise qa.CandidateError("staging input contains model, audio, or library data")
        if stat.S_ISLNK(mode):
            try:
                valid = not path.readlink().is_absolute() and path.resolve(strict=True).is_relative_to(root)
            except (OSError, RuntimeError):
                valid = False
            if not valid:
                raise qa.CandidateError("native bundle contains a broken or escaping symlink")
        elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
            raise qa.CandidateError("native bundle contains a special file")


def relative_link(at: Path, target: Path) -> None:
    at.symlink_to(os.path.relpath(target, at.parent))


def flatten_runtime(frameworks: Path, resources: Path) -> list[Path]:
    """Put real Mach-O files directly in Frameworks, preserving Python aliases."""
    sources = sorted(path for path in resources.rglob("*") if native_file(path))
    counts = Counter(p.name.casefold() for p in sources)
    occupied: set[str] = set()
    moved: list[Path] = []
    for source in sources:
        # Distinct packages may own identically named native extensions.
        key = source.relative_to(resources).as_posix().encode("utf-8")
        name = source.name if counts[source.name.casefold()] == 1 else (
            hashlib.sha256(key).hexdigest()[:16] + "-" + source.name
        )
        target = frameworks / name
        if name.casefold() in occupied or target.exists() or target.is_symlink():
            raise qa.CandidateError("native module flattening collision")
        occupied.add(name.casefold())
        source.rename(target)
        relative_link(source, target)
        moved.append(target)
    for source in resources.iterdir():
        target = frameworks / source.name
        if target.exists() or target.is_symlink():
            if source.resolve(strict=True) != target.resolve(strict=True):
                raise qa.CandidateError("native and resource names do not resolve to the same payload")
        else:
            relative_link(target, source)
    # MLX resolves compiled Metal data next to libmlx's physical dyld
    # path. Keep the bytes in Resources, with an in-bundle lookup alias.
    metal = resources / METAL_RESOURCE
    if (not metal.is_file() or metal.is_symlink() or native_file(metal)
            or not native_file(frameworks / "libmlx.dylib")):
        raise qa.CandidateError("the pinned MLX Metal resource or library is absent")
    relative_link(frameworks / "mlx.metallib", metal)
    return moved


def load_commands(report: str) -> tuple[list[str], list[str]]:
    runpaths: list[str] = []
    libraries: list[str] = []
    blocks = re.split(r"(?m)^Load command [0-9]+\s*$", report)
    if len(blocks) < 2:
        raise qa.CandidateError("missing Mach-O load commands")
    for part in blocks:
        if re.search(r"(?m)^\s*cmd LC_RPATH\s*$", part):
            match = re.search(r"(?m)^\s*path (.+) \(offset [0-9]+\)", part)
            if not match:
                raise qa.CandidateError("unreadable LC_RPATH")
            runpaths.append(match[1])
        elif LOAD_DYLIB.search(part):
            match = re.search(r"(?m)^\s*name (.+) \(offset [0-9]+\)", part)
            if not match:
                raise qa.CandidateError("unreadable library load command")
            libraries.append(match[1])
        elif re.search(r"(?m)^\s*cmd LC_LOAD_DYLINKER\s*$", part):
            if not re.search(r"(?m)^\s*name /usr/lib/dyld \(offset [0-9]+\)", part):
                raise qa.CandidateError("unrecognized dynamic linker")
        elif re.search(r"(?m)^\s*cmd LC_ID_DYLIB\s*$", part):
            if not re.search(r"(?m)^\s*name @rpath/[^/\n]+ \(offset [0-9]+\)", part):
                raise qa.CandidateError("non-relative dynamic library identity")
        elif re.search(r"(?m)^\s*cmd LC_(?:DYLD_ENVIRONMENT|PREBOUND_DYLIB|SUB_\w+)\s*$", part):
            raise qa.CandidateError("unsupported legacy or environment-based dynamic load command")
    return runpaths, libraries


def validate_library_loads(libraries: list[str], frameworks: Path) -> bool:
    """Require Apple system libraries or an exact direct flat dependency."""
    anchor = False
    for link in libraries:
        if link.startswith(("/usr/lib/", "/System/Library/")) and ".." not in Path(link).parts:
            continue
        if not re.fullmatch(r"@rpath/[^/]+", link):
            raise qa.CandidateError("unrelocatable non-system library reference")
        target = frameworks / link.removeprefix("@rpath/")
        if (not target.is_file() or target.resolve(strict=True).parent != frameworks
                or not native_file(target.resolve(strict=True))):
            raise qa.CandidateError("private library does not resolve inside the flat runtime")
        anchor = True
    return anchor


def relocate_linkage(binaries: list[Path], frameworks: Path, otool: Path, linker: Path) -> int:
    rewrites = 0
    for binary in binaries:
        old, libraries = load_commands(qa.command([otool, "-l", binary], capture=True))
        desired = [RELATIVE_RUNPATH] if validate_library_loads(libraries, frameworks) else []
        if old != desired:
            changes: list[str | Path] = [linker]
            for existing in old:
                changes.extend(["-delete_rpath", existing])
            for needed in desired:
                changes.extend(["-add_rpath", needed])
            qa.command([*changes, binary])
            # Restore mandatory arm64 ad-hoc code integrity after changing
            # load commands. No identity, entitlements, or bundle signing.
            qa.command(["/usr/bin/codesign", "--force", "--sign", "-", binary])
            rewrites += 1
        final, new_libraries = load_commands(qa.command([otool, "-l", binary], capture=True))
        if final != desired or libraries != new_libraries:
            raise qa.CandidateError("native linkage differs from the verified relocation")
    return rewrites


def stage_helper(onedir: Path, helper: Path, otool: Path, linker: Path) -> tuple[int, int]:
    validate_tree(onedir)
    contents = helper / "Contents"
    macos, frameworks, resources = (contents / name for name in ("MacOS", "Frameworks", "Resources"))
    macos.mkdir(parents=True)
    frameworks.mkdir()
    executable = macos / "syllva-core"
    shutil.copy2(onedir / "syllva-core", executable)
    base = onedir / "_internal"
    marker = base / BUNDLE_MARKER
    if base.is_symlink() or marker.is_symlink() or not marker.is_file():
        raise qa.CandidateError("nested Core must contain the fixed MLX bundle")
    shutil.copytree(base, resources, symlinks=True)
    files = flatten_runtime(frameworks, resources)
    for path in contents.rglob("*"):
        if native_file(path) and path != executable and path.parent != frameworks:
            raise qa.CandidateError("native code is not in a direct standard code location")
    validate_tree(helper)
    return len(files) + 1, relocate_linkage([executable, *files], frameworks, otool, linker)


def write_bundle_info(app: Path, identifier: str, binary: str, version: str, minimum: qa.Version, *,
                      helper: bool = False) -> None:
    plist = {
        "CFBundleDevelopmentRegion": "ko", "CFBundleExecutable": binary, "CFBundleIdentifier": identifier,
        "CFBundleName": "SyllvaCore" if helper else "Syllva", "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version, "CFBundleVersion": version,
        "LSMinimumSystemVersion": qa.version_text(minimum),
    }
    if helper:
        plist["LSBackgroundOnly"] = True
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(plist))


def build(args: argparse.Namespace) -> None:
    output = qa.new_output_path(args.output)
    versions = qa.validate_profile()
    source = qa.source_commit()
    version = tomllib.loads(qa.command(["git", "show", f"{source}:pyproject.toml"], cwd=qa.ROOT,
                                       env=qa.git_context(), capture=True))["project"]["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise qa.CandidateError("app requires a numeric repository version")
    vtool, otool, linker = (Path(qa.command(["/usr/bin/xcrun", "--find", name], capture=True))
                            for name in ("vtool", "otool", "install_name_tool"))
    outside = qa.build_parent(qa.SYSTEM_BUILD_PARENT, qa.ROOT)
    feature = "fixed-macos-gui-smoke" if args.gui_smoke else "fixed-macos-helper"
    identifier = GUI_TEST_ID if args.gui_smoke else APP_ID
    with tempfile.TemporaryDirectory(prefix="syllva-layout-", dir=outside) as temporary:
        scratch = Path(temporary).resolve()
        shell, onedir, toolchain = qa.build_inputs(
            scratch, source=source, cargo_home=args.cargo_home, toolchain_bin=args.rust_toolchain_bin,
            feature=feature, validation_identifier=GUI_TEST_ID if args.gui_smoke else None,
        )
        app = scratch / "Syllva.app"
        shell_path, helper = app / SHELL_BIN, app / HELPER
        shell_path.parent.mkdir(parents=True)
        shutil.copy2(shell, shell_path)
        count, rewrites = stage_helper(onedir, helper, otool, linker)
        outer_runpaths, outer_libs = load_commands(qa.command([otool, "-l", shell_path], capture=True))
        if outer_runpaths or validate_library_loads(outer_libs, app / "Contents/Frameworks"):
            raise qa.CandidateError("outer desktop Shell unexpectedly loads private libraries")
        entrypoints = [SHELL_BIN.as_posix(), HELPER_BIN.as_posix()]
        _, minima = qa.inventory(app, vtool, entrypoints)
        minimum = qa.declared_floor([(26, 0, 0), *minima], args.minimum_macos, platform.mac_ver()[0])
        write_bundle_info(app, identifier, "syllva-shell", version, minimum)
        write_bundle_info(helper, CORE_ID, "syllva-core", version, minimum, helper=True)
        files, _ = qa.inventory(app, vtool, entrypoints)
        if sum("minimum_macos" in item for item in files) != count + 1:
            raise qa.CandidateError("unexpected native content in the app bundle")
        if qa.source_commit() != source:
            raise qa.CandidateError("the committed source changed during staging")
        receipt = {
            "source_commit": source, "architecture": "arm64", "minimum_macos": qa.version_text(minimum),
            "host_macos": platform.mac_ver()[0], "toolchain": {**versions, **toolchain}, "model_revision": REVISION,
            "model_download_bytes": sum(size for _, size, _ in FILES), "weights_embedded": False,
            "profile": "guarded-nonpersistent-wk-smoke" if args.gui_smoke else "unsigned-normal-layout-inspection",
            "distribution_status": "not signed for distribution or notarized", "native_files": count + 1,
            "runpaths_rewritten": rewrites, "app_files": files,
        }
        output.mkdir(mode=0o700, exist_ok=False)
        shutil.move(app, output / app.name)
        (output / "layout.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="an absent directory for the inspection app")
    parser.add_argument("--cargo-home", type=Path, required=True)
    parser.add_argument("--rust-toolchain-bin", type=Path, required=True)
    parser.add_argument("--minimum-macos")
    parser.add_argument("--gui-smoke", action="store_true", help="guarded fixture with its own ephemeral WebView")
    args = parser.parse_args()
    try:
        build(args)
    except (qa.CandidateError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"normal bundle not staged: {exc}\n")
    print("Unsigned macOS app staged for local inspection; not installed, Developer ID signed, or notarized")


if __name__ == "__main__":
    main()
