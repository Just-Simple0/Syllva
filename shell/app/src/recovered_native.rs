//! macOS offline child, starting exclusively after the ordinary child is reaped.
use base64::{engine::general_purpose::STANDARD, Engine};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::{
    ffi::{CString, OsString},
    fs::{self, File, OpenOptions},
    io::{self, BufReader, Write},
    os::{
        fd::AsRawFd,
        unix::{
            ffi::{OsStrExt, OsStringExt},
            fs::{MetadataExt, OpenOptionsExt},
        },
    },
    path::{Path, PathBuf},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc::{sync_channel, Receiver, RecvTimeoutError},
        Arc, Mutex,
    },
    thread,
    time::{Duration, Instant},
};
use syllva_shell_proto::{frame, secret::ShellSecret};

use crate::core::{self, Core, Release};

const START_TIMEOUT: Duration = Duration::from_secs(90);
const READ_TIMEOUT: Duration = Duration::from_secs(60);
const TEXT_MAX: usize = 8 << 20;
const PDF_MAX: usize = 64 << 20;
const CHUNK: usize = 24 << 10;

// The window/renderer never sees these values or the source paths.
pub struct Selection {
    path: String,
    dev: u64,
    ino: u64,
}

impl Selection {
    pub fn from_dialog(path: &Path) -> Result<Self, &'static str> {
        if !path.is_absolute() || path.file_name().is_none() {
            return Err("INVALID_LIBRARY");
        }
        let dir = crate::native_backup::local_folder(path).map_err(|_| "INVALID_LIBRARY")?;
        let state = dir.metadata().map_err(|_| "INVALID_LIBRARY")?;
        let entry = fs::symlink_metadata(path).map_err(|_| "INVALID_LIBRARY")?;
        let path = path
            .to_str()
            .filter(|p| p.chars().count() <= 4096)
            .ok_or("INVALID_LIBRARY")?;
        if !entry.is_dir() || (state.dev(), state.ino()) != (entry.dev(), entry.ino()) {
            return Err("INVALID_LIBRARY");
        }
        Ok(Self {
            path: path.into(),
            dev: state.dev(),
            ino: state.ino(),
        })
    }
}

type Stamp = (u64, u64, u64, i64, i64);
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Check {
    v: u64,
    t: String,
    ticket: String,
    lock: Stamp,
    db: Stamp,
    blobs: (u64, u64),
    normal_lock: (u64, u64),
}

pub struct Checked {
    selection: Selection,
    probe: Check,
    normal: DefaultLease,
}

type Frame = Map<String, Value>;

fn map(value: Value) -> Frame {
    match value {
        Value::Object(value) => value,
        _ => unreachable!("frames are objects"),
    }
}

fn write(pipe: &Mutex<Option<ChildStdin>>, value: Value) -> Result<(), &'static str> {
    let line = frame::encode_message(map(value)).map_err(|_| "PROTOCOL")?;
    let mut pipe = pipe.lock().map_err(|_| "VIEW_UNAVAILABLE")?;
    let pipe = pipe.as_mut().ok_or("VIEW_UNAVAILABLE")?;
    pipe.write_all(&line)
        .and_then(|()| pipe.flush())
        .map_err(|_| "VIEW_UNAVAILABLE")
}

pub fn check(core: &Core, selection: Selection) -> Result<Checked, String> {
    check_using(
        core,
        selection,
        normal_lock_path().ok_or("VIEW_UNAVAILABLE")?,
    )
}

fn check_using(core: &Core, selection: Selection, normal_path: PathBuf) -> Result<Checked, String> {
    let mut random = [0u8; 16];
    getrandom::getrandom(&mut random).map_err(|_| "VIEW_UNAVAILABLE")?;
    let ticket: String = random.iter().map(|x| format!("{x:02x}")).collect();
    let reply = core
        .request(map(
            json!({"t":"view.check","ticket":ticket,"folder":selection.path,
                                         "dev":selection.dev,"ino":selection.ino}),
        ))
        .map_err(|_| "VIEW_BUSY")?;
    if kind(&reply) == Some("view.refused") && matches_ticket(&reply, &ticket) && reply.len() == 4 {
        return Err(code(&reply).into());
    }
    let probe: Check = serde_json::from_value(Value::Object(reply)).map_err(|_| "PROTOCOL")?;
    if probe.t != "view.checked" || probe.v != 1 || probe.ticket != ticket {
        return Err("PROTOCOL".into());
    }
    let normal = DefaultLease::pin(normal_path, probe.normal_lock)?;
    Ok(Checked {
        selection,
        probe,
        normal,
    })
}

