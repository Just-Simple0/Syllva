//! User-initiated native selection and one-way shutdown into offline reading.
use rfd::{AsyncFileDialog, AsyncMessageDialog, MessageButtons, MessageDialogResult, MessageLevel};
use std::{
    sync::{
        atomic::{AtomicBool, AtomicU8, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};
use syllva_shell_proto::relay::Jar;
use tauri::{
    menu::{Menu, MenuId, MenuItem, Submenu},
    webview::NewWindowResponse,
    AppHandle, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder, WindowEvent, Wry,
};

use crate::{
    archive_menu::native_dialog_when,
    core::Core,
    recovered_native::{self, Selection, SwitchError},
    recovered_ownership::Ownership,
    recovered_screen::{Screen, LABEL},
};

const OPEN: &str = "open-restored-library-readonly";
const CLOSE: &str = "close-restored-library-readonly";
const VISIBLE_NOTICE: &str = "복원한 폴더를 읽기 전용으로 열려면 현재 Syllva 창과 사용 중인 라이브러리를 닫습니다. 편집 중인 내용은 먼저 저장하세요. 기존 라이브러리를 바꾸거나 기본 위치를 변경하지 않습니다.\n\nCanvas 동기화나 편집 없이 저장된 내용만 확인합니다. 기본 라이브러리로 돌아가려면 읽기 전용 창을 닫고 Syllva를 직접 다시 여세요.";
const CONFIRM: &str = "기본 앱 닫고 열기";
const NORMAL: u8 = 0;
const PICKING: u8 = 1;
const TRANSITION: u8 = 2;
const OPENING: u8 = 3; // the normal process was reaped and its window destroyed
const VIEWER: u8 = 4;
const EXITING: u8 = 5;

fn reader_close_enabled(mode: u8) -> bool {
    matches!(mode, OPENING | VIEWER)
}

pub struct Controls {
    mode: AtomicU8,
    closing_main: AtomicBool,
    destroyed_main: AtomicBool,
    open: MenuItem<Wry>,
    close: MenuItem<Wry>,
    viewer: Ownership<Screen>,
}

pub fn install(app: &AppHandle, menu: &Menu<Wry>) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, OPEN, "복원본 읽기 전용으로 열기…", true, None::<&str>)?;
    let close = MenuItem::with_id(app, CLOSE, "읽기 전용 창 닫기", false, None::<&str>)?;
    menu.append(&Submenu::with_items(app, "복원본", true, &[&open, &close])?)?;
    app.manage(Arc::new(Controls {
        mode: AtomicU8::new(NORMAL),
        closing_main: AtomicBool::new(false),
        destroyed_main: AtomicBool::new(false),
        open,
        close,
        viewer: Ownership::default(),
    }));
    Ok(())
}

fn controls(app: &AppHandle) -> Option<Arc<Controls>> {
    app.try_state::<Arc<Controls>>()
        .map(|value| Arc::clone(&value))
}

pub fn normal_allowed(app: &AppHandle) -> bool {
    controls(app).is_none_or(|c| matches!(c.mode.load(Ordering::SeqCst), NORMAL | PICKING))
}

pub fn defer_exit(app: &AppHandle, code: Option<i32>) -> bool {
    let Some(c) = controls(app) else {
        return false;
    };
    if !matches!(c.mode.load(Ordering::SeqCst), TRANSITION | OPENING) {
        return false;
    }
    // Wry uses None for the automatic last-window exit. A programmatic
    // Quit/close has an explicit code; a user-closing the main window
    // before we intentionally destroy it also cancels the handoff.
    if code.is_some() || !c.closing_main.load(Ordering::SeqCst) {
        c.viewer.cancel();
    }
    true
}

pub fn screen(app: &AppHandle) -> Option<Arc<Screen>> {
    let c = controls(app)?;
    if c.mode.load(Ordering::SeqCst) != VIEWER {
        return None;
    }
    c.viewer.current()
}

pub fn close_screen(app: &AppHandle) {
    if let Some(c) = controls(app) {
        c.mode.store(EXITING, Ordering::SeqCst);
        // Cocoa termination can go directly to Exit. Startup workers
        // registered before spawn do not need the UI thread to unwind.
        if let Some(screen) = c.viewer.cancel_and_take() {
            screen.close();
        }
    }
}

