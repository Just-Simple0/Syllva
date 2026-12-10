//! Stage verified archive bytes in the destination directory. Never overwrite
//! another file, including one that appears while the copy is running.

use sha2::{Digest, Sha256};
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};

pub const MAX_EXPORT: u64 = 200 * 1024 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub enum SaveOutcome {
    Saved,
    DirectorySyncUnconfirmed,
}

struct Pending(PathBuf);

impl Drop for Pending {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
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
    let parent = destination
        .parent()
        .ok_or_else(|| invalid("no destination directory"))?;
    #[cfg(unix)]
    let directory = fs::File::open(parent);
    let mut random = [0u8; 16];
    getrandom::getrandom(&mut random)
        .map_err(|_| io::Error::other("cannot generate staging name"))?;
    let path = parent.join(format!(".syllva-{}.partial", hex(&random)));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let opened = options.open(&path)?;
    let pending = Pending(path);
    let mut file = opened;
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
    fs::hard_link(&pending.0, destination)?;
    drop(pending);
    // Sync the published name (and staging-name removal), not just the bytes.
    // If sync fails, the verified file already exists; never delete or retry it.
    #[cfg(unix)]
    if directory
        .and_then(|directory| directory.sync_all())
        .is_err()
    {
        return Ok(SaveOutcome::DirectorySyncUnconfirmed);
    }
    Ok(SaveOutcome::Saved)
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

    struct FailedRead;
    impl Read for FailedRead {
        fn read(&mut self, _: &mut [u8]) -> io::Result<usize> {
            Err(io::Error::other("interrupted stream"))
        }
    }
}
