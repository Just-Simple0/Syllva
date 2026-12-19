from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path

import pytest
from scripts import build_macos_fixed_candidate as builder

MODERN = """
Load command 10
      cmd LC_BUILD_VERSION
  cmdsize 32
 platform MACOS
    minos 26.2
      sdk 27.3
   ntools 1
     tool LD
  version 27200.0
"""

LEGACY = """
Load command 10
      cmd LC_VERSION_MIN_MACOSX
  cmdsize 16
  version 11.0
      sdk 12.3
"""


def test_vtool_minima_use_target_not_sdk_or_linker_version():
    assert builder.parse_native_floor(MODERN) == (26, 2, 0)
    assert builder.parse_native_floor(LEGACY) == (11, 0, 0)
    assert builder.parse_native_floor(MODERN + LEGACY) == (26, 2, 0)


@pytest.mark.parametrize("report", ["", MODERN.replace("MACOS", "IOS"), MODERN.replace("minos", "other")])
def test_missing_or_wrong_platform_minimum_is_refused(report):
    with pytest.raises(builder.CandidateError):
        builder.parse_native_floor(report)


def test_declared_macos_is_never_lower_than_the_embedded_code():
    paths = [(11, 0, 0), (26, 0, 0), (26, 2, 0)]
    assert builder.declared_floor(paths, None, "26.7.3") == (26, 2, 0)
    assert builder.declared_floor(paths, "26.3.1", "26.7") == (26, 3, 1)
    for lower in ("15.0", "26.0", "26.1.99"):
        with pytest.raises(builder.CandidateError, match="packaged floor"):
            builder.declared_floor(paths, lower, "26.7.3")
    with pytest.raises(builder.CandidateError, match="this Mac cannot verify"):
        builder.declared_floor(paths, None, "26.1")
    with pytest.raises(builder.CandidateError, match="supported deployment floor"):
        builder.declared_floor([(11, 0, 0)], None, "26.7")


def test_local_candidate_plist_is_distinct_and_honest(tmp_path):
    contents = tmp_path / "Syllva.app/Contents"
    contents.mkdir(parents=True)
    builder.write_plist(contents.parent, "0.1.3", "a" * 40, (26, 2, 0))
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "app.syllva.desktop.candidate"
    assert info["CFBundleExecutable"] == "syllva-shell"
    assert info["LSMinimumSystemVersion"] == "26.2"
    assert info["CFBundleVersion"] == info["CFBundleShortVersionString"] == "0.1.3"
    assert info["SyllvaLocalUnsignedCandidate"] is True


def test_never_overwrite_existing_directory_file_or_dangling_link(tmp_path):
    parent = tmp_path.resolve()
    assert builder.new_output_path(parent / "new") == parent / "new"
    directory, file, link = [parent / name for name in ("existing-dir", "file", "dangling")]
    directory.mkdir()
    file.write_text("keep", encoding="utf-8")
    paths = [directory, file]
    if os.name != "nt":
        link.symlink_to(parent / "absent")
        paths.append(link)
    for path in paths:
        with pytest.raises(builder.CandidateError, match="nothing will be overwritten"):
            builder.new_output_path(path)
    assert file.read_text(encoding="utf-8") == "keep"
    if os.name != "nt":
        assert link.is_symlink()


