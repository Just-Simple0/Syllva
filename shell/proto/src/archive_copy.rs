//! Stage verified archive bytes in the destination directory. Never overwrite
//! another file, including one that appears while the copy is running.

#[cfg(windows)]
#[path = "archive_windows.rs"]
mod windows;

use sha2::{Digest, Sha256};
use std::ffi::OsStr;
#[cfg(any(test, not(any(unix, windows))))]
use std::fs;
use std::fs::File;
#[cfg(not(any(unix, windows)))]
use std::fs::OpenOptions;
use std::io::{self, Read, Write};
#[cfg(unix)]
use std::os::unix::fs::MetadataExt;
use std::path::Path;
#[cfg(test)]
use std::path::PathBuf;

pub const MAX_EXPORT: u64 = 200 * 1024 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub enum SaveOutcome {
    Saved,
    DirectorySyncUnconfirmed,
}

struct Destination<'a> {
    path: &'a Path,
    #[cfg(any(unix, windows))]
    dir: File,
}

impl<'a> Destination<'a> {
    fn open(path: &'a Path) -> io::Result<Self> {
        #[cfg(unix)]
        let dir = rustix::fs::open(
            path,
            rustix::fs::OFlags::RDONLY
                | rustix::fs::OFlags::DIRECTORY
                | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )?
        .into();
        #[cfg(unix)]
        Self::require_private_directory(&dir)?;
        #[cfg(windows)]
        let dir = windows::open_directory(path)?;
        Ok(Self {
            path,
            #[cfg(any(unix, windows))]
            dir,
        })
    }

    fn stage<'b>(&'b self, name: String) -> io::Result<Pending<'a, 'b>> {
        #[cfg(unix)]
        let file = {
            use rustix::fs::{openat, Mode, OFlags};
            openat(
                &self.dir,
                name.as_str(),
                OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::CLOEXEC,
                Mode::RUSR | Mode::WUSR,
            )?
            .into()
        };
        #[cfg(windows)]
        let file = windows::create_stage(&self.dir, &name)?;
        #[cfg(not(any(unix, windows)))]
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(self.path.join(&name))?;
        let stage = Pending {
            destination: self,
            #[cfg(not(windows))]
            name,
            file,
            #[cfg(windows)]
            published: false,
        };
        #[cfg(target_os = "macos")]
        require_no_extended_acl(&stage.file)?;
        Ok(stage)
    }

    #[cfg(unix)]
    fn require_private_directory(dir: &File) -> io::Result<()> {
        let meta = dir.metadata()?;
        // Group-class write also covers writable entries granted by a POSIX ACL
        // mask. A peer must not be able to move or replace a staging name.
        if meta.uid() != rustix::process::geteuid().as_raw() || meta.mode() & 0o022 != 0 {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "choose a personal export folder",
            ));
        }
        #[cfg(target_os = "macos")]
        require_no_extended_acl(dir)?;
        Ok(())
    }

    #[cfg(unix)]
    fn same_visible_directory(&self) -> io::Result<bool> {
        let pinned = self.dir.metadata()?;
        let visible = std::fs::metadata(self.path)?;
        Ok(pinned.dev() == visible.dev() && pinned.ino() == visible.ino())
    }

    #[cfg(windows)]
    fn same_visible_directory(&self) -> io::Result<bool> {
        Ok(windows::directory_id(&self.dir)?
            == windows::directory_id(&windows::open_directory(self.path)?)?)
    }

    fn publish(&self, stage: &mut Pending<'_, '_>, name: &OsStr) -> io::Result<()> {
        #[cfg(unix)]
        {
            use rustix::fs::{linkat, AtFlags};
            Self::require_private_directory(&self.dir)?;
            if !self.same_visible_directory()? {
                return Err(invalid("archive destination directory changed"));
            }
            // The verified staging file, its new name, and the later sync all
            // refer to the same directory handle even if its path is retargeted.
            linkat(
                &self.dir,
                stage.name.as_str(),
                &self.dir,
                name,
                AtFlags::empty(),
            )?;
        }
        #[cfg(windows)]
        {
            if !self.same_visible_directory()? {
                return Err(invalid("archive destination directory changed"));
            }
            windows::publish(&stage.file, &stage.destination.dir, name)?;
            stage.published = true;
        }
        #[cfg(not(any(unix, windows)))]
        fs::hard_link(self.path.join(&stage.name), self.path.join(name))?;
        Ok(())
    }

    fn sync_publication(&self) -> SaveOutcome {
        #[cfg(unix)]
        if self.dir.sync_all().is_err() || !self.same_visible_directory().unwrap_or(false) {
            // It was already published in the pinned directory. Do not remove
            // or retry it, but do not claim that the selected path is durable.
            return SaveOutcome::DirectorySyncUnconfirmed;
        }
        #[cfg(windows)]
        if !self.same_visible_directory().unwrap_or(false) {
            return SaveOutcome::DirectorySyncUnconfirmed;
        }
        SaveOutcome::Saved
    }
}