/// Acquire the old data layout's exact inode *after* the old Core returns it.
/// This prevents a second ordinary instance from using the default database
/// during the reader. The viewer child isn't told this path.
struct DefaultLease {
    file: File,
    path: PathBuf,
    identity: (u64, u64),
}

fn normal_lock_path() -> Option<PathBuf> {
    let configured = std::env::var_os("SYLLVA_DATA_DIR");
    let root = if let Some(path) = configured.filter(|p| !p.is_empty()) {
        // An expanded "~/" is legitimate for developer runs; fail closed
        // on ambiguous "~other-user" paths rather than guessing the inode.
        let path = PathBuf::from(path);
        if let Ok(rest) = path.strip_prefix("~") {
            std::env::home_dir()?.join(rest)
        } else {
            path
        }
    } else {
        std::env::home_dir()?.join("Library/Application Support/Syllva")
    };
    Some(root.join("db.lock"))
}

impl DefaultLease {
    fn pin(path: PathBuf, identity: (u64, u64)) -> Result<Self, &'static str> {
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path)
            .map_err(|_| "VIEW_UNAVAILABLE")?;
        let info = file.metadata().map_err(|_| "VIEW_UNAVAILABLE")?;
        if !info.is_file()
            || info.nlink() != 1
            || (info.dev(), info.ino()) != identity
            || info.uid() != unsafe { libc::geteuid() }
        {
            return Err("VIEW_UNAVAILABLE");
        }
        Ok(Self {
            file,
            path,
            identity,
        })
    }

    fn take(&self) -> Result<(), &'static str> {
        // SAFETY: an open regular file, and no modification of its contents.
        if unsafe { libc::flock(self.file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
            return Err("DEFAULT_REOPENED");
        }
        if !self.matches() {
            return Err("DEFAULT_REOPENED");
        }
        Ok(())
    }

    fn matches(&self) -> bool {
        fs::symlink_metadata(&self.path)
            .is_ok_and(|m| m.is_file() && m.nlink() == 1 && (m.dev(), m.ino()) == self.identity)
    }
}

pub enum SwitchError {
    Refused(String),
    Unconfirmed,
    Closed(String),
}

pub struct Released(Checked);

impl Checked {
    pub fn release(self, core: &Core) -> Result<Released, SwitchError> {
        match core.release_for_offline(&self.probe.ticket, &self.selection.path) {
            Release::Refused(code) => Err(SwitchError::Refused(code)),
            Release::Unconfirmed => Err(SwitchError::Unconfirmed),
            Release::Reaped => {
                self.normal
                    .take()
                    .map_err(|code| SwitchError::Closed(code.into()))?;
                Ok(Released(self))
            }
        }
    }
}

// Private local scratch, owned by the Shell until the child has exited/reaped.
// A changed directory is never recursively removed by its former name.
struct Scratch {
    path: PathBuf,
    identity: (u64, u64),
    cleanup_on_drop: bool,
}

impl Scratch {
    fn new_under(base: &Path) -> Result<Self, &'static str> {
        let root = base.canonicalize().map_err(|_| "VIEW_UNAVAILABLE")?;
        let mut template =
            CString::new(root.join(".syllva-offline-XXXXXXXX").as_os_str().as_bytes())
                .map_err(|_| "VIEW_UNAVAILABLE")?
                .into_bytes_with_nul();
        // SAFETY: mkdtemp consumes a writable NUL-terminated template and
        // creates an exclusive mode-0700 directory. We own this byte buffer.
        if unsafe { libc::mkdtemp(template.as_mut_ptr().cast()) }.is_null() {
            return Err("VIEW_UNAVAILABLE");
        }
        template.pop();
        let path = PathBuf::from(OsString::from_vec(template));
        let info = fs::symlink_metadata(&path).map_err(|_| "VIEW_UNAVAILABLE")?;
        Ok(Self {
            path,
            identity: (info.dev(), info.ino()),
            cleanup_on_drop: true,
        })
    }

    fn remove_owned(&self) -> io::Result<()> {
        match fs::symlink_metadata(&self.path) {
            Ok(info) if info.is_dir() && (info.dev(), info.ino()) == self.identity => {
                fs::remove_dir_all(&self.path)
            }
            Ok(_) => Ok(()), // the name now belongs to another filesystem entry
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(err) => Err(err),
        }
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        if self.cleanup_on_drop {
            let _ = self.remove_owned();
        }
    }
}

