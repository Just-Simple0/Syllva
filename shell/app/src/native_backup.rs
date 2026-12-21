//! Private macOS backup target and validated stdio client. No WebView types.
use objc2_foundation::{NSFileManager, NSURL};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    fs, io,
    mem::MaybeUninit,
    os::{fd::AsRawFd, unix::fs::MetadataExt},
    path::{Path, PathBuf},
};

pub struct Target {
    path: String,
    dev: u64,
    ino: u64,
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
}
impl Outcome {
    pub fn message(self) -> &'static str {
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
            Self::Uncertain => "백업 파일이 이미 만들어졌을 수 있지만 선택한 위치에 저장이 완료됐는지는 확인하지 못했습니다. 자동으로 다시 저장하지 않습니다. 먼저 Finder에서 선택한 위치를 확인해 주세요.",
        }
    }
}
fn known_sync_path(path: &Path) -> bool {
    path.ancestors()
        .any(|p| p.ends_with("Library/CloudStorage") || p.ends_with("Library/Mobile Documents"))
}
pub fn target(path: PathBuf) -> Result<Target, Outcome> {
    if !path.is_absolute()
        || !path
            .extension()
            .and_then(|s| s.to_str())
            .is_some_and(|s| s.eq_ignore_ascii_case("syllvabackup"))
    {
        return Err(Outcome::Invalid);
    }
    match fs::symlink_metadata(&path) {
        Ok(_) => return Err(Outcome::Existing),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(_) => return Err(Outcome::Invalid),
    }
    let parent = path
        .parent()
        .ok_or(Outcome::Invalid)?
        .canonicalize()
        .map_err(|_| Outcome::Invalid)?;
    let dir = fs::File::open(&parent).map_err(|_| Outcome::Invalid)?;
    let meta = dir.metadata().map_err(|_| Outcome::Invalid)?;
    if !meta.is_dir() || known_sync_path(&parent) {
        return Err(Outcome::Invalid);
    }
    let mut mount = MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: dir remains open; Darwin fills one statfs on success, and only then do we inspect it.
    if unsafe { libc::fstatfs(dir.as_raw_fd(), mount.as_mut_ptr()) } != 0
        || unsafe { mount.assume_init() }.f_flags & libc::MNT_LOCAL as u32 == 0
    {
        return Err(Outcome::Invalid);
    }
    let manager = NSFileManager::defaultManager();
    for p in parent.ancestors() {
        let url = NSURL::from_directory_path(p).ok_or(Outcome::Invalid)?;
        if manager.isUbiquitousItemAtURL(&url) {
            return Err(Outcome::Invalid);
        }
    }
    Ok(Target {
        path: path
            .into_os_string()
            .into_string()
            .map_err(|_| Outcome::Invalid)?,
        dev: meta.dev(),
        ino: meta.ino(),
    })
}
#[derive(Deserialize)]
#[serde(tag = "t", deny_unknown_fields)]
enum Reply {
    #[serde(rename = "backup.state")]
    State {
        v: u8,
        job: String,
        state: String,
        code: String,
    },
    #[serde(rename = "backup.refused")]
    Refused { v: u8, job: String, code: String },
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
        "BACKUP_FAILED" | "LIBRARY_NOT_OPEN" => Outcome::Failed,
        _ => Outcome::Uncertain,
    }
}
/// Start exactly once. Only start includes the destination. Cancel once, then poll
/// to learn whether publication or cancellation actually won.
pub fn run(
    target: Target,
    mut exchange: impl FnMut(Value) -> Option<Value>,
    mut next: impl FnMut() -> bool,
) -> Outcome {
    let mut bytes = [0u8; 16];
    if getrandom::getrandom(&mut bytes).is_err() {
        return Outcome::Failed;
    }
    let id = format!("{:032x}", u128::from_be_bytes(bytes));
    let mut reply = exchange(
        json!({"t":"backup.start","job":id,"destination":target.path,"parent_dev":target.dev,"parent_ino":target.ino}),
    );
    let mut starting = true;
    let mut cancel_sent = false;
    loop {
        let decoded = reply.and_then(|value| serde_json::from_value::<Reply>(value).ok());
        let (job, state, code) = match decoded {
            Some(Reply::State {
                v: 1,
                job,
                state,
                code,
            }) if job == id => (job, state, code),
            Some(Reply::Refused { v: 1, job, code }) if starting && job == id => {
                return match code.as_str() {
                    "INVALID_TARGET" => Outcome::Invalid,
                    "BUSY" => Outcome::Busy,
                    "STOPPING" | "BAD_REQUEST" => Outcome::Failed,
                    _ => Outcome::Uncertain,
                }
            }
            _ => return Outcome::Uncertain,
        };
        match (state.as_str(), code.as_str()) {
            ("RUNNING", "") => {}
            ("SAVED", "") => return Outcome::Saved,
            ("CANCELLED", "") => return Outcome::Cancelled,
            ("FAILED", code) => return failed(code),
            _ => return Outcome::Uncertain,
        }
        let kind = if next() && !cancel_sent {
            cancel_sent = true;
            "backup.cancel"
        } else {
            "backup.status"
        };
        reply = exchange(json!({"t":kind,"job":job}));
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
        for (status, expected) in [("FAILED", Outcome::Limit), ("UNCERTAIN", Outcome::Uncertain)] {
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
        assert!(Outcome::Limit.message().contains("새 백업 파일은 저장하지 않았습니다"));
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
        core.shutdown();
        assert_eq!(result, Outcome::Saved);
        assert!(path.is_file());
        assert!(matches!(target(path), Err(Outcome::Existing)));
    }
}