@pytest.fixture
def fake_app(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("native candidate inventory requires POSIX executable modes and symlinks")
    root = tmp_path.resolve() / "Syllva.app"
    shell = root / "Contents/MacOS/syllva-shell"
    core = shell.parent / "syllva-core/syllva-core"
    core.parent.mkdir(parents=True)
    for binary in (shell, core):
        binary.write_bytes(bytes.fromhex("cffaedfe") + b"synthetic")
        binary.chmod(0o755)
    monkeypatch.setattr(builder, "command", lambda cmd, **kw: MODERN)
    return root, core


def test_inventory_records_native_members_and_only_internal_links(fake_app):
    root, core = fake_app
    link = core.parent / "relative-link"
    link.symlink_to("syllva-core")
    files, minima = builder.inventory(root, Path("/fake/vtool"))
    assert minima == [(26, 2, 0), (26, 2, 0)]
    assert [f["symlink"] for f in files if "symlink" in f] == ["syllva-core"]
    assert sum(f.get("minimum_macos") == "26.2" for f in files) == 2


@pytest.mark.parametrize("kind", ["absolute", "escape", "missing", "weights", "sound", "non-executable", "too-big"])
def test_inventory_refuses_bad_input_without_changing_it(fake_app, tmp_path, monkeypatch, kind):
    root, core = fake_app
    link = core.parent / "link"
    if kind == "absolute":
        link.symlink_to(core)
    elif kind == "escape":
        (root.parent / "outside").write_bytes(b"keep")
        link.symlink_to(root.parent / "outside")
    elif kind == "missing":
        link.symlink_to("missing")
    elif kind == "weights":
        (core.parent / "model.safetensors").write_bytes(b"not for the image")
    elif kind == "sound":
        (core.parent / "lecture.m4a").write_bytes(b"not for the image")
    elif kind == "non-executable":
        core.chmod(0o600)
    else:
        monkeypatch.setattr(builder, "PAYLOAD_LIMIT", 1)
    with pytest.raises(builder.CandidateError):
        builder.inventory(root, Path("/fake/vtool"))
    assert core.exists()
    if kind == "escape":
        assert (root.parent / "outside").read_bytes() == b"keep"


@pytest.mark.skipif(os.name != "posix", reason="candidate Git context uses the system Unix tools")
def test_build_export_cannot_admit_untracked_static_or_ignored_migration_files(tmp_path, monkeypatch):
    checkout = tmp_path / "source"
    checkout.mkdir()
    static = checkout / "src/syllva/ui/static"
    migrations = checkout / "src/syllva/state/v2"
    for folder in (static, migrations):
        folder.mkdir(parents=True)
    git = lambda *args: subprocess.check_output(["git", *args], cwd=checkout, text=True)
    git("init")
    (static / "index.html").write_text("tracked", encoding="utf-8")
    (migrations / "001.sql").write_text("-- tracked", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "synthetic packaging fixture")
    commit = git("rev-parse", "HEAD").strip()
    (checkout / ".git/info/exclude").write_text("private-local.sql\n", encoding="utf-8")
    (static / "private-local.txt").write_text("untracked ordinary text", encoding="utf-8")
    (migrations / "private-local.sql").write_text("-- ignored fixture", encoding="utf-8")
    (static / "index.html").write_text("uncommitted replacement", encoding="utf-8")
    monkeypatch.setattr(builder, "ROOT", checkout)
    exported = tmp_path / "exact"
    builder.export_tracked_source(commit, exported)
    assert sorted(p.name for p in (exported / static.relative_to(checkout)).iterdir()) == ["index.html"]
    assert sorted(p.name for p in (exported / migrations.relative_to(checkout)).iterdir()) == ["001.sql"]
    assert (exported / static.relative_to(checkout) / "index.html").read_text(encoding="utf-8") == "tracked"


@pytest.mark.parametrize("config_name", ["config", "config.toml"])
def test_build_parent_rejects_ancestor_cargo_options_and_checkout_subdirectories(tmp_path, config_name):
    checkout, outside = tmp_path / "repo", tmp_path / "system"
    checkout.mkdir()
    outside.mkdir()
    nested = checkout / "output"
    nested.mkdir()
    assert builder.build_parent(outside, checkout) == outside.resolve()
    with pytest.raises(builder.CandidateError, match="outside the source checkout"):
        builder.build_parent(nested, checkout)
    config = tmp_path / ".cargo"
    config.mkdir()
    (config / config_name).write_text("[build]\ntarget-dir = 'wrong-fixture'\n", encoding="utf-8")
    with pytest.raises(builder.CandidateError, match="ancestor Cargo configuration"):
        builder.build_parent(outside, checkout)


def test_copied_cargo_home_has_only_offline_public_index_and_locked_crates(tmp_path):
    origin, staged = tmp_path / "original-cargo", tmp_path / "private-cargo"
    source = origin / "registry"
    sparse = source / "index" / builder.CRATES_IO / ".cache"
    crates = source / "cache" / builder.CRATES_IO
    for folder in (sparse, crates, source / "src"):
        folder.mkdir(parents=True)
    (origin / "config.toml").write_text("[build]\ntarget-dir = 'ignored-fixture'\n", encoding="utf-8")
    (origin / "A.txt").write_text("not a crate", encoding="utf-8")
    (source / "src/foo.rs").write_text("not trusted compile input", encoding="utf-8")
    (sparse / "index-entry").write_bytes(b"synthetic sparse metadata")
    crate = crates / "example-1.2.3.crate"
    crate.write_bytes(b"synthetic locked crate data")
    (crates / "unrelated-1.0.0.crate").write_bytes(b"not a locked crate")
    lock = tmp_path / "Cargo.lock"
    lock.write_text(f'[[package]]\nname = "example"\nversion = "1.2.3"\n'
                    f'source = "{builder.CRATES_SOURCE}"\nchecksum = "{builder.digest(crate)}"\n', encoding="utf-8")
    builder.stage_cargo_cache(origin, staged, lock)
    assert (staged / crate.relative_to(origin)).read_bytes() == crate.read_bytes()
    assert (staged / sparse.relative_to(origin) / "index-entry").is_file()
    for name in ("config.toml", "A.txt", "registry/src", str(crates.relative_to(origin) / "unrelated-1.0.0.crate")):
        assert not (staged / name).exists()
    crate.write_bytes(b"unexpected local fixture change")
    with pytest.raises(builder.CandidateError, match="does not match the committed lockfile"):
        builder.stage_cargo_cache(origin, tmp_path / "unaccepted", lock)


@pytest.mark.skipif(os.name != "posix", reason="candidate Git context uses the system Unix tools")
def test_ambient_git_directory_worktree_and_config_do_not_change_source(tmp_path, monkeypatch):
    root, other = tmp_path / "expected", tmp_path / "other"
    def repo(path, note):
        path.mkdir()
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=path, text=True)
        git("init")
        (path / "preview.txt").write_text(note, encoding="utf-8")
        git("add", "preview.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        return git("rev-parse", "HEAD").strip()
    wanted = repo(root, "expected committed bytes")
    wrong = repo(other, "other committed bytes")
    assert wanted != wrong
    monkeypatch.setattr(builder, "ROOT", root.resolve())
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(other))
    assert builder.source_commit() == wanted
    dest = tmp_path / "archive"
    builder.export_tracked_source(wanted, dest)
    assert (dest / "preview.txt").read_text(encoding="utf-8") == "expected committed bytes"


