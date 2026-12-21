//! macOS main-window sheets only. Never registered as an invoke command.
use crate::{
    archive_menu::native_dialog_when,
    core::Core,
    native_backup::{self, Outcome},
};
use rfd::{AsyncFileDialog, AsyncMessageDialog, MessageButtons, MessageDialogResult, MessageLevel};
use serde_json::Value;
use std::future::Future;
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};
use tauri::{
    menu::{Menu, MenuItem, Submenu},
    AppHandle, Manager, WebviewWindow, Wry,
};

pub const SAVE: &str = "backup-local-library";
pub const CANCEL: &str = "cancel-local-library-backup";
const TITLE: &str = "학습 라이브러리 백업";
const LABEL: &str = "학습 라이브러리 백업…";
const UNREAD: &str = "마지막 백업 결과 확인…";
const NOTICE: &str = "과목 자료 원본, 전사문, 노트와 풀이 기록을 암호화하지 않고 저장합니다. 이 파일을 가진 사람은 내용을 읽을 수 있습니다. Canvas 로그인 정보와 음성 모델은 포함되지 않습니다.\n\n공유·클라우드 동기화가 꺼진 로컬 폴더에 새 파일을 선택하세요. Syllva는 업로드하거나 기존 파일을 덮어쓰지 않습니다. 다른 프로그램의 동기화까지 막을 수는 없습니다. 도중에 앱이 종료되면 파일이 이미 만들어졌을 수 있으니 먼저 저장 위치를 확인하세요.";
const CONSENT: &str = "저장 위치 선택";
struct Controls {
    save: MenuItem<Wry>,
    cancel: MenuItem<Wry>,
    job: Mutex<Option<Arc<AtomicBool>>>,
    receipt: Mutex<Receipt>,
}
pub fn install(app: &AppHandle, menu: &Menu<Wry>, pdf: &MenuItem<Wry>) -> tauri::Result<()> {
    let save = MenuItem::with_id(app, SAVE, LABEL, true, None::<&str>)?;
    let cancel = MenuItem::with_id(app, CANCEL, "진행 중인 백업 취소", false, None::<&str>)?;
    menu.append(&Submenu::with_items(
        app,
        "자료",
        true,
        &[pdf, &save, &cancel],
    )?)?;
    app.manage(Arc::new(Controls {
        save,
        cancel,
        job: Mutex::new(None),
        receipt: Mutex::new(Receipt::default()),
    }));
    Ok(())
}
fn front(window: &WebviewWindow) -> bool {
    window.is_visible().unwrap_or(false)
        && !window.is_minimized().unwrap_or(true)
        && window.is_focused().unwrap_or(false)
}
/// A dismiss/hidden parent at either sheet, or a lost foreground window after
/// the save panel, has no authority to start a job.
async fn approved_file<T, C, P, F, A, B>(consent: C, choose: P, active: A) -> Option<T>
where
    C: Future<Output = Option<MessageDialogResult>>,
    P: FnOnce() -> F,
    F: Future<Output = Option<Option<T>>>,
    A: FnOnce() -> B,
    B: Future<Output = bool>,
{
    if consent.await != Some(MessageDialogResult::Custom(CONSENT.into())) {
        return None;
    }
    let file = choose().await??;
    active().await.then_some(file)
}

/// Path-free and in memory. A hidden/dismissed sheet is not a delivery receipt.
#[derive(Default)]
struct Receipt {
    pending: Option<Outcome>,
    presenting: bool,
}
impl Receipt {
    fn presentation(&mut self, front: bool) -> Option<Outcome> {
        if !front || self.presenting {
            return None;
        }
        let result = self.pending?;
        self.presenting = true;
        Some(result)
    }
    fn finish(&mut self, acknowledged: bool) {
        self.presenting = false;
        if acknowledged {
            self.pending = None;
        }
    }
}
impl Controls {
    fn unread(&self) -> bool {
        self.receipt.lock().map_or(true, |r| r.pending.is_some())
    }
}
/// Focus/menu retries presentation only; this path never calls the Core.
pub fn show_previous(app: &AppHandle) {
    let Some(state) = app.try_state::<Arc<Controls>>() else {
        return;
    };
    let controls = Arc::clone(state.inner());
    let foreground = app.get_webview_window("main").as_ref().is_some_and(front);
    let Some(result) = controls
        .receipt
        .lock()
        .ok()
        .and_then(|mut r| r.presentation(foreground))
    else {
        return;
    };
    let owner = app.clone();
    tauri::async_runtime::spawn(async move {
        let answer = native_dialog_when(&owner, front, move |window| {
            AsyncMessageDialog::new()
                .set_parent(window)
                .set_title(TITLE)
                .set_level(if matches!(result, Outcome::Saved | Outcome::Cancelled) {
                    MessageLevel::Info
                } else {
                    MessageLevel::Warning
                })
                .set_description(result.message())
                .show()
        })
        .await;
        let acknowledged = answer == Some(MessageDialogResult::Ok);
        if let Ok(mut r) = controls.receipt.lock() {
            r.finish(acknowledged);
        }
        let _ = controls
            .save
            .set_text(if acknowledged { LABEL } else { UNREAD });
    });
}

