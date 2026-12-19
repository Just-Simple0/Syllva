"""Defensive layout fixtures; no live linker, signed artifact, account or recording."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from scripts import build_macos_fixed_app as mac
from scripts import build_macos_fixed_candidate as qa

pytestmark = pytest.mark.contract


def macho(path: Path, tag: bytes = b"native fixture") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes.fromhex("cffaedfe") + tag)
    return path


@pytest.mark.skipif(os.name != "posix", reason="the fixed Mac layout uses POSIX relative links")
def test_colliding_python_names_and_metal_resource_stay_in_proper_physical_locations(tmp_path):
    parent = tmp_path.resolve()
    frameworks, resources = parent / "Frameworks", parent / "Resources"
    frameworks.mkdir()
    one = macho(resources / "module_a/_rust.abi3.so", b"a")
    two = macho(resources / "module_b/_rust.abi3.so", b"b")
    lib = macho(resources / "mlx/lib/libmlx.dylib")
    metal = resources / mac.METAL_RESOURCE
    metal.write_bytes(b"opaque shader fixture")
    (resources / "libmlx.dylib").symlink_to("mlx/lib/libmlx.dylib")
    files = mac.flatten_runtime(frameworks, resources)
    assert len(files) == 3 and len(set(files)) == 3
    assert frameworks / "libmlx.dylib" in files
    assert all(p.parent == frameworks and mac.native_file(p) for p in files)
    assert one.is_symlink() and two.is_symlink() and lib.is_symlink()
    assert one.read_bytes().endswith(b"a") and two.read_bytes().endswith(b"b")
    assert one.resolve() != two.resolve()
    assert (frameworks / "module_a").resolve() == one.parent
    assert (frameworks / "mlx.metallib").resolve() == metal
    assert metal.is_file() and not metal.is_symlink()
    mac.validate_tree(parent)
    assert not any(mac.native_file(p) for p in resources.rglob("*"))


def test_load_commands_distinguish_identity_linker_and_dependencies():
    report = """
Load command 0
          cmd LC_ID_DYLIB
         name @rpath/libA.dylib (offset 24)
Load command 1
          cmd LC_LOAD_DYLINKER
         name /usr/lib/dyld (offset 12)
Load command 2
          cmd LC_RPATH
         path @loader_path/.. (offset 12)
Load command 3
          cmd LC_LOAD_WEAK_DYLIB
         name /System/Library/Frameworks/Metal.framework/Metal (offset 24)
Load command 4
          cmd LC_REEXPORT_DYLIB
         name @rpath/libB.dylib (offset 24)
"""
    assert mac.load_commands(report) == (
        ["@loader_path/.."], ["/System/Library/Frameworks/Metal.framework/Metal", "@rpath/libB.dylib"],
    )
    for native_part, wrong in (("@rpath/libA.dylib", "/outside/libA.dylib"), ("/usr/lib/dyld", "/outside/ld"),
                               ("LC_RPATH", "LC_DYLD_ENVIRONMENT")):
        with pytest.raises(qa.CandidateError):
            mac.load_commands(report.replace(native_part, wrong))
    with pytest.raises(qa.CandidateError, match="missing"):
        mac.load_commands("")


def test_decoder_dependencies_cannot_point_at_non_flat_or_non_bundle_files(tmp_path):
    frameworks = tmp_path.resolve() / "Frameworks"
    macho(frameworks / "official.dylib")
    macho(frameworks / "nested/private.dylib")
    assert mac.validate_library_loads(["@rpath/official.dylib", "/usr/lib/libSystem.B.dylib"], frameworks)
    assert not mac.validate_library_loads(["/System/Library/Frameworks/Metal.framework/Metal"], frameworks)
    for name in ("@rpath/nested/private.dylib", "@rpath/absent.dylib", "/usr/lib/../../opt/libB",
                 "/opt/libB", "@loader_path/libB", "@rpath/..", "@rpath/"):
        with pytest.raises(qa.CandidateError):
            mac.validate_library_loads([name], frameworks)


@pytest.mark.skipif(os.name != "posix", reason="the fixed Mac layout uses POSIX relative links")
def test_outside_link_and_model_payload_are_not_staged(tmp_path):
    root = tmp_path / "Contents"
    root.mkdir()
    outside = tmp_path / "foreign.txt"
    outside.write_text("keep", encoding="utf-8")
    link = root / "outside"
    link.symlink_to("../foreign.txt")
    with pytest.raises(qa.CandidateError, match="escaping"):
        mac.validate_tree(root)
    link.unlink()
    (root / "unknown.safetensors").write_bytes(b"fixture only")
    with pytest.raises(qa.CandidateError, match="model"):
        mac.validate_tree(root)
    assert outside.read_text(encoding="utf-8") == "keep"
