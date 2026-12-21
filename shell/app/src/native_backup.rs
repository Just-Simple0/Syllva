//! Native macOS file placement and exact-job private stdio. No WebView authority.
use objc2_foundation::{NSFileManager, NSURL};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    ffi::CString,
    fs, io,
    mem::MaybeUninit,
    os::{
        fd::AsRawFd,
        unix::{
            ffi::OsStrExt,
            fs::{MetadataExt, OpenOptionsExt},
        },
    },
    path::{Path, PathBuf},
};

pub struct Target {
    path: String,
    dev: u64,
    ino: u64,
}
pub struct RestoreSource {
    path: String,
    identity: (u64, u64, u64, i64, i64),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Operation {
    Backup,
    Restore,
}
impl Operation {
    fn prefix(self) -> &'static str {
        match self {
            Self::Backup => "backup",
            Self::Restore => "restore",
        }
    }
    fn success(self) -> &'static str {
        match self {
            Self::Backup => "SAVED",
            Self::Restore => "RESTORED",
        }
    }
}

pub enum Start {
    Backup(Target),
    Restore {
        source: RestoreSource,
        destination: Target,
    },
}
impl From<Target> for Start {
    fn from(target: Target) -> Self {
        Self::Backup(target)
    }
}
impl Start {
    pub fn operation(&self) -> Operation {
        match self {
            Self::Backup(_) => Operation::Backup,
            Self::Restore { .. } => Operation::Restore,
        }
    }
    fn request(self, id: &str) -> Value {
        match self {
            Self::Backup(target) => json!({"t":"backup.start","job":id,"destination":target.path,
                                           "parent_dev":target.dev,"parent_ino":target.ino}),
            Self::Restore {
                source,
                destination,
            } => {
                json!({"t":"restore.start","job":id,"destination":destination.path,"source":source.path,
                       "parent_dev":destination.dev,"parent_ino":destination.ino,"source_identity":source.identity})
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Saved,
    Cancelled,
    Existing,
    Invalid,
    Busy,
    NoSpace,
    Limit,
    Incomplete,
    Failed,
    Uncertain,
    InvalidBackup,
    SourceChanged,
    StagingIncomplete,
}
impl Outcome {
    pub fn message(self, operation: Operation) -> &'static str {
        if operation == Operation::Restore {
            return match self {
                Self::Saved => "선택한 위치에 새 라이브러리를 복원했습니다. 사용 중인 라이브러리는 그대로입니다.",
                Self::Cancelled => "복원을 취소했습니다. 새 라이브러리 폴더는 만들지 않았습니다.",
                Self::Existing => "같은 이름의 파일이나 폴더가 있어 복원하지 않았습니다. 기존 항목은 그대로입니다.",
                Self::Invalid => "라이브러리 밖에서 동기화되지 않는 로컬 폴더를 선택해 주세요. 바뀌었거나 지원하지 않는 위치에는 복원하지 않습니다.",
                Self::Busy => "다른 백업 또는 복원이 실행 중입니다. 이번 복원은 시작하지 않았습니다.",
                Self::NoSpace => "디스크 공간이 부족해 복원하지 못했습니다. 선택한 디스크의 여유 공간을 확인해 주세요.",
                Self::Limit => "백업의 크기나 파일 수가 한도를 넘어 복원하지 않았습니다.",
                Self::InvalidBackup | Self::Incomplete => "백업이 손상됐거나 지원되지 않는 형식입니다. 새 라이브러리는 만들지 않았습니다.",
                Self::SourceChanged => "선택한 뒤 백업 파일이 바뀌어서 복원하지 않았습니다. 파일을 다시 확인해 주세요.",
                Self::StagingIncomplete => "새 라이브러리를 만들지 않았지만 임시 복원 자료를 모두 정리하지 못했습니다. 선택한 위치를 확인해 주세요.",
                Self::Failed => "복원하지 못했습니다. 백업 파일과 저장 위치를 확인해 주세요.",
                Self::Uncertain => "새 복원 폴더가 이미 만들어졌을 수 있지만 완료를 확인하지 못했습니다. 자동으로 다시 복원하지 않습니다. 먼저 Finder에서 선택한 위치를 확인해 주세요.",
            };
        }
        match self {
            Self::Saved => "학습 라이브러리 백업을 저장하고 파일 내용을 확인했습니다.",
            Self::Cancelled => "백업을 취소했습니다. 새 백업 파일은 만들지 않았습니다.",
            Self::Existing => "같은 이름의 파일이 있어 저장하지 않았습니다. 기존 파일은 그대로입니다.",
            Self::Invalid => "새 .syllvabackup 파일을 만들 수 있는, 동기화되지 않는 로컬 폴더를 선택해 주세요. 라이브러리 내부나 변경된 위치에는 저장하지 않습니다.",
            Self::Busy => "라이브러리 작업이 진행 중이라 이번 백업은 저장하지 않았습니다. 작업이 끝난 뒤 다시 선택해 주세요.",
            Self::NoSpace => "디스크 공간이 부족해 백업을 저장하지 못했습니다. 백업 위치와 Mac의 여유 공간을 확인해 주세요.",
            Self::Limit => "백업 형식이 허용하는 용량이나 파일 개수 한도를 넘었습니다. 새 백업 파일은 저장하지 않았습니다.",
            Self::Incomplete => "자료가 누락됐거나 지원하지 않는 형식이 있어 라이브러리 전체를 백업할 수 없습니다. 백업은 저장하지 않았습니다.",
            Self::Failed => "백업을 저장하지 못했습니다. 라이브러리와 저장 위치를 확인해 주세요.",
            _ => "백업 파일이 이미 만들어졌을 수 있지만 선택한 위치에 저장이 완료됐는지는 확인하지 못했습니다. 자동으로 다시 저장하지 않습니다. 먼저 Finder에서 선택한 위치를 확인해 주세요.",
        }
    }
}

fn known_sync_path(path: &Path) -> bool {
    path.ancestors().any(|p| {
        let library = p
            .parent()
            .and_then(Path::file_name)
            .and_then(|s| s.to_str());
        let directory = p.file_name().and_then(|s| s.to_str());
        library.is_some_and(|s| s.eq_ignore_ascii_case("Library"))
            && directory.is_some_and(|s| {
                s.eq_ignore_ascii_case("CloudStorage") || s.eq_ignore_ascii_case("Mobile Documents")
            })
    })
}

pub(crate) fn local_folder(path: &Path) -> Result<fs::File, Outcome> {
    if known_sync_path(path) {
        return Err(Outcome::Invalid);
    }
    let canonical = path.canonicalize().map_err(|_| Outcome::Invalid)?;
    if known_sync_path(&canonical) {
        return Err(Outcome::Invalid);
    }
    let dir = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
        .open(&canonical)
        .map_err(|_| Outcome::Invalid)?;
    let mut mount = MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: the directory FD is open and we inspect the Darwin result only on success.
    if unsafe { libc::fstatfs(dir.as_raw_fd(), mount.as_mut_ptr()) } != 0
        || unsafe { mount.assume_init() }.f_flags & libc::MNT_LOCAL as u32 == 0
    {
        return Err(Outcome::Invalid);
    }
    let manager = NSFileManager::defaultManager();
    for p in canonical.ancestors() {
        let url = NSURL::from_directory_path(p).ok_or(Outcome::Invalid)?;
        if manager.isUbiquitousItemAtURL(&url) {
            return Err(Outcome::Invalid);
        }
    }
    Ok(dir)
}

fn archive_path(path: &Path) -> bool {
    path.is_absolute()
        && path
            .extension()
            .and_then(|s| s.to_str())
            .is_some_and(|s| s.eq_ignore_ascii_case("syllvabackup"))
}

fn new_target(path: PathBuf) -> Result<Target, Outcome> {
    let dir = local_folder(path.parent().ok_or(Outcome::Invalid)?)?;
    match fs::symlink_metadata(&path) {
        Ok(_) => return Err(Outcome::Existing),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(_) => return Err(Outcome::Invalid),
    }
    let meta = dir.metadata().map_err(|_| Outcome::Invalid)?;
    Ok(Target {
        path: path
            .into_os_string()
            .into_string()
            .map_err(|_| Outcome::Invalid)?,
        dev: meta.dev(),
        ino: meta.ino(),
    })
}

pub fn target(path: PathBuf) -> Result<Target, Outcome> {
    if !archive_path(&path) {
        return Err(Outcome::Invalid);
    }
    new_target(path)
}

pub fn restore_target(parent: &Path, name: &str) -> Result<Target, Outcome> {
    if !parent.is_absolute()
        || name.is_empty()
        || matches!(name, "." | "..")
        || name.contains(['/', '\\', '\0'])
    {
        return Err(Outcome::Invalid);
    }
    new_target(parent.join(name))
}

pub fn restore_source(path: PathBuf) -> Result<RestoreSource, Outcome> {
    if !archive_path(&path) {
        return Err(Outcome::InvalidBackup);
    }
    let dir = local_folder(path.parent().ok_or(Outcome::InvalidBackup)?)?;
    let name = CString::new(path.file_name().ok_or(Outcome::InvalidBackup)?.as_bytes())
        .map_err(|_| Outcome::InvalidBackup)?;
    let mut item = MaybeUninit::<libc::stat>::uninit();
    // SAFETY: use the local directory already checked, never follow a final
    // link or read any bytes here. Darwin initializes one stat on success.
    if unsafe {
        libc::fstatat(
            dir.as_raw_fd(),
            name.as_ptr(),
            item.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        return Err(Outcome::InvalidBackup);
    }
    let info = unsafe { item.assume_init() };
    if info.st_mode & libc::S_IFMT != libc::S_IFREG
        || info.st_dev as u64 != dir.metadata().map_err(|_| Outcome::Invalid)?.dev()
    {
        return Err(Outcome::InvalidBackup);
    }
    let url = NSURL::from_file_path(&path).ok_or(Outcome::InvalidBackup)?;
    if NSFileManager::defaultManager().isUbiquitousItemAtURL(&url) {
        return Err(Outcome::Invalid);
    }
    let ns = |sec: i64, frac: i64| {
        sec.checked_mul(1_000_000_000)
            .and_then(|s| s.checked_add(frac))
            .ok_or(Outcome::InvalidBackup)
    };
    let identity = (
        info.st_dev as u64,
        info.st_ino,
        u64::try_from(info.st_size).map_err(|_| Outcome::InvalidBackup)?,
        ns(info.st_mtime, info.st_mtime_nsec)?,
        ns(info.st_ctime, info.st_ctime_nsec)?,
    );
    Ok(RestoreSource {
        path: path
            .into_os_string()
            .into_string()
            .map_err(|_| Outcome::InvalidBackup)?,
        identity,
    })
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Reply {
    State {
        t: String,
        v: u8,
        job: String,
        state: String,
        code: String,
    },
    Refused {
        t: String,
        v: u8,
        job: String,
        code: String,
    },
}

fn failed(code: &str) -> Outcome {
    match code {
        "TARGET_EXISTS" => Outcome::Existing,
        "INVALID_TARGET" | "TARGET_CHANGED" | "UNSUPPORTED_FILESYSTEM" => Outcome::Invalid,
        "LIBRARY_BUSY" => Outcome::Busy,
        "NO_SPACE" => Outcome::NoSpace,
        "BACKUP_LIMIT" => Outcome::Limit,
        "INCOMPLETE_LIBRARY"
        | "NONPORTABLE_METADATA"
        | "UNSUPPORTED_LIBRARY"
        | "INVALID_OUTPUT" => Outcome::Incomplete,
        "INVALID_BACKUP" | "UNSUPPORTED_BACKUP" | "RESTORE_VERIFICATION_FAILED" => {
            Outcome::InvalidBackup
        }
        "BACKUP_CHANGED" => Outcome::SourceChanged,
        "STAGING_CLEANUP_INCOMPLETE" => Outcome::StagingIncomplete,
        "BACKUP_FAILED" | "RESTORE_FAILED" | "LIBRARY_NOT_OPEN" => Outcome::Failed,
        _ => Outcome::Uncertain,
    }
}

/// Start exactly once. Only start includes paths. Cancel once, then poll to
/// learn whether publication or cancellation actually won.
pub fn run(
    start: impl Into<Start>,
    mut exchange: impl FnMut(Value) -> Option<Value>,
    mut next: impl FnMut() -> bool,
) -> Outcome {
    let start = start.into();
    let operation = start.operation();
    let prefix = operation.prefix();
    let (state_tag, refused_tag) = (format!("{prefix}.state"), format!("{prefix}.refused"));
    let mut bytes = [0u8; 16];
    if getrandom::getrandom(&mut bytes).is_err() {
        return Outcome::Failed;
    }
    let id = format!("{:032x}", u128::from_be_bytes(bytes));
    let mut reply = exchange(start.request(&id));
    let mut starting = true;
    let mut cancel_sent = false;
    loop {
        let decoded = reply.and_then(|value| serde_json::from_value::<Reply>(value).ok());
        let (job, state, code) = match decoded {
            Some(Reply::State {
                t,
                v: 1,
                job,
                state,
                code,
            }) if t == state_tag && job == id => (job, state, code),
            Some(Reply::Refused { t, v: 1, job, code })
                if t == refused_tag && starting && job == id =>
            {
                return match code.as_str() {
                    "INVALID_TARGET" => Outcome::Invalid,
                    "INVALID_BACKUP" => Outcome::InvalidBackup,
                    "BUSY" => Outcome::Busy,
                    "STOPPING" | "BAD_REQUEST" => Outcome::Failed,
                    _ => Outcome::Uncertain,
                }
            }
            _ => return Outcome::Uncertain,
        };
        match (state.as_str(), code.as_str()) {
            ("RUNNING", "") => {}
            (name, "") if name == operation.success() => return Outcome::Saved,
            ("CANCELLED", "") => return Outcome::Cancelled,
            ("FAILED", code) => return failed(code),
            _ => return Outcome::Uncertain,
        }
        let verb = if next() && !cancel_sent {
            cancel_sent = true;
            "cancel"
        } else {
            "status"
        };
        reply = exchange(json!({"t":format!("{prefix}.{verb}"),"job":job}));
        starting = false;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn fixture() -> Target {
        Target {
            path: "/synthetic/name.syllvabackup".into(),
            dev: 1,
            ino: 2,
        }
    }
    fn state(job: &Value, status: &str, code: &str) -> Value {
        json!({"v":1,"t":"backup.state","job":job,"state":status,"code":code})
    }

    #[test]
    fn cancel_is_sent_once_never_guessed_and_status_carries_no_path() {
        for (finish, expected) in [("SAVED", Outcome::Saved), ("CANCELLED", Outcome::Cancelled)] {
            let mut seen = vec![];
            let result = run(
                fixture(),
                |request| {
                    let index = seen.len();
                    let job = request["job"].clone();
                    seen.push(request);
                    Some(state(&job, if index < 2 { "RUNNING" } else { finish }, ""))
                },
                || true,
            );
            assert_eq!(result, expected);
            assert_eq!(seen.len(), 3);
            assert_eq!(seen[0]["t"], "backup.start");
            let job = &seen[0]["job"];
            assert_eq!(job.as_str().unwrap().len(), 32);
            assert_eq!(seen[1], json!({"t":"backup.cancel","job":job}));
            assert_eq!(seen[2], json!({"t":"backup.status","job":job}));
        }
    }

    #[test]
    fn only_confirmed_prepublication_limit_gets_a_definite_failure() {
        for (status, expected) in [
            ("FAILED", Outcome::Limit),
            ("UNCERTAIN", Outcome::Uncertain),
        ] {
            let mut sends = 0;
            let result = run(
                fixture(),
                |r| {
                    sends += 1;
                    Some(state(&r["job"], status, "BACKUP_LIMIT"))
                },
                || panic!("terminal result must not poll or retry"),
            );
            assert_eq!(result, expected);
            assert_eq!(sends, 1);
        }
        assert!(Outcome::Limit
            .message(Operation::Backup)
            .contains("새 백업 파일은 저장하지 않았습니다"));
    }

    #[test]
    fn publication_uncertainty_lost_response_and_wrong_job_never_restart() {
        for case in 0..9 {
            let mut sends = 0;
            let result = run(
                fixture(),
                |r| {
                    sends += 1;
                    if sends == 1 && case < 7 {
                        return Some(state(&r["job"], "RUNNING", ""));
                    }
                    match case {
                        0 | 7 => None,
                        1 | 8 => Some(state(&json!("other"), "SAVED", "")),
                        2 => Some(state(&r["job"], "UNCERTAIN", "PUBLISHED_TARGET_CHANGED")),
                        3 => Some(state(
                            &r["job"],
                            "UNCERTAIN",
                            "PUBLISHED_CLEANUP_INCOMPLETE",
                        )),
                        4 => Some(state(&r["job"], "UNCERTAIN", "PUBLISHED_SYNC_UNCONFIRMED")),
                        5 => Some(state(&r["job"], "FAILED", "PUBLISHED_SYNC_UNCONFIRMED")),
                        _ => Some(
                            json!({"v":1,"t":"backup.refused","job":r["job"],"code":"UNKNOWN_JOB"}),
                        ),
                    }
                },
                || false,
            );
            assert_eq!(result, Outcome::Uncertain);
            assert_eq!(sends, if case < 7 { 2 } else { 1 });
        }
    }

    #[test]
    fn native_target_requires_a_new_local_file_and_binds_the_chosen_directory() {
        let mut random = [0u8; 16];
        getrandom::getrandom(&mut random).unwrap();
        let base = std::env::temp_dir().join(format!(
            "syllva-native-backup-{:032x}",
            u128::from_be_bytes(random)
        ));
        fs::create_dir(&base).unwrap();
        struct Cleanup(PathBuf);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _owned = Cleanup(base.clone());
        let good = base.join("new.syllvabackup");
        let chosen = target(good.clone()).unwrap();
        let stat = fs::metadata(&base).unwrap();
        assert_eq!((chosen.dev, chosen.ino), (stat.dev(), stat.ino()));
        assert!(!good.exists());
        fs::write(&good, b"keep").unwrap();
        assert_eq!(target(good.clone()).err(), Some(Outcome::Existing));
        assert_eq!(fs::read(&good).unwrap(), b"keep");
        assert_eq!(target(base.join("note.txt")).err(), Some(Outcome::Invalid));
        for synced in ["Library/CloudStorage", "Library/Mobile Documents"] {
            let cloud = base.join(synced);
            fs::create_dir_all(&cloud).unwrap();
            assert_eq!(
                target(cloud.join("x.syllvabackup")).err(),
                Some(Outcome::Invalid)
            );
        }
        symlink(base.join("Library/CloudStorage"), base.join("alias")).unwrap();
        assert_eq!(
            target(base.join("alias/x.syllvabackup")).err(),
            Some(Outcome::Invalid)
        );
    }

    /// Explicit Mac integration fixture: no real Shell window, profile, keychain
    /// entry or external service. Never fall back to the ordinary application.
    #[test]
    #[ignore = "requires a test Python with the v2 dev dependencies and a synthetic TMPDIR"]
    fn rust_menu_client_reaches_real_python_core_on_private_stdio() {
        use crate::core::Core;
        use std::{
            process::Command,
            time::{Duration, Instant},
        };
        use syllva_shell_proto::secret::ShellSecret;
        let mut bytes = [0u8; 16];
        getrandom::getrandom(&mut bytes).unwrap();
        let root = std::env::temp_dir().join(format!(
            "syllva-integration-{:032x}",
            u128::from_be_bytes(bytes)
        ));
        fs::create_dir(&root).unwrap();
        struct Remove(PathBuf);
        impl Drop for Remove {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _owned = Remove(root.clone());
        for child in ["home", "tmp", "out"] {
            fs::create_dir(root.join(child)).unwrap();
        }
        let mut command = Command::new(
            std::env::var_os("SYLLVA_TEST_PYTHON").expect("explicit test interpreter"),
        );
        command
            .args(["-B", "-m", "syllva", "core", "--stdio"])
            .env_clear()
            .env("HOME", root.join("home"))
            .env("TMPDIR", root.join("tmp"))
            .env("SYLLVA_DATA_DIR", root.join("library"))
            .env("PATH", "/usr/bin:/bin")
            .env("PYTHONNOUSERSITE", "1")
            .env(
                "PYTHONPATH",
                std::env::var_os("SYLLVA_TEST_PYTHONPATH").expect("explicit test dependencies"),
            );
        let (core, _) =
            Core::start_with(command, &ShellSecret::generate(), Box::new(|_| {})).unwrap();
        let path = root.join("out/fixture.syllvabackup");
        let t = target(path.clone()).unwrap();
        let deadline = Instant::now() + Duration::from_secs(15);
        let result = run(
            t,
            |v| core.request(v.as_object()?.clone()).ok().map(Value::Object),
            || {
                assert!(Instant::now() < deadline);
                std::thread::sleep(Duration::from_millis(15));
                false
            },
        );
        assert_eq!(result, Outcome::Saved);
        let package = fs::read(&path).unwrap();
        let out = root.join("out");
        let restored = out.join("fresh-library");
        let result = run(
            Start::Restore {
                source: restore_source(path.clone()).unwrap(),
                destination: restore_target(&out, "fresh-library").unwrap(),
            },
            |v| core.request(v.as_object()?.clone()).ok().map(Value::Object),
            || {
                assert!(Instant::now() < deadline);
                std::thread::sleep(Duration::from_millis(15));
                false
            },
        );
        assert_eq!(result, Outcome::Saved);
        assert!(!restored.join("db.lock").exists());
        assert!(root.join("library/db.lock").exists());
        core.shutdown();
        assert!(restored.join("state.sqlite3").is_file());
        assert_eq!(fs::read(&path).unwrap(), package);
        assert!(matches!(target(path), Err(Outcome::Existing)));
    }

    #[test]
    fn restore_uses_exact_operation_and_keeps_both_paths_out_of_followups() {
        for result in [
            "RESTORED",
            "CANCELLED",
            "SAVED",
            "UNCERTAIN",
            "wrong-type",
            "lost",
        ] {
            let mut messages = vec![];
            let outcome = run(
                Start::Restore {
                    source: RestoreSource {
                        path: "/synthetic/read.syllvabackup".into(),
                        identity: (1, 2, 3, 4, 5),
                    },
                    destination: fixture(),
                },
                |r| {
                    messages.push(r.clone());
                    if messages.len() == 1 {
                        Some(
                            json!({"t":"restore.state","v":1,"job":r["job"],"state":"RUNNING","code":""}),
                        )
                    } else if result == "lost" {
                        None
                    } else {
                        Some(
                            json!({"t":if result == "wrong-type" { "backup.state" } else { "restore.state" },
                                  "v":1,"job":r["job"],"state":result,"code":""}),
                        )
                    }
                },
                || true,
            );
            assert_eq!(messages.len(), 2);
            assert_eq!(messages[0]["t"], "restore.start");
            assert_eq!(messages[0]["source_identity"], json!([1, 2, 3, 4, 5]));
            assert_eq!(
                messages[1],
                json!({"t":"restore.cancel","job":messages[0]["job"]})
            );
            assert_eq!(
                outcome,
                match result {
                    "RESTORED" => Outcome::Saved,
                    "CANCELLED" => Outcome::Cancelled,
                    _ => Outcome::Uncertain,
                }
            );
        }
    }

    #[test]
    fn known_cloud_components_are_case_insensitive_and_not_prefixes() {
        for path in [
            "/fixture/library/CLOUDstorage",
            "/fixture/LIBRARY/mobile DOCUMENTS/synthetic",
            "/fixture/Library/cLoUdStOrAgE/one/two",
        ] {
            assert!(known_sync_path(Path::new(path)));
        }
        for path in [
            "/fixture/Library/CloudStorage-local",
            "/fixture/NotLibrary/Mobile Documents",
            "/fixture/Library/personal/CloudStorage",
        ] {
            assert!(!known_sync_path(Path::new(path)));
        }
    }

    #[test]
    fn local_restore_selection_refuses_existing_folders_link_sources_and_synced_locations() {
        let mut random = [0u8; 16];
        getrandom::getrandom(&mut random).unwrap();
        let root = std::env::temp_dir().join(format!(
            "syllva-native-restore-{:032x}",
            u128::from_be_bytes(random)
        ));
        fs::create_dir(&root).unwrap();
        struct Remove(PathBuf);
        impl Drop for Remove {
            fn drop(&mut self) {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
        let _owned = Remove(root.clone());
        let source = root.join("fixture.syllvabackup");
        fs::write(&source, b"synthetic archive selection only").unwrap();
        let expected = fs::metadata(&source).unwrap();
        let chosen = restore_source(source.clone()).unwrap();
        assert_eq!(chosen.identity.0, expected.dev());
        assert_eq!(chosen.identity.1, expected.ino());
        assert_eq!(chosen.identity.2, expected.size());
        let alias = root.join("alias.syllvabackup");
        symlink(source, &alias).unwrap();
        assert_eq!(restore_source(alias).err(), Some(Outcome::InvalidBackup));
        let new = restore_target(&root, "future-dir").unwrap();
        assert!(!Path::new(&new.path).exists());
        fs::create_dir(&new.path).unwrap();
        assert_eq!(
            restore_target(&root, "future-dir").err(),
            Some(Outcome::Existing)
        );
        assert_eq!(restore_target(&root, "..").err(), Some(Outcome::Invalid));
        let cloud = root.join("LiBrArY/cLoUdStOrAgE");
        fs::create_dir_all(&cloud).unwrap();
        let selected = cloud.join("test.syllvabackup");
        fs::write(&selected, b"fixture").unwrap();
        assert_eq!(restore_source(selected).err(), Some(Outcome::Invalid));
        assert_eq!(restore_target(&cloud, "new").err(), Some(Outcome::Invalid));
    }
}
