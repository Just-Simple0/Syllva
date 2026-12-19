//! Opt-in unsigned CI smoke. Use the release resolver, stdio protocol and real Shell relay.
use crate::{core::Core, relay, transcription_menu::Exchange};
use serde_json::{json, Value};
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use syllva_shell_proto::{relay::Jar, secret::ShellSecret};
use tauri::http::Request;

pub(crate) fn scratch_data() -> Result<(), &'static str> {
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

pub fn run(mlx: bool) -> Result<(), &'static str> {
    scratch_data()?;
    let exe = std::env::current_exe().map_err(|_| "missing shell location")?;
    let folder = exe.parent().ok_or("missing MacOS folder")?;
    if !exe.ends_with(Path::new("Syllva.app/Contents/MacOS/syllva-shell"))
        || !folder.join("syllva-core/syllva-core").is_file()
    {
        return Err("missing macOS sidecar layout");
    }
    if mlx {
        // Only the opt-in smoke launcher writes this staging directory. The real
        // user's HOME/library must never be opened or populated by a smoke run.
        let home = PathBuf::from(std::env::var_os("HOME").ok_or("test home missing")?);
        let root = home.parent().ok_or("test root missing")?;
        let runtime = home.join("Library/Application Support/Syllva Runtime");
        std::fs::create_dir_all(runtime.parent().ok_or("no application support")?)
            .map_err(|_| "cannot create scratch application support")?;
        // In the empty fixture, test the exact first-run path. Never start a
        // download in the shipped smoke: the later fixture is staged offline.
        run_core(Mode::FirstRun)?;
        std::fs::create_dir_all(&runtime).map_err(|_| "cannot create test runtime")?;
        std::fs::rename(root.join("staged-models"), runtime.join("speech-models"))
            .map_err(|_| "missing staged test model")?;
    }
    run_core(if mlx { Mode::Fixed } else { Mode::Legacy })?;
    if mlx {
        println!("unsigned release Shell: fixed MLX settings, offline GPU preview and confirmed removal preserving draft, clean shutdown");
    } else {
        println!("unsigned release Shell: bundled Core ready, relay authenticated, model setup and clear verified, clean shutdown");
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum Mode { Legacy, FirstRun, Fixed }

fn run_core(mode: Mode) -> Result<(), &'static str> {
    let secret = ShellSecret::generate();
    let (core, bootstrap) = Core::start(&secret).map_err(|_| "release Core did not become ready")?;
    let checked = if core.fixed_speech_model == matches!(mode, Mode::FirstRun | Mode::Fixed) {
        check_relay(&core, &secret, bootstrap, mode)
    } else { Err("release menu capability does not match bundled Core") };
    let graceful = core.smoke_shutdown();
    checked?;
    if !graceful {
        return Err("Core did not exit cleanly");
    }
    Ok(())
}

fn check_relay(core: &Core, secret: &ShellSecret, bootstrap: String, mode: Mode) -> Result<(), &'static str> {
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
    match mode {
        Mode::FirstRun => return check_first_run(core, secret, &jar, csrf),
        Mode::Fixed => return check_mlx(core, secret, &jar, csrf),
        Mode::Legacy => {}
    }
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

fn check_first_run(core: &Core, secret: &ShellSecret, jar: &Mutex<Jar>, csrf: &str) -> Result<(), &'static str> {
    use std::time::{Duration, Instant};
    let status = |wanted: &str| -> Result<Value, &'static str> {
        let until = Instant::now() + Duration::from_secs(60);
        loop {
            let req = Request::get("syllva://localhost/api/transcription")
                .header("Origin", "syllva://localhost").body(Vec::new()).map_err(|_| "invalid setup status")?;
            let res = relay::handle(core.port, secret.bytes(), "main", jar, req).response;
            let value: Value = serde_json::from_slice(res.body()).map_err(|_| "invalid setup reply")?;
            if res.status().as_u16() != 200 || value["enabled"] != false || !value["job_id"].is_null() {
                return Err("unexpected first-run availability");
            }
            let setup = &value["model_setup"];
            if setup["state"].as_str() == Some(wanted) && setup["received_bytes"] == 0
                && setup["total_bytes"] == 1_650_679_458_u64 {
                return Ok(setup.clone());
            }
            if !matches!(setup["state"].as_str(), Some("CHECKING" | "DEFERRING")) || Instant::now() >= until {
                return Err("first-run setup state did not converge");
            }
            std::thread::sleep(Duration::from_millis(100));
        }
    };
    let missing = status("MISSING")?;
    let req = Request::post("syllva://localhost/api/speech-model/setup")
        .header("Origin", "syllva://localhost").header("X-Syllva-CSRF", csrf)
        .header("Content-Type", "application/json")
        .body(json!({"action":"skip", "version":missing["version"]}).to_string().into_bytes())
        .map_err(|_| "invalid setup skip request")?;
    let res = relay::handle(core.port, secret.bytes(), "main", jar, req).response;
    if res.status().as_u16() != 202 { return Err("first-run skip not accepted"); }
    status("DEFERRED")?;
    let req = Request::get("syllva://localhost/api/library/items").header("Origin", "syllva://localhost")
        .body(Vec::new()).map_err(|_| "invalid library request")?;
    if relay::handle(core.port, secret.bytes(), "main", jar, req).response.status().as_u16() != 200 {
        return Err("library gated by deferred transcription");
    }
    Ok(())
}

