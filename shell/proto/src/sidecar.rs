//! Where the Shell finds the Core (implementation spec §13.6; R2-5 bundle spike).
//!
//! A packaged app carries the Core as a PyInstaller onedir folder `syllva-core/` beside the
//! Shell executable (`syllva-core/syllva-core[.exe]`). A development build may instead name
//! any Core executable with `SYLLVA_CORE_BIN`; release builds ignore that variable so the
//! Core binary cannot be redirected through the environment.

use std::{ffi::OsStr, path::{Path, PathBuf}};

pub const SIDECAR_DIR: &str = "syllva-core";
const FIXED_HELPER_APP: &str = "SyllvaCore.app";
const FIXED_MARKER: &str = "syllva-buzz-mlx-v1";

pub fn sidecar_name() -> &'static str {
    if cfg!(windows) {
        "syllva-core.exe"
    } else {
        "syllva-core"
    }
}

/// The bundled Core for a Shell executable at `shell_exe`.
pub fn bundled_core(shell_exe: &Path) -> Option<PathBuf> {
    Some(shell_exe.parent()?.join(SIDECAR_DIR).join(sidecar_name()))
}

fn macos_contents(executable: &Path) -> Option<&Path> {
    let macos = executable.parent().filter(|p| p.file_name() == Some(OsStr::new("MacOS")))?;
    let contents = macos.parent().filter(|p| p.file_name() == Some(OsStr::new("Contents")))?;
    contents.parent().filter(|p| p.extension() == Some(OsStr::new("app")))?;
    Some(contents)
}

/// The opt-in normal Mac layout never takes a development override or sibling fallback.
pub fn macos_fixed_helper(shell_exe: &Path) -> Option<PathBuf> {
    let contents = macos_contents(shell_exe)?;
    Some(contents.join("Helpers").join(FIXED_HELPER_APP).join("Contents/MacOS/syllva-core"))
}

/// Locate the physical marker for a known nested helper, not its Frameworks alias.
pub fn macos_fixed_marker(helper_exe: &Path) -> Option<PathBuf> {
    let contents = macos_contents(helper_exe)?;
    contents.parent().filter(|p| p.file_name() == Some(OsStr::new(FIXED_HELPER_APP)))?;
    if helper_exe.file_name() != Some(OsStr::new(SIDECAR_DIR)) {
        return None;
    }
    Some(contents.join("Resources").join(FIXED_MARKER))
}

/// The Core program: the development override (debug builds only), else the bundled sidecar.
pub fn core_program(dev_override: Option<String>, debug_build: bool, shell_exe: Option<&Path>) -> Option<PathBuf> {
    if debug_build {
        if let Some(program) = dev_override.filter(|p| !p.is_empty()) {
            return Some(PathBuf::from(program));
        }
    }
    bundled_core(shell_exe?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bundled_core_sits_beside_the_shell() {
        let exe = Path::new("/opt/Syllva/syllva-shell");
        assert_eq!(bundled_core(exe).unwrap(), Path::new("/opt/Syllva").join("syllva-core").join(sidecar_name()));
    }

    #[test]
    fn normal_mac_helper_and_marker_have_a_fixed_nested_location() {
        let shell = Path::new("/relocated folder/Syllva.app/Contents/MacOS/syllva-shell");
        let helper = macos_fixed_helper(shell).unwrap();
        assert_eq!(helper, Path::new("/relocated folder/Syllva.app/Contents/Helpers/SyllvaCore.app/Contents/MacOS/syllva-core"));
        assert_eq!(macos_fixed_marker(&helper).unwrap(),
                   Path::new("/relocated folder/Syllva.app/Contents/Helpers/SyllvaCore.app/Contents/Resources/syllva-buzz-mlx-v1"));
        assert!(macos_fixed_helper(Path::new("/relocated folder/syllva-shell")).is_none());
        assert!(macos_fixed_marker(shell).is_none());
    }

    #[test]
    fn release_builds_ignore_the_override() {
        let exe = Path::new("/opt/Syllva/syllva-shell");
        let bundled = bundled_core(exe).unwrap();
        assert_eq!(core_program(Some("/tmp/evil".into()), false, Some(exe)).unwrap(), bundled);
        assert_eq!(core_program(Some("/dev/syllva".into()), true, Some(exe)).unwrap(), PathBuf::from("/dev/syllva"));
        assert_eq!(core_program(Some(String::new()), true, Some(exe)).unwrap(), bundled);
        assert_eq!(core_program(None, true, None), None);
    }
}
