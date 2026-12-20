// C-18 harness (spec §10.5, design §5.4a): runs the real v2 UI (index.html + app.js) in jsdom
// against a scripted backend whose every string is hostile, then reports what the DOM contains.
// Used only by tests/contract/v2/test_v2_ui_xss.py. Never bundled.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const STATIC = process.argv[2];
const PAYLOADS = JSON.parse(process.argv[3]);
const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf8").replace(/<script[^>]*><\/script>/g, "");
const dom = new JSDOM(html, { url: "http://syllva.localhost/bootstrap#token123", runScripts: "outside-only", pretendToBeVisual: true });
const { window } = dom;
window.__xss = [];
window.alert = () => window.__xss.push("alert");
const p = (i) => PAYLOADS[i % PAYLOADS.length];
const items = PAYLOADS.map((_, i) => ({
  material_id: "NET-M0" + (i % 9 + 1), title: p(i), course_key: p(i + 1), course_name: p(i + 2), kind: p(i + 3),
  processing_status: "READY", verified: false, session_id: p(i + 4),
}));
const candidates = PAYLOADS.map((_, i) => ({
  candidate_id: "INT-" + i, state: "NEEDS_REVIEW", name: p(i), reason: p(i + 1), blockers: [p(i + 2)],
  suggested_kind: p(i + 3), material_id: null,
}));
const evidence = { material_id: "NET-M01", warnings: [{ code: p(0) }],
  evidence: PAYLOADS.map((x, i) => ({ locator: p(i + 1), part: 1, parts: 1, text: x })) };
const routes = {
  "POST /api/session": { csrf: "c", window_label: "main" },
  "GET /api/session": { window_label: "main" },
  "GET /api/library/items": { items, courses: items.map(m => ({ course_key: m.course_key, name: m.course_name })) },
  "GET /api/intake/candidates": { candidates },
  "GET /api/library/NET-M01/context": evidence,
  "GET /api/settings/canvas": { connected: true, needs_token: false, profile_id: "c" + "0".repeat(32), origin: p(5),
    display_name: p(1), token_set_at: p(2), file_hosts: [p(3)], courses: [] },
  "POST /api/canvas/sync": { started: true },
  "GET /api/activities": { activities: PAYLOADS.map((_, i) => ({ activity_id: "NET-A0" + (i % 9 + 1), title: p(i),
    due_at: p(i + 1), submission_status: "NOT_SUBMITTED", origin: "CANVAS", course_key: p(i + 3), course_name: p(i + 4),
    canvas_linked: true, canvas_active: i % 2 === 0 })) },
  "GET /api/canvas/status": { running: false, error: p(6), courses: PAYLOADS.map((_, i) => ({ canvas_course_id: "1",
    name: p(i), course_key: p(i + 1), last: { status: p(i + 2), reason: p(i + 3), started_at: p(i), finished_at: null },
    archive_changes: i === 0 ? { checked_at: "2026-12-13T12:00:00Z", previous: true,
      changes: [{ title: p(1), change: "NEW_LOCAL_PDF" }, { title: p(2), change: "REVISED_PDF" }] } : null,
    briefing: { since: p(i + 1), through: p(i + 2), count: 1, changes: [{ change: "DUE_CHANGED", kind: "ASSIGNMENT",
      title: "briefing: " + p(i), previous_due_at: p(i + 4), due_at: p(i + 5) }] } })) },
  "GET /api/canvas/courses": { courses: PAYLOADS.map((_, i) => ({ canvas_course_id: String(100 + i), name: p(i),
    code: p(i + 1), term_name: p(i + 2), linked_course_key: p(i + 3) })) },
};
routes["GET /api/study/sessions"] = { sessions: [
  { course_name: "Networks", held_on: "2026-09-08", session_id: "NET-S02" },
  { course_name: "Networks", held_on: "2026-09-01", session_id: "NET-S01" }
] };
routes["GET /api/study/sessions/NET-S02/coverage"] = { materials: [], ranges: [] };
routes["GET /api/study/sessions/NET-S01/coverage"] = { materials: [], ranges: [] };
routes["GET /api/study/sessions/NET-S01/context"] = { context_id: "synthetic-study", warnings: [],
  evidence: [{ locator: "NET-M01:p1", part: 1, parts: 1, text: p(0) },
    { locator: "NET-M01:p2", part: 1, parts: 1, text: "not selected" }] };
const previewRequests = [];
let resolveLate;

