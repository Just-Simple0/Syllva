//! Syllva desktop shell (design §3.1, rev 5; implementation spec §2, §6, §13.6).

#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod archive_http;
mod archive_menu;
#[cfg(target_os = "macos")]
mod backup_menu;
#[cfg(target_os = "macos")]
mod native_backup;
#[cfg(target_os = "macos")]
mod recovered_menu;
#[cfg(target_os = "macos")]
mod recovered_native;
#[cfg(target_os = "macos")]
mod recovered_ownership;
#[cfg(target_os = "macos")]
mod recovered_pdf;
#[cfg(target_os = "macos")]
mod recovered_screen;
mod core;
mod gate;
#[cfg(all(feature = "fixed-macos-gui-smoke", target_os = "macos"))]
mod macos_layout_gui;
mod relay;
mod transcription_menu;
#[cfg(all(feature = "bundle-smoke", target_os = "macos", not(debug_assertions)))]
mod bundle_smoke;

use serde_json::{json, Value};
use std::sync::{Arc, Mutex};
use syllva_shell_proto::relay::Jar;
use syllva_shell_proto::secret::ShellSecret;
use tauri::menu::{Menu, MenuItem, Submenu};
use tauri::{Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, WindowEvent};

pub fn bootstrap_url(token: &str) -> String {
    if cfg!(windows) {
        format!("http://syllva.localhost/bootstrap#{token}")
    } else {
        format!("syllva://localhost/bootstrap#{token}")
    }
}

/// The window's session idled out (8 h) or was ended: get a fresh bootstrap token for this window and reload it.
/// (A Core that exits ends the whole app — see core.rs — so there is no Core restart path.)
fn recover_session(app: &tauri::AppHandle, core: &core::Core, label: &str) {
    let request = json!({"t": "session.bootstrap", "window_label": label});
    let Ok(reply) = core.request(request.as_object().cloned().unwrap_or_default()) else { return };
    let Some(token) = reply.get("bootstrap").and_then(Value::as_str) else { return };
    if let (Some(window), Ok(url)) = (app.get_webview_window(label), bootstrap_url(token).parse()) {
        let _ = window.navigate(url);
    }
}

