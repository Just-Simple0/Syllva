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
const generation = "a".repeat(32), successor = "b".repeat(32);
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
const projection = get("course-projection");
function assertProjectionStatus(text) {
  assert.equal(get("course-projection"), projection, "a status must not be replaced on update");
  assert.equal(projection.getAttribute("role"), "status"); // implicit aria-live=polite
  assert.equal(projection.getAttribute("aria-atomic"), "true");
  assert.equal(projection.closest("[hidden], [aria-hidden=true]"), null);
  assert.equal(projection.textContent, text);
}
assertProjectionStatus(""); // before the app and before a local course is selected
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
    const connectionLine = get("course-connection-state");
    assert.match(connectionLine.textContent, /Canvas 미연결/);
    assert.equal(connectionLine.getAttribute("role"), "status"); // polite live region
    assertProjectionStatus("");
    const textChanges = [];
    const observer = new w.MutationObserver(records => {
      for (const { target } of records) textChanges.push((target.nodeType === w.Node.TEXT_NODE ? target.parentElement : target)?.id);
    });
    for (const suffix of ["directory-state", "connection-state", "last-check", "projection", "comparison",
                          "archive-summary", "external", "record-summary", "activities", "materials", "network-state"]) {
      observer.observe(get("course-" + suffix), { childList: true, characterData: true, subtree: true });
    }
    for (const id of ["activity-filter-note", "material-filter-note"]) {
      observer.observe(get(id), { childList: true, characterData: true, subtree: true });
    }
    await actions.loadActivities({ polling: true });
    assert.deepEqual(textChanges.splice(0), [], "unchanged polls do not re-announce course fields");
    assert.equal(get("course-changes").disabled, true);
    get("course-materials").click();
    assert.equal(doc.activeElement, get("library-items-heading"));
    assert.equal(doc.querySelector("#workspace-nav [aria-current]").dataset.jump, "library-heading");
    assert.equal(visible("library-list").length, 1);
    assert.match(visible("library-list")[0], /A<> 자료/);

    // Focus follows the exact visible material, never a sibling with the same title.
    const libraryHeading = get("library-items-heading");
    const materialButton = id => [...get("library-list").querySelectorAll("[data-material]")]
      .find(button => button.dataset.material === id);
    const focusMaterial = () => {
      const button = materialButton("A-M01");
      button.focus();
      assert.equal(doc.activeElement, button);
      return button;
    };
    const keep = { ...item("A<>"), title: "같은 자료 제목" };
    const neighbor = { ...keep, material_id: "A-M02" };
    const readCatalog = items => {
      catalog = () => route({ courses, items });
      return actions.loadLocalCatalog();
    };
    const original = focusMaterial();
    await readCatalog([neighbor, item("B"), keep]);
    assert.equal(original.isConnected, false);
    assert.equal(doc.activeElement, materialButton("A-M01"));
    await readCatalog([neighbor, item("B")]);
    assert.equal(materialButton("A-M01"), undefined);
    assert.equal(doc.activeElement, libraryHeading, "a removed material returns focus to the list heading");

    await readCatalog([neighbor, item("B"), keep]);
    assert.equal(doc.activeElement, libraryHeading); // recovery never steals focus from the heading
    focusMaterial();
    await readCatalog([neighbor, item("B"), { ...keep, course_key: "B" }]);
    assert.equal(materialButton("A-M01").closest("li").hidden, true);
    assert.equal(doc.activeElement, libraryHeading, "a filtered replacement must not receive focus");

    await readCatalog([neighbor, item("B"), keep]);
    focusMaterial();
    let finishCatalog;
    catalog = () => new Promise(resolve => { finishCatalog = resolve; });
    const delayedCatalog = actions.loadLocalCatalog();
    const awayFromLibrary = get("course-reload");
    awayFromLibrary.focus();
    finishCatalog(route({ courses, items: [neighbor, item("B")] }));
    await delayedCatalog;
    assert.equal(doc.activeElement, awayFromLibrary, "an in-flight refresh must not pull focus back");
    await readCatalog([item("A<>"), item("B")]);

    get("material-filter-clear").click();
    assert.equal(visible("library-list").length, 2);
    assert.equal(doc.activeElement, get("library-items-heading"));
    choose(1);
    assert.match(connectionLine.textContent, /Canvas 연결 설정됨/);
    await Promise.resolve();
    assert.equal(textChanges.splice(0).filter(id => id === "course-connection-state").length, 1);
    assert.match(get("course-last-check").textContent, /처음 동기화하기 전/);
    assert.match(get("course-record-summary").textContent, /현재 과제 1건/);
    const since = "2026-12-01T08:30:00Z", through = "2026-12-02T09:45:00Z";
    const stamp = new w.Intl.DateTimeFormat("ko-KR", {dateStyle: "medium", timeStyle: "medium"}).format(Date.parse(through));
    const snapshot = { ...linked, last: { status: "COMPLETE", attempt_id: 1, finished_at: through },
      briefing: { since, through, count: 2, changes: [] },
      archive: { total: 5, checked: 4, saved: 2, skipped: 1, failed: 1 }, external_tool_count: 3,
      archive_changes: { previous: false, checked_at: through, changes: [{ change: "NEW_LOCAL_PDF", title: "PDF" }] } };
    const readSchool = async (course, extra = {}) => {
      status = () => route({ running: false, connection_generation: generation, courses: [course], ...extra });
      await actions.loadActivities();
    };
    const line = id => get("course-" + id).textContent;
    await readSchool(snapshot);
    assert.match(line("last-check"), /목록 확인 완료/);
    assert.ok(line("last-check").includes(stamp));
    assert.match(line("comparison"), /Canvas 목록 변경 2건/);
    assert.doesNotMatch(line("record-summary"), /Canvas 목록 변경|PDF/);
    assert.match(line("archive-summary"), /첨부 5건 중 원본 보관 확인 2건.*보관 제외 1건.*보관 실패 1건.*미확인 1건.*이번 확인에서.*PDF 1건/);
    assert.match(line("external"), /외부 도구 항목 3건.*Canvas 목록만 확인.*원본 미보관/);
    assert.doesNotMatch(line("external"), /링크만 확인/, "a module listing does not verify an external URL");
    assert.equal(line("materials"), "자료 기록 1건 보기", "catalog rows are not files or attachment receipts");
    choose(0);
    assert.equal(line("projection") + line("comparison") + line("archive-summary") + line("external"), "", "same title cannot inherit school records");
    choose(1);
    const warningSnapshot = { ...snapshot, last: { ...snapshot.last, reason: "COURSE_CODE_INVALID" } };
    await Promise.resolve(); // deliver the two selection updates before testing the next poll
    textChanges.length = 0;
    await readSchool(warningSnapshot);
    const warningText = "로컬 반영 확인 필요: 과목 코드 형식 때문에 일부 과제를 이 기기에 추가하지 못했습니다.";
    assertProjectionStatus(warningText);
    assert.deepEqual(textChanges.splice(0), ["course-projection"], "poll updates the mounted warning once");
    await actions.loadActivities({ polling: true });
    await actions.loadLocalCatalog();
    assert.deepEqual(textChanges.splice(0), [], "unchanged warnings and surrounding text do not mutate on refresh");
    choose(0);
    assertProjectionStatus("");
    choose(1);
    assertProjectionStatus(warningText);
    await Promise.resolve();
    assert.equal(textChanges.splice(0).filter(id => id === "course-projection").length, 2,
      "choosing away clears the warning, choosing back changes that same live region");

    catalog = () => route({}, 503);
    await actions.loadLocalCatalog();
    assert.equal(get("course-directory").hidden, true);
    assertProjectionStatus("");
    textChanges.length = 0;
    await actions.loadLocalCatalog();
    await actions.loadActivities({ polling: true });
    assert.deepEqual(textChanges.splice(0), [], "another catalog failure does not mutate already-cleared text");
    await readCatalog([item("A<>"), item("B")]);
    assertProjectionStatus(warningText); // same intended course after recovery
    for (const [reason, hint] of [["COURSE_CODE_INVALID", "과목 코드"], ["ID_SPACE_EXHAUSTED", "과제 번호"]]) {
      await readSchool({...snapshot, last: {...snapshot.last, reason}});
      assert.ok(line("projection").includes(hint) && line("projection").includes("추가하지 못했습니다"));
      assert.ok(!line("projection").includes(reason));
    }
    await readSchool({...snapshot, last: { status: "INCOMPLETE", reason: "PERMISSION_MISSING" },
      archive_changes: {...snapshot.archive_changes, previous: true}, external_tool_count: null});
    assert.match(connectionLine.textContent, /연결 설정됨/, "school access failure does not unlink the course");
    assert.match(line("last-check"), /학기 종료 여부는.*확인할 수 없습니다/);
    assertProjectionStatus(""); // never keep a projection warning without its matching receipt
    assert.match(line("comparison"), /마지막 완료 기록의 Canvas 목록 변경 2건/);
    assert.match(line("archive-summary"), /마지막 완료 목록의 보관 대상 첨부 5건.*보관 확인 2건.*이전 확인에서.*PDF 1건/);
    assert.doesNotMatch(line("external"), /\d+건/);
    assert.match(line("record-summary"), /현재 과제 1건/);
    await readSchool(snapshot, { running: true });
    assert.match(line("last-check"), /이 과목의 새 결과는 아직 확정되지/);
    assert.doesNotMatch(line("external"), /3건/);
    assert.doesNotMatch(line("archive-summary"), /PDF 1건/, "the in-progress same-attempt PDF delta is not a past collection");
    await readSchool({...snapshot, last: { status: "RUNNING" }}, {running: true});
    assert.match(line("last-check"), /이 과목의 Canvas 목록을 확인하는 중/);
    await readSchool({...snapshot, last: {...snapshot.last, finished_at: "2026-02-31T09:45:00Z"},
      briefing: {since: through, through: since, count: 0, changes: []}, archive: {...snapshot.archive, checked: 8},
      archive_changes: null, external_tool_count: null});
    assert.match(line("last-check"), /시각 미확인/);
    assert.match(line("comparison"), /비교 구간 미확인/);
    assert.equal(line("archive-summary"), "첨부 원본 보관 결과 미확인");
    assert.doesNotMatch(line("external"), /0건/);
    await readSchool({...snapshot, briefing: {since: null, through, count: 0, changes: []},
      archive: {total: 0, checked: 0, saved: 0, skipped: 0, failed: 0}, archive_changes: null});
    assert.match(line("comparison"), /첫 목록을 비교 기준/);
    assert.match(line("archive-summary"), /마지막 완료 목록에서 보관 대상으로 식별한 첨부 0건/);
    await readSchool({...linked, canvas_course_id: "33" }, {connection_generation: successor});
    assert.doesNotMatch([line("comparison"),line("archive-summary"),line("external")].join(" "), /PDF 1건|외부 도구 항목 3건|보관 확인 2건|목록 변경 2건/);
    await readSchool(snapshot);
    get("course-activities").click();
    assert.equal(doc.activeElement, get("activities-heading"));
    assert.equal(visible("activity-list").length, 1);
    assert.match(visible("activity-list")[0], /B 과제/);
    doc.querySelector('[data-jump="activities-heading"]').click();
    assert.equal(visible("activity-list").length, 2);
    get("course-changes").click();
    assert.equal(doc.activeElement.textContent, linked.name);
    assert.ok(get("canvas-briefing").contains(doc.activeElement));
    const firstHeading = doc.activeElement;
    await actions.loadActivities();
    assert.equal(doc.activeElement, firstHeading, "identical snapshot must keep the heading");
    const scoped = (round, scope = generation, id = linked.canvas_course_id) => () => route({
      running: false, connection_generation: scope, courses: [{ ...linked, canvas_course_id: id,
        last: { status: "COMPLETE", attempt_id: round }, briefing: {
          since: "2026-12-01", through: "2026-12-02", count: round, changes: [],
        },
      }],
    });
    // Reordering can move the same proven heading offscreen. Only reveal focus
    // when it was actually visible before; unfocused updates must not move the viewport.
    firstHeading.getBoundingClientRect = () => ({ top:30, bottom:52 });
    const scrolled = [];
    const originalScroll = w.HTMLElement.prototype.scrollIntoView;
    w.HTMLElement.prototype.scrollIntoView = function (opts) { if (this.tagName === "H3") scrolled.push([this, opts.block]); };
    status = scoped(2);
    await actions.loadActivities();
    assert.deepEqual(scrolled, [[get("canvas-briefing").querySelector("h3"), "nearest"]]);
    if (originalScroll) w.HTMLElement.prototype.scrollIntoView = originalScroll;
    else delete w.HTMLElement.prototype.scrollIntoView;
    assert.equal(firstHeading.isConnected, false);
    assert.equal(doc.activeElement, get("canvas-briefing").querySelector("h3"),
      "a changed snapshot restores focus in the same proven course");
    const away = get("notes-body");
    away.focus();
    assert.equal(doc.activeElement, away);
    status = scoped(3);
    await actions.loadActivities();
    assert.equal(doc.activeElement, away, "never steal focus after navigating away");
    get("course-changes").click();
    assert.equal(doc.activeElement, get("canvas-briefing").querySelector("h3"));
    status = scoped(4, successor);
    await actions.loadActivities();
    assert.notEqual(doc.activeElement, get("canvas-briefing").querySelector("h3"),
      "identical course key and remote ID cannot prove a different connection");
    get("course-changes").click();
    assert.equal(doc.activeElement, get("canvas-briefing").querySelector("h3"));
    status = scoped(5, successor, "33");
    await actions.loadActivities();
    assert.notEqual(doc.activeElement, get("canvas-briefing").querySelector("h3"),
      "a different Canvas course ID cannot inherit focus");
    choose(2);
    assert.match(get("course-materials").textContent, /0건/);
    get("course-materials").click();
    assert.equal(visible("library-list").length, 0);
    assert.match(get("material-filter-note").textContent, /빈 <b>과목<\/b> · Z · 이 기기에 저장된 자료 기록 0건/);
    choose(1);
    status = () => route({ running: false, courses: [{ ...linked, last: { status: "FAILED", reason: "INVALID_CREDENTIAL" } }] });
    await actions.loadActivities();
    assert.match(get("course-last-check").textContent, /만료·취소/);
    assert.doesNotMatch(get("course-record-summary").textContent, /Canvas 목록 변경|PDF 1건/);
    assert.equal(get("course-materials").disabled, false);
    status = () => route({ running: false, courses: [{ ...linked, last: { status: "FAILED", reason: "PERMISSION_MISSING" } }] });
    await actions.loadActivities();
    assert.match(get("course-last-check").textContent, /학기 종료 여부는.*확인할 수 없습니다/);
    get("course-activities").click();
    assert.equal(visible("activity-list").length, 1);
    await readSchool(warningSnapshot);
    assertProjectionStatus(warningText);
    status = () => route({}, 503);
    activities = () => route({}, 503);
    await actions.loadActivities();
    assert.equal(get("activity-list").children.length, 0);
    assert.match(get("activity-filter-note").textContent, /같은 이름 · B · .*목록을 확인하지 못했습니다/);
    assert.match(get("course-connection-state").textContent, /상태 미확인/);
    assertProjectionStatus("");
    assert.equal(line("comparison") + line("archive-summary") + line("external"), "", "an unreadable status must retire school evidence");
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
    await readSchool(warningSnapshot);
    assertProjectionStatus(warningText);
    assert.match(line("archive-summary"), /PDF 1건/);
    let releaseDisconnect;
    disconnect = () => new Promise(resolve => { releaseDisconnect = resolve; });
    get("canvas-forget").click();
    assertProjectionStatus("");
    assert.equal(line("comparison") + line("archive-summary") + line("external"), "", "retire old school receipts before the credential change finishes");
    assert.match(line("materials"), /자료 기록 1건/);
    const settingsGets = () => calls.filter(([u,m]) => u === "/api/settings/canvas" && m === "GET").length;
    const beforeChange = settingsGets();
    get("course-reload").click(); await tick();
    assert.equal(settingsGets(), beforeChange);
    account = () => route({ connected: false });
    status = () => route({ running: false, courses: [] });
    releaseDisconnect(route({ ok: true })); await tick();
    assert.match(get("canvas-status").textContent, /연결되지 않음/);

    const beforeRecovery = calls.filter(([u]) => u === "/api/canvas/courses").length;
    status = () => route({ running: false, courses: [] });
    activities = () => route({ activities: [activity("A<>"), activity("B")] });
    await actions.loadActivities();
    choose(1);
    get("course-activities").click();
    get("course-materials").click();
    const names = () => get("course-choice").options[get("course-choice").selectedIndex]?.textContent;
    assert.equal(names(), "같은 이름 · B");
    assert.equal(visible("activity-list").length, 1);
    assert.match(visible("activity-list")[0], /B 과제/);
    assert.match(visible("library-list")[0], /B 자료/);
    assert.match(get("material-filter-note").textContent, /같은 이름 · B ·/);

    let late; catalog = () => new Promise(resolve => { late = resolve; });
    const old = actions.loadLocalCatalog();
    catalog = () => route({}, 503);
    get("course-reload").click(); await tick();
    late(route({ courses, items: [item("A<>")] })); await old;
    assert.equal(get("course-directory").hidden, true);
    assert.match(get("course-directory-state").textContent, /읽지 못했습니다/);
    assert.match(get("activity-filter-note").textContent, /같은 이름 · B ·/);
    assert.equal(visible("activity-list").length, 1);
    assert.match(visible("activity-list")[0], /B 과제/);
    assert.equal(visible("library-list").length, 0);
    assert.doesNotMatch(get("course-directory-state").textContent, /아직 이 기기에 만든 과목이 없습니다/);

    catalog = () => route({ courses: courses.slice(0,2), items: [item("A<>"), item("B")] });
    get("course-reload").click(); await tick();
    assert.equal(get("course-directory").hidden, false);
    assert.equal(names(), "같은 이름 · B");
    assert.equal(visible("activity-list").length, 1);
    assert.match(visible("activity-list")[0], /B 과제/);
    assert.equal(visible("library-list").length, 1);
    assert.match(visible("library-list")[0], /B 자료/);
    assert.equal(calls.filter(([u]) => u === "/api/canvas/courses").length, beforeRecovery);

    catalog = () => route({ courses: [], items: [] });
    await actions.loadLocalCatalog();
    assert.equal(get("course-directory").hidden, true);
    assert.match(get("course-directory-state").textContent, /아직 이 기기에 만든 과목이 없습니다/);
    assert.equal(visible("activity-list").length, 0);
    assert.match(get("activity-filter-note").textContent, /B · 최근 로컬 목록에 없는 과목/);
    catalog = () => route({ courses: [courses[0]], items: [item("A<>")] });
    await actions.loadLocalCatalog();
    assert.equal(names(), "다른 과목을 선택하세요");
    assert.equal(get("course-activities").disabled, true);
    assert.equal(get("course-materials").disabled, true);
    assert.equal(visible("activity-list").length, 0);
    assert.equal(visible("library-list").length, 0);

    catalog = () => route({ courses, items: [item("A<>"), item("B")] });
    await actions.loadLocalCatalog();
    assert.match(get("course-directory-state").textContent, /3개/);
    assert.equal(names(), "같은 이름 · B");
    assert.match(visible("activity-list")[0], /B 과제/);
    assert.match(visible("library-list")[0], /B 자료/);
    choose(0); // a deliberate selection updates both existing scoped lists
    assert.equal(names(), "같은 이름 · A<>");
    assert.match(visible("activity-list")[0], /A<> 과제/);
    assert.match(visible("library-list")[0], /A<> 자료/);
    observer.disconnect();
    console.log("Course workspace: exact-key records, offline/auth/unknown, local recovery and explicit onboarding passed");
  } finally { w.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
