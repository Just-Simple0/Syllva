//! A no-script, read-only view on its own custom scheme and WebView label.
//! Paths here are opaque view-local handles, never file paths or SQL inputs.
use serde::Deserialize;
use serde_json::json;
use std::{collections::BTreeMap, fmt::Write as _, sync::Mutex};
use syllva_shell_proto::secret::ShellSecret;
use tauri::http::{Request, Response, StatusCode};

use crate::{recovered_native::Reader, recovered_pdf};

pub const LABEL: &str = "recovered-readonly";
pub const SCHEME: &str = "syllva-view";
const HOST: &str = "offline";
const CSP: &str = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; script-src 'none'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors 'none'";
const CSP_META: &str = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; script-src 'none'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'";
const SHELL_LIMIT: usize = 512;
const STYLE: &str = "html{color-scheme:light dark;font:17px system-ui}body{margin:0;background:Canvas;color:CanvasText}header,main{padding:1.3rem clamp(1rem,4vw,3rem);max-width:66rem;margin:auto}header{border-bottom:1px solid GrayText}small,.muted{color:CanvasText;font-size:.875rem}nav{display:flex;flex-wrap:wrap;gap:1.2rem}a{color:LinkText}a:focus-visible{outline:2px solid Highlight;outline-offset:4px}li{margin:.8rem 0;overflow-wrap:anywhere}article{border-top:1px solid GrayText;padding:.75rem 0}pre{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.55;font:inherit}img{display:block;max-width:100%;background:#fff;margin:1.2rem auto}h1,h2{overflow-wrap:anywhere}";

#[derive(Clone)]
enum Link {
    Next { exam: bool, after: String },
    Material(Material),
    Exam(Exam),
}

#[derive(Clone, Deserialize)]
struct Material {
    material_id: String,
    course_key: String,
    title: String,
    kind: String,
    source_version: u64,
}

#[derive(Clone, Deserialize)]
struct Exam {
    exam_id: String,
    course_key: String,
    title: String,
}

#[derive(Deserialize)]
struct Listing<T> {
    items: Vec<T>,
    next_after: Option<String>,
}

#[derive(Deserialize)]
struct History {
    notes: Vec<Note>,
    mistakes: Vec<Mistake>,
}

#[derive(Deserialize)]
struct Note {
    section: u64,
    title: String,
    body: String,
}

#[derive(Deserialize)]
struct Mistake {
    question_id: String,
    selected_choice: Option<u64>,
}

#[derive(Default)]
struct Targets {
    last: u64,
    links: BTreeMap<u64, Link>,
    png: Option<(u64, Vec<u8>)>,
}

impl Targets {
    fn id(&mut self) -> u64 {
        self.last += 1;
        self.last
    }

    fn link(&mut self, link: Link) -> u64 {
        let id = self.id();
        self.links.insert(id, link);
        if self.links.len() > SHELL_LIMIT {
            self.links.pop_first();
        }
        id
    }
}

pub struct Screen {
    token: String,
    reader: Reader,
    targets: Mutex<Targets>,
    loading: Mutex<()>,
}

fn escape(raw: &str) -> String {
    let mut clean = String::with_capacity(raw.len());
    for c in raw.chars() {
        match c {
            '&' => clean.push_str("&amp;"),
            '<' => clean.push_str("&lt;"),
            '>' => clean.push_str("&gt;"),
            '"' => clean.push_str("&quot;"),
            '\'' => clean.push_str("&#39;"),
            _ => clean.push(c),
        }
    }
    clean
}