fn main() {
    #[cfg(all(feature = "bundle-smoke", target_os = "macos", not(debug_assertions)))]
    if let Some(mode @ ("--bundle-smoke" | "--bundle-smoke-mlx")) =
        std::env::args_os().nth(1).as_deref().and_then(|s| s.to_str())
    {
        match bundle_smoke::run(mode == "--bundle-smoke-mlx") {
            Ok(()) => return,
            Err(error) => {
                eprintln!("bundle smoke: {error}");
                std::process::exit(1);
            }
        }
    }
    // The local packaging fixture is relay-only. Never create a WebView or
    // load the default desktop profile, even with an otherwise private HOME.
    if cfg!(all(feature = "local-candidate", target_os = "macos", not(debug_assertions))) {
        eprintln!("Local unsigned Syllva candidate: only the isolated relay smoke entry is available.");
        std::process::exit(78);
    }
    let context = tauri::generate_context!();
    #[cfg(all(feature = "fixed-macos-gui-smoke", target_os = "macos"))]
    let gui_smoke_mode = macos_layout_gui::preflight(&context.config().identifier).unwrap_or_else(|error| {
        eprintln!("macOS layout GUI smoke: {error}");
        std::process::exit(78);
    });
    let secret = Arc::new(ShellSecret::generate());
    let (core, bootstrap) = match core::Core::start(&secret) {
        Ok(started) => started,
        Err(message) => {
            rfd::MessageDialog::new().set_title("Syllva").set_description(message).show();
            std::process::exit(1);
        }
    };
    let core = Arc::new(core);
    let port = core.port;
    let fixed_model = core.fixed_speech_model;
    let jar: Arc<Mutex<Jar>> = Arc::new(Mutex::new(Jar::default()));
    let relay_secret = Arc::clone(&secret);
    let relay_jar = Arc::clone(&jar);
    let relay_core = Arc::clone(&core);
    let window_jar = Arc::clone(&jar);
    let window_core = Arc::clone(&core);
    let menu_secret = Arc::clone(&secret);
    let app = tauri::Builder::default()
        .menu(move |handle| {
            let menu = Menu::default(handle)?;
            let save = MenuItem::with_id(handle, archive_menu::ID, "보관 PDF 저장", true, None::<&str>)?;
            #[cfg(target_os = "macos")]
            {
                backup_menu::install(handle, &menu, &save)?;
                recovered_menu::install(handle, &menu)?;
            }
            #[cfg(not(target_os = "macos"))]
            menu.append(&Submenu::with_items(handle, "자료", true, &[&save])?)?;
            if fixed_model {
                let settings = MenuItem::with_id(handle, transcription_menu::MANAGE, "한국어 음성 모델 관리…", true, None::<&str>)?;
                menu.append(&Submenu::with_items(handle, "전사", true, &[&settings])?)?;
            } else {
                let model = MenuItem::with_id(handle, transcription_menu::CHOOSE, "로컬 모델 폴더 선택…", true, None::<&str>)?;
                let clear = MenuItem::with_id(handle, transcription_menu::CLEAR, "모델 설정 해제…", true, None::<&str>)?;
                menu.append(&Submenu::with_items(handle, "전사", true, &[&model, &clear])?)?;
            }
            Ok(menu)
        })
        .on_menu_event(move |app, event| {
            #[cfg(target_os = "macos")]
            if recovered_menu::handle(app, event.id(), &jar) || !recovered_menu::normal_allowed(app)
                || backup_menu::handle(app, event.id()) {
                return;
            }
            if event.id() == archive_menu::ID {
                archive_menu::start(app, port, &menu_secret, &jar);
            } else if fixed_model && event.id() == transcription_menu::MANAGE {
                if let Some(window) = app.get_webview_window("main") {
                    let _ = window.set_focus();
                    // Static navigation only: never grant confirmation or trigger a download.
                    let _ = window.eval("window.dispatchEvent(new Event('syllva-open-speech-settings'))");
                }
            } else if !fixed_model && (event.id() == transcription_menu::CHOOSE || event.id() == transcription_menu::CLEAR) {
                transcription_menu::start(app, port, menu_secret.bytes(), &jar, event.id() == transcription_menu::CLEAR);
            }
        })
        .manage(Arc::clone(&core))
        .manage(Arc::clone(&secret))
        .register_asynchronous_uri_scheme_protocol("syllva", move |ctx, request, responder| {
            #[cfg(all(feature = "fixed-macos-gui-smoke", target_os = "macos"))]
            if request.method() == tauri::http::Method::POST && request.uri().path() == "/api/speech-model/setup" {
                macos_layout_gui::record_setup_post();
            }
            // the window identity comes from Tauri (the webview that made the request), never from page content
            let label = ctx.webview_label().to_string();
            let app = ctx.app_handle().clone();
            #[cfg(target_os = "macos")]
            if label != "main" || !recovered_menu::normal_allowed(&app) {
                responder.respond(recovered_screen::denied());
                return;
            }
            let (secret, jar, core) = (Arc::clone(&relay_secret), Arc::clone(&relay_jar), Arc::clone(&relay_core));
            std::thread::spawn(move || {
                let relayed = relay::handle(port, secret.bytes(), &label, &jar, request);
                responder.respond(relayed.response);
                if relayed.session_lost {
                    #[cfg(target_os = "macos")]
                    if !recovered_menu::normal_allowed(&app) { return; }
                    recover_session(&app, &core, &label);
                }
            });
        })
        .on_window_event(move |window, event| {
            #[cfg(target_os = "macos")]
            recovered_menu::window_event(window, event);
            #[cfg(target_os = "macos")]
            if matches!(event, WindowEvent::Focused(true)) && window.label() == "main" {
                backup_menu::show_previous(window.app_handle());
            }
            if let WindowEvent::Destroyed = event {
                #[cfg(target_os = "macos")]
                if window.label() != "main" || !recovered_menu::normal_allowed(window.app_handle()) {
                    return;
                }
                let label = window.label().to_string();
                window_jar.lock().expect("jar lock").forget(&label); // the session id dies with the window
                let core = Arc::clone(&window_core);
                std::thread::spawn(move || {
                    // and the Core ends that session now instead of after 8 h idle (plan §7.3 R5)
                    let _ = core.request(json!({"t": "session.end", "window_label": label}).as_object().cloned().unwrap_or_default());
                });
            }
        })
        .invoke_handler(tauri::generate_handler![gate::confirm_gate]);
    #[cfg(target_os = "macos")]
    let app = app.register_asynchronous_uri_scheme_protocol(recovered_screen::SCHEME, move |ctx, request, responder| {
        let label = ctx.webview_label().to_owned();
        let Some(screen) = recovered_menu::screen(ctx.app_handle()).filter(|s| s.accepts(&label, &request)) else {
            responder.respond(recovered_screen::denied());
            return;
        };
        tauri::async_runtime::spawn_blocking(move || responder.respond(screen.respond(&label, &request)));
    });
    let app = app
        .setup(move |app| {
            let url = WebviewUrl::CustomProtocol(bootstrap_url(&bootstrap).parse()?);
            #[cfg(all(feature = "fixed-macos-gui-smoke", target_os = "macos"))]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);
            let window_builder = WebviewWindowBuilder::new(app, "main", url)
                .title("Syllva")
                .inner_size(1100.0, 760.0)
                .on_navigation(relay::allowed_navigation);
            #[cfg(all(feature = "fixed-macos-gui-smoke", target_os = "macos"))]
            {
                let window = window_builder.incognito(true).visible(false).build()?;
                macos_layout_gui::probe(window, gui_smoke_mode);
            }
            #[cfg(not(all(feature = "fixed-macos-gui-smoke", target_os = "macos")))]
            window_builder.build()?;
            Ok(())
        })
        .build(context)
        .expect("failed to build the Syllva shell");
    app.run(move |_app, event| {
        #[cfg(target_os = "macos")]
        if let RunEvent::ExitRequested { code, api, .. } = &event {
            if recovered_menu::defer_exit(_app, *code) { api.prevent_exit(); }
        }
        if let RunEvent::Exit = event {
            #[cfg(target_os = "macos")]
            recovered_menu::close_screen(_app);
            #[cfg(target_os = "macos")]
            if backup_menu::active(_app) {
                core.shutdown_during_portable_job();
                return;
            }
            core.shutdown();
        }
    });
}
