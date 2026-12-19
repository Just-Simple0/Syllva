"""Build a local-only arm64 MLX validation .app/.dmg. No signing credentials or uploads."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Iterable
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from syllva.buzz_manifest import DIRECTORY_NAME, FILES, MODEL_ID, REVISION, WEIGHTS
from syllva.stt_mlx import BUNDLE_MARKER, PINS

ROOT = Path(__file__).resolve().parents[1]
PYTHON = (3, 12, 15)
RUST = "1.100.1"
TOOLS = {"av": "19.1.0", "pyinstaller": "6.22.3", "pyinstaller-hooks-contrib": "2026.11"}
WHEEL_TAGS = {
    "mlx": "cp312-cp312-macosx_26_0_arm64",
    "mlx-metal": "py3-none-macosx_26_0_arm64",
}
APP_NAME = "Syllva.app"
APP_ID = "app.syllva.desktop.candidate"
VOLUME = "Syllva Local QA"
SYSTEM_BUILD_PARENT = Path("/private/tmp")
CRATES_IO = "index.crates.io-1949cf8c6b5b557f"
CRATES_SOURCE = "registry+https://github.com/rust-lang/crates.io-index"
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
PAYLOAD_LIMIT = 768 * 1024**2
PROHIBITED_ASSETS = {".safetensors", ".gguf", ".ckpt", ".wav", ".mp3", ".m4a", ".sqlite", ".sqlite3"}
MACHO_MAGIC = {bytes.fromhex(s) for s in (
    "cffaedfe", "feedfacf", "cafebabe", "cafebabf", "bebafeca", "bfbafeca", "cefaedfe", "feedface",
)}
Version = tuple[int, int, int]


class CandidateError(RuntimeError):
    pass


def command(argv: list[str | Path], *, cwd: Path = ROOT,
            env: dict[str, str] | None = None, capture: bool = False) -> str:
    result = subprocess.run(argv, cwd=cwd, env=env, check=True, text=True, stdout=subprocess.PIPE if capture else None)
    return (result.stdout or "").strip()


def os_version(value: str) -> Version:
    if not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?", value):
        raise CandidateError("macOS version must be MAJOR.MINOR or MAJOR.MINOR.PATCH")
    major, minor, *patch = (int(n) for n in value.split("."))
    return major, minor, patch[0] if patch else 0


def version_text(version: Version) -> str:
    major, minor, patch = version
    return f"{major}.{minor}.{patch}" if patch else f"{major}.{minor}"


def parse_native_floor(report: str) -> Version:
    # vtool is invoked for arm64. macOS LC_BUILD_VERSION and the old macOS
    # LC_VERSION_MIN_MACOSX are the only recognized deployment load commands.
    groups = re.split(r"(?m)^Load command [0-9]+\s*$", report)
    targets: list[Version] = []
    for group in groups:
        if re.search(r"(?m)^\s*cmd LC_BUILD_VERSION\s*$", group):
            if not re.search(r"(?m)^\s*platform (?:MACOS|1)\s*$", group):
                raise CandidateError("native binary is not an arm64 macOS executable")
            line = re.search(r"(?m)^\s*minos (\S+)[ \t]*$", group)
        elif re.search(r"(?m)^\s*cmd LC_VERSION_MIN_MACOSX\s*$", group):
            line = re.search(r"(?m)^\s*version (\S+)[ \t]*$", group)
        else:
            continue
        if not line:
            raise CandidateError("native macOS minimum version could not be read")
        targets.append(os_version(line[1]))
    if not targets:
        raise CandidateError("native macOS minimum version could not be read")
    return max(targets)


def declared_floor(minima: Iterable[Version], declared: str | None, host: str) -> Version:
    actual = max(minima, default=(0, 0, 0))
    if actual < (15, 0, 0):
        raise CandidateError("fixed runtime did not report a supported deployment floor")
    desired = os_version(declared) if declared is not None else actual
    if desired < actual:
        raise CandidateError(f"requested minimum is below the packaged floor ({version_text(actual)})")
    if os_version(host) < desired:
        raise CandidateError("this Mac cannot verify the requested minimum macOS version")
    return desired


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def validate_profile() -> dict[str, str]:
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise CandidateError("this candidate must be built natively on Apple Silicon")
    if sys.implementation.name != "cpython" or sys.version_info[:3] != PYTHON:
        raise CandidateError("use the tested arm64 CPython 3.12.15 environment")
    pinfile = ROOT / "packaging/macos-fixed-candidate-constraints.txt"
    recorded = dict(line.split("==", 1) for line in pinfile.read_text(encoding="utf-8").splitlines()
                    if line and not line.startswith("#"))
    if recorded != TOOLS:
        raise CandidateError("candidate tool pins and constraints differ")
    versions = {**PINS, **TOOLS}
    try:
        for name, version in versions.items():
            dist = distribution(name)
            if dist.version != version:
                raise CandidateError(f"candidate build requires {name}=={version}")
            if name in WHEEL_TAGS and f"Tag: {WHEEL_TAGS[name]}" not in (dist.read_text("WHEEL") or "").splitlines():
                raise CandidateError(f"use the tested macOS 26.0 arm64 wheel for {name}")
    except PackageNotFoundError as exc:
        raise CandidateError("install the documented candidate build dependencies") from exc
    return {**versions, "python": platform.python_version()}


def inventory(app: Path, vtool: Path,
              entrypoints: Iterable[str] = ("Contents/MacOS/syllva-shell", "Contents/MacOS/syllva-core/syllva-core")
              ) -> tuple[list[dict[str, str | int]], list[Version]]:
    native_roots = set(entrypoints)
    items: list[dict[str, str | int]] = []
    minima: list[Version] = []
    size = 0
    for path in sorted(app.rglob("*")):
        relative = path.relative_to(app).as_posix()
        info = path.lstat()
        if path.name in {DIRECTORY_NAME, WEIGHTS} or path.suffix.lower() in PROHIBITED_ASSETS:
            raise CandidateError("candidate must not contain model weights, recordings, or library files")
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(path)
            try:
                contained = not Path(target).is_absolute() and path.resolve(strict=True).is_relative_to(app)
            except (OSError, RuntimeError):
                contained = False
            if not contained or relative in native_roots:
                raise CandidateError("candidate contains a broken or escaping symlink")
            items.append({"path": relative, "symlink": target})
        elif stat.S_ISDIR(info.st_mode):
            continue
        elif stat.S_ISREG(info.st_mode):
            size += info.st_size
            if size > PAYLOAD_LIMIT:
                raise CandidateError("candidate payload exceeds its model-free size limit")
            item: dict[str, str | int] = {"path": relative, "bytes": info.st_size, "sha256": digest(path)}
            with path.open("rb") as f:
                native = f.read(4) in MACHO_MAGIC
            if native:
                floor = parse_native_floor(command([vtool, "-arch", "arm64", "-show-build", path], capture=True))
                minima.append(floor)
                item["minimum_macos"] = version_text(floor)
                if relative in native_roots and info.st_mode & 0o111:
                    native_roots.remove(relative)
            items.append(item)
        else:
            raise CandidateError("candidate contains a non-file object")
    if native_roots:
        raise CandidateError("candidate Shell or Core is missing or not an executable arm64 binary")
    return items, minima


def write_plist(app: Path, version: str, source: str, minimum: Version) -> None:
    plist = {
        "CFBundleDevelopmentRegion": "ko",
        "CFBundleDisplayName": "Syllva (로컬 검증용)",
        "CFBundleExecutable": "syllva-shell",
        "CFBundleIdentifier": APP_ID,
        "CFBundleName": "Syllva Local QA",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": version,
        "CFBundleVersion": version,
        "LSMinimumSystemVersion": version_text(minimum),
        "SyllvaLocalUnsignedCandidate": True,
        "SyllvaSourceRevision": source,
    }
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps(plist))


def git_context() -> dict[str, str]:
    # Never let environment injections select another source, read user config,
    # or apply a HOME-controlled filter. The checked out Git root is fixed.
    env = {
        "PATH": SYSTEM_PATH, "LANG": "C", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
    }
    where = command(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, env=env, capture=True)
    if Path(where).resolve(strict=True) != ROOT.resolve():
        raise CandidateError("Git source root must be this Syllva checkout")
    return env


def export_tracked_source(commit: str, destination: Path) -> None:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise CandidateError("expected an exact Git commit")
    data = subprocess.check_output(["git", "archive", "--format=tar", commit], cwd=ROOT, env=git_context())
    destination.mkdir(mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        archive.extractall(destination, filter="data")


def build_parent(system: Path, checkout: Path) -> Path:
    parent = system.resolve(strict=True)
    if not parent.is_dir() or parent.is_relative_to(checkout.resolve()):
        raise CandidateError("build scratch must be outside the source checkout")
    # Cargo walks ancestors of its working directory. An arbitrary output
    # parent (or TMPDIR) must not lend a configuration to the archived source.
    for ancestor in (parent, *parent.parents):
        for name in ("config", "config.toml"):
            config = ancestor / ".cargo" / name
            if config.exists() or config.is_symlink():
                raise CandidateError("the system temporary build parent has ancestor Cargo configuration")
    return parent


def stage_cargo_cache(origin: Path, staged: Path, lockfile: Path) -> None:
    """Use only the public sparse index and the locked crate archives, not user config or source caches."""
    origin = origin.resolve(strict=True)
    if not origin.is_dir():
        raise CandidateError("Cargo cache must be an existing pre-fetched public registry cache")
    registry = origin / "registry"
    sparse = registry / "index" / CRATES_IO / ".cache"
    if not sparse.resolve().is_relative_to(origin) or not sparse.is_dir():
        raise CandidateError("pre-fetch the public Cargo sparse registry for this candidate")
    if any(path.is_symlink() for path in sparse.rglob("*")):
        raise CandidateError("the public Cargo sparse cache may not contain symlinks")
    index = staged / "registry/index" / CRATES_IO
    cache = staged / "registry/cache" / CRATES_IO
    index.mkdir(parents=True, mode=0o700)
    cache.mkdir(parents=True, mode=0o700)
    shutil.copytree(sparse, index / ".cache")
    (index / "config.json").write_text(
        '{"dl":"https://static.crates.io/crates","api":"https://crates.io"}\n', encoding="ascii",
    )
    with lockfile.open("rb") as stream:
        entries = tomllib.load(stream)["package"]
    for pkg in entries:
        source = pkg.get("source")
        if source is None:
            continue
        if source != CRATES_SOURCE:
            raise CandidateError("this candidate supports only locked crates.io dependencies")
        name = f'{pkg["name"]}-{pkg["version"]}.crate'
        if not re.fullmatch(r"[a-zA-Z0-9_.+\-]+\.crate", name):
            raise CandidateError("invalid locked Cargo archive name")
        archive = registry / "cache" / CRATES_IO / name
        # Cross-platform entries will be absent from a target-specific fetch.
        # A missing applicable crate stops the offline cargo build.
        if not archive.exists() and not archive.is_symlink():
            continue
        if archive.is_symlink() or not archive.is_file() or not archive.resolve().is_relative_to(origin):
            raise CandidateError("Cargo archive must be inside the public cache")
        copied = cache / name
        shutil.copyfile(archive, copied)
        if digest(copied) != pkg.get("checksum"):
            raise CandidateError("Cargo archive does not match the committed lockfile")


def build_rust(shell_workspace: Path, env: dict[str, str], toolchain_bin: Path, *,
               feature: str = "local-candidate", validation_identifier: str | None = None) -> dict[str, str]:
    location = toolchain_bin.resolve(strict=True)
    cargo, rustc = (location / "cargo").resolve(strict=True), (location / "rustc").resolve(strict=True)
    if (cargo.name != "cargo" or rustc.name != "rustc" or cargo.parent != location or rustc.parent != location
            or not cargo.is_file() or not rustc.is_file() or cargo.samefile(rustc)):
        raise CandidateError("provide the actual installed cargo and rustc binaries, not rustup launchers")
    tool_env = {**env, "RUSTC": str(rustc), "PATH": f"{location}:{env['PATH']}"}
    if validation_identifier is not None:
        tool_env["TAURI_CONFIG"] = json.dumps({"identifier": validation_identifier})
    versions = {}
    for binary in (cargo, rustc):
        version = command([binary, "--version", "--verbose"], cwd=shell_workspace, env=tool_env, capture=True)
        if f"release: {RUST}" not in version.splitlines() or "host: aarch64-apple-darwin" not in version.splitlines():
            raise CandidateError(f"use the tested arm64 Rust {RUST} toolchain")
        versions[binary.name] = version.splitlines()[0]
    versions["macos_sdk"] = command(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"],
                                   cwd=shell_workspace, env=tool_env, capture=True)
    command([cargo, "build", "--release", "--locked", "--offline", "-p", "syllva-shell",
             "--features", feature], cwd=shell_workspace, env=tool_env)
    return versions


def build_inputs(scratch: Path, *, source: str, cargo_home: Path,
                 toolchain_bin: Path, feature: str = "local-candidate",
                 validation_identifier: str | None = None) -> tuple[Path, Path, dict[str, str]]:
    # The PyInstaller spec globs static resources and migrations. Import only
    # the exact committed tree, not ignored/untracked data from the checkout.
    exported = scratch / "source"
    export_tracked_source(source, exported)
    home, temporary, cargo = scratch / "home", scratch / "tmp", scratch / "cargo"
    stage_cargo_cache(cargo_home, cargo, exported / "shell/Cargo.lock")
    for directory in (home, temporary):
        directory.mkdir(mode=0o700)
    env = {
        "PATH": SYSTEM_PATH, "LANG": "en_US.UTF-8", "HOME": str(home), "TMPDIR": str(temporary),
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PIP_NO_INDEX": "1",
        "PYTHONPATH": str(exported / "src"), "PYINSTALLER_CONFIG_DIR": str(scratch / "pyinstaller"),
        "CARGO_HOME": str(cargo), "CARGO_TARGET_DIR": str(scratch / "rust"), "CARGO_NET_OFFLINE": "true",
    }
    command([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", scratch / "dist",
             "--workpath", scratch / "pybuild", "syllva-core.spec", "--", "--with-mlx-transcription"],
            cwd=exported / "packaging", env=env)
    build_parent(exported / "shell", ROOT)
    versions = build_rust(exported / "shell", env, toolchain_bin, feature=feature,
                          validation_identifier=validation_identifier)
    return scratch / "rust/release/syllva-shell", scratch / "dist/syllva-core", versions


def source_commit() -> str:
    env = git_context()
    if command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, env=env, capture=True):
        raise CandidateError("build from a clean, committed source revision")
    return command(["git", "rev-parse", "--verify", "HEAD"], cwd=ROOT, env=env, capture=True)


def new_output_path(output: Path) -> Path:
    output = output.absolute()
    output = output.parent.resolve(strict=True) / output.name
    if output.exists() or output.is_symlink():
        raise CandidateError("output must be a new directory; nothing will be overwritten")
    return output


def build(output: Path, declared: str | None, cargo_home: Path, toolchain_bin: Path) -> tuple[str, Version]:
    output = new_output_path(output)
    if declared is not None:
        os_version(declared)
    versions = validate_profile()
    source = source_commit()
    pyproject = command(["git", "show", f"{source}:pyproject.toml"], cwd=ROOT, env=git_context(), capture=True)
    version = tomllib.loads(pyproject)["project"]["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise CandidateError("candidate bundle requires the numeric repository version")
    outside = build_parent(SYSTEM_BUILD_PARENT, ROOT)
    vtool = Path(command(["/usr/bin/xcrun", "--find", "vtool"], capture=True))
    name = f"Syllva-{version}-arm64-LOCAL-QA-UNSIGNED"
    with tempfile.TemporaryDirectory(prefix="syllva-candidate-", dir=outside) as tmp:
        scratch = Path(tmp).resolve()
        shell, core, toolchain = build_inputs(scratch, source=source, cargo_home=cargo_home,
                                              toolchain_bin=toolchain_bin)
        versions.update(toolchain)
        stage = scratch / "image"
        app = stage / APP_NAME
        macos = app / "Contents/MacOS"
        macos.mkdir(parents=True)
        shutil.copy2(shell, macos / "syllva-shell")
        shutil.copytree(core, macos / "syllva-core", symlinks=True)
        marker = macos / "syllva-core/_internal" / BUNDLE_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise CandidateError("Core is not the fixed-model variant")
        files, minima = inventory(app, vtool)
        minimum = declared_floor([os_version("26.0"), *minima], declared, platform.mac_ver()[0])
        write_plist(app, version, source, minimum)
        plist_path = app / "Contents/Info.plist"
        files.insert(0, {"path": "Contents/Info.plist", "sha256": digest(plist_path), "bytes": plist_path.stat().st_size})
        image = scratch / f"{name}.dmg"
        command(["/usr/bin/hdiutil", "create", "-fs", "HFS+", "-format", "UDZO", "-volname", VOLUME,
                 "-srcfolder", stage, image])
        command(["/usr/bin/hdiutil", "verify", image])
        image_hash = digest(image)
        provenance = {
            "distribution": "local-qa-unsigned-not-for-distribution",
            "source_commit": source, "version": version, "architecture": "arm64",
            "build_macos": platform.mac_ver()[0], "minimum_macos": version_text(minimum),
            "measured_macho_floor": version_text(max(minima)), "toolchain": versions,
            "runtime_wheel_tags": WHEEL_TAGS, "app_files": files,
            "model": {"id": MODEL_ID, "revision": REVISION, "download_bytes": sum(size for _, size, _ in FILES),
                      "weights_embedded": False},
            "dmg": {"filename": image.name, "bytes": image.stat().st_size, "sha256": image_hash},
        }
        if source_commit() != source:
            raise CandidateError("the committed source changed during the build")
        # Reserve only a fresh directory after verifying all outputs; never update an install.
        output.mkdir(mode=0o700, exist_ok=False)
        shutil.move(app, output / APP_NAME)
        shutil.move(image, output / image.name)
        (output / "candidate.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        (output / "SHA256SUMS").write_text(f"{image_hash}  {image.name}\n", encoding="ascii")
    return name, minimum


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="an absent local output directory")
    parser.add_argument("--minimum-macos", help="optional minimum; not lower than the actual embedded code")
    parser.add_argument("--cargo-home", type=Path, required=True,
                        help="pre-fetched public Cargo cache; only locked archives and index are copied")
    parser.add_argument("--rust-toolchain-bin", type=Path, required=True,
                        help="directory of the actual installed arm64 1.100.1 cargo/rustc binaries")
    args = parser.parse_args()
    try:
        name, floor = build(args.output, args.minimum_macos, args.cargo_home, args.rust_toolchain_bin)
    except (CandidateError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"local candidate not built: {exc}\n")
    print(f"{name}.dmg: built local-only candidate for arm64 macOS {version_text(floor)} or later; not a signed release")


if __name__ == "__main__":
    main()
