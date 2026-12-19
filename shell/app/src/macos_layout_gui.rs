//! Opt-in normally routed WKWebView smoke; never uses the production website data store.
use std::{
    ffi::OsStr,
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU32, Ordering},
        mpsc,
    },
    time::{Duration, Instant},
};
use tauri::{Manager, WebviewWindow};

static SETUP_POSTS: AtomicU32 = AtomicU32::new(0);

pub fn record_setup_post() {
    SETUP_POSTS.fetch_add(1, Ordering::Relaxed);
}

#[derive(Clone, Copy)]
pub enum Smoke {
    FirstRun,
    Reopen,
}

fn private_dir(path: &Path) -> bool {
    std::fs::symlink_metadata(path).is_ok_and(|meta| meta.is_dir()
        && meta.permissions().mode() & 0o077 == 0
        && path.canonicalize().ok().as_deref() == Some(path))
}

fn empty_dir(path: &Path) -> bool {
    path.read_dir().is_ok_and(|mut entries| entries.next().is_none())
}

fn only_child(path: &Path, name: &str) -> bool {
    path.read_dir().is_ok_and(|mut entries| {
        entries.next().is_some_and(|item| item.is_ok_and(|item| item.file_name() == OsStr::new(name)))
            && entries.next().is_none()
    })
}

fn own_deferral_fixture(home: &Path) -> bool {
    let mut path = home.to_path_buf();
    for name in ["Library", "Application Support", "Syllva Runtime", ".setup-deferred-v1"] {
        if !only_child(&path, name) {
            return false;
        }
        path.push(name);
        if !private_dir(&path) {
            return false;
        }
    }
    empty_dir(&path)
}

pub fn preflight(identifier: &str) -> Result<Smoke, &'static str> {
    if identifier != "app.syllva.desktop.layoutqa" || std::env::var_os("SYLLVA_STT_MODEL_DIR").is_some() {
        return Err("expected the isolated validation app and explicit smoke entry");
    }
    let (mode, data_dir) = match std::env::args_os().nth(1).as_deref() {
        Some(arg) if arg == OsStr::new("--layout-gui-smoke") => (Smoke::FirstRun, "data"),
        Some(arg) if arg == OsStr::new("--layout-gui-smoke-reopen") => (Smoke::Reopen, "data-reopened"),
        _ => return Err("expected the isolated validation app and explicit smoke entry"),
    };
    let home = PathBuf::from(std::env::var_os("HOME").ok_or("missing test HOME")?);
    let data = PathBuf::from(std::env::var_os("SYLLVA_DATA_DIR").ok_or("missing test library")?);
    let root = home
        .parent()
        .filter(|p| {
            p.is_absolute()
                && p.file_name().and_then(|n| n.to_str()).is_some_and(|name| name.starts_with("syllva-layout-validation-"))
        })
        .ok_or("test directories must be in a dedicated fixture root")?;
    if home != root.join("home") || data != root.join(data_dir) {
        return Err("test home and data must be private siblings");
    }
    if ![root, home.as_path(), data.as_path()].into_iter().all(private_dir) || !empty_dir(&data) {
        return Err("test library must be a fresh private native directory");
    }
    if !(match mode {
        Smoke::FirstRun => empty_dir(&home),
        Smoke::Reopen => own_deferral_fixture(&home),
    }) {
        return Err("test home must be empty or contain only the test Skip marker");
    }
    Ok(mode)
}