struct Requests {
    rx: Option<Receiver<Frame>>,
    next: u64,
}

pub struct Body {
    pub bytes: Vec<u8>,
    pub status: String,
}

pub struct Reader {
    pipe: Arc<Mutex<Option<ChildStdin>>>,
    child: Mutex<Option<Child>>,
    requests: Mutex<Requests>,
    auth: Arc<ShellSecret>,
    ended: Arc<AtomicBool>,
    // Field order matters: close/reap explicitly before releasing these.
    scratch: Mutex<Option<Scratch>>,
    default: DefaultLease,
}

fn kind(reply: &Frame) -> Option<&str> {
    reply.get("t").and_then(Value::as_str)
}

fn matches_ticket(reply: &Frame, ticket: &str) -> bool {
    reply.get("ticket").and_then(Value::as_str) == Some(ticket)
}

fn code(reply: &Frame) -> &str {
    reply
        .get("code")
        .and_then(Value::as_str)
        .filter(|text| {
            text.len() <= 48
                && !text.is_empty()
                && text.bytes().all(|c| c.is_ascii_uppercase() || c == b'_')
        })
        .unwrap_or("PROTOCOL")
}

impl Released {
    pub fn start(self, cancelled: impl Fn() -> bool) -> Result<Reader, String> {
        let mut launch = core::core_command().map_err(|_| "VIEW_UNAVAILABLE")?;
        for variable in [
            "HOME",
            "USERPROFILE",
            "SYLLVA_DATA_DIR",
            "SYLLVA_STT_MODEL_DIR",
        ] {
            launch.env_remove(variable);
        }
        Reader::launch(
            launch,
            self.0,
            Scratch::new_under(Path::new("/private/tmp"))?,
            cancelled,
        )
    }
}

