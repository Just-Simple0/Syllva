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