fn check_mlx(core: &Core, secret: &ShellSecret, jar: &Mutex<Jar>, csrf: &str) -> Result<(), &'static str> {
    use std::time::{Duration, Instant};
    let get = |uri: &str| -> Result<Value, &'static str> {
        let req = Request::get(uri)
            .header("Origin", "syllva://localhost")
            .body(Vec::new()).map_err(|_| "invalid smoke status request")?;
        let res = relay::handle(core.port, secret.bytes(), "main", jar, req).response;
        if res.status().as_u16() != 200 { return Err("smoke status unavailable"); }
        serde_json::from_slice(res.body()).map_err(|_| "invalid smoke status")
    };
    let base = "syllva://localhost/api/transcription";
    let deadline = Instant::now() + Duration::from_secs(180);
    loop {
        let state = get(base)?;
        match state["model_state"].as_str() {
            Some("FIXED_MODEL_READY") if state["enabled"] == true && state["job_id"].is_null() => break,
            Some("FIXED_MODEL_CHECKING") if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(100)),
            _ => return Err("fixed MLX model not ready"),
        }
    }
    let home = PathBuf::from(std::env::var_os("HOME").ok_or("test home missing")?);
    let audio = home.parent().ok_or("test root missing")?.join("fixture.wav");
    let metadata = std::fs::symlink_metadata(&audio).map_err(|_| "test audio missing")?;
    if !metadata.is_file() || !(45..=4 * 1024 * 1024).contains(&metadata.len()) {
        return Err("expected a short test waveform");
    }
    let body = std::fs::read(audio).map_err(|_| "cannot read test waveform")?;
    let request = Request::post(format!("{base}?language=ko&bytes={}", body.len()))
        .header("Origin", "syllva://localhost").header("X-Syllva-CSRF", csrf)
        .header("Content-Type", "application/octet-stream").header("X-Syllva-Filename", "synthetic.wav")
        .body(body).map_err(|_| "invalid speech probe")?;
    let reply = relay::handle(core.port, secret.bytes(), "main", jar, request).response;
    if reply.status().as_u16() != 202 { return Err("fixed MLX admission failed"); }
    let value: Value = serde_json::from_slice(reply.body()).map_err(|_| "bad admission reply")?;
    let id = value["job_id"].as_str().filter(|id| !id.is_empty() && id.bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')).ok_or("missing test job")?;
    loop {
        let status = get(&format!("{base}/{id}"))?;
        match status["state"].as_str() {
            Some("RUNNING" | "UPLOADING") if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(250)),
            Some("READY") => {
                let preview = status["preview"].as_str().ok_or("preview missing")?;
                let valid = preview.lines().all(|line| {
                    let b = line.as_bytes();
                    b.len() > 11 && b[0] == b'[' && b[3] == b':' && b[6] == b':' && b[9..11] == *b"] "
                        && [1,2,4,5,7,8].iter().all(|i| b[*i].is_ascii_digit())
                        && !line[11..].trim().is_empty()
                });
                if !valid || preview.is_empty() { return Err("preview lacks timestamped speech"); }
                let state = get(base)?;
                let version = &state["model_setup"]["version"];
                let submit = |payload: Value| -> Result<u16, &'static str> {
                    let req = Request::post("syllva://localhost/api/speech-model/setup")
                        .header("Origin", "syllva://localhost").header("X-Syllva-CSRF", csrf)
                        .header("Content-Type", "application/json").body(payload.to_string().into_bytes())
                        .map_err(|_| "invalid model removal request")?;
                    Ok(relay::handle(core.port, secret.bytes(), "main", jar, req).response.status().as_u16())
                };
                if submit(json!({"action":"remove","version":version}))? != 400
                    || submit(json!({"action":"remove","version":version,"confirmed":true}))? != 202 {
                    return Err("explicit model removal confirmation failed");
                }
                let until = Instant::now() + Duration::from_secs(90);
                loop {
                    let next = get(base)?;
                    match next["model_setup"]["state"].as_str() {
                        Some("DEFERRED") if next["enabled"] == false && next["job_id"] == id => break,
                        Some("CHECKING" | "REMOVING") if Instant::now() < until => std::thread::sleep(Duration::from_millis(100)),
                        _ => return Err("confirmed removal did not converge"),
                    }
                }
                if get(&format!("{base}/{id}"))? != status {
                    return Err("completed preview changed on removal");
                }
                get("syllva://localhost/api/library/items")?;
                return Ok(());
            }
            _ => return Err("bundled GPU speech probe did not produce a preview"),
        }
    }
}