pub fn user_error(code: &str) -> &'static str {
    match code {
        "VIEW_BUSY" | "VIEW_LOCKED" => "다른 작업이 진행 중이거나 복원 폴더가 열려 있습니다. 작업이나 다른 앱을 닫은 뒤 다시 선택해 주세요.",
        "RESTORE_AGAIN" | "NOT_INACTIVE" => "이 폴더는 안전하게 열 수 있는 새 복원본이 아닙니다. 원본 백업을 ‘새 폴더로 학습 라이브러리 복원…’에서 다시 복원해 주세요.",
        "CHECK_EXPIRED" | "SELECTION_CHANGED" => "선택을 확인하는 동안 시간이 지났거나 복원본이 바뀌었습니다. 복원한 폴더를 다시 선택해 주세요.",
        "BACKUP_LIMIT" => "이 자료 또는 복원본이 읽기 전용 열람 한도를 넘었습니다. PDF 페이지 열람 한도는 파일당 64 MiB입니다.",
        "VIEW_UNAVAILABLE" | "DEFAULT_REOPENED" => "읽기 전용 열람을 사용할 수 없습니다. 다른 Syllva 창과 Mac의 여유 공간을 확인해 주세요.",
        "SOURCE_STALE" | "INCOMPLETE_LIBRARY" | "UNKNOWN_RECORD" | "INVALID_RECORD" =>
            "선택한 버전의 자료를 확인할 수 없습니다. 열람 목록으로 돌아가거나 복원본을 다시 확인해 주세요.",
        "PDF_UNAVAILABLE" | "UNSUPPORTED_MATERIAL" =>
            "이 자료는 이 창에서 열 수 없습니다. 저장된 PDF 페이지, 전사문, 노트와 오답 기록만 열람할 수 있습니다.",
        _ => "복원본을 열지 못했습니다. 지원되는 새 복원 폴더인지 확인해 주세요.",
    }
}

fn response(status: StatusCode, content_type: &str, bytes: Vec<u8>) -> Response<Vec<u8>> {
    Response::builder()
        .status(status)
        .header("content-type", content_type)
        .header("content-security-policy", CSP)
        .header("cache-control", "no-store")
        .header("referrer-policy", "no-referrer")
        .header("x-content-type-options", "nosniff")
        .body(bytes)
        .expect("fixed response headers")
}

pub fn denied() -> Response<Vec<u8>> {
    response(
        StatusCode::FORBIDDEN,
        "text/plain; charset=utf-8",
        Vec::new(),
    )
}

#[derive(Debug, PartialEq, Eq)]
enum Route {
    Catalog,
    Exams,
    Follow(u64),
    Pdf(u64, usize),
    Image(u64),
}

fn id(raw: &str) -> Option<u64> {
    let number = raw.parse::<u64>().ok()?;
    (number != 0 && raw == number.to_string()).then_some(number)
}

fn route(label: &str, token: &str, request: &Request<Vec<u8>>) -> Option<Route> {
    let uri = request.uri();
    if label != LABEL
        || request.method() != "GET"
        || !request.body().is_empty()
        || uri.scheme_str() != Some(SCHEME)
        || uri.authority()?.as_str() != HOST
        || uri.query().is_some()
    {
        return None;
    }
    let path = uri
        .path()
        .strip_prefix('/')?
        .strip_prefix(token)?
        .strip_prefix('/')?;
    let parts: Vec<_> = path.split('/').take(4).collect();
    match parts.as_slice() {
        ["" | "materials"] => Some(Route::Catalog),
        ["history"] => Some(Route::Exams),
        ["open", link] => Some(Route::Follow(id(link)?)),
        ["pdf", link, page] => Some(Route::Pdf(id(link)?, id(page)?.try_into().ok()?)),
        ["image", image] => Some(Route::Image(id(image)?)),
        _ => None,
    }
}

impl Screen {
    pub fn new(reader: Reader) -> Self {
        Self {
            token: ShellSecret::generate().hello_value(),
            reader,
            targets: Mutex::default(),
            loading: Mutex::new(()),
        }
    }

    fn href(&self, inner: &str) -> String {
        format!("/{}/{inner}", self.token)
    }

    pub fn url(&self) -> tauri::Url {
        format!("{SCHEME}://{HOST}{}", self.href("materials"))
            .parse()
            .expect("fixed valid viewer URL")
    }

    pub fn allow_navigation(&self, url: &tauri::Url) -> bool {
        url.scheme() == SCHEME
            && url.host_str() == Some(HOST)
            && url.username().is_empty()
            && url.password().is_none()
            && url.port().is_none()
            && url.query().is_none()
            && url.fragment().is_none()
            && url.path().starts_with(&self.href(""))
    }

