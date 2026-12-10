//! The only write trigger is a native menu selection and a native save dialog.

use rfd::{AsyncFileDialog, AsyncMessageDialog, MessageButtons, MessageDialogResult, MessageLevel};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use syllva_shell_proto::{relay::Jar, secret::ShellSecret};
use tauri::{AppHandle, Manager};

use crate::archive_http::Exchange;

pub const ID: &str = "save-archived-pdf";
static SAVING: AtomicBool = AtomicBool::new(false);

struct Release;
impl Drop for Release {
    fn drop(&mut self) {
        SAVING.store(false, Ordering::Release);
    }
}

pub fn start(app: &AppHandle, port: u16, key: &Arc<ShellSecret>, jar: &Arc<Mutex<Jar>>) {
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    if SAVING.swap(true, Ordering::AcqRel) {
        return;
    }
    let exchange = jar
        .lock()
        .ok()
        .and_then(|jar| Exchange::new(port, key.bytes(), &jar));
    tauri::async_runtime::spawn(async move {
        let _release = Release;
        let mut message = AsyncMessageDialog::new()
            .set_title("Syllva")
            .set_parent(&window);
        let Some((exchange, selection)) = tauri::async_runtime::spawn_blocking(move || {
            exchange.and_then(|request| request.selection().map(|sel| (request, sel)))
        })
        .await
        .ok()
        .flatten() else {
            message
                .set_description("자료 화면에서 ‘보관된 PDF 저장 준비’를 먼저 선택해 주세요.")
                .show()
                .await;
            return;
        };
        let title: String = selection
            .title
            .chars()
            .filter(|c| !c.is_control())
            .take(100)
            .collect();
        let confirmation = AsyncMessageDialog::new()
            .set_title("보관 PDF 저장")
            .set_parent(&window)
            .set_description(format!(
                "저장할 원본: {title} (버전 {})\n같은 이름의 기존 파일은 덮어쓰지 않습니다.",
                selection.version
            ))
            .set_buttons(MessageButtons::OkCancel)
            .show()
            .await;
        if confirmation != MessageDialogResult::Ok {
            return;
        }
        let suggested = format!("syllva-lecture-v{}.pdf", selection.version);
        let Some(destination) = AsyncFileDialog::new()
            .set_parent(&window)
            .set_title(format!("보관 PDF 저장 · {title} (v{})", selection.version))
            .add_filter("PDF", &["pdf"])
            .set_file_name(suggested)
            .save_file()
            .await
        else {
            return;
        };
        let path = destination.path().to_path_buf();
        let result =
            tauri::async_runtime::spawn_blocking(move || exchange.save(&selection, &path)).await;
        message = match result {
            Ok(Ok(())) => message.set_description("보관 PDF를 저장했습니다."),
            Ok(Err(error)) => message
                .set_level(MessageLevel::Warning)
                .set_description(error),
            Err(_) => message
                .set_level(MessageLevel::Warning)
                .set_description("PDF를 저장하지 못했습니다."),
        };
        message.show().await;
    });
}
