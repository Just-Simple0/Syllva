//! Fixed loopback transport used only by the native menu, not by WebView IPC.

use serde::Deserialize;
use std::io::Read;
use std::path::Path;
use std::time::Duration;
use syllva_shell_proto::archive_copy::{verify_and_save, SaveOutcome, MAX_EXPORT};
use syllva_shell_proto::relay::{shape_request, Jar};

#[derive(Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Selection {
    pub title: String,
    pub version: u64,
    material: String,
    ticket: String,
    sha256: String,
    size: u64,
}

pub struct Exchange {
    agent: ureq::Agent,
    url: String,
    headers: Vec<(String, String)>,
}

impl Exchange {
    pub fn new(port: u16, key: &[u8; 32], jar: &Jar) -> Option<Self> {
        jar.get("main")?;
        Some(Self {
            agent: ureq::AgentBuilder::new()
                .redirects(0)
                .try_proxy_from_env(false)
                .timeout_connect(Duration::from_secs(3))
                .timeout(Duration::from_secs(30))
                .build(),
            url: format!("http://127.0.0.1:{port}/api/desktop/archived-pdf"),
            headers: shape_request(key, "main", &[], jar),
        })
    }

    fn request(&self, ticket: Option<&str>, mime: &str) -> Option<ureq::Response> {
        let mut req = self
            .agent
            .get(&self.url)
            .set("x-syllva-native-archive", "1");
        for (name, value) in &self.headers {
            req = req.set(name, value);
        }
        if let Some(ticket) = ticket {
            req = req.query("ticket", ticket);
        }
        let response = req.call().ok()?;
        (response.status() == 200 && response.header("content-type") == Some(mime))
            .then_some(response)
    }

    pub fn selection(&self) -> Option<Selection> {
        let mut raw = Vec::new();
        self.request(None, "application/json")?
            .into_reader()
            .take(4097)
            .read_to_end(&mut raw)
            .ok()?;
        if raw.len() > 4096 {
            return None;
        }
        let sel: Selection = serde_json::from_slice(&raw).ok()?;
        let is_hex = |s: &str, len| {
            s.len() == len
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        };
        (sel.version > 0
            && sel.size > 0
            && sel.size <= MAX_EXPORT
            && is_hex(&sel.ticket, 32)
            && is_hex(&sel.sha256, 64))
        .then_some(sel)
    }

    pub fn save(
        &self,
        selection: &Selection,
        destination: &Path,
    ) -> Result<SaveOutcome, &'static str> {
        if self.selection().as_ref() != Some(selection) {
            return Err("자료가 바뀌었거나 선택 시간이 지났습니다. 다시 선택해 주세요.");
        }
        let source = self
            .request(Some(&selection.ticket), "application/pdf")
            .ok_or("보관된 PDF 원본을 읽을 수 없습니다.")?;
        verify_and_save(
            source.into_reader(),
            destination,
            selection.size,
            &selection.sha256,
            || self.selection().as_ref() == Some(selection),
        )
        .map_err(|err| {
            if err.kind() == std::io::ErrorKind::AlreadyExists {
                "같은 이름의 파일이 있습니다. 기존 파일은 유지했습니다."
            } else if err.kind() == std::io::ErrorKind::PermissionDenied {
                "개인 파일을 보호할 수 있는 저장 폴더가 필요합니다. 공유 폴더 대신 개인 폴더를 선택해 주세요."
            } else {
                "PDF를 저장하지 못했습니다. 원본이나 저장 위치를 확인해 주세요."
            }
        })
    }
}
