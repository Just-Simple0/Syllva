//! Stage verified archive bytes in the destination directory. Never overwrite
//! another file, including one that appears while the copy is running.

use sha2::{Digest, Sha256};
use std::ffi::OsStr;
#[cfg(any(test, not(unix)))]
use std::fs;
use std::fs::File;
#[cfg(not(unix))]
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
    #[cfg(unix)]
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
        Ok(Self {
            path,
            #[cfg(unix)]
            dir,
        })
    }

    fn stage<'b>(&'b self, name: String) -> io::Result<(File, Pending<'a, 'b>)> {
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
        #[cfg(not(unix))]
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(self.path.join(&name))?;
        Ok((
            file,
            Pending {
                destination: self,
                name,
            },
        ))
    }

    #[cfg(unix)]
    fn same_visible_directory(&self) -> io::Result<bool> {
        let pinned = self.dir.metadata()?;
        let visible = std::fs::metadata(self.path)?;
        Ok(pinned.dev() == visible.dev() && pinned.ino() == visible.ino())
    }

    fn publish(&self, stage: &str, name: &OsStr) -> io::Result<()> {
        #[cfg(unix)]
        {
            use rustix::fs::{linkat, AtFlags};
            if !self.same_visible_directory()? {
                return Err(invalid("archive destination directory changed"));
            }
            // The verified staging file, its new name, and the later sync all
            // refer to the same directory handle even if its path is retargeted.
            linkat(&self.dir, stage, &self.dir, name, AtFlags::empty())?;
        }
        #[cfg(not(unix))]
        fs::hard_link(self.path.join(stage), self.path.join(name))?;
        Ok(())
    }

    fn sync_publication(&self) -> SaveOutcome {
        #[cfg(unix)]
        if self.dir.sync_all().is_err() || !self.same_visible_directory().unwrap_or(false) {
            // It was already published in the pinned directory. Do not remove
            // or retry it, but do not claim that the selected path is durable.
            return SaveOutcome::DirectorySyncUnconfirmed;
        }
        SaveOutcome::Saved
    }
}

struct Pending<'a, 'b> {
    destination: &'b Destination<'a>,
    name: String,
}

impl Drop for Pending<'_, '_> {
    fn drop(&mut self) {
        #[cfg(unix)]
        let _ = rustix::fs::unlinkat(
            &self.destination.dir,
            self.name.as_str(),
            rustix::fs::AtFlags::empty(),
        );
        #[cfg(not(unix))]
        let _ = fs::remove_file(self.destination.path.join(&self.name));
    }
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
    let (opened, pending) = parent.stage(format!(".syllva-{}.partial", hex(&random)))?;
    let mut file = opened; // Close before pending's cleanup, including on Windows errors.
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
    drop(file); // On Windows the staging file must be closed before publishing.
    if !still_selected() {
        return Err(invalid("archive selection changed"));
    }
    // Same-directory hard link is an atomic no-clobber publish on filesystems
    // that support it. Do not fall back to a non-atomic copy/overwrite.
    parent.publish(&pending.name, name)?;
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

    struct FailedRead;
    impl Read for FailedRead {
        fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("interrupted stream"))
        }
    }
}