    pub fn accepts(&self, label: &str, request: &Request<Vec<u8>>) -> bool {
        route(label, &self.token, request).is_some()
    }

    fn html(&self, headline: &str, content: &str) -> Response<Vec<u8>> {
        let title = escape(headline);
        let materials = self.href("materials");
        let history = self.href("history");
        let body = format!("<!doctype html><html lang=\"ko\"><meta charset=\"utf-8\">\
            <meta http-equiv=\"Content-Security-Policy\" content=\"{CSP_META}\">\
            <meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\
            <title>{title} · Syllva 읽기 전용</title><style>{STYLE}</style>\
            <header><strong>Syllva · 복원본 읽기 전용</strong>\
            <p>이 창은 오프라인입니다. 내용은 수정할 수 없으며 기본 라이브러리와 Canvas에는 연결하지 않습니다.\
            기본 라이브러리로 돌아가려면 이 창을 닫고 Syllva를 다시 여세요.</p>\
            <nav aria-label=\"복원본 열람\"><a href=\"{materials}\">강의 자료</a><a href=\"{history}\">노트와 오답</a></nav></header>\
            <main id=\"content\"><h1>{title}</h1>{content}</main></html>");
        response(
            StatusCode::OK,
            "text/html; charset=utf-8",
            body.into_bytes(),
        )
    }

    pub fn respond(&self, label: &str, request: &Request<Vec<u8>>) -> Response<Vec<u8>> {
        let Some(route) = route(label, &self.token, request) else {
            return denied();
        };
        match self.load(route) {
            Ok(page) => page,
            Err(code) => {
                let wording = user_error(&code);
                self.html("복원본 열람 안내", &format!("<p>{wording}</p>"))
            }
        }
    }

    fn load(&self, route: Route) -> Result<Response<Vec<u8>>, String> {
        let _one = self.loading.try_lock().map_err(|_| "VIEW_BUSY")?;
        match route {
            Route::Catalog => self.listing(false, ""),
            Route::Exams => self.listing(true, ""),
            Route::Follow(id) => {
                let link = self
                    .targets
                    .lock()
                    .map_err(|_| "VIEW_UNAVAILABLE")?
                    .links
                    .get(&id)
                    .cloned()
                    .ok_or("UNKNOWN_RECORD")?;
                match link {
                    Link::Next { exam, after } => self.listing(exam, &after),
                    Link::Material(record) if record.kind == "TRANSCRIPT" => {
                        self.transcript(&record)
                    }
                    Link::Material(record) => self.pdf(id, &record, 1),
                    Link::Exam(exam) => self.history(&exam),
                }
            }
            Route::Pdf(id, page) => {
                let entry = self
                    .targets
                    .lock()
                    .map_err(|_| "VIEW_UNAVAILABLE")?
                    .links
                    .get(&id)
                    .cloned();
                match entry {
                    Some(Link::Material(record)) if record.kind != "TRANSCRIPT" => {
                        self.pdf(id, &record, page)
                    }
                    _ => Err("UNKNOWN_RECORD".into()),
                }
            }
            Route::Image(number) => {
                let targets = self.targets.lock().map_err(|_| "VIEW_UNAVAILABLE")?;
                match &targets.png {
                    Some((id, bytes)) if number == *id => {
                        Ok(response(StatusCode::OK, "image/png", bytes.clone()))
                    }
                    _ => Ok(denied()),
                }
            }
        }
    }