impl Reader {
    fn launch(
        mut command: Command,
        checked: Checked,
        scratch: Scratch,
        cancelled: impl Fn() -> bool,
    ) -> Result<Self, String> {
        if cancelled() {
            return Err("VIEW_CANCELLED".into());
        }
        let path = scratch.path.to_str().ok_or("VIEW_UNAVAILABLE")?.to_owned();
        let mut child = command
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| "VIEW_UNAVAILABLE")?;
        let (Some(stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
            let _ = child.kill();
            let _ = child.wait();
            return Err("VIEW_UNAVAILABLE".into());
        };
        let (tx, rx) = sync_channel(4);
        let pipe = Arc::new(Mutex::new(Some(stdin)));
        let ended = Arc::new(AtomicBool::new(false));
        let auth = Arc::new(ShellSecret::generate());
        let reader = Self {
            pipe,
            child: Mutex::new(Some(child)),
            requests: Mutex::new(Requests {
                rx: Some(rx),
                next: 1,
            }),
            auth,
            ended,
            default: checked.normal,
            scratch: Mutex::new(Some(scratch)),
        };
        let reached_eof = Arc::clone(&reader.ended);
        thread::spawn(move || {
            let mut stdout = BufReader::new(stdout);
            while let Ok(msg) = frame::read_message(&mut stdout) {
                if tx.send(msg).is_err() {
                    break;
                }
            }
            reached_eof.store(true, Ordering::Release);
        });
        let ticket = &checked.probe.ticket;
        let probe = &checked.probe;
        let selected = checked.selection;
        write(
            &reader.pipe,
            json!({"t":"view.hello","platform":"darwin","auth":reader.auth.hello_value(),
            "ticket":ticket,"folder":selected.path,"dev":selected.dev,"ino":selected.ino,
            "lock":probe.lock,"db":probe.db,"blobs":probe.blobs,"scratch":path}),
        )?;
        let (ping, auth, ended) = (
            Arc::clone(&reader.pipe),
            Arc::clone(&reader.auth),
            Arc::clone(&reader.ended),
        );
        thread::spawn(move || {
            while !ended.load(Ordering::Acquire) {
                thread::sleep(Duration::from_secs(10));
                if ended.load(Ordering::Acquire)
                    || write(&ping, json!({"t":"view.ping","auth":auth.hello_value()})).is_err()
                {
                    return;
                }
            }
        });
        let deadline = Instant::now() + START_TIMEOUT;
        let hello = {
            let state = reader.requests.lock().map_err(|_| "VIEW_UNAVAILABLE")?;
            let queue = state.rx.as_ref().ok_or("VIEW_UNAVAILABLE")?;
            loop {
                if cancelled() {
                    return Err("VIEW_CANCELLED".into());
                }
                let left = deadline.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return Err("VIEW_UNAVAILABLE".into());
                }
                match queue.recv_timeout(left.min(Duration::from_millis(40))) {
                    Ok(frame) => break frame,
                    Err(RecvTimeoutError::Timeout) => continue,
                    Err(RecvTimeoutError::Disconnected) => return Err("VIEW_UNAVAILABLE".into()),
                }
            }
        };
        if matches_ticket(&hello, ticket) {
            match kind(&hello) {
                Some("view.ready") if hello.len() == 3 && !reader.ended.load(Ordering::Acquire) => {
                    return Ok(reader)
                }
                Some("view.refused") if hello.len() == 4 => return Err(code(&hello).into()),
                _ => {}
            }
        }
        Err("PROTOCOL".into())
    }

    pub fn fetch(&self, op: &str, parameters: Value) -> Result<Body, String> {
        self.fetch_for(op, parameters, READ_TIMEOUT)
    }

    fn fetch_for(&self, op: &str, parameters: Value, timeout: Duration) -> Result<Body, String> {
        if self.ended.load(Ordering::Acquire) || !self.default.matches() {
            self.close();
            return Err("VIEW_UNAVAILABLE".into());
        }
        let mut requests = self.requests.try_lock().map_err(|_| "VIEW_BUSY")?;
        match self.receive(&mut requests, op, parameters, timeout) {
            Ok(Ok(body)) => Ok(body),
            // A matched, complete view.error ends this request normally.
            Ok(Err(code)) => Err(code),
            Err(fault) => {
                self.ended.store(true, Ordering::Release);
                requests.rx.take(); // discard any abandoned sequence before stopping the child
                drop(requests);
                self.close(); // terminal transport/protocol failure: never issue a new request
                Err(fault.into())
            }
        }
    }

    fn receive(
        &self,
        requests: &mut Requests,
        op: &str,
        parameters: Value,
        timeout: Duration,
    ) -> Result<Result<Body, String>, &'static str> {
        let seq = requests.next;
        requests.next = seq.checked_add(1).ok_or("PROTOCOL")?;
        let queue = requests.rx.as_ref().ok_or("VIEW_UNAVAILABLE")?;
        let mut query = map(parameters);
        query.insert("t".into(), json!("view.read"));
        query.insert("auth".into(), json!(self.auth.hello_value()));
        query.insert("seq".into(), json!(seq));
        query.insert("op".into(), json!(op));
        write(&self.pipe, Value::Object(query))?;
        let started = Instant::now();
        let receive = || {
            queue
                .recv_timeout(timeout.saturating_sub(started.elapsed()))
                .map_err(|_| "VIEW_UNAVAILABLE")
        };
        let mut body = Vec::new();
        let mut header = None;
        loop {
            let answer = receive()?;
            if answer.get("seq").and_then(Value::as_u64) != Some(seq) {
                return Err("PROTOCOL");
            }
            match kind(&answer) {
                Some("view.error") if answer.len() == 4 && code(&answer) != "PROTOCOL" => {
                    return Ok(Err(code(&answer).into()));
                }
                Some("view.body") if header.is_none() && answer.len() == 6 => {
                    let format = answer
                        .get("format")
                        .and_then(Value::as_str)
                        .ok_or("PROTOCOL")?;
                    let expected = match op {
                        "pdf" | "transcript" => op,
                        _ => "json",
                    };
                    let bound = if op == "pdf" { PDF_MAX } else { TEXT_MAX };
                    if format != expected {
                        return Err("PROTOCOL");
                    }
                    let size = answer
                        .get("size")
                        .and_then(Value::as_u64)
                        .filter(|n| *n <= bound as u64)
                        .ok_or("PROTOCOL")? as usize;
                    let status = answer
                        .get("status")
                        .and_then(Value::as_str)
                        .filter(|s| {
                            if op == "pdf" {
                                matches!(*s, "READY" | "PARTIAL" | "NEEDS_REVIEW")
                            } else {
                                s.is_empty()
                            }
                        })
                        .ok_or("PROTOCOL")?
                        .to_owned();
                    header = Some((size, status));
                }
                Some("view.chunk") if answer.len() == 5 => {
                    let Some((size, _)) = &header else {
                        return Err("PROTOCOL");
                    };
                    if answer.get("offset").and_then(Value::as_u64) != Some(body.len() as u64) {
                        return Err("PROTOCOL");
                    }
                    let data = answer
                        .get("data")
                        .and_then(Value::as_str)
                        .filter(|s| s.len() <= CHUNK * 4 / 3)
                        .ok_or("PROTOCOL")?;
                    let part = STANDARD.decode(data).map_err(|_| "PROTOCOL")?;
                    if part.is_empty() || body.len() + part.len() > *size {
                        return Err("PROTOCOL");
                    }
                    body.extend(part);
                }
                Some("view.done") if answer.len() == 3 => {
                    return match header {
                        Some((size, status)) if body.len() == size => Ok(Ok(Body {
                            bytes: body,
                            status,
                        })),
                        _ => Err("PROTOCOL"),
                    };
                }
                _ => return Err("PROTOCOL"),
            }
        }
    }

    pub fn close(&self) {
        self.stop_and_clean();
    }

    fn stop_and_clean(&self) -> bool {
        self.ended.store(true, Ordering::Release);
        if let Ok(mut state) = self.requests.try_lock() {
            state.rx.take(); // do not let the bounded stdout pump block cleanup
        }
        let _ = write(
            &self.pipe,
            json!({"t":"view.close","auth":self.auth.hello_value()}),
        );
        if let Ok(mut pipe) = self.pipe.lock() {
            pipe.take();
        }
        let mut child = self
            .child
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        if let Some(process) = child.as_mut() {
            if !reap_reader(process) {
                return false; // retain the scratch: the process may still have it open
            }
            child.take();
        }
        // Reaping and scratch removal are one synchronized retirement step.
        // A Window, responder or other Reader Arc may still be alive.
        let mut scratch = self
            .scratch
            .lock()
            .unwrap_or_else(|poison| poison.into_inner());
        if let Some(owned) = scratch.as_ref() {
            if owned.remove_owned().is_ok() {
                scratch.take();
            }
        }
        true
    }
}

