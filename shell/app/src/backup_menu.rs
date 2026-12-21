//! macOS main-window sheets only. Never registered as an invoke command.
use crate::{
    archive_menu::native_dialog_when,
    core::Core,
    native_backup::{self, Operation, Outcome, Start},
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
const RESTORE: &str = "restore-local-library";
const NOTICE: &str = "과목 자료 원본, 전사문, 노트와 풀이 기록을 암호화하지 않고 저장합니다. 이 파일을 가진 사람은 내용을 읽을 수 있습니다. Canvas 로그인 정보와 음성 모델은 포함되지 않습니다.\n\n공유·클라우드 동기화가 꺼진 로컬 폴더에 새 파일을 선택하세요. Syllva는 업로드하거나 기존 파일을 덮어쓰지 않습니다. 다른 프로그램의 동기화까지 막을 수는 없습니다. 도중에 앱이 종료되면 파일이 이미 만들어졌을 수 있으니 먼저 저장 위치를 확인하세요.";
const CONSENT: &str = "저장 위치 선택";
const RESTORE_NOTICE: &str = "출처를 아는 Syllva 백업만 선택하세요. 백업은 암호화되거나 서명되지 않았습니다. 공유·클라우드 동기화가 꺼진 로컬 위치를 사용하세요.\n\n복원은 새 폴더에만 이루어집니다. 사용 중인 라이브러리는 바꾸거나 전환하지 않습니다. Syllva는 자료를 업로드하지 않습니다. 도중 앱이 종료되면 선택한 위치에서 새 폴더가 생겼는지 먼저 확인하세요.";
impl Operation {
    fn title(self) -> &'static str {
        match self {
            Self::Backup => "학습 라이브러리 백업",
            Self::Restore => "새 폴더로 학습 라이브러리 복원",
        }
    }
    fn label(self) -> &'static str {
        match self {
            Self::Backup => "학습 라이브러리 백업…",
            Self::Restore => "새 폴더로 학습 라이브러리 복원…",
        }
    }
    fn running(self, requested: bool) -> &'static str {
        match (self, requested) {
            (Self::Backup, false) => "라이브러리 백업 중…",
            (Self::Restore, false) => "라이브러리 복원 중…",
            (Self::Backup, true) => "백업 취소 요청됨…",
            (Self::Restore, true) => "복원 취소 요청됨…",
        }
    }
    fn cancel(self) -> &'static str {
        match self {
            Self::Backup => "진행 중인 백업 취소",
            Self::Restore => "진행 중인 복원 취소",
        }
    }
    fn result(self) -> &'static str {
        match self {
            Self::Backup => "마지막 백업 결과 확인…",
            Self::Restore => "마지막 복원 결과 확인…",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Finished(Operation, Outcome);
struct Controls {
    save: MenuItem<Wry>,
    restore: MenuItem<Wry>,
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
    Choosing(Operation),
    Starting(Operation),
    Running(Operation, Arc<AtomicBool>),
}

impl State {
    fn begin(&mut self, operation: Operation, foreground: bool) -> bool {
        if !foreground || !matches!(self.job, Job::Idle) || self.receipt.pending.is_some() {
            return false;
        }
        self.job = Job::Choosing(operation);
        true
    }

    /// Cancels only an accepted job. No window, dialog, or destination is needed.
    fn request_cancel(&self) -> bool {
        match &self.job {
            Job::Running(_, signal) => !signal.swap(true, Ordering::AcqRel),
            _ => false,
        }
    }

    fn menu(&self) -> MenuState {
        let mut menu = MenuState {
            save: Operation::Backup.label(),
            restore: Operation::Restore.label(),
            cancel: Operation::Backup.cancel(),
            result: Operation::Backup.result(),
            can_start: false,
            can_cancel: false,
            can_read: false,
        };
        if let Some(Finished(operation, _)) = self.receipt.pending {
            menu.result = operation.result();
            menu.can_read = true;
        }
        let (active, requested) = match &self.job {
            Job::Idle => {
                menu.can_start = !menu.can_read;
                return menu;
            }
            Job::Choosing(operation) => {
                menu.cancel = operation.cancel();
                return menu;
            }
            Job::Starting(operation) => (*operation, false),
            Job::Running(operation, signal) => {
                let requested = signal.load(Ordering::Acquire);
                menu.can_cancel = !requested;
                (*operation, requested)
            }
        };
        menu.cancel = active.cancel();
        match active {
            Operation::Backup => menu.save = active.running(requested),
            Operation::Restore => menu.restore = active.running(requested),
        }
        menu
    }
}

struct MenuState {
    save: &'static str,
    restore: &'static str,
    cancel: &'static str,
    result: &'static str,
    can_start: bool,
    can_cancel: bool,
    can_read: bool,
}

pub fn install(app: &AppHandle, menu: &Menu<Wry>, pdf: &MenuItem<Wry>) -> tauri::Result<()> {
    let save = MenuItem::with_id(app, SAVE, Operation::Backup.label(), true, None::<&str>)?;
    let restore = MenuItem::with_id(app, RESTORE, Operation::Restore.label(), true, None::<&str>)?;
    let cancel = MenuItem::with_id(app, CANCEL, Operation::Backup.cancel(), false, None::<&str>)?;
    let result = MenuItem::with_id(app, RESULT, Operation::Backup.result(), false, None::<&str>)?;
    menu.append(&Submenu::with_items(
        app,
        "자료",
        true,
        &[pdf, &save, &restore, &cancel, &result],
    )?)?;
    app.manage(Arc::new(Controls {
        save,
        restore,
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
        let Ok(menu) = controls.state.lock().map(|s| s.menu()) else {
            return;
        };
        let _ = controls.save.set_text(menu.save);
        let _ = controls.restore.set_text(menu.restore);
        let _ = controls.cancel.set_text(menu.cancel);
        let _ = controls.result.set_text(menu.result);
        let _ = controls.save.set_enabled(menu.can_start);
        let _ = controls.restore.set_enabled(menu.can_start);
        let _ = controls.cancel.set_enabled(menu.can_cancel);
        let _ = controls.result.set_enabled(menu.can_read);
    });
}
/// A dismiss/hidden parent at either sheet, or a lost foreground window after
/// the save panel, has no authority to start a job.
async fn approved_file<T, C, P, F, A, B>(
    consent: C,
    accept: &str,
    choose: P,
    active: A,
) -> Option<T>
where
    C: Future<Output = Option<MessageDialogResult>>,
    P: FnOnce() -> F,
    F: Future<Output = Option<Option<T>>>,
    A: FnOnce() -> B,
    B: Future<Output = bool>,
{
    if consent.await != Some(MessageDialogResult::Custom(accept.into())) {
        return None;
    }
    let file = choose().await??;
    active().await.then_some(file)
}

/// Path-free and in memory. A hidden/dismissed sheet is not a delivery receipt.
#[derive(Default)]
struct Receipt {
    pending: Option<Finished>,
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
    Present(Finished),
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
    let (operation, result) = match action {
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
        Some(ReceiptAction::Present(Finished(operation, result))) => (operation, result),
        _ => return,
    };
    let owner = app.clone();
    tauri::async_runtime::spawn(async move {
        let answer = native_dialog_when(&owner, front, move |window| {
            AsyncMessageDialog::new()
                .set_parent(window)
                .set_title(operation.title())
                .set_level(if matches!(result, Outcome::Saved | Outcome::Cancelled) {
                    MessageLevel::Info
                } else {
                    MessageLevel::Warning
                })
                .set_description(result.message(operation))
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
    result: Option<Finished>,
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
        start(app, Operation::Backup);
    } else if id == RESTORE {
        start(app, Operation::Restore);
    } else {
        return false;
    }
    true
}

async fn choose_backup(owner: &AppHandle) -> Option<Result<Start, Outcome>> {
    let file = approved_file(
        native_dialog_when(owner, front, |window| {
            AsyncMessageDialog::new()
                .set_parent(window)
                .set_title(Operation::Backup.title())
                .set_level(MessageLevel::Warning)
                .set_description(NOTICE)
                .set_buttons(MessageButtons::OkCancelCustom(
                    CONSENT.into(),
                    "취소".into(),
                ))
                .show()
        }),
        CONSENT,
        || {
            native_dialog_when(owner, front, |window| {
                AsyncFileDialog::new()
                    .set_parent(window)
                    .set_title("새 라이브러리 백업 파일 저장")
                    .set_file_name("Syllva-library.syllvabackup")
                    .add_filter("Syllva 백업", &["syllvabackup"])
                    .save_file()
            })
        },
        || async { still_front(owner).await },
    )
    .await?;
    let path = file.path().to_path_buf();
    Some(
        tauri::async_runtime::spawn_blocking(move || {
            native_backup::target(path).map(Start::Backup)
        })
        .await
        .unwrap_or(Err(Outcome::Failed)),
    )
}

async fn still_front(owner: &AppHandle) -> bool {
    native_dialog_when(owner, front, |_| std::future::ready(()))
        .await
        .is_some()
}

/// Source, existing parent and final explicit permission are separate native
/// decisions. No Core request can be constructed if any one is missing.
async fn approved_restore<S, T, A, P, B, C, D>(
    source: A,
    parent: P,
    confirm: C,
) -> Option<Result<(S, T), Outcome>>
where
    A: Future<Output = Option<Result<S, Outcome>>>,
    P: FnOnce() -> B,
    B: Future<Output = Option<Result<(String, T), Outcome>>>,
    C: FnOnce(String) -> D,
    D: Future<Output = bool>,
{
    let source = match source.await? {
        Ok(source) => source,
        Err(e) => return Some(Err(e)),
    };
    let (name, destination) = match parent().await? {
        Ok(result) => result,
        Err(e) => return Some(Err(e)),
    };
    confirm(name).await.then_some(Ok((source, destination)))
}

async fn choose_restore(owner: &AppHandle) -> Option<Result<Start, Outcome>> {
    approved_restore(
        async {
            let file = approved_file(
                native_dialog_when(owner, front, |window| {
                    AsyncMessageDialog::new().set_parent(window).set_title(Operation::Restore.title()).set_level(MessageLevel::Warning)
                        .set_description(RESTORE_NOTICE)
                        .set_buttons(MessageButtons::OkCancelCustom("백업 파일 선택".into(), "취소".into())).show()
                }),
                "백업 파일 선택",
                || native_dialog_when(owner, front, |window| {
                    AsyncFileDialog::new().set_parent(window).set_title("신뢰하는 로컬 백업 파일 선택")
                        .set_can_create_directories(false).add_filter("Syllva 백업", &["syllvabackup"]).pick_file()
                }),
                || async { still_front(owner).await },
            ).await?;
            let path = file.path().to_path_buf();
            Some(tauri::async_runtime::spawn_blocking(move || native_backup::restore_source(path))
                .await.unwrap_or(Err(Outcome::Failed)))
        },
        || async {
            let folder = native_dialog_when(owner, front, |window| {
                AsyncFileDialog::new().set_parent(window).set_title("새 복원본을 넣을 기존 로컬 폴더 선택")
                    .set_can_create_directories(false).pick_folder()
            }).await??;
            let parent = folder.path().to_path_buf();
            Some(tauri::async_runtime::spawn_blocking(move || {
                let mut bytes = [0u8; 8];
                getrandom::getrandom(&mut bytes).map_err(|_| Outcome::Failed)?;
                let name = format!("Syllva-복원-{:016x}", u64::from_be_bytes(bytes));
                let destination = native_backup::restore_target(&parent, &name)?;
                Ok((name, destination))
            }).await.unwrap_or(Err(Outcome::Failed)))
        },
        |name| async move {
            let notice = format!("선택한 위치에 ‘{name}’ 폴더를 새로 만듭니다. 같은 이름이 있으면 복원하지 않습니다.\n\n현재 사용 중인 라이브러리와 백업 파일은 바꾸지 않습니다. 복원본으로 전환하거나 Canvas에 연결하지도 않습니다.");
            let confirmed = native_dialog_when(owner, front, move |window| {
                AsyncMessageDialog::new().set_parent(window).set_title(Operation::Restore.title()).set_description(notice)
                    .set_buttons(MessageButtons::OkCancelCustom("새 폴더에 복원".into(), "취소".into())).show()
            }).await;
            confirmed == Some(MessageDialogResult::Custom("새 폴더에 복원".into())) && still_front(owner).await
        },
    ).await.map(|chosen| chosen.map(|(source, destination)| Start::Restore { source, destination }))
}

fn start(app: &AppHandle, operation: Operation) {
    let foreground = app.get_webview_window("main").as_ref().is_some_and(front);
    let controls = Arc::clone(app.state::<Arc<Controls>>().inner());
    if !controls
        .state
        .lock()
        .is_ok_and(|mut s| s.begin(operation, foreground))
    {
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
        let selected = match operation {
            Operation::Backup => choose_backup(&owner).await,
            Operation::Restore => choose_restore(&owner).await,
        };
        let Some(selected) = selected else {
            return;
        };
        let result = match selected {
            Ok(start) if still_front(&owner).await => {
                let app = owner.clone();
                tauri::async_runtime::spawn_blocking(move || run_job(&app, &controls, &core, start))
                    .await
                    .unwrap_or(Outcome::Uncertain)
            }
            Ok(_) => return, // the native window went away before the job started
            Err(reason) => reason,
        };
        reset.result = Some(Finished(operation, result));
        drop(reset);
        show_previous(&owner);
    });
}

fn run_job(app: &AppHandle, controls: &Controls, core: &Core, start: Start) -> Outcome {
    let operation = start.operation();
    let Ok(mut state) = controls.state.lock() else {
        return Outcome::Failed;
    };
    state.job = Job::Starting(operation);
    drop(state);
    refresh_menu(app);
    let signal = Arc::new(AtomicBool::new(false));
    let mut accepted = false;
    native_backup::run(
        start,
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
                    state.job = Job::Running(operation, Arc::clone(&signal));
                }
                accepted = true;
                refresh_menu(app);
            }
            std::thread::sleep(Duration::from_millis(500));
            signal.load(Ordering::Acquire)
        },
    )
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
            assert!(!state.begin(Operation::Backup, hidden)); // a hidden new-export action does not activate the window
            assert!(!state.request_cancel());
            assert!(state.begin(Operation::Restore, true));
            assert!(!state.request_cancel()); // no picker/consent bypass
            state.job = Job::Starting(Operation::Backup);
            assert!(!state.request_cancel()); // start is not yet accepted
            let signal = Arc::new(AtomicBool::new(false));
            state.job = Job::Running(Operation::Restore, Arc::clone(&signal));
            assert!(state.menu().can_cancel);
            // The native app menu's Cancel is independent of the current window.
            assert!(!hidden);
            assert!(state.request_cancel());
            assert!(signal.load(Ordering::Acquire));
            assert!(!state.request_cancel());
            assert!(!state.menu().can_cancel);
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
                let result = Finished(Operation::Restore, result);
                state.receipt.pending = Some(result);
                assert!(!state.begin(Operation::Restore, true)); // new export is disabled while a receipt is unread
                assert!(state.menu().can_read && !state.menu().can_start);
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
                assert!(state.menu().can_start && !state.menu().can_read);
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
                        CONSENT,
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

    #[test]
    fn restore_never_constructs_a_request_without_source_parent_and_final_confirmation() {
        for source in [None, Some(Err(Outcome::InvalidBackup)), Some(Ok(1))] {
            for parent in [None, Some(Err(Outcome::Existing)), Some(Ok(2))] {
                for confirm in [false, true] {
                    let picked = Cell::new(false);
                    let approved = Cell::new(false);
                    let selected = tauri::async_runtime::block_on(approved_restore(
                        ready(source),
                        || {
                            picked.set(true);
                            ready(parent.map(|p| p.map(|p| ("Syllva-fixture".to_string(), p))))
                        },
                        |name| {
                            assert_eq!(name, "Syllva-fixture");
                            approved.set(true);
                            ready(confirm)
                        },
                    ));
                    assert_eq!(picked.get(), source == Some(Ok(1)));
                    assert_eq!(
                        approved.get(),
                        source == Some(Ok(1)) && parent == Some(Ok(2))
                    );
                    assert_eq!(
                        matches!(selected, Some(Ok((1, 2)))),
                        approved.get() && confirm
                    );
                }
            }
        }
    }

    #[test]
    fn backup_and_restore_share_one_chooser_one_running_job_and_one_receipt() {
        let mut state = State::default();
        assert!(state.begin(Operation::Backup, true));
        assert!(!state.begin(Operation::Restore, true));
        state.job = Job::Running(Operation::Restore, Arc::new(AtomicBool::new(false)));
        assert!(!state.begin(Operation::Backup, true));
        assert_eq!(state.menu().cancel, Operation::Restore.cancel());
        state.job = Job::Idle;
        state.receipt.pending = Some(Finished(Operation::Restore, Outcome::Uncertain));
        assert!(!state.begin(Operation::Backup, true));
        assert!(!state.begin(Operation::Restore, true));
        assert_eq!(state.menu().result, Operation::Restore.result());
    }
}
