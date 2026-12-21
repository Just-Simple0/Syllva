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
    menu::{Menu, MenuId, MenuItem, Submenu},
    AppHandle, Manager, WebviewWindow, Wry,
};

const SAVE: &str = "backup-local-library";
const CANCEL: &str = "cancel-local-library-backup";
const RESULT: &str = "show-local-library-backup-result";
const TITLE: &str = "학습 라이브러리 백업";
const LABEL: &str = "학습 라이브러리 백업…";
const NOTICE: &str = "과목 자료 원본, 전사문, 노트와 풀이 기록을 암호화하지 않고 저장합니다. 이 파일을 가진 사람은 내용을 읽을 수 있습니다. Canvas 로그인 정보와 음성 모델은 포함되지 않습니다.\n\n공유·클라우드 동기화가 꺼진 로컬 폴더에 새 파일을 선택하세요. Syllva는 업로드하거나 기존 파일을 덮어쓰지 않습니다. 다른 프로그램의 동기화까지 막을 수는 없습니다. 도중에 앱이 종료되면 파일이 이미 만들어졌을 수 있으니 먼저 저장 위치를 확인하세요.";
const CONSENT: &str = "저장 위치 선택";
struct Controls {
    save: MenuItem<Wry>,
    cancel: MenuItem<Wry>,
    result: MenuItem<Wry>,
    state: Mutex<State>,
}

#[derive(Default)]
struct State {
    job: Job,
    receipt: Receipt,
}

#[derive(Default)]
enum Job {
    #[default]
    Idle,
    Choosing,
    Starting,
    Running(Arc<AtomicBool>),
}

impl State {
    fn begin(&mut self, foreground: bool) -> bool {
        if !foreground || !matches!(self.job, Job::Idle) || self.receipt.pending.is_some() {
            return false;
        }
        self.job = Job::Choosing;
        true
    }

    /// Cancels only an accepted job. No window, dialog, or destination is needed.
    fn request_cancel(&self) -> bool {
        match &self.job {
            Job::Running(signal) => !signal.swap(true, Ordering::AcqRel),
            _ => false,
        }
    }

    fn menu(&self) -> (&'static str, bool, bool, bool) {
        let unread = self.receipt.pending.is_some();
        match &self.job {
            Job::Idle => (LABEL, !unread, false, unread),
            Job::Choosing => (LABEL, false, false, false),
            Job::Starting => ("라이브러리 백업 중…", false, false, false),
            Job::Running(signal) if signal.load(Ordering::Acquire) => {
                ("백업 취소 요청됨…", false, false, false)
            }
            Job::Running(_) => ("라이브러리 백업 중…", false, true, false),
        }
    }
}

pub fn install(app: &AppHandle, menu: &Menu<Wry>, pdf: &MenuItem<Wry>) -> tauri::Result<()> {
    let save = MenuItem::with_id(app, SAVE, LABEL, true, None::<&str>)?;
    let cancel = MenuItem::with_id(app, CANCEL, "진행 중인 백업 취소", false, None::<&str>)?;
    let result = MenuItem::with_id(app, RESULT, "마지막 백업 결과 확인…", false, None::<&str>)?;
    menu.append(&Submenu::with_items(
        app,
        "자료",
        true,
        &[pdf, &save, &cancel, &result],
    )?)?;
    app.manage(Arc::new(Controls {
        save,
        cancel,
        result,
        state: Mutex::new(State::default()),
    }));
    Ok(())
}

fn foreground(visible: bool, minimized: bool, focused: bool) -> bool {
    visible && !minimized && focused
}

fn front(window: &WebviewWindow) -> bool {
    foreground(
        window.is_visible().unwrap_or(false),
        window.is_minimized().unwrap_or(true),
        window.is_focused().unwrap_or(false),
    )
}