pub fn window_event(window: &tauri::Window, event: &WindowEvent) {
    if let WindowEvent::Destroyed = event {
        if let Some(c) = controls(window.app_handle()) {
            if window.label() == "main" {
                c.destroyed_main.store(true, Ordering::SeqCst);
            } else if window.label() == LABEL && c.mode.load(Ordering::SeqCst) == VIEWER {
                // Normal window never restarts automatically at viewer close.
                window.app_handle().exit(0);
            }
        }
    }
}

fn front(window: &WebviewWindow) -> bool {
    window.is_visible().unwrap_or(false)
        && window.is_focused().unwrap_or(false)
        && !window.is_minimized().unwrap_or(true)
}

fn shell_work(app: &AppHandle) -> bool {
    crate::archive_menu::active()
        || crate::transcription_menu::active()
        || crate::backup_menu::active(app)
        || crate::gate::active()
}

fn refresh(app: &AppHandle, c: &Arc<Controls>) {
    let c = Arc::clone(c);
    let _ = app.run_on_main_thread(move || {
        let mode = c.mode.load(Ordering::SeqCst);
        let _ = c.open.set_enabled(mode == NORMAL);
        let _ = c.close.set_enabled(reader_close_enabled(mode));
        let _ = c.close.set_text(if mode == OPENING {
            "복원본 열기 취소"
        } else {
            "읽기 전용 창 닫기"
        });
    });
}

async fn inform(app: &AppHandle, code: &str) {
    let text = crate::recovered_screen::user_error(code);
    let _ = native_dialog_when(app, front, move |window| {
        AsyncMessageDialog::new()
            .set_title("복원본 읽기 전용 열기")
            .set_description(text)
            .set_level(MessageLevel::Warning)
            .set_parent(window)
            .show()
    })
    .await;
}

fn finish_exit(app: &AppHandle, c: &Controls) {
    c.mode.store(EXITING, Ordering::SeqCst);
    app.exit(0);
}

fn cancelled_exit(app: &AppHandle, c: &Controls) -> bool {
    if !c.viewer.cancelled() {
        return false;
    }
    finish_exit(app, c);
    true
}

async fn late_failure(app: &AppHandle, c: &Controls, code: &str) {
    if cancelled_exit(app, c) {
        return;
    }
    let text = format!("{}\n\n읽기 전용 열람을 시작하지 않았습니다. 기본 라이브러리로 돌아가려면 Syllva를 닫고 직접 다시 여세요.",
                       crate::recovered_screen::user_error(code));
    let owner = app.clone();
    let (send, mut recv) = tauri::async_runtime::channel(1);
    let _ = app.run_on_main_thread(move || {
        let dialog = AsyncMessageDialog::new()
            .set_title("복원본 열람을 시작하지 못했습니다")
            .set_level(MessageLevel::Warning)
            .set_description(text);
        let show = if let Some(main) = owner.get_webview_window("main") {
            dialog.set_parent(&main).show()
        } else {
            dialog.show()
        };
        let _ = send.try_send(show);
    });
    if let Some(future) = recv.recv().await {
        future.await;
    }
    finish_exit(app, c);
}

struct ResetPick(AppHandle, Arc<Controls>);
impl Drop for ResetPick {
    fn drop(&mut self) {
        let _ = self
            .1
            .mode
            .compare_exchange(PICKING, NORMAL, Ordering::SeqCst, Ordering::SeqCst);
        refresh(&self.0, &self.1);
    }
}

