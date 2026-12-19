//! Opt-in normally routed WKWebView smoke; never uses the production website data store.
use std::{os::unix::fs::PermissionsExt, path::PathBuf, sync::mpsc, time::{Duration, Instant}};
use tauri::{Manager, WebviewWindow};

pub fn preflight(identifier: &str) -> Result<(), &'static str> {
    if identifier != "app.syllva.desktop.layoutqa"
        || std::env::args_os().nth(1).and_then(|v| v.into_string().ok()).as_deref() != Some("--layout-gui-smoke")
        || std::env::var_os("SYLLVA_STT_MODEL_DIR").is_some()
    {
        return Err("expected the isolated validation app and explicit smoke entry");
    }
    let home = PathBuf::from(std::env::var_os("HOME").ok_or("missing test HOME")?);
    let data = PathBuf::from(std::env::var_os("SYLLVA_DATA_DIR").ok_or("missing test library")?);
    let root = home.parent().filter(|p| p.is_absolute() && p.file_name().and_then(|n| n.to_str())
        .is_some_and(|name| name.starts_with("syllva-layout-validation-")))
        .ok_or("test directories must be in a dedicated fixture root")?;
    if home != root.join("home") || data != root.join("data") {
        return Err("test home and data must be private siblings");
    }
    for path in [root, home.as_path(), data.as_path()] {
        let meta = std::fs::symlink_metadata(path).map_err(|_| "test directory missing")?;
        if !meta.is_dir() || meta.permissions().mode() & 0o077 != 0
            || path.canonicalize().ok().as_deref() != Some(path)
        {
            return Err("test directory is not a private native directory");
        }
    }
    if [home, data].iter().any(|path| {
        path.read_dir().map_or(true, |mut entries| entries.next().is_some())
    }) {
        return Err("test home and library must start empty");
    }
    Ok(())
}

fn observe(window: &WebviewWindow, javascript: &str) -> bool {
    let deadline = Instant::now() + Duration::from_secs(35);
    while Instant::now() < deadline {
        let (send, reply) = mpsc::channel();
        if window.eval_with_callback(javascript, move |value| {
            let _ = send.send(value == "true");
        }).is_ok() && reply.recv_timeout(Duration::from_secs(1)) == Ok(true) {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    false
}

pub fn probe(window: WebviewWindow) {
    std::thread::spawn(move || {
        // Read the real WKWebView DOM, not a synthetic receipt. The page must
        // have bootstrapped a real relay session to unlock the consent buttons.
        let offered = observe(&window, r#"(() => {
          const q = id => document.getElementById(id);
          const visible = id => !!q(id) && !q(id).closest("[hidden]");
          return visible("audio-setup-info") && q("audio-setup-info").textContent.includes("1.65 GB")
            && q("audio-setup-info").textContent.includes("전송하지 않습니다")
            && visible("audio-setup-install") && !q("audio-setup-install").disabled
            && visible("audio-setup-skip") && !q("audio-setup-skip").disabled
            && visible("library-section") && !visible("audio-form");
        })()"#);
        let ledger = window.app_handle();
        if offered && window.eval("document.getElementById('audio-setup-skip').click()").is_ok()
            && observe(&window, r#"(() => {
              const q = id => document.getElementById(id);
              return q("audio-setup-status")?.textContent.includes("받지 않고 계속합니다")
                && q("audio-setup-skip")?.hidden === true
                && q("audio-form")?.hidden === true && !q("library-section")?.hidden;
            })()"#)
        {
            println!("native WKWebView: fixed-model consent offered, explicit Skip applied, library visible");
            ledger.exit(0);
        } else {
            eprintln!("native WKWebView: first-run state did not satisfy the isolated check");
            ledger.exit(1);
        }
    });
}
