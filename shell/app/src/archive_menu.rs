//! The only write trigger is a native menu selection and a native save dialog.

use rfd::{AsyncFileDialog, AsyncMessageDialog, MessageButtons, MessageDialogResult, MessageLevel};
use std::{
    future::Future,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
};
use syllva_shell_proto::{archive_copy::SaveOutcome, relay::Jar, secret::ShellSecret};
use tauri::{AppHandle, Manager, WebviewWindow};

use crate::archive_http::Exchange;

pub const ID: &str = "save-archived-pdf";
static SAVING: AtomicBool = AtomicBool::new(false);

#[cfg(target_os = "macos")]
pub(crate) fn active() -> bool {
    SAVING.load(Ordering::Acquire)
}

struct Release;
impl Drop for Release {
    fn drop(&mut self) {
        SAVING.store(false, Ordering::Release);
    }
}

/// rfd resolves the AppKit parent when creating the future, not on its first
/// poll. Acquire the live window and start the sheet on the UI thread, then
/// await its already-started future off-thread.
pub(crate) async fn native_dialog<T, F, D>(app: &AppHandle, open: F) -> Option<T>
where
    F: FnOnce(&WebviewWindow) -> D + Send + 'static,
    D: Future<Output = T> + Send + 'static,
{
    native_dialog_when(app, |_| true, open).await
}

pub(crate) async fn native_dialog_when<T, F, D>(app: &AppHandle, eligible: fn(&WebviewWindow) -> bool, open: F) -> Option<T>
where
    F: FnOnce(&WebviewWindow) -> D + Send + 'static,
    D: Future<Output = T> + Send + 'static,
{
    let (send, mut recv) = tauri::async_runtime::channel(1);
    let owner = app.clone();
    app.run_on_main_thread(move || {
        if let Some(window) = owner
            .get_webview_window("main")
            .filter(|w| w.is_visible().unwrap_or(false) && eligible(w))
        {
            let _ = send.try_send(open(&window));
        }
    })
    .ok()?;
    Some(recv.recv().await?.await)
}

async fn message(app: &AppHandle, description: &'static str, level: MessageLevel) {
    native_dialog(app, move |window| {
        AsyncMessageDialog::new()
            .set_parent(window)
            .set_title("Syllva")
            .set_level(level)
            .set_description(description)
            .show()
    })
    .await;
}

pub fn start(app: &AppHandle, port: u16, key: &Arc<ShellSecret>, jar: &Arc<Mutex<Jar>>) {
    if app.get_webview_window("main").is_none() || SAVING.swap(true, Ordering::AcqRel) {
        return;
    }
    let exchange = jar
        .lock()
        .ok()
        .and_then(|jar| Exchange::new(port, key.bytes(), &jar));
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let _release = Release;
        let Some((exchange, selection)) = tauri::async_runtime::spawn_blocking(move || {
            exchange.and_then(|request| request.selection().map(|sel| (request, sel)))
        })
        .await
        .ok()
        .flatten() else {
            message(
                &app,
                "자료 화면에서 ‘보관된 PDF 저장 준비’를 먼저 선택해 주세요.",
                MessageLevel::Info,
            )
            .await;
            return;
        };
        let title: String = selection
            .title
            .chars()
            .filter(|c| !c.is_control())
            .take(100)
            .collect();
        let version = selection.version;
        let note = format!(
            "저장할 원본: {title} (버전 {version})\n같은 이름의 기존 파일은 덮어쓰지 않습니다."
        );
        let confirmation = native_dialog(&app, move |window| {
            AsyncMessageDialog::new()
                .set_parent(window)
                .set_title("보관 PDF 저장")
                .set_description(note)
                .set_buttons(MessageButtons::OkCancel)
                .show()
        })
        .await;
        if confirmation != Some(MessageDialogResult::Ok) {
            return;
        }
        let Some(Some(destination)) = native_dialog(&app, move |window| {
            AsyncFileDialog::new()
                .set_parent(window)
                .set_title("보관 PDF 저장")
                .add_filter("PDF", &["pdf"])
                .set_file_name(format!("syllva-lecture-v{version}.pdf"))
                .save_file()
        })
        .await
        else {
            return;
        };
        let path = destination.path().to_path_buf();
        let result =
            tauri::async_runtime::spawn_blocking(move || exchange.save(&selection, &path)).await;
        let (text, level) = match result {
            Ok(Ok(SaveOutcome::Saved)) => ("보관 PDF를 저장했습니다.", MessageLevel::Info),
            Ok(Ok(SaveOutcome::DirectorySyncUnconfirmed)) => (
                "PDF 사본을 만들었지만 선택한 위치나 디스크 동기화를 확인하지 못했습니다.",
                MessageLevel::Warning,
            ),
            Ok(Err(error)) => (error, MessageLevel::Warning),
            Err(_) => ("PDF를 저장하지 못했습니다.", MessageLevel::Warning),
        };
        message(&app, text, level).await;
    });
}