    fn listing(&self, exam: bool, after: &str) -> Result<Response<Vec<u8>>, String> {
        let response = self.reader.fetch(
            if exam { "exams" } else { "catalog" },
            json!({"after":after}),
        )?;
        let (items, next): (Vec<Link>, Option<String>) = if exam {
            let items: Listing<Exam> =
                serde_json::from_slice(&response.bytes).map_err(|_| "PROTOCOL")?;
            (
                items.items.into_iter().map(Link::Exam).collect(),
                items.next_after,
            )
        } else {
            let items: Listing<Material> =
                serde_json::from_slice(&response.bytes).map_err(|_| "PROTOCOL")?;
            let records = items
                .items
                .into_iter()
                .filter(|rec| {
                    rec.kind == "TRANSCRIPT" || rec.title.to_ascii_lowercase().ends_with(".pdf")
                })
                .map(Link::Material)
                .collect();
            (records, items.next_after)
        };
        let mut targets = self.targets.lock().map_err(|_| "VIEW_UNAVAILABLE")?;
        let mut output = String::new();
        if items.is_empty() {
            output.push_str("<p>이 페이지에 열람할 기록이 없습니다.</p>");
        } else {
            output.push_str("<ul>");
            for entry in items {
                let (title, course, label) = match &entry {
                    Link::Material(rec) => (
                        &rec.title,
                        &rec.course_key,
                        if rec.kind == "TRANSCRIPT" {
                            "전사문"
                        } else {
                            "PDF"
                        },
                    ),
                    Link::Exam(rec) => (&rec.title, &rec.course_key, "시험 기록"),
                    _ => unreachable!("typed listing"),
                };
                let title = escape(title);
                let course = escape(course);
                let key = targets.link(entry);
                let path = self.href(&format!("open/{key}"));
                let _ = write!(
                    output,
                    "<li><a href=\"{path}\">{title}</a> <small>{course} · {label}</small></li>"
                );
            }
            output.push_str("</ul>");
        }
        if let Some(after) = next {
            let key = targets.link(Link::Next { exam, after });
            let path = self.href(&format!("open/{key}"));
            let _ = write!(output, "<p><a href=\"{path}\">다음 목록</a></p>");
        }
        Ok(self.html(
            if exam {
                "저장된 노트와 오답"
            } else {
                "저장된 강의 자료"
            },
            &output,
        ))
    }

    fn transcript(&self, record: &Material) -> Result<Response<Vec<u8>>, String> {
        let body = self.reader.fetch(
            "transcript",
            json!({"record":record.material_id,"revision":record.source_version}),
        )?;
        let contents = std::str::from_utf8(&body.bytes).map_err(|_| "INVALID_RECORD")?;
        Ok(self.html(
            &record.title,
            &format!(
                "<p class=\"muted\">보관된 전사문입니다.</p><pre>{}</pre>",
                escape(contents)
            ),
        ))
    }

    fn history(&self, exam: &Exam) -> Result<Response<Vec<u8>>, String> {
        let reply = self.reader.fetch("history", json!({"exam":exam.exam_id}))?;
        let history: History = serde_json::from_slice(&reply.bytes).map_err(|_| "PROTOCOL")?;
        let mut page = String::from("<p>복원 당시 저장된 기록입니다. 현재 출처를 재검증하거나 답안을 다시 채점하지 않습니다.</p><h2>노트</h2>");
        if history.notes.is_empty() {
            page.push_str("<p>저장된 노트가 없습니다.</p>");
        }
        for note in history.notes {
            let _ = write!(
                page,
                "<article><h3>구역 {} · {}</h3><pre>{}</pre></article>",
                note.section,
                escape(&note.title),
                escape(&note.body)
            );
        }
        page.push_str("<h2>오답 기록</h2>");
        if history.mistakes.is_empty() {
            page.push_str("<p>저장된 오답이 없습니다.</p>");
        } else {
            page.push_str("<ul>");
            for mistake in history.mistakes {
                let choice = mistake
                    .selected_choice
                    .and_then(|n| n.checked_add(1))
                    .map(|n| format!("선택 {n}번"))
                    .unwrap_or_else(|| "선택 기록 없음".into());
                let _ = write!(
                    page,
                    "<li>문항 {} · {choice} · 오답</li>",
                    escape(&mistake.question_id)
                );
            }
            page.push_str("</ul>");
        }
        Ok(self.html(&exam.title, &page))
    }