def test_rust_versions_and_build_share_exact_workspace_and_filtered_environment(tmp_path, monkeypatch):
    location, workspace = tmp_path / "bin", tmp_path / "archived-source/shell"
    location.mkdir()
    workspace.mkdir(parents=True)
    for tool in ("cargo", "rustc"):
        (location / tool).write_bytes(b"synthetic native tool fixture")
    calls = []
    def fake(argv, *, cwd, env, capture=False):
        calls.append((argv, cwd, env.copy(), capture))
        assert cwd == workspace and env["RUSTC"] == str(location / "rustc")
        assert env["HOME"] == "isolated-home" and "RUSTUP_TOOLCHAIN" not in env
        if "--version" in argv:
            return f"{Path(argv[0]).name} {builder.RUST} (fixture)\nrelease: {builder.RUST}\nhost: aarch64-apple-darwin"
        return "27.3" if "--show-sdk-version" in argv else ""
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "not-the-candidate")
    monkeypatch.setattr(builder, "command", fake)
    versions = builder.build_rust(workspace, {"HOME": "isolated-home", "PATH": builder.SYSTEM_PATH}, location)
    assert versions == {"cargo": f"cargo {builder.RUST} (fixture)", "rustc": f"rustc {builder.RUST} (fixture)",
                        "macos_sdk": "27.3"}
    assert [c[0][0] for c in calls if "--version" in c[0] or "build" in c[0]] == [
        location / "cargo", location / "rustc", location / "cargo",
    ]
    assert "--offline" in calls[-1][0] and "--locked" in calls[-1][0]
    assert all(c[2] == calls[-1][2] for c in calls)