const examRequests = [];
const exams = [];
routes["GET /api/study/exams"] = { exams, courses: [{ course_key: "NET", name: p(0) }] };
routes["GET /api/study/exams/materials"] = { materials: [{ material_id: "NET-M01", title: p(1), kind: "LECTURE", source_version: 1 }] };
const syncRequests = [];
const syncActions = [];
const fixtureGeneration = "c".repeat(32);
const reconnectScenario = process.argv[4];
if (process.argv[5]) {
  routes["GET /api/canvas/status"].inbox = JSON.parse(process.argv[5]);
}
const archiveRequests = [];
if (reconnectScenario === "archived-pdf") {
  routes["GET /api/library/NET-M01/archived-pdf"] = { archive: { title: p(0), version: 2 } };
}
const nativeExam = [];
const examBegins = [];
if (reconnectScenario === "exam-native") {
  window.__TAURI__ = { core: { invoke: async (command, args) => {
    nativeExam.push({ command, args });
    exams[0].state = "CONFIRMED";
    return { status: "COMMITTED" };
  } } };
}
window.fetch = async (url, init) => {
  const key = ((init && init.method) || "GET") + " " + String(url).split("?")[0];
  if (key === "POST /api/library/NET-M01/archived-pdf") {
    archiveRequests.push({ data: JSON.parse(init.body), csrf: init.headers["X-Syllva-CSRF"] });
    if (archiveRequests.length === 1) throw new Error("synthetic transport error");
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  }
  if (key === "POST /api/canvas/sync") {
    syncRequests.push(init.headers["X-Syllva-CSRF"]);
    syncActions.push({ url, body: init.body ? JSON.parse(init.body) : null });
    if (reconnectScenario === "single-online-replaced" && syncRequests.length === 1) {
      return { ok: true, status: 202, json: async () => ({ started: true, connection_generation: fixtureGeneration }) };
    }
    if (reconnectScenario === "successor-online" && syncRequests.length === 1) {
      await new Promise((resolve) => window.setTimeout(() => {
        window.dispatchEvent(new window.Event("online"));
        resolve();
      }, 0));
      return { ok: true, status: 202, json: async () => ({ started: true, connection_generation: fixtureGeneration }) };
    }
    if (reconnectScenario && reconnectScenario !== "success-empty" && syncRequests.length === 1) {
      return { ok: false, status: 409, json: async () => ({ error: "SYNC_RUNNING", connection_generation: fixtureGeneration }) };
    }
  }
  if (key === "POST /api/study/sessions/NET-S01/evidence-preview") {
    previewRequests.push(JSON.parse(init.body));
    if (previewRequests.length > 1) await new Promise((resolve) => { resolveLate = resolve; });
    return { ok: true, status: 200, json: async () => ({ evidence: [
      { locator: "NET-M01:p1", part: 1, parts: 1, source_version: 1, text: p(0) }
    ] }) };
  }
  if (key === "POST /api/gate/begin" && reconnectScenario === "exam-native") {
    examBegins.push(JSON.parse(init.body));
    return { ok: true, status: 200, json: async () => ({ nonce_id: "synthetic-native-exam" }) };
  }
  if (key === "POST /api/study/exams") {
    const request = JSON.parse(init.body);
    examRequests.push(request);
    exams.splice(0, 1, { ...request, exam_id: "NET-E01", revision: examRequests.length, state: "PROVISIONAL" });
    return { ok: true, status: 201, json: async () => ({ exam_id: "NET-E01", revision: examRequests.length, state: "PROVISIONAL" }) };
  }
  let body = routes[key];
  if (key === "GET /api/canvas/status" && reconnectScenario === "success-empty") {
    const course = body.courses[0];
    body = { ...body, error: null, courses: [{ ...course, last: { status: "COMPLETE" },
      ...(syncRequests.length < 2 ? {} : { previous_changes: course.briefing,
        briefing: { since: "2026-12-01T00:00:00Z", through: "2026-12-01T00:01:00Z", count: 0, changes: [] } }),
    }] };
  } else if (key === "GET /api/canvas/status" && reconnectScenario && syncRequests.length === 1) {
    const results = reconnectScenario === "prior-failed" ? ["FAILED"]
      : reconnectScenario === "prior-mixed" ? ["FAILED", "COMPLETE"]
      : reconnectScenario === "prior-failed-with-fresh" ? ["FAILED", null]
      : reconnectScenario === "prior-incomplete-with-fresh" ? ["INCOMPLETE", null]
      : ["fresh-only", "fresh-inbox-incomplete", "fresh-inbox-connection-changed"].includes(reconnectScenario) ? [null] : ["COMPLETE"];
    const incompleteInbox = ["fresh-inbox-incomplete", "fresh-inbox-connection-changed", "complete-inbox-incomplete"].includes(reconnectScenario);
    body = { ...body, error: null,
      connection_generation: ["fresh-inbox-connection-changed", "successor-online", "single-online-replaced"].includes(reconnectScenario) ? "d".repeat(32) : fixtureGeneration,
      ...(incompleteInbox ? { inbox: { state: "INCOMPLETE" } } : {}),
      courses: results.map((status, index) => ({
      ...body.courses[index], auto_eligible: status !== null, last: status ? { status, attempt_id: 40 + index } : null,
    })) };
  }
  return { ok: body !== undefined, status: body ? 200 : 404, json: async () => body || { error: "NOT_FOUND" } };
};
window.eval(fs.readFileSync(path.join(STATIC, "app.js"), "utf8"));
// JSDOM emits DOMContentLoaded itself; do not bind handlers twice.
setTimeout(async () => {
  const doc = window.document;
  const open = doc.querySelector('[data-material="NET-M01"]');
  if (open) { open.click(); }
  const load = doc.getElementById("canvas-load");
  if (load) { load.click(); }
  window.dispatchEvent(new window.Event("online"));
  if (!["fresh-inbox-connection-changed", "successor-online", "single-online-replaced"].includes(reconnectScenario)) {
    window.dispatchEvent(new window.Event("online"));
  }
  await new Promise((r) => setTimeout(r, 50));
  if (reconnectScenario === "success-empty") {
    window.dispatchEvent(new window.Event("online"));
    await new Promise((r) => setTimeout(r, 50));
  }
  let archive = null;
  if (reconnectScenario === "archived-pdf") {
    const actions = doc.getElementById("material-actions");
    const button = [...actions.querySelectorAll("button")].find((b) => b.textContent === "보관된 PDF 저장 준비");
    const status = actions.querySelector('p[role="status"]');
    if (!button || !status) throw new Error("archived PDF controls are missing");
    button.click();
    await new Promise((r) => setTimeout(r, 5));
    const afterError = { enabled: !button.disabled, text: status.textContent };
    button.click();
    await new Promise((r) => setTimeout(r, 5));
    archive = { afterError, text: status.textContent, archiveRequests };
  }
  let study = null;
  if (reconnectScenario === "study-refresh") {
    const loadStudy = doc.getElementById("study-load");
    const select = doc.getElementById("study-session");
    const materialSection = doc.getElementById("material-section");
    loadStudy.click();
    await new Promise((r) => setTimeout(r, 20));
    select.value = "NET-S01";
    select.dispatchEvent(new window.Event("change"));
    await new Promise((r) => setTimeout(r, 20));
    doc.getElementById("study-evidence-open").click();
    await new Promise((r) => setTimeout(r, 20));
    const opened = !materialSection.hidden && doc.getElementById("evidence-list").textContent.includes(p(0));
    loadStudy.click();
    await new Promise((r) => setTimeout(r, 20));
    study = { opened, afterId: select.value, hidden: materialSection.hidden,
      evidence: doc.getElementById("evidence-list").textContent };
  }
  let preview = null;
  if (reconnectScenario === "study-preview") {
    doc.getElementById("study-load").click();
    await new Promise((r) => setTimeout(r, 30));
    const select = doc.getElementById("study-session");
    select.value = "NET-S01";
    select.dispatchEvent(new window.Event("change"));
    doc.getElementById("study-evidence-open").click();
    await new Promise((r) => setTimeout(r, 30));
    const [first] = doc.querySelectorAll("#study-pick-list input");
    first.click();
    const button = doc.getElementById("study-preview");
    const list = doc.getElementById("study-preview-list");
    button.click();
    await new Promise((r) => setTimeout(r, 20));
    const text = list.querySelector("pre").textContent;
    const noHtml = list.querySelector("img, script") === null;
    button.click();
    select.value = "NET-S02";
    select.dispatchEvent(new window.Event("change"));
    resolveLate();
    await new Promise((r) => setTimeout(r, 20));
    preview = { text, noHtml, requests: previewRequests,
      cleared: doc.getElementById("study-pick").hidden && list.textContent === "" };
  }
  let exam = null;
  if (reconnectScenario === "exam-draft" || reconnectScenario === "exam-native") {
    const examNode = (id) => doc.getElementById("exam-" + id);
    const pause = () => new Promise((r) => setTimeout(r, 25));
    examNode("load").click();
    await pause();
    const before = examNode("save").disabled;
    examNode("title").value = p(0);
    examNode("notice").value = "synthetic notice 1";
    examNode("first").value = "2";
    examNode("last").value = "3";
    examNode("add").click();
    examNode("form").dispatchEvent(new window.Event("submit", { cancelable: true }));
    await pause();
    const after = examNode("status").textContent;
    examNode("notice").value = "synthetic notice 2";
    examNode("form").dispatchEvent(new window.Event("submit", { cancelable: true }));
    await pause();
    const hiddenWithoutNative = examNode("confirm").hidden;
    if (reconnectScenario === "exam-native") {
      examNode("confirm").click();
      await pause();
    }
    exam = { before, after, examRequests, active: examNode("revise").value,
      confirmed: examNode("status").textContent, nativeExam, examBegins, hiddenWithoutNative,
      noHtml: examNode("form").querySelector("img, script") === null };
  }
  const tags = new Set([...doc.querySelectorAll("*")].map((e) => e.tagName.toLowerCase()));
  const attrs = [];
  for (const el of doc.querySelectorAll("*")) {
    for (const a of el.attributes) { attrs.push(a.name + "=" + a.value); }
  }
  process.stdout.write(JSON.stringify({
    tags: [...tags].sort(), attrs, text: doc.body.textContent, xss: window.__xss, hash: window.location.hash,
    briefing: doc.getElementById("canvas-briefing").textContent, syncRequests, syncActions, study, preview, exam, archive,
    inbox: doc.querySelector('[aria-label="Canvas 받은편지함"]')?.textContent || null,
  }));
}, 100);
