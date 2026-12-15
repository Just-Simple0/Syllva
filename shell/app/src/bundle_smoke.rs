//! Opt-in unsigned CI smoke. Use the release resolver, stdio protocol and real Shell relay.
use crate::{core::Core, relay, transcription_menu::Exchange};
use serde_json::{json, Value};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use syllva_shell_proto::{relay::Jar, secret::ShellSecret};
use tauri::http::Request;

fn scratch_data() -> Result<(), &'static str> {
    let data = std::env::var_os("SYLLVA_DATA_DIR").map(PathBuf::from).ok_or("test data root missing")?;
    let home = std::env::var_os("HOME").map(PathBuf::from).ok_or("test home missing")?;
    let root = home.parent().ok_or("test root missing")?;
    // The launcher makes one private root containing sibling home and data directories.
    for (path, name) in [(home.as_path(), "home"), (data.as_path(), "data")] {
        let meta = std::fs::symlink_metadata(path).map_err(|_| "test directory missing")?;
        if !root.is_absolute() || path != root.join(name) || !meta.is_dir()
            || meta.permissions().mode() & 0o077 != 0
            || path.read_dir().map_err(|_| "test directory unreadable")?.next().is_some()
        {
            return Err("test directory not private and empty");
        }
    }
    let root_meta = std::fs::symlink_metadata(root).map_err(|_| "test root unreadable")?;
    if !root_meta.is_dir() || root_meta.mode() & 0o077 != 0 || root.file_name()
        .and_then(|value| value.to_str()).is_none_or(|name| !name.starts_with("syllva-bundle-smoke-"))
        || std::env::var_os("SYLLVA_STT_MODEL_DIR").is_some()
    {
        return Err("expected isolated no-model environment");
    }
    Ok(())
}

pub fn run() -> Result<(), &'static str> {
    scratch_data()?;
    let exe = std::env::current_exe().map_err(|_| "missing shell location")?;
    let folder = exe.parent().ok_or("missing MacOS folder")?;
    if !exe.ends_with(Path::new("Syllva.app/Contents/MacOS/syllva-shell"))
        || !folder.join("syllva-core/syllva-core").is_file()
    {
        return Err("missing macOS sidecar layout");
    }
    let secret = ShellSecret::generate();
    let (core, bootstrap) = Core::start(&secret).map_err(|_| "release Core did not become ready")?;
    let checked = check_relay(&core, &secret, bootstrap);
    let graceful = core.smoke_shutdown();
    checked?;
    if !graceful {
        return Err("Core did not exit cleanly");
    }
    println!("unsigned release Shell: bundled Core ready, relay authenticated, model setup and clear verified, clean shutdown");
    Ok(())
}

fn check_relay(core: &Core, secret: &ShellSecret, bootstrap: String) -> Result<(), &'static str> {
    let jar = Mutex::new(Jar::default());
    let req = Request::post("syllva://localhost/api/session")
        .header("Origin", "syllva://localhost")
        .header("Content-Type", "application/json")
        .body(json!({"bootstrap": bootstrap}).to_string().into_bytes())
        .map_err(|_| "invalid session request")?;
    let response = relay::handle(core.port, secret.bytes(), "main", &jar, req).response;
    if response.status().as_u16() != 200 {
        return Err("session exchange rejected");
    }
    let exchanged: Value = serde_json::from_slice(response.body()).map_err(|_| "invalid session result")?;
    let csrf = exchanged["csrf"].as_str().filter(|value| !value.is_empty()).ok_or("missing session CSRF")?;
    let state = Request::get("syllva://localhost/api/transcription")
        .header("Origin", "syllva://localhost")
        .body(Vec::new())
        .map_err(|_| "invalid state request")?;
    let response = relay::handle(core.port, secret.bytes(), "main", &jar, state).response;
    let state: Value = serde_json::from_slice(response.body()).map_err(|_| "invalid transcription state")?;
    if response.status().as_u16() != 200 || state.get("enabled") != Some(&Value::Bool(false))
        || state.get("job_id") != Some(&Value::Null)
    {
        return Err("unexpected no-model state");
    }
    let start = Request::post("syllva://localhost/api/transcription")
        .header("Origin", "syllva://localhost")
        .header("X-Syllva-CSRF", csrf)
        .header("Content-Type", "application/octet-stream")
        .header("X-Syllva-Filename", "synthetic.m4a")
        .body(vec![0])
        .map_err(|_| "invalid no-model probe")?;
    let response = relay::handle(core.port, secret.bytes(), "main", &jar, start).response;
    let error: Value = serde_json::from_slice(response.body()).map_err(|_| "invalid no-model reply")?;
    if response.status().as_u16() != 503 || error["error"] != "STT_UNAVAILABLE" {
        return Err("no-model request was not explicitly refused");
    }
    let home = std::env::var_os("HOME").map(PathBuf::from).ok_or("test home missing")?;
    let synthetic = home.join("합성 모델");
    std::fs::create_dir(&synthetic).map_err(|_| "cannot create model fixture")?;
    for name in ["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"] {
        std::fs::write(synthetic.join(name), b"synthetic preflight fixture")
            .map_err(|_| "cannot create model fixture")?;
    }

    let forged = Request::post("syllva://localhost/api/desktop/transcription-model")
        .header("X-Syllva-Native-Transcription-Model", "1")
        .header("Content-Type", "application/json")
        .body(br#"{"path":null}"#.to_vec())
        .map_err(|_| "invalid renderer probe")?;
    if relay::handle(core.port, secret.bytes(), "main", &jar, forged).response.status().as_u16() != 403 {
        return Err("renderer forwarded native model authority");
    }

    let exchange = jar.lock().ok().and_then(|jar| Exchange::new(core.port, secret.bytes(), &jar))
        .ok_or("missing native model session")?;
    if exchange.model_state().as_deref() != Some("MODEL_NOT_SET") {
        return Err("unexpected fresh model preference");
    }
    let selected = synthetic.to_str().ok_or("test fixture path encoding")?;
    exchange.apply(Some(selected));
    if exchange.model_state().as_deref() != Some("SAVED_MODEL") {
        return Err("native selection did not apply");
    }
    exchange.apply(None);
    if exchange.model_state().as_deref() != Some("MODEL_NOT_SET") || !synthetic.join("model.bin").is_file() {
        return Err("native clear did not preserve the model files");
    }
    Ok(())
}