    fn pdf(&self, id: u64, record: &Material, number: usize) -> Result<Response<Vec<u8>>, String> {
        let body = self.reader.fetch(
            "pdf",
            json!({"record":record.material_id,"revision":record.source_version}),
        )?;
        let answer = recovered_pdf::render(&body.bytes, number)?;
        let mut targets = self.targets.lock().map_err(|_| "VIEW_UNAVAILABLE")?;
        let image = targets.id();
        targets.png = Some((image, answer.png));
        drop(targets);
        let (src, pages) = (self.href(&format!("image/{image}")), answer.pages);
        let mut output = format!(
            "<p>{number} / {pages}쪽 · 복원본 PDF 이미지</p><nav aria-label=\"PDF 페이지\">"
        );
        if number > 1 {
            let prev = self.href(&format!("pdf/{id}/{}", number - 1));
            let _ = write!(output, "<a href=\"{prev}\">이전 쪽</a>");
        }
        if number < pages {
            let next = self.href(&format!("pdf/{id}/{}", number + 1));
            let _ = write!(output, "<a href=\"{next}\">다음 쪽</a>");
        }
        output.push_str("</nav>");
        if body.status != "READY" {
            output.push_str("<p>저장된 원본만 표시합니다. 검색·출처 확인에 쓸 수 있는 자료로 확정하지 않습니다.</p>");
        }
        let _ = write!(output, "<img src=\"{src}\" alt=\"PDF {number}쪽 이미지\">");
        Ok(self.html(&record.title, &output))
    }

    pub fn close(&self) {
        self.reader.close();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ordinary_viewer_labels_use_the_canvas_foreground_in_every_color_scheme() {
        for (selector, expected) in [
            ("html", "color-scheme:light dark"),
            ("body", "background:Canvas"),
            ("body", "color:CanvasText"),
            ("small,.muted", "color:CanvasText"),
            ("small,.muted", "font-size:.875rem"),
            ("header", "border-bottom:1px solid GrayText"),
            ("article", "border-top:1px solid GrayText"),
        ] {
            let rules = STYLE
                .split('}')
                .filter_map(|rule| rule.split_once('{'))
                .find_map(|(key, rules)| (key == selector).then_some(rules))
                .expect("static viewer selector");
            assert!(
                rules.split(';').any(|rule| rule == expected),
                "{selector}: {expected}"
            );
        }
        assert!(!STYLE.contains("forced-color-adjust"));
    }

    #[test]
    fn renderer_cannot_select_paths_or_touch_another_origin_or_window() {
        let token = "fresh_random_shelf";
        let req = |method, uri| {
            Request::builder()
                .method(method)
                .uri(uri)
                .body(Vec::new())
                .unwrap()
        };
        assert_eq!(
            route(
                LABEL,
                token,
                &req("GET", "syllva-view://offline/fresh_random_shelf/open/40")
            ),
            Some(Route::Follow(40))
        );
        for (label, method, path) in [
            (
                "main",
                "GET",
                "syllva-view://offline/fresh_random_shelf/open/40",
            ),
            (
                LABEL,
                "POST",
                "syllva-view://offline/fresh_random_shelf/open/40",
            ),
            (LABEL, "GET", "syllva-view://offline/old/open/40"),
            (
                LABEL,
                "GET",
                "syllva-view://offline/fresh_random_shelf/open/%2Ftmp",
            ),
            (
                LABEL,
                "GET",
                "syllva-view://offline/fresh_random_shelf/open/40?folder=x",
            ),
            (
                LABEL,
                "GET",
                "syllva-view://offline/fresh_random_shelf/api/settings/canvas",
            ),
            (
                LABEL,
                "GET",
                "syllva-view://offline:80/fresh_random_shelf/image/40",
            ),
            (LABEL, "GET", "https://offline/fresh_random_shelf/open/40"),
        ] {
            assert_eq!(route(label, token, &req(method, path)), None);
        }
        assert_eq!(
            escape("<img alt=\"a&b\">"),
            "&lt;img alt=&quot;a&amp;b&quot;&gt;"
        );
    }
}
