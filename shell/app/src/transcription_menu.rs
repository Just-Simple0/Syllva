//! Only native menu actions can select a model folder or clear that selection.

use std::{
    io::Read,
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
    time::Duration,
};

use rfd::{AsyncFileDialog, AsyncMessageDialog, MessageButtons, MessageDialogResult};
use serde_json::{json, Value};
use syllva_shell_proto::relay::{shape_request, Jar};
use tauri::{AppHandle, Manager};

use crate::archive_menu::native_dialog;

pub const MANAGE: &str = "manage-fixed-speech-model";
pub const CHOOSE: &str = "choose-transcription-model";
pub const CLEAR: &str = "clear-transcription-model";
static PICKING: AtomicBool = AtomicBool::new(false);

#[cfg(target_os = "macos")]
pub(crate) fn active() -> bool {
    PICKING.load(Ordering::Acquire)
}

struct Release;
impl Drop for Release {
    fn drop(&mut self) {
        PICKING.store(false, Ordering::Release);
    }
}

pub(crate) struct Exchange {
    agent: ureq::Agent,
    origin: String,
    headers: Vec<(String, String)>,
}

impl Exchange {
    pub(crate) fn new(port: u16, key: &[u8; 32], jar: &Jar) -> Option<Self> {
        jar.get("main")?;
        Some(Self {
            agent: ureq::AgentBuilder::new()
                .redirects(0)
                .try_proxy_from_env(false)
                .timeout_connect(Duration::from_secs(3))
                .timeout(Duration::from_secs(30))
                .build(),
            origin: format!("http://127.0.0.1:{port}"),
            headers: shape_request(key, "main", &[], jar),
        })
    }

    fn request(&self, method: &str, path: &str) -> ureq::Request {
        self.headers.iter().fold(
            self.agent.request(method, &format!("{}{path}", self.origin)),
            |req, (name, value)| req.set(name, value),
        )
    }

    pub(crate) fn model_state(&self) -> Option<String> {
        let reply = self.request("GET", "/api/transcription").call().ok()?;
        read_json(reply)?.get("model_state")?.as_str().map(str::to_owned)
    }

    pub(crate) fn apply(&self, selected: Option<&str>) -> &'static str {
        let body = json!({"path": selected}).to_string();
        match self.request("POST", "/api/desktop/transcription-model")
            .set("content-type", "application/json")
            .set("x-syllva-native-transcription-model", "1")
            .send_string(&body)
        {
            Ok(reply) => {
                if read_json(reply).and_then(|v| v.get("ok").and_then(Value::as_bool)) != Some(true) {
                    return "전사 모델 설정 결과를 확인하지 못했습니다. 현재 상태를 확인하세요.";
                }
                if selected.is_some() {
                    "로컬 모델 폴더를 저장했습니다. 다음 전사부터 사용합니다."
                } else {
                    "전사 모델 설정을 해제했습니다. 모델 파일과 기존 전사 초안은 그대로입니다."
                }
            }
            Err(ureq::Error::Status(_, reply)) => {
                let payload = read_json(reply);
                match payload.as_ref().and_then(|p| p.get("error")).and_then(Value::as_str) {
                    Some("LOCAL_MODEL_DIRECTORY_REQUIRED" | "MODEL_ASSET_MISSING") =>
                        "model.bin, config.json, tokenizer.json, vocabulary 파일이 있는 CTranslate2 모델 폴더를 선택하세요.",
                    Some("MODEL_ASSET_INVALID" | "MODEL_PREPROCESSOR_INVALID" | "MODEL_PATH_UNSUPPORTED") =>
                        "이 폴더의 모델 파일이나 경로를 지원하지 않습니다. 로컬 디스크의 호환 모델을 선택하세요.",
                    Some("ENV_MODEL_OVERRIDE") =>
                        "환경 변수로 모델이 지정되어 있습니다. 앱에서 변경하려면 환경 변수를 해제하세요.",
                    Some("RUNTIME_UNAVAILABLE") => "전사 구성 요소가 포함된 Core가 필요합니다.",
                    Some("NO_SESSION") => "앱 세션이 바뀌었습니다. 다시 선택하세요.",
                    Some("MODEL_SELECTION_SUPERSEDED") => "더 최근에 변경한 모델 설정을 유지했습니다.",
                    _ => "전사 모델 설정을 저장하지 못했습니다. 현재 상태를 확인하세요.",
                }
            }
            _ => "전사 모델 설정 결과를 확인하지 못했습니다. 현재 상태를 확인하세요.",
        }
    }
}