fn observe(window: &WebviewWindow, javascript: &str, expected: u32) -> Result<(), Option<u32>> {
    let deadline = Instant::now() + Duration::from_secs(35);
    let mut last = None;
    while Instant::now() < deadline {
        let (send, reply) = mpsc::channel();
        if window
            .eval_with_callback(javascript, move |value| {
                let _ = send.send(serde_json::from_str::<u32>(&value).ok());
            })
            .is_ok()
        {
            if let Ok(Some(value)) = reply.recv_timeout(Duration::from_secs(1)) {
                if value & expected == expected {
                    return Ok(());
                }
                last = Some(value);
            }
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    Err(last)
}

const FIRST_RUN: &str = r#"(() => {
  const q = id => document.getElementById(id);
  const visible = id => !!q(id) && !q(id).closest("[hidden]");
  return Number(visible("audio-setup-info") && q("audio-setup-info").textContent.includes("1.65 GB"))
    | (Number(q("audio-setup-info")?.textContent.includes("전송하지 않습니다") || false) << 1)
    | (Number(visible("audio-setup-install") && !q("audio-setup-install").disabled) << 2)
    | (Number(visible("audio-setup-skip") && !q("audio-setup-skip").disabled) << 3)
    | (Number(visible("library-section")) << 4)
    | (Number(q("audio-form")?.hidden === true) << 5)
    | (Number(!!q("audio-model-status")?.textContent) << 6)
    | (Number(!!q("audio-setup-status")?.textContent.includes("고정 모델을 준비할 수 없습니다")) << 7)
    | (Number(!!q("audio-setup-status")?.textContent.includes("확인 중입니다")) << 8)
    | (Number(typeof state !== "undefined" && Boolean(state.csrf)) << 9);
})()"#;

const AFTER_SKIP: &str = r#"(() => {
  const q = id => document.getElementById(id);
  return Number(q("audio-setup-status")?.textContent.includes("받지 않고 계속합니다") || false)
    | (Number(q("audio-setup-skip")?.hidden === true) << 1)
    | (Number(q("audio-form")?.hidden === true) << 2)
    | (Number(q("library-section")?.hidden === false) << 3)
    | (Number(q("audio-setup-install")?.hidden === false && !q("audio-setup-install").disabled) << 4)
    | (Number(typeof state !== "undefined" && Boolean(state.csrf)) << 5);
})()"#;

fn check(window: &WebviewWindow, mode: Smoke) -> Result<&'static str, String> {
    // Probe the real WKWebView DOM and its authenticated relay session.
    let expected_posts = match mode {
        Smoke::FirstRun => {
            observe(window, FIRST_RUN, 0x23f).map_err(|bits| format!("consent (DOM flags: {bits:?})"))?;
            if SETUP_POSTS.load(Ordering::Relaxed) != 0 {
                return Err("unexpected model action before consent".into());
            }
            window
                .eval("document.getElementById('audio-setup-skip').click()")
                .map_err(|_| "could not click Skip".to_owned())?;
            1
        }
        Smoke::Reopen => 0,
    };
    observe(window, AFTER_SKIP, 0x3f).map_err(|bits| format!("Skip result (DOM flags: {bits:?})"))?;
    // Verify a real read of a non-transcription feature; not just static HTML.
    // Return only a fixture boolean, never the session or response contents.
    window
        .eval(r#"void (async () => {
          const list = document.getElementById("library-section");
          const result = await api("GET", "/api/library/items");
          if (result.ok && Array.isArray(result.data.items) && result.data.items.length === 0
              && Array.isArray(result.data.courses) && result.data.courses.length === 0) {
            list.dataset.layoutQaRead = "ok";
          }
        })().catch(() => {});"#)
        .map_err(|_| "could not initiate test library read".to_owned())?;
    observe(
        window,
        r#"Number(document.getElementById("library-section")?.dataset.layoutQaRead === "ok")"#,
        1,
    )
    .map_err(|_| "authenticated library read did not complete".to_owned())?;
    if SETUP_POSTS.load(Ordering::Relaxed) != expected_posts {
        return Err("unexpected model action from the test window".into());
    }
    Ok(match mode {
        Smoke::FirstRun => "consent offered, only explicit Skip sent, authenticated library read passed",
        Smoke::Reopen => "Skip persisted with a new session, no model action, authenticated library read passed",
    })
}

pub fn probe(window: WebviewWindow, mode: Smoke) {
    std::thread::spawn(move || {
        let ledger = window.app_handle();
        match check(&window, mode) {
            Ok(result) => {
                println!("native WKWebView: {result}");
                ledger.exit(0);
            }
            Err(stage) => {
                eprintln!("native WKWebView did not verify first-run {stage}");
                ledger.exit(1);
            }
        }
    });
}
