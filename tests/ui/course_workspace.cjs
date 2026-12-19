"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const dir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(dir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#fixture", runScripts: "outside-only", pretendToBeVisual: true,
});
const w = dom.window, doc = w.document, get = id => doc.getElementById(id);
const tick = () => new Promise(resolve => setTimeout(resolve, 12));
const route = (data, status = 200) => ({ ok: status < 400, status, json: async () => structuredClone(data) });
const courses = [{ course_key: "A<>", name: "같은 이름" }, { course_key: "B", name: "같은 이름" },
  { course_key: "Z", name: "빈 <b>과목</b>" }];
const item = key => ({ material_id: key === "B" ? "B-M01" : "A-M01", title: key + " 자료", course_key: key,
  course_name: "같은 이름", kind: "LECTURE", processing_status: "READY", verified: false });
const activity = key => ({ activity_id: key === "B" ? "B-A01" : "A-A01", title: key + " 과제", course_key: key,
  course_name: "같은 이름", submission_status: "NOT_SUBMITTED", origin: "USER", due_at: null });
let catalog = () => route({ courses, items: [item("A<>"), item("B")] });
let activities = () => route({ activities: [activity("A<>"), activity("B")] });
const linked = { course_key: "B", canvas_course_id: "22", name: "학교에서의 다른 이름", last: null, briefing: null };
let status = () => route({ running: false, courses: [linked] });
let school = () => route({ courses: [] }), disconnect = () => route({});
let account = () => route({ connected: true, courses: [], display_name: "학교", origin: "fixture" });
const calls = [];
w.fetch = async (url, init) => {
  calls.push([url, init.method]);
  if (url === "/api/session") return route({ csrf: "fixture", window_label: "main" });
  if (url === "/api/library/items") return catalog();
  if (url === "/api/activities") return activities();
  if (url === "/api/canvas/status") return status();
  if (url === "/api/settings/canvas" && init.method === "DELETE") return disconnect();
  if (url === "/api/settings/canvas") return account();
  if (url === "/api/intake/candidates") return route({ candidates: [] });
  if (url === "/api/canvas/courses") return school();
  if (url === "/api/canvas/sync?automatic=1") return route({ started: false, error: "TOKEN_NOT_SET" }, 409);
  return route({}, 404);
};
const actions = w.eval(fs.readFileSync(path.join(dir, "app.js"), "utf8") + "\n;({ loadActivities,loadLocalCatalog })");
const visible = id => [...get(id).children].filter(row => !row.hidden).map(row => row.textContent);
const choose = n => { get("course-choice").selectedIndex = n; get("course-choice").dispatchEvent(new w.Event("change")); };
(async () => {
  try {
    await tick();
    assert.equal(get("canvas-management").open, false);
    assert.ok(get("course-directory").compareDocumentPosition(get("canvas-section")) & w.Node.DOCUMENT_POSITION_FOLLOWING);
    assert.deepEqual([...get("course-choice").options].map(o => o.textContent),
      ["같은 이름 · A<>", "같은 이름 · B", "빈 <b>과목</b> · Z"]);
    assert.equal(get("course-directory").querySelector("b"), null);
    assert.ok([...get("course-choice").options].every(o => !o.value.includes("<")));
    assert.match(get("course-connection-state").textContent, /Canvas 미연결/);
    assert.equal(get("course-changes").disabled, true);
    get("course-materials").click();
    assert.equal(doc.activeElement, get("library-items-heading"));
    assert.equal(doc.querySelector("#workspace-nav [aria-current]").dataset.jump, "library-heading");
    assert.equal(visible("library-list").length, 1);
    assert.match(visible("library-list")[0], /A<> 자료/);
    get("material-filter-clear").click();
    assert.equal(visible("library-list").length, 2);
    assert.equal(doc.activeElement, get("library-items-heading"));
    choose(1);
    assert.match(get("course-connection-state").textContent, /Canvas 연결 과목/);
    assert.match(get("course-last-check").textContent, /처음 동기화하기 전/);
    assert.match(get("course-record-summary").textContent, /현재 과제 1건/);
    status = () => route({ running: false, courses: [{ ...linked, last: { status: "COMPLETE", attempt_id: 1 },
      briefing: { since: "2026-12-01", through: "2026-12-02", count: 2, changes: [] },
      archive_changes: { previous: false, checked_at: "2026-12-02", changes: [{ change: "NEW_LOCAL_PDF", title: "PDF" }] }
    }] });
    await actions.loadActivities();
    assert.match(get("course-record-summary").textContent, /Canvas 목록 변경 2건.*PDF 1건/);
    get("course-activities").click();
    assert.equal(doc.activeElement, get("activities-heading"));
    assert.equal(visible("activity-list").length, 1);
    assert.match(visible("activity-list")[0], /B 과제/);
    doc.querySelector('[data-jump="activities-heading"]').click();
    assert.equal(visible("activity-list").length, 2);
    get("course-changes").click();
    assert.equal(doc.activeElement.textContent, linked.name);
    assert.ok(get("canvas-briefing").contains(doc.activeElement));
    choose(2);
    assert.match(get("course-materials").textContent, /0건/);
    get("course-materials").click();
    assert.equal(visible("library-list").length, 0);
    assert.match(get("material-filter-note").textContent, /빈 <b>과목<\/b> · 이 기기에 저장된 보관 자료 0건/);
    choose(1);
    status = () => route({ running: false, courses: [{ ...linked, last: { status: "FAILED", reason: "INVALID_CREDENTIAL" } }] });
    await actions.loadActivities();
    assert.match(get("course-last-check").textContent, /만료·취소/);
    assert.doesNotMatch(get("course-record-summary").textContent, /Canvas 목록 변경|PDF 1건/);
    assert.equal(get("course-materials").disabled, false);
    status = () => route({ running: false, courses: [{ ...linked, last: { status: "FAILED", reason: "PERMISSION_MISSING" } }] });
    await actions.loadActivities();
    assert.match(get("course-last-check").textContent, /학기 종료 여부는.*확인할 수 없습니다/);
    status = () => route({}, 503);
    activities = () => route({}, 503);
    await actions.loadActivities();
    assert.match(get("course-connection-state").textContent, /상태 미확인/);
    assert.equal(get("course-activities").disabled, true);
    assert.equal(get("course-changes").disabled, true);
    get("course-materials").click();
    assert.match(visible("library-list")[0], /B 자료/);
    assert.equal(calls.filter(([url]) => url === "/api/canvas/courses").length, 0);
    assert.equal(calls.filter(([,method]) => method !== "GET").length, 1); // bootstrap only
    get("course-reload").click(); await tick();
    assert.equal(calls.filter(([url]) => url === "/api/canvas/courses").length, 0);
    w.dispatchEvent(new w.Event("offline"));
    assert.match(get("course-network-state").textContent, /오프라인/);
    w.dispatchEvent(new w.Event("online")); await tick();
    assert.match(get("course-network-state").textContent, /네트워크가 돌아/);
    w.document.querySelector('[data-jump="canvas-heading"]').click();
    assert.equal(get("canvas-management").open, true);
    assert.equal(doc.activeElement, get("canvas-heading"));
    assert.deepEqual([...get("canvas-management").querySelectorAll("h3")].slice(0,3).map(h=>h.textContent),
      ["1. 학교 계정 연결","2. 가져올 과목 선택","3. 로컬 과목에 연결"]);
    get("canvas-load").click(); await tick();
    assert.match(get("canvas-course-list-state").textContent, /학교가 이번 조회에서 반환한 과목이 없습니다/);
    school = () => route({ error: "INVALID_CREDENTIAL" }, 403);
    get("canvas-load").click(); await tick();
    assert.match(get("canvas-course-list-state").textContent, /만료·취소/);
    // A local recovery click must not re-read the old profile during a credential change.
    let releaseDisconnect;
    disconnect = () => new Promise(resolve => { releaseDisconnect = resolve; });
    get("canvas-forget").click();
    const settingsGets = () => calls.filter(([u,m]) => u === "/api/settings/canvas" && m === "GET").length;
    const beforeChange = settingsGets();
    get("course-reload").click(); await tick();
    assert.equal(settingsGets(), beforeChange);
    account = () => route({ connected: false });
    releaseDisconnect(route({ ok: true })); await tick();
    assert.match(get("canvas-status").textContent, /연결되지 않음/);

    let late; catalog = () => new Promise(resolve => { late = resolve; });
    const old = actions.loadLocalCatalog();
    catalog = () => route({}, 503);
    await actions.loadLocalCatalog();
    late(route({ courses, items: [item("B")] })); await old;
    assert.equal(get("course-directory").hidden, true);
    assert.match(get("course-directory-state").textContent, /읽지 못했습니다/);
    catalog = () => route({ courses: [], items: [] });
    await actions.loadLocalCatalog();
    assert.match(get("course-directory-state").textContent, /아직 이 기기에 만든 과목이 없습니다/);
    catalog = () => route({ courses, items: [] });
    await actions.loadLocalCatalog();
    assert.match(get("course-directory-state").textContent, /3개/);
    assert.equal(get("course-directory").hidden, false);
    console.log("Course workspace: exact-key records, offline/auth/unknown, local recovery and explicit onboarding passed");
  } finally { w.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