fn reap_reader(process: &mut Child) -> bool {
    let until = Instant::now() + Duration::from_secs(5);
    while Instant::now() < until {
        match process.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => thread::sleep(Duration::from_millis(20)),
            Err(err) if err.raw_os_error() == Some(libc::ECHILD) => return true,
            Err(_) => break,
        }
    }
    let _ = process.kill();
    match process.wait() {
        Ok(_) => true,
        Err(err) => err.raw_os_error() == Some(libc::ECHILD),
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        if !self.stop_and_clean() {
            if let Some(owned) = self
                .scratch
                .get_mut()
                .unwrap_or_else(|p| p.into_inner())
                .as_mut()
            {
                owned.cleanup_on_drop = false;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture_checked(dir: &Path) -> Checked {
        let lock = dir.join("db.lock");
        fs::write(&lock, b"fixture normal lock").unwrap();
        let info = fs::metadata(&lock).unwrap();
        let normal_lock = (info.dev(), info.ino());
        let normal = DefaultLease::pin(lock, normal_lock).unwrap();
        normal.take().unwrap();
        Checked {
            selection: Selection {
                path: dir.to_str().unwrap().into(),
                dev: 10,
                ino: 20,
            },
            probe: Check {
                v: 1,
                t: "view.checked".into(),
                ticket: "a".repeat(32),
                lock: (1, 2, 0, 3, 4),
                db: (1, 3, 100, 3, 4),
                blobs: (1, 4),
                normal_lock,
            },
            normal,
        }
    }

    fn child(script: &str) -> Command {
        let program = std::env::var("PYTHON").unwrap_or_else(|_| "python3".into());
        let mut run = Command::new(program);
        run.args(["-c", script]);
        run
    }

    #[test]
    fn cancelled_startup_reaps_the_real_unannounced_child_before_default_can_reopen() {
        use crate::recovered_ownership::Ownership;
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let started = root.path.join("started");
        let finished = root.path.join("finished");
        let checked = fixture_checked(&root.path);
        let scratch = Scratch::new_under(&root.path).unwrap();
        let scratch_name = scratch.path.clone();
        let mut command = child(
            r#"
from pathlib import Path
import json, os, sys, time
hello = json.loads(sys.stdin.readline())
Path(os.environ["STARTED"]).touch()
close = json.loads(sys.stdin.readline())
assert close['t'] == 'view.close' and close['auth'] == hello['auth']
time.sleep(.25)
Path(os.environ["FINISHED"]).touch()
"#,
        );
        command.env("STARTED", &started).env("FINISHED", &finished);
        let owner = Arc::new(Ownership::<Reader>::default());
        let worker_owner = Arc::clone(&owner);
        let worker = thread::spawn(move || {
            let opening = worker_owner.begin().unwrap();
            match Reader::launch(command, checked, scratch, || worker_owner.cancelled()) {
                Err(code) => assert_eq!(code, "VIEW_CANCELLED"),
                Ok(reader) => {
                    assert!(
                        !opening.publish(reader),
                        "must not publish after cancellation"
                    );
                }
            }
        });
        let until = Instant::now() + Duration::from_secs(8);
        while !started.exists() && Instant::now() < until {
            thread::sleep(Duration::from_millis(5));
        }
        assert!(
            started.exists(),
            "synthetic child has opened its pipes without sending ready"
        );
        let writer = OpenOptions::new()
            .write(true)
            .open(root.path.join("db.lock"))
            .unwrap();
        let try_write =
            || unsafe { libc::flock(writer.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        assert_eq!(try_write(), -1, "default is still excluded at startup");
        assert!(
            owner.cancel_and_take().is_none(),
            "Exit must wait for the unannounced child, not publish it"
        );
        assert!(
            finished.exists(),
            "graceful delayed child cleanup completed before Exit"
        );
        assert!(
            !scratch_name.exists(),
            "private scratch was removed before Exit"
        );
        assert_eq!(
            try_write(),
            0,
            "manual default restart only after the viewer process was reaped"
        );
        worker.join().unwrap();
    }

    #[test]
    fn an_abandoned_or_malformed_response_retires_the_viewer_pipe() {
        for (tail, delay, expected) in [
            ("time.sleep(.35)", 0.08, "VIEW_UNAVAILABLE"),
            (
                "emit({'t':'view.done','seq':call['seq'] + 1})",
                1.0,
                "PROTOCOL",
            ),
        ] {
            let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
            let checked = fixture_checked(&root.path);
            let scratch = Scratch::new_under(&root.path).unwrap();
            let script = format!(
                r#"
import sys, json, time
def emit(item):
    print(json.dumps({{'v':1, **item}}), flush=True)
hello = json.loads(sys.stdin.readline())
emit({{'t':'view.ready','ticket':hello['ticket']}})
call = json.loads(sys.stdin.readline())
{tail}
assert json.loads(sys.stdin.readline())['t'] == 'view.close'
"#
            );
            let reader = Reader::launch(child(&script), checked, scratch, || false).unwrap();
            assert_eq!(
                reader
                    .fetch_for(
                        "catalog",
                        json!({"after":""}),
                        Duration::from_secs_f64(delay)
                    )
                    .err()
                    .as_deref(),
                Some(expected)
            );
            assert!(
                reader.child.lock().unwrap().is_none(),
                "the retired child was reaped"
            );
            assert!(
                reader.pipe.lock().unwrap().is_none(),
                "no subsequent command can reuse the retired serial pipe"
            );
            assert_eq!(
                reader
                    .fetch("catalog", json!({"after":""}))
                    .err()
                    .as_deref(),
                Some("VIEW_UNAVAILABLE")
            );
        }
    }

    #[test]
    fn forced_child_failure_scrubs_owned_scratch_while_other_references_survive() {
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let checked = fixture_checked(&root.path);
        let scratch = Scratch::new_under(&root.path).unwrap();
        let name = scratch.path.clone();
        let script = r#"
from pathlib import Path
import sys, json, time
hello = json.loads(sys.stdin.readline())
workspace = Path(hello["scratch"]) / "fixture-private-snapshot"
workspace.mkdir(mode=0o700)
(workspace / "state.sqlite3").write_text("local synthetic data")
print(json.dumps({"v":1,"t":"view.ready","ticket":hello["ticket"]}), flush=True)
time.sleep(60)
"#;
        let reader = Arc::new(Reader::launch(child(script), checked, scratch, || false).unwrap());
        let retained = Arc::clone(&reader);
        assert!(name
            .join("fixture-private-snapshot/state.sqlite3")
            .is_file());
        reader
            .child
            .lock()
            .unwrap()
            .as_mut()
            .unwrap()
            .kill()
            .unwrap(); // test-owned child only
        reader.close();
        assert!(retained.child.lock().unwrap().is_none());
        assert!(
            !name.exists(),
            "cleanup is synchronous, not deferred to the final Arc drop"
        );
        let normal = OpenOptions::new()
            .write(true)
            .open(root.path.join("db.lock"))
            .unwrap();
        let take = || unsafe { libc::flock(normal.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        assert_eq!(
            take(),
            -1,
            "the existing session still owns the default-library lease"
        );
        drop(reader);
        drop(retained);
        assert_eq!(take(), 0);
    }

    #[test]
    fn cleanup_refuses_to_remove_a_replacement_scratch_name() {
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let scratch = Scratch::new_under(&root.path).unwrap();
        let original_name = scratch.path.clone();
        let moved = root.path.join("previous-scratch");
        fs::rename(&original_name, &moved).unwrap();
        fs::create_dir(&original_name).unwrap();
        fs::write(original_name.join("unrelated"), b"fixture unrelated entry").unwrap();
        drop(scratch);
        assert_eq!(
            fs::read(original_name.join("unrelated")).unwrap(),
            b"fixture unrelated entry"
        );
    }

    #[test]
    fn a_matched_view_level_refusal_leaves_the_next_sequence_usable() {
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let checked = fixture_checked(&root.path);
        let scratch = Scratch::new_under(&root.path).unwrap();
        let script = r#"
import sys, json
def emit(item):
    print(json.dumps({'v':1, **item}), flush=True)
hello = json.loads(sys.stdin.readline())
emit({'t':'view.ready','ticket':hello['ticket']})
one = json.loads(sys.stdin.readline())
emit({'t':'view.error','seq':one['seq'],'code':'VIEW_UNAVAILABLE'})
two = json.loads(sys.stdin.readline())
assert two['seq'] == one['seq'] + 1
emit({'t':'view.body','seq':two['seq'],'format':'json','size':2,'status':''})
emit({'t':'view.chunk','seq':two['seq'],'offset':0,'data':'e30='})
emit({'t':'view.done','seq':two['seq']})
assert json.loads(sys.stdin.readline())['t'] == 'view.close'
"#;
        let reader = Reader::launch(child(script), checked, scratch, || false).unwrap();
        assert_eq!(
            reader
                .fetch("catalog", json!({"after":""}))
                .err()
                .as_deref(),
            Some("VIEW_UNAVAILABLE")
        );
        assert_eq!(
            reader.fetch("catalog", json!({"after":""})).unwrap().bytes,
            b"{}"
        );
    }

    #[test]
    fn default_lease_excludes_the_existing_writer_inode_without_writing_it() {
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let lock = root.path.join("db.lock");
        fs::write(&lock, b"fixture ordinary owner").unwrap();
        let info = fs::metadata(&lock).unwrap();
        let pinned = DefaultLease::pin(lock.clone(), (info.dev(), info.ino())).unwrap();
        let writer = OpenOptions::new().write(true).open(&lock).unwrap();
        let lock_ex =
            |file: &File| unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        assert_eq!(lock_ex(&writer), 0);
        assert_eq!(pinned.take(), Err("DEFAULT_REOPENED"));
        drop(writer);
        assert_eq!(pinned.take(), Ok(()));
        let writer = OpenOptions::new().write(true).open(&lock).unwrap();
        assert_eq!(lock_ex(&writer), -1);
        drop(pinned);
        assert_eq!(lock_ex(&writer), 0);
        assert_eq!(fs::read(lock).unwrap(), b"fixture ordinary owner");
    }

    #[test]
    #[ignore = "requires the v2 Python environment and isolated temporary macOS checkout"]
    fn rust_client_switches_between_real_ordinary_and_offline_python_children() {
        const FIXTURE: &str = r#"
import io, os, socket, sys
from pathlib import Path
from syllva.state.v2.database import open_database
from syllva.state.v2.portable_backup import export_backup
from syllva.state.v2.portable_restore import restore_backup
from syllva.library.paths import layout
from syllva.library.blobs import BlobStore
from syllva.intake.v2 import LocalIntake
root = Path(os.environ["SYLLVA_TEST_ROOT"])
active = layout(root / "ordinary")
def blocked(*args, **kw):
    raise AssertionError("network or real service provision is forbidden in this fixture")
socket.socket.connect = blocked
socket.socket.connect_ex = blocked
if sys.argv[1] == "seed":
    with open_database(active) as db:
        db.connection.execute("INSERT INTO courses(course_key,name,code,semester,created_at) VALUES(?,?,?,?,?)",
                              ("NET", "Synthetic", "NET", "fixture", "2026-01-01T00:00:00Z"))
        intake = LocalIntake(db.writer(), BlobStore(active.blobs_dir, active.tmp_dir))
        row = intake.receive(io.BytesIO(b"[00:01:00] Synthetic offline transcript.\n"), display_name="lecture.txt")
        intake.classify(row.candidate_id)
        intake.confirm(row.candidate_id, course_key="NET", kind="TRANSCRIPT")
        assert intake.process(row.candidate_id).state == "READY"
        export_backup(db, root / "portable.syllvabackup")
    restore_backup(active, root / "portable.syllvabackup", root / "recovered")
    (root / "portable.syllvabackup").unlink()
    sys.exit(0)
from syllva.core import stdio
if sys.argv[1] == "ordinary":
    os.environ["SYLLVA_DATA_DIR"] = str(active.root)
    from syllva.canvas.credential import CanvasCredentials
    from syllva.core import transcription_models
    CanvasCredentials.recover = lambda _: None
    CanvasCredentials.status = lambda _: {"connected": False}
    transcription_models.fixed_bundle = lambda: False
    transcription_models._available = lambda: False
    bind = socket.socket.bind
    def local_bind(sock, address):
        if address != ("127.0.0.1", 0):
            blocked()
        return bind(sock, address)
    socket.socket.bind = local_bind
else:
    socket.socket.bind = blocked
    stdio.layout = blocked
    stdio.configure = blocked
stdio.main_stdio()
"#;
        let root = Scratch::new_under(&std::env::temp_dir()).unwrap();
        let make = |mode| {
            let mut command =
                Command::new(std::env::var("PYTHON").expect("set isolated v2 Python"));
            command
                .args(["-c", FIXTURE, mode])
                .current_dir(&root.path)
                .env("HOME", &root.path)
                .env("SYLLVA_TEST_ROOT", &root.path)
                .env("PYTHONNOUSERSITE", "1")
                .env("PYTHONDONTWRITEBYTECODE", "1");
            command
        };
        assert!(make("seed").status().unwrap().success());
        let (ordinary, _) = Core::start_with(
            make("ordinary"),
            &ShellSecret::generate(),
            Box::new(|_| panic!("ordinary Core lost unexpectedly")),
        )
        .unwrap();
        let checked = check_using(
            &ordinary,
            Selection::from_dialog(&root.path.join("recovered")).unwrap(),
            root.path.join("ordinary/db.lock"),
        )
        .expect("bounded preflight");
        let released = checked
            .release(&ordinary)
            .ok()
            .expect("actual Core release and successful wait");
        let floor = root.path.join("recovered/state.sqlite3");
        let original = fs::read(&floor).unwrap();
        let scratch = Scratch::new_under(&root.path).unwrap();
        let dir = scratch.path.clone();
        {
            let reader = Reader::launch(make("viewer"), released.0, scratch, || false)
                .expect("new real viewer handshake");
            let record: Value = serde_json::from_slice(
                &reader.fetch("catalog", json!({"after":""})).unwrap().bytes,
            )
            .unwrap();
            let key = record["items"][0]["material_id"].as_str().unwrap();
            let view = reader
                .fetch("transcript", json!({"record":key,"revision":1}))
                .unwrap();
            assert_eq!(view.bytes, b"[00:01:00] Synthetic offline transcript.\n");
            assert_eq!(fs::read(&floor).unwrap(), original);
            let default = OpenOptions::new()
                .write(true)
                .open(root.path.join("ordinary/db.lock"))
                .unwrap();
            assert_eq!(
                unsafe { libc::flock(default.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
                -1
            );
        } // close the real viewer, reap it, remove scratch, then release ordinary lock
        assert!(!dir.exists());
        let (reopened, _) = Core::start_with(
            make("ordinary"),
            &ShellSecret::generate(),
            Box::new(|_| panic!("ordinary Core lost unexpectedly")),
        )
        .unwrap();
        reopened.shutdown(); // manually started; the offline reader never restarted it
        assert_eq!(fs::read(&floor).unwrap(), original);
    }
}