struct Pending<'a, 'b> {
    destination: &'b Destination<'a>,
    #[cfg(not(windows))]
    name: String,
    file: File,
    #[cfg(windows)]
    published: bool,
}

impl Drop for Pending<'_, '_> {
    fn drop(&mut self) {
        #[cfg(unix)]
        let _ = rustix::fs::unlinkat(
            &self.destination.dir,
            self.name.as_str(),
            rustix::fs::AtFlags::empty(),
        );
        #[cfg(windows)]
        if !self.published {
            windows::clean_stage(&self.file);
        }
        #[cfg(not(any(unix, windows)))]
        let _ = fs::remove_file(self.destination.path.join(&self.name));
    }
}

/// Darwin's extended ACL entries do not participate in the POSIX mode mask.
/// A peer-write allow or inherited read ACE therefore needs a separate check.
#[cfg(target_os = "macos")]
fn require_no_extended_acl(file: &File) -> io::Result<()> {
    use std::ffi::{c_int, c_void};
    use std::os::fd::AsRawFd;
    use std::ptr;
    unsafe extern "C" {
        fn acl_get_fd_np(fd: c_int, acl_type: c_int) -> *mut c_void;
        fn acl_get_entry(acl: *mut c_void, entry_id: c_int, entry: *mut *mut c_void) -> c_int;
        fn acl_free(acl: *mut c_void) -> c_int;
    }
    const ACL_TYPE_EXTENDED: c_int = 0x100;
    const ACL_FIRST_ENTRY: c_int = 0;
    // SAFETY: the fd is live; the returned opaque object is freed below.
    let acl = unsafe { acl_get_fd_np(file.as_raw_fd(), ACL_TYPE_EXTENDED) };
    if acl.is_null() {
        let result = io::Error::last_os_error();
        // APFS reports an absent extended ACL as ENOENT even for a live fd.
        if result.kind() == io::ErrorKind::NotFound {
            return Ok(());
        }
        return Err(result);
    }
    let mut first = ptr::null_mut();
    // SAFETY: acl is a non-null ACL allocated above and first is a live out pointer.
    let result = unsafe { acl_get_entry(acl, ACL_FIRST_ENTRY, &mut first) };
    let error = (result == -1).then(io::Error::last_os_error);
    // SAFETY: free only the owned ACL; its borrowed entry is not used.
    unsafe { acl_free(acl) };
    // With a valid, just-returned ACL and constant first-entry index, EINVAL
    // means there is no first entry. Any extension entry or other error fails closed.
    if error.is_some_and(|err| err.kind() == io::ErrorKind::InvalidInput) {
        return Ok(());
    }
    Err(io::Error::new(
        io::ErrorKind::PermissionDenied,
        "choose a folder without extended ACLs",
    ))
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

pub fn verify_and_save(
    mut source: impl Read,
    destination: &Path,
    size: u64,
    sha256: &str,
    still_selected: impl FnOnce() -> bool,
) -> io::Result<SaveOutcome> {
    if !destination.is_absolute()
        || destination.file_name().is_none()
        || size == 0
        || size > MAX_EXPORT
    {
        return Err(invalid("invalid archive destination or size"));
    }
    if sha256.len() != 64
        || !sha256
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(invalid("invalid archive digest"));
    }
    let name = destination
        .file_name()
        .ok_or_else(|| invalid("no destination filename"))?;
    let parent = Destination::open(
        destination
            .parent()
            .ok_or_else(|| invalid("no destination directory"))?,
    )?;
    let mut random = [0u8; 16];
    getrandom::getrandom(&mut random)
        .map_err(|_| io::Error::other("cannot generate staging name"))?;
    let mut pending = parent.stage(format!(".syllva-{}.partial", hex(&random)))?;
    let mut file = &pending.file;
    let mut digest = Sha256::new();
    let mut measured = 0;
    let mut buffer = [0u8; 64 * 1024];
    loop {
        let take = buffer.len().min((size + 1 - measured) as usize);
        let n = source.read(&mut buffer[..take])?;
        if n == 0 {
            break;
        }
        measured += n as u64;
        if measured > size {
            return Err(invalid("archive exceeds expected size"));
        }
        digest.update(&buffer[..n]);
        file.write_all(&buffer[..n])?;
    }
    if measured != size || hex(&digest.finalize()) != sha256 {
        return Err(invalid("archive failed integrity verification"));
    }
    file.sync_all()?;
    if !still_selected() {
        return Err(invalid("archive selection changed"));
    }
    // Same-directory hard link is an atomic no-clobber publish on filesystems
    // that support it. Do not fall back to a non-atomic copy/overwrite.
    parent.publish(&mut pending, name)?;
    drop(pending);
    Ok(parent.sync_publication())
}