struct Reset(Arc<Controls>);
impl Drop for Reset {
    fn drop(&mut self) {
        if let Ok(mut slot) = self.0.job.lock() {
            *slot = None;
        }
        let _ = self.0.cancel.set_enabled(false);
        let _ = self
            .0
            .save
            .set_text(if self.0.unread() { UNREAD } else { LABEL });
        let _ = self.0.save.set_enabled(true);
    }
}
pub fn active(app: &AppHandle) -> bool {
    app.try_state::<Arc<Controls>>()
        .is_some_and(|menu| menu.job.lock().is_ok_and(|slot| slot.is_some()))
}
pub fn handle(app: &AppHandle, cancel: bool) {
    if !app.get_webview_window("main").as_ref().is_some_and(front) {
        return;
    }
    let controls = Arc::clone(app.state::<Arc<Controls>>().inner());
    if !cancel && controls.unread() {
        show_previous(app);
        return;
    }
    let signal = {
        let Ok(mut slot) = controls.job.lock() else {
            return;
        };
        if cancel {
            if let Some(job) = slot.as_ref() {
                job.store(true, Ordering::Release);
            }
            return;
        }
        if slot.is_some() || controls.unread() {
            return;
        }
        let signal = Arc::new(AtomicBool::new(false));
        *slot = Some(Arc::clone(&signal));
        signal
    };
    let _ = controls.save.set_enabled(false);
    let core = Arc::clone(app.state::<Arc<Core>>().inner());
    let owner = app.clone();
    tauri::async_runtime::spawn(async move {
        let _reset = Reset(Arc::clone(&controls));
        let Some(file) = approved_file(
            native_dialog_when(&owner, front, |window| {
                AsyncMessageDialog::new()
                    .set_parent(window)
                    .set_title(TITLE)
                    .set_level(MessageLevel::Warning)
                    .set_description(NOTICE)
                    .set_buttons(MessageButtons::OkCancelCustom(
                        CONSENT.into(),
                        "취소".into(),
                    ))
                    .show()
            }),
            || {
                native_dialog_when(&owner, front, |window| {
                    AsyncFileDialog::new()
                        .set_parent(window)
                        .set_title("새 라이브러리 백업 파일 저장")
                        .set_file_name("Syllva-library.syllvabackup")
                        .add_filter("Syllva 백업", &["syllvabackup"])
                        .save_file()
                })
            },
            || async {
                native_dialog_when(&owner, front, |_| std::future::ready(()))
                    .await
                    .is_some()
            },
        )
        .await
        else {
            return;
        };
        let note = Arc::clone(&controls);
        let path = file.path().to_path_buf();
        let result = tauri::async_runtime::spawn_blocking(move || {
            let target = match native_backup::target(path) {
                Ok(target) => target,
                Err(reason) => return reason,
            };
            let _ = controls.save.set_text("라이브러리 백업 중…");
            let _ = controls.cancel.set_enabled(true);
            let mut shown_cancel = false;
            native_backup::run(
                target,
                |request| {
                    let Value::Object(map) = request else {
                        return None;
                    };
                    core.request(map).ok().map(Value::Object)
                },
                || {
                    std::thread::sleep(Duration::from_millis(500));
                    let cancel = signal.load(Ordering::Acquire);
                    if cancel && !shown_cancel {
                        shown_cancel = true;
                        let _ = controls.cancel.set_enabled(false);
                        let _ = controls.save.set_text("백업 취소 요청됨…");
                    }
                    cancel
                },
            )
        })
        .await
        .unwrap_or(Outcome::Uncertain);
        if let Ok(mut receipt) = note.receipt.lock() {
            receipt.pending = Some(result);
        }
        drop(_reset);
        show_previous(&owner);
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::future::ready;

    #[test]
    fn hide_then_reopen_delivers_the_terminal_result_once_without_restarting() {
        for terminal in [Outcome::Saved, Outcome::Uncertain] {
            let mut receipt = Receipt {
                pending: Some(terminal),
                presenting: false,
            };
            assert_eq!(receipt.presentation(false), None); // hidden at completion: keep receipt
            assert_eq!(receipt.pending, Some(terminal)); // menu intent is show, not export
            assert_eq!(receipt.presentation(true), Some(terminal));
            assert_eq!(receipt.presentation(true), None); // focus and menu concurrently
            receipt.finish(false); // window hid before acknowledging the sheet
            assert_eq!(receipt.presentation(true), Some(terminal));
            receipt.finish(true);
            assert_eq!(receipt.presentation(true), None); // no duplicate sheet or new export
            assert!(receipt.pending.is_none());
        }
    }

    #[test]
    fn only_explicit_consent_then_selection_with_a_live_front_window_advances() {
        for consent in [
            None,
            Some(MessageDialogResult::Cancel),
            Some(MessageDialogResult::Ok),
            Some(MessageDialogResult::Custom("취소".into())),
            Some(MessageDialogResult::Custom(CONSENT.into())),
        ] {
            for picker in [None, Some(None), Some(Some(1))] {
                for front in [false, true] {
                    let picked = Cell::new(false);
                    let checked = Cell::new(false);
                    let grants = consent == Some(MessageDialogResult::Custom(CONSENT.into()));
                    let file = tauri::async_runtime::block_on(approved_file(
                        ready(consent.clone()),
                        || {
                            picked.set(true);
                            ready(picker)
                        },
                        || {
                            checked.set(true);
                            ready(front)
                        },
                    ));
                    assert_eq!(picked.get(), grants);
                    assert_eq!(checked.get(), grants && picker == Some(Some(1)));
                    assert_eq!(file.is_some(), grants && picker == Some(Some(1)) && front);
                }
            }
        }
    }
}