/// Look up state on the UI thread rather than queuing stale enable/label updates.
fn refresh_menu(app: &AppHandle) {
    let owner = app.clone();
    let _ = app.run_on_main_thread(move || {
        let Some(controls) = owner.try_state::<Arc<Controls>>() else {
            return;
        };
        let Ok((label, can_save, can_cancel, can_read)) = controls.state.lock().map(|s| s.menu())
        else {
            return;
        };
        let _ = controls.save.set_text(label);
        let _ = controls.save.set_enabled(can_save);
        let _ = controls.cancel.set_enabled(can_cancel);
        let _ = controls.result.set_enabled(can_read);
    });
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

#[derive(Clone, Copy)]
enum ReceiptTrigger {
    Foreground,
    ExplicitMenu,
}

#[derive(Debug, PartialEq, Eq)]
enum ReceiptAction {
    None,
    Reveal,
    Present(Outcome),
}

impl Receipt {
    fn action(&mut self, trigger: ReceiptTrigger, foreground: bool) -> ReceiptAction {
        let Some(result) = self.pending else {
            return ReceiptAction::None;
        };
        if !foreground {
            return match trigger {
                ReceiptTrigger::Foreground => ReceiptAction::None,
                ReceiptTrigger::ExplicitMenu => ReceiptAction::Reveal,
            };
        }
        if self.presenting {
            return ReceiptAction::None;
        }
        self.presenting = true;
        ReceiptAction::Present(result)
    }

    fn finish(&mut self, acknowledged: bool) {
        self.presenting = false;
        if acknowledged {
            self.pending = None;
        }
    }
}

/// Foreground changes can show a receipt, but never bring a window forward.
pub fn show_previous(app: &AppHandle) {
    previous(app, ReceiptTrigger::Foreground);
}

fn previous(app: &AppHandle, trigger: ReceiptTrigger) {
    let Some(state) = app.try_state::<Arc<Controls>>() else {
        return;
    };
    let controls = Arc::clone(state.inner());
    let Some(window) = app.get_webview_window("main") else {
        return;
    };
    let foreground = front(&window);
    let action = controls
        .state
        .lock()
        .ok()
        .map(|mut s| s.receipt.action(trigger, foreground));
    let result = match action {
        Some(ReceiptAction::Reveal) => {
            // Only the explicit result menu option can put the existing main
            // window back in front. The focus callback covers asynchronous
            // deminiaturizing; try once here too if it was synchronous.
            let _ = app.show();
            let _ = window.unminimize();
            let _ = window.show();
            let _ = window.set_focus();
            show_previous(app);
            return;
        }
        Some(ReceiptAction::Present(result)) => result,
        _ => return,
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
        if let Ok(mut state) = controls.state.lock() {
            state
                .receipt
                .finish(answer == Some(MessageDialogResult::Ok));
        }
        refresh_menu(&owner);
    });
}

struct Reset {
    controls: Arc<Controls>,
    owner: AppHandle,
    result: Option<Outcome>,
}

impl Drop for Reset {
    fn drop(&mut self) {
        if let Ok(mut state) = self.controls.state.lock() {
            state.job = Job::Idle;
            if let Some(result) = self.result {
                state.receipt.pending = Some(result);
            }
        }
        refresh_menu(&self.owner);
    }
}

pub fn active(app: &AppHandle) -> bool {
    app.try_state::<Arc<Controls>>().is_some_and(|controls| {
        controls
            .state
            .lock()
            .is_ok_and(|state| !matches!(state.job, Job::Idle))
    })
}

pub fn handle(app: &AppHandle, id: &MenuId) -> bool {
    if id == RESULT {
        previous(app, ReceiptTrigger::ExplicitMenu);
    } else if id == CANCEL {
        if app.try_state::<Arc<Controls>>().is_some_and(|controls| {
            controls
                .state
                .lock()
                .is_ok_and(|state| state.request_cancel())
        }) {
            refresh_menu(app);
        }
    } else if id == SAVE {
        start(app);
    } else {
        return false;
    }
    true
}