async fn remove_normal_window(app: &AppHandle, c: &Arc<Controls>, jar: &Arc<Mutex<Jar>>) -> bool {
    if let Ok(mut jar) = jar.lock() {
        jar.seal();
    } else {
        return false;
    }
    let owner = app.clone();
    let state = Arc::clone(c);
    let (send, mut recv) = tauri::async_runtime::channel(1);
    if app
        .run_on_main_thread(move || {
            state.closing_main.store(true, Ordering::SeqCst);
            let ok = owner
                .get_webview_window("main")
                .is_some_and(|window| window.destroy().is_ok())
                || state.destroyed_main.load(Ordering::SeqCst);
            let _ = send.try_send(ok);
        })
        .is_err()
        || recv.recv().await != Some(true)
    {
        return false;
    }
    let state = Arc::clone(c);
    tauri::async_runtime::spawn_blocking(move || {
        let until = Instant::now() + Duration::from_secs(3);
        while Instant::now() < until && state.mode.load(Ordering::SeqCst) == TRANSITION {
            if state.destroyed_main.load(Ordering::SeqCst) {
                return true;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        false
    })
    .await
    .unwrap_or(false)
}

enum Admission {
    Confirmed,
    Busy,
    NoWindow,
}

/// Native menu handlers and the freeze decision run on the same UI thread.
async fn admit(app: &AppHandle, c: &Arc<Controls>) -> Admission {
    let owner = app.clone();
    let state = Arc::clone(c);
    let (send, mut recv) = tauri::async_runtime::channel(1);
    if app
        .run_on_main_thread(move || {
            let verdict = if !owner.get_webview_window("main").as_ref().is_some_and(front)
                || state
                    .mode
                    .compare_exchange(PICKING, TRANSITION, Ordering::SeqCst, Ordering::SeqCst)
                    .is_err()
            {
                Admission::NoWindow
            } else if shell_work(&owner) {
                state.mode.store(NORMAL, Ordering::SeqCst);
                Admission::Busy
            } else {
                Admission::Confirmed
            };
            let _ = send.try_send(verdict);
        })
        .is_err()
    {
        return Admission::NoWindow;
    }
    recv.recv().await.unwrap_or(Admission::NoWindow)
}

async fn open(app: AppHandle, c: Arc<Controls>, jar: Arc<Mutex<Jar>>) {
    let _reset = ResetPick(app.clone(), Arc::clone(&c));
    if shell_work(&app) {
        inform(&app, "VIEW_BUSY").await;
        return;
    }
    let Some(Some(folder)) = native_dialog_when(&app, front, |window| {
        AsyncFileDialog::new()
            .set_parent(window)
            .set_title("읽을 복원본 폴더 선택")
            .pick_folder()
    })
    .await
    else {
        return;
    };
    let path = folder.path().to_path_buf();
    let Some(core) = app.try_state::<Arc<Core>>().map(|core| Arc::clone(&core)) else {
        return;
    };
    let preflight = Arc::clone(&core);
    let checked = match tauri::async_runtime::spawn_blocking(move || {
        recovered_native::check(&preflight, Selection::from_dialog(&path)?)
    })
    .await
    {
        Ok(Ok(candidate)) => candidate,
        Ok(Err(code)) => {
            inform(&app, &code).await;
            return;
        }
        Err(_) => {
            inform(&app, "VIEW_UNAVAILABLE").await;
            return;
        }
    };
    let confirmed = native_dialog_when(&app, front, |window| {
        AsyncMessageDialog::new()
            .set_parent(window)
            .set_title("복원본 읽기 전용 열기")
            .set_level(MessageLevel::Warning)
            .set_description(VISIBLE_NOTICE)
            .set_buttons(MessageButtons::OkCancelCustom(
                CONFIRM.into(),
                "취소".into(),
            ))
            .show()
    })
    .await;
    if !matches!(confirmed, Some(MessageDialogResult::Ok))
        && !matches!(confirmed, Some(MessageDialogResult::Custom(ref text)) if text == CONFIRM)
    {
        return;
    }
    match admit(&app, &c).await {
        Admission::Confirmed => refresh(&app, &c),
        Admission::Busy => {
            inform(&app, "VIEW_BUSY").await;
            return;
        }
        Admission::NoWindow => return,
    }
    let released = match tauri::async_runtime::spawn_blocking(move || checked.release(&core)).await
    {
        Ok(Ok(released)) => released,
        Ok(Err(SwitchError::Refused(code))) => {
            if cancelled_exit(&app, &c) {
                return;
            }
            c.mode.store(NORMAL, Ordering::SeqCst);
            inform(&app, &code).await;
            return;
        }
        Ok(Err(SwitchError::Closed(code))) => {
            let _ = remove_normal_window(&app, &c, &jar).await;
            late_failure(&app, &c, &code).await;
            return;
        }
        Ok(Err(SwitchError::Unconfirmed)) | Err(_) => {
            if let Ok(mut jar) = jar.lock() {
                jar.seal();
            }
            late_failure(&app, &c, "VIEW_UNAVAILABLE").await;
            return;
        }
    };
    if !remove_normal_window(&app, &c, &jar).await {
        drop(released);
        late_failure(&app, &c, "VIEW_UNAVAILABLE").await;
        return;
    }
    if c.viewer.cancelled() {
        drop(released);
        finish_exit(&app, &c);
        return;
    }
    // No reader cancellation is advertised or admitted until the
    // ordinary Core has actually released and its old window is gone.
    if c.mode
        .compare_exchange(TRANSITION, OPENING, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        drop(released);
        return;
    }
    refresh(&app, &c);
    let state = Arc::clone(&c);
    match tauri::async_runtime::spawn_blocking(move || {
        // Register before spawn. The guard remains held until any unannounced
        // child has closed/reaped or a ready Screen belongs to the Shell.
        let owner = state.viewer.begin().ok_or("VIEW_CANCELLED")?;
        let reader = released.start(|| state.viewer.cancelled())?;
        if owner.publish(Screen::new(reader)) {
            Ok::<(), String>(())
        } else {
            Err("VIEW_CANCELLED".into())
        }
    })
    .await
    {
        Ok(Ok(())) => {}
        Ok(Err(code)) => {
            late_failure(&app, &c, &code).await;
            return;
        }
        Err(_) => {
            late_failure(&app, &c, "VIEW_UNAVAILABLE").await;
            return;
        }
    }
    if cancelled_exit(&app, &c) {
        return;
    }
    let owner = app.clone();
    let state = Arc::clone(&c);
    let (send, mut recv) = tauri::async_runtime::channel(1);
    if app
        .run_on_main_thread(move || {
            let Some(viewer) = state.viewer.current() else {
                let _ = send.try_send(false);
                return;
            };
            if state
                .mode
                .compare_exchange(OPENING, VIEWER, Ordering::SeqCst, Ordering::SeqCst)
                .is_err()
            {
                let _ = send.try_send(false);
                return;
            }
            let url = viewer.url();
            let navigation = Arc::downgrade(&viewer);
            let opened = WebviewWindowBuilder::new(&owner, LABEL, WebviewUrl::CustomProtocol(url))
                .title("Syllva · 복원본 읽기 전용")
                .inner_size(960., 740.)
                .incognito(true)
                .devtools(false)
                .disable_drag_drop_handler()
                .on_download(|_, _| false)
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .on_navigation(move |url| {
                    navigation
                        .upgrade()
                        .is_some_and(|screen| screen.allow_navigation(url))
                })
                .build()
                .is_ok();
            let _ = send.try_send(opened);
        })
        .is_err()
        || recv.recv().await != Some(true)
    {
        late_failure(&app, &c, "VIEW_UNAVAILABLE").await;
    }
}

pub fn handle(app: &AppHandle, id: &MenuId, jar: &Arc<Mutex<Jar>>) -> bool {
    let Some(c) = controls(app) else {
        return false;
    };
    if id == CLOSE {
        if reader_close_enabled(c.mode.load(Ordering::SeqCst)) {
            app.exit(0);
        }
        return true;
    }
    if id != OPEN {
        return false;
    }
    if !app.get_webview_window("main").as_ref().is_some_and(front)
        || c.mode
            .compare_exchange(NORMAL, PICKING, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
    {
        return true;
    }
    refresh(app, &c);
    tauri::async_runtime::spawn(open(app.clone(), c, Arc::clone(jar)));
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancel_open_cannot_quit_the_ordinary_session_while_release_can_still_refuse() {
        // This same predicate controls both the menu appearance and handling
        // a menu event queued before a phase update. A busy/refused release
        // has only TRANSITION -> NORMAL and therefore cannot create Quit.
        for phase in [NORMAL, PICKING, TRANSITION, NORMAL, EXITING] {
            assert!(!reader_close_enabled(phase));
        }
        assert!(reader_close_enabled(OPENING)); // real Core reap + window destruction succeeded
        assert!(reader_close_enabled(VIEWER));
    }
}