#[cfg(test)]
mod tests {
    use super::*;

    struct Sandbox(PathBuf);
    impl Sandbox {
        fn new() -> Self {
            let mut id = [0u8; 16];
            getrandom::getrandom(&mut id).unwrap();
            let path = std::env::temp_dir().join(format!("syllva-archive-test-{}", hex(&id)));
            fs::create_dir(&path).unwrap();
            Self(path)
        }
        fn entries(&self) -> usize {
            fs::read_dir(&self.0).unwrap().count()
        }
    }
    impl Drop for Sandbox {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn verified_bytes_are_published_without_clobbering() {
        let folder = Sandbox::new();
        let dest = folder.0.join("lecture.pdf");
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        verify_and_save(&bytes[..], &dest, bytes.len() as u64, &hash, || true).unwrap();
        assert_eq!(fs::read(&dest).unwrap(), bytes);
        assert_eq!(folder.entries(), 1);

        let replacement = b"%PDF-second";
        let hash = hex(&Sha256::digest(replacement));
        assert_eq!(
            verify_and_save(
                &replacement[..],
                &dest,
                replacement.len() as u64,
                &hash,
                || true
            )
            .unwrap_err()
            .kind(),
            io::ErrorKind::AlreadyExists
        );
        assert_eq!(fs::read(&dest).unwrap(), bytes);
        assert_eq!(folder.entries(), 1);
    }

    #[test]
    fn failed_and_stale_transfers_publish_nothing() {
        let folder = Sandbox::new();
        let dest = folder.0.join("lecture.pdf");
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        let n = bytes.len() as u64;
        for body in [
            &bytes[..4],
            &b"%PDF-wrong"[..],
            &b"%PDF-test+"[..],
            &b"%PDF-fake"[..],
        ] {
            assert!(verify_and_save(body, &dest, n, &hash, || true).is_err());
            assert_eq!(folder.entries(), 0);
        }
        assert!(verify_and_save(&bytes[..], &dest, n, &hash, || false).is_err());
        assert!(verify_and_save(&bytes[..], &dest, MAX_EXPORT + 1, &hash, || true).is_err());
        let broken = &bytes[..5];
        let broken = broken.chain(FailedRead);
        assert!(verify_and_save(broken, &dest, n, &hash, || true).is_err());
        assert_eq!(folder.entries(), 0);
    }