fn read_json(response: ureq::Response) -> Option<Value> {
    let mut raw = Vec::new();
    response.into_reader().take(4097).read_to_end(&mut raw).ok()?;
    if raw.len() > 4096 {
        return None;
    }
    serde_json::from_slice(&raw).ok()
}

async fn message(app: &AppHandle, text: &'static str) {
    native_dialog(app, move |window| {
        AsyncMessageDialog::new()
            .set_title("Syllva 전사 모델")
            .set_parent(window)
            .set_description(text)
            .show()
    }).await;
}

pub fn start(app: &AppHandle, port: u16, key: &[u8; 32], jar: &Mutex<Jar>, clear: bool) {
    if app.get_webview_window("main").is_none() || PICKING.swap(true, Ordering::AcqRel) {
        return;
    }
    // Capture the current main session before the picker appears. Never
    // substitute a newer session if the owner closed or reloaded the window.
    let exchange = jar.lock().ok().and_then(|jar| Exchange::new(port, key, &jar));
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let _release = Release;
        let Some((exchange, state)) = tauri::async_runtime::spawn_blocking(move || {
            let exchange = exchange?;
            let state = exchange.model_state()?;
            Some((exchange, state))
        }).await.ok().flatten() else {
            message(&app, "Syllva에 연결된 뒤 다시 시도하세요.").await;
            return;
        };
        if matches!(state.as_str(), "ENV_MODEL" | "ENV_MODEL_INVALID") {
            message(&app, "환경 변수로 모델이 지정되어 있습니다. 앱에서 변경하려면 환경 변수를 해제하세요.").await;
            return;
        }
        if state.starts_with("FIXED_MODEL_") {
            message(&app, "이 빌드는 고정된 한국어 음성 모델을 사용합니다.").await;
            return;
        }
        if !clear && state == "RUNTIME_UNAVAILABLE" {
            message(&app, "전사 구성 요소가 포함된 Core가 필요합니다.").await;
            return;
        }
        let selected = if clear {
            let yes = native_dialog(&app, |window| {
                AsyncMessageDialog::new()
                    .set_title("전사 모델 설정 해제")
                    .set_description("이 앱의 모델 선택만 지웁니다. 원본 파일과 전사 초안은 그대로 유지합니다.")
                    .set_buttons(MessageButtons::OkCancel)
                    .set_parent(window)
                    .show()
            }).await;
            if yes != Some(MessageDialogResult::Ok) {
                return;
            }
            None
        } else {
            let Some(Some(folder)) = native_dialog(&app, |window| {
                AsyncFileDialog::new()
                    .set_title("기존 CTranslate2 Whisper 모델 폴더 선택")
                    .set_can_create_directories(false)
                    .set_parent(window)
                    .pick_folder()
            }).await else {
                return;  // A cancelled picker never sends a preference request.
            };
            let Some(path) = folder.path().to_str() else {
                message(&app, "이 폴더 이름의 문자 인코딩을 지원하지 않습니다.").await;
                return;
            };
            Some(path.to_owned())
        };
        let result = tauri::async_runtime::spawn_blocking(move || exchange.apply(selected.as_deref()))
            .await.unwrap_or("전사 모델 설정 결과를 확인하지 못했습니다.");
        if let Some(window) = app.get_webview_window("main") {
            // No path or other untrusted value enters the renderer. A static
            // event means “re-read status”, not “the operation succeeded”.
            let _ = window.eval("window.dispatchEvent(new Event('syllva-transcription-model-changed'))");
        }
        message(&app, result).await;
    });
}