fn start(app: &AppHandle) {
    let foreground = app.get_webview_window("main").as_ref().is_some_and(front);
    let controls = Arc::clone(app.state::<Arc<Controls>>().inner());
    if !controls.state.lock().is_ok_and(|mut s| s.begin(foreground)) {
        return;
    }
    refresh_menu(app);
    let core = Arc::clone(app.state::<Arc<Core>>().inner());
    let owner = app.clone();
    tauri::async_runtime::spawn(async move {
        let mut reset = Reset {
            controls: Arc::clone(&controls),
            owner: owner.clone(),
            result: None,
        };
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
        let path = file.path().to_path_buf();
        let app = owner.clone();
        reset.result = Some(
            tauri::async_runtime::spawn_blocking(move || {
                let target = match native_backup::target(path) {
                    Ok(target) => target,
                    Err(reason) => return reason,
                };
                let Ok(mut state) = controls.state.lock() else {
                    return Outcome::Failed;
                };
                state.job = Job::Starting;
                drop(state);
                refresh_menu(&app);
                let signal = Arc::new(AtomicBool::new(false));
                let mut accepted = false;
                native_backup::run(
                    target,
                    |request| {
                        let Value::Object(map) = request else {
                            return None;
                        };
                        core.request(map).ok().map(Value::Object)
                    },
                    || {
                        if !accepted {
                            // This callback runs only after a validated RUNNING state.
                            if let Ok(mut state) = controls.state.lock() {
                                state.job = Job::Running(Arc::clone(&signal));
                            }
                            accepted = true;
                            refresh_menu(&app);
                        }
                        std::thread::sleep(Duration::from_millis(500));
                        signal.load(Ordering::Acquire)
                    },
                )
            })
            .await
            .unwrap_or(Outcome::Uncertain),
        );
        drop(reset);
        show_previous(&owner);
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::future::ready;

    #[test]
    fn cancel_only_signals_an_accepted_job_even_when_main_is_hidden_or_minimized() {
        for hidden in [
            foreground(false, false, false),
            foreground(true, true, false),
        ] {
            let mut state = State::default();
            assert!(!state.begin(hidden)); // a hidden new-export action does not activate the window
            assert!(!state.request_cancel());
            assert!(state.begin(true));
            assert!(!state.request_cancel()); // no picker/consent bypass
            state.job = Job::Starting;
            assert!(!state.request_cancel()); // start is not yet accepted
            let signal = Arc::new(AtomicBool::new(false));
            state.job = Job::Running(Arc::clone(&signal));
            assert!(state.menu().2);
            // The native app menu's Cancel is independent of the current window.
            assert!(!hidden);
            assert!(state.request_cancel());
            assert!(signal.load(Ordering::Acquire));
            assert!(!state.request_cancel());
            assert!(!state.menu().2);
        }
    }

    #[test]
    fn explicit_receipt_reveals_hidden_or_minimized_main_without_restarting() {
        for hidden in [
            foreground(false, false, false),
            foreground(true, true, false),
        ] {
            for result in [Outcome::Saved, Outcome::Uncertain] {
                let mut state = State::default();
                state.receipt.pending = Some(result);
                assert!(!state.begin(true)); // new export is disabled while a receipt is unread
                assert_eq!(state.menu(), (LABEL, false, false, true));
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::Foreground, hidden),
                    ReceiptAction::None
                );
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::ExplicitMenu, hidden),
                    ReceiptAction::Reveal
                );
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::Foreground, true),
                    ReceiptAction::Present(result)
                );
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::Foreground, true),
                    ReceiptAction::None
                );
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::ExplicitMenu, true),
                    ReceiptAction::None
                );
                state.receipt.finish(false); // hidden/dismissed before acknowledging
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::ExplicitMenu, true),
                    ReceiptAction::Present(result)
                );
                state.receipt.finish(true);
                assert_eq!(
                    state.receipt.action(ReceiptTrigger::ExplicitMenu, hidden),
                    ReceiptAction::None
                );
                assert_eq!(state.menu(), (LABEL, true, false, false));
                assert!(matches!(state.job, Job::Idle)); // stale result click can never launch a new export
            }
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