    #[cfg(unix)]
    #[test]
    fn retargeted_destination_path_is_not_published_and_pinned_staging_is_cleaned() {
        let folder = Sandbox::new();
        let selected = folder.0.join("selected");
        let moved = folder.0.join("moved");
        fs::create_dir(&selected).unwrap();
        let destination = selected.join("lecture.pdf");
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        let result = verify_and_save(&bytes[..], &destination, bytes.len() as u64, &hash, || {
            fs::rename(&selected, &moved).unwrap();
            fs::create_dir(&selected).unwrap();
            true
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::InvalidData);
        assert_eq!(fs::read_dir(selected).unwrap().count(), 0);
        assert_eq!(fs::read_dir(moved).unwrap().count(), 0);
    }

    #[cfg(windows)]
    #[test]
    fn windows_stage_refuses_other_readers_writers_or_rename_and_cleans_up() {
        let folder = Sandbox::new();
        let destination = folder.0.join("lecture.pdf");
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        let result = verify_and_save(&bytes[..], &destination, bytes.len() as u64, &hash, || {
            let stage = fs::read_dir(&folder.0)
                .unwrap()
                .next()
                .unwrap()
                .unwrap()
                .path();
            assert!(File::open(&stage).is_err());
            assert!(fs::OpenOptions::new().write(true).open(&stage).is_err());
            assert!(fs::rename(&stage, folder.0.join("moved-stage")).is_err());
            false
        });
        assert!(result.is_err());
        assert_eq!(folder.entries(), 0);
    }

    #[cfg(windows)]
    #[test]
    fn staging_parent_identity_refuses_a_different_directory() {
        let root = Sandbox::new();
        let first = root.0.join("first");
        let other = root.0.join("other");
        fs::create_dir(&first).unwrap();
        fs::create_dir(&other).unwrap();
        let expected = windows::open_directory(&first).unwrap();
        let actual = windows::open_directory(&other).unwrap();
        let stage = windows::create_stage(&actual, ".syllva-test.partial").unwrap();
        assert!(windows::stage_belongs_to(&stage, &actual).unwrap());
        assert!(!windows::stage_belongs_to(&stage, &expected).unwrap());
        assert_eq!(stage.metadata().unwrap().len(), 0);
        windows::clean_stage(&stage);
        drop(stage);
        assert_eq!(fs::read_dir(other).unwrap().count(), 0);
    }

    #[cfg(unix)]
    #[test]
    fn a_peer_writable_folder_never_receives_staged_bytes() {
        use std::os::unix::fs::PermissionsExt;
        let folder = Sandbox::new();
        fs::set_permissions(&folder.0, fs::Permissions::from_mode(0o770)).unwrap();
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        let result = verify_and_save(
            &bytes[..],
            &folder.0.join("lecture.pdf"),
            bytes.len() as u64,
            &hash,
            || panic!("must reject before transfer"),
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(folder.entries(), 0);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn darwin_acl_cannot_bypass_owner_only_mode() {
        use std::os::unix::fs::PermissionsExt;
        use std::process::Command;

        let folder = Sandbox::new();
        fs::set_permissions(&folder.0, fs::Permissions::from_mode(0o700)).unwrap();
        assert!(Command::new("/bin/chmod")
            .args(["+a", "everyone allow add_file"])
            .arg(&folder.0)
            .status()
            .unwrap()
            .success());
        assert_eq!(
            fs::metadata(&folder.0).unwrap().permissions().mode() & 0o022,
            0
        );
        let bytes = b"%PDF-test";
        let hash = hex(&Sha256::digest(bytes));
        let result = verify_and_save(
            &bytes[..],
            &folder.0.join("lecture.pdf"),
            bytes.len() as u64,
            &hash,
            || panic!("must reject ACL before transfer"),
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
        assert_eq!(folder.entries(), 0);
    }

    struct FailedRead;
    impl Read for FailedRead {
        fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("interrupted stream"))
        }
    }
}
