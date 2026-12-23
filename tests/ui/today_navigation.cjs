"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const dir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(dir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#synthetic-once", runScripts: "outside-only", pretendToBeVisual: true,
});
const w = dom.window, doc = w.document;
const get = id => doc.getElementById(id);
const sidebar = doc.querySelector(".sidebar");
let resizeSidebar;
w.ResizeObserver = class {
  constructor(callback) { resizeSidebar = callback; }
  observe(node) { assert.equal(node, sidebar); }
};
const tick = () => new Promise(resolve => setTimeout(resolve, 20));
const route = (data, code = 200) => ({ ok: code < 400, status: code, json: async () => structuredClone(data) });
function row(title, due_at, more = {}) {
  return { activity_id: title, course_key: "LAB", course_name: "연습 과목", title, due_at, origin: "USER",
    submission_status: "NOT_SUBMITTED", canvas_linked: false, canvas_active: true, ...more };
}
const records = [
  row("경계 다음", "2099-01-02T00:00:00Z"),
  row("현지 시각 정렬", "2099-01-02T02:00:00+09:00", { origin:"CANVAS", canvas_linked:true }),
  row("기준보다 일찍", "2099-01-01T16:15:00Z"),
  row("표시 한도 밖", "2099-02-01T00:00:00Z"),
  row("지난 과제", "2000-01-01T00:00:00Z"), row("날짜 미정", null), row("잘못된 날짜", "not-a-dateZ"),
  row("표준시 미상", "2098-02-03T12:00:00"),
  row("제출 완료", "2098-01-01T00:00:00Z", { submission_status:"SUBMITTED" }),
  row("사라짐", "2098-01-01T00:00:00Z", { origin:"CANVAS", canvas_linked:true, canvas_active:false }),
  row("연결 해제", "2098-01-01T00:00:00Z", { origin:"CANVAS", canvas_linked:false }),
];
let activityReply = () => route({ activities:records });
let status = { running:false, courses:[] };
let connection = { connected:true, display_name:"연습 Canvas", origin:"https://canvas.example.edu" };
let mutationReply, disconnectReply;
let now = Date.parse("2040-03-15T10:00:00Z");
w.Date.now = () => now;
const timers = new Map();
const setTimeoutNative = w.setTimeout.bind(w), clearTimeoutNative = w.clearTimeout.bind(w);
w.setTimeout = (fn, delay) => {
  if (fn.name !== "renderUpcoming") return setTimeoutNative(fn, delay);
  const key = Symbol();
  timers.set(key, { fn, delay });
  return key;
};
w.clearTimeout = id => typeof id === "symbol" ? timers.delete(id) : clearTimeoutNative(id);
const calls = [];
w.fetch = async (url, init) => {
  calls.push([url,init.method]);
  if (url === "/api/session") return route({ csrf:"unit-only", window_label:"main" });
  if (url === "/api/activities") return activityReply();
  if (url === "/api/canvas/status") return route(status);
  if (url === "/api/settings/canvas" && init.method === "DELETE") return disconnectReply();
  if (url === "/api/settings/canvas") return route(connection);
  if (url === "/api/canvas/courses") return route({ courses: [{
    canvas_course_id:"77", name:"연습 과목", code:"LAB", term_name:"샘플",
    linked_course_key:"LAB",
  }] });
  if (url === "/api/canvas/courses/77") return mutationReply();
  if (url === "/api/intake/candidates") return route({ candidates:[] });
  if (url === "/api/library/items") return route({ items:[] });
  return route({}, 404);
};
const actions = w.eval(fs.readFileSync(path.join(dir, "app.js"), "utf8") + "\n;({ loadActivities })");
(async () => {
  try {
    await tick();
    const headings = ["today-heading", "courses-heading", "library-heading", "study-heading"];
    const tabs = [...doc.querySelectorAll("#workspace-nav button")];
    const names = () => [...get("today-due-list").querySelectorAll(".deadline-name")].map(el => el.textContent);
    assert.deepEqual(names(), ["기준보다 일찍","현지 시각 정렬","경계 다음"]);
    assert.match(get("today-due-state").textContent, /이 기기에 저장된 미제출/);
    assert.match(get("today-due-state").textContent, /날짜를 읽을 수 없는 과제/);
    assert.ok(get("activity-list").textContent.includes("연결 해제"));
    assert.equal(w.location.hash, "");
    assert.deepEqual(tabs.map(x => x.dataset.jump), headings);
    assert.deepEqual([...doc.querySelectorAll(".workspace")].map(x=>x.getAttribute("aria-labelledby")), headings);
    assert.equal(new Set([...doc.querySelectorAll("[id]")].map(x => x.id)).size, doc.querySelectorAll("[id]").length);
    const text = get("notes-body");
    text.value = "작성 중인 단권화";
    const before = calls.length;
    for (const button of [...tabs, ...doc.querySelectorAll(".today-workspace [data-jump]")]) {
      button.click();
      const heading = get(button.dataset.jump);
      assert.equal(doc.activeElement, heading);
      assert.equal(heading.closest("[hidden]"), null);
      const current = doc.querySelectorAll("#workspace-nav [aria-current=location]");
      assert.equal(current.length, 1);
      assert.equal(current[0].dataset.jump, heading.closest(".workspace").getAttribute("aria-labelledby"));
    }
    assert.equal(text.value, "작성 중인 단권화");
    assert.equal(calls.length,before);
    assert.equal(w.location.hash,"");
    // Opening the Library's instructions should never launch a native operation or alter a draft.
    tabs.find(tab => tab.dataset.jump === "library-heading").click();
    const guide = get("library-heading").parentElement.querySelector("details.library-backup-guide");
    const summary = guide.querySelector("summary");
    assert.match(summary.textContent, /백업·복원 안내.*macOS/);
    assert.equal(guide.open, false);
    const transitions = [];
    guide.addEventListener("toggle", () => transitions.push(guide.open));
    summary.focus();
    summary.click();
    await tick(); // Do not let an immediate close coalesce away the opening event.
    assert.equal(guide.open, true);
    const steps = [...guide.querySelectorAll(".backup-steps > li")];
    assert.deepEqual(steps.map(s => s.querySelector("h3").textContent), [
      "1단계 백업 파일 만들기", "2단계 새 폴더에 복원하기", "3단계 읽기 전용으로 열기",
    ]);
    assert.deepEqual(steps.map(s => s.querySelector(".backup-menu-path").textContent), [
      "자료 → 학습 라이브러리 백업…", "자료 → 새 폴더로 학습 라이브러리 복원…", "복원본 → 복원본 읽기 전용으로 열기…",
    ]);
    assert.ok(steps[0].textContent.includes("새 .syllvabackup 파일"));
    assert.match(steps[1].textContent, /기존 상위 폴더/);
    assert.match(steps[2].textContent, /백업 파일이 아닌 복원으로 만든 폴더/);
    const pdfLimit = steps[2].querySelector(".section-note").textContent;
    assert.match(pdfLimit, /64 MiB를 넘는 PDF는 읽기 전용 창에서 미리 볼 수 없/);
    assert.match(pdfLimit, /열람 한도만으로는 백업 누락이나 복원 실패를 판단할 수 없/);
    assert.deepEqual([...guide.querySelectorAll(".backup-result-help .backup-key")].map(node => node.textContent),
      ["마지막 백업 결과 확인…", "마지막 복원 결과 확인…"]);
    assert.equal(guide.querySelector("a, button, input, form, select, textarea"), null);
    summary.click();
    await tick();
    assert.deepEqual(transitions, [true, false]);
    assert.equal(guide.open, false);
    assert.equal(doc.activeElement, summary);
    assert.equal(calls.length, before);
    assert.equal(text.value, "작성 중인 단권화");
    // A retained comparison, this attempt, and the account-wide Inbox are independent evidence.
    {
      const since = "2026-12-01T02:00:00+09:00", through = "2026-12-02T03:15:00+09:00";
      const quiet = { since, through, count:0, changes:[] };
      const delta = { ...quiet, count:1, changes:[{ kind:"ANNOUNCEMENT", change:"NEW", title:"샘플 공지" }] };
      const course = (id, state, briefing) => ({ canvas_course_id:id, course_key:"C"+id, name:"과목 "+id,
        last:{ status:state, finished_at:through, reason:state === "INCOMPLETE" ? "TIMEOUT" : null }, briefing });
      const courses = [course("1", "COMPLETE", quiet), course("2", "INCOMPLETE", quiet),
        course("3", "COMPLETE", { ...quiet, since:null }), course("4", "COMPLETE", delta)];
      courses[1].previous_changes = delta;
      courses[1].archive_changes = { previous:true, checked_at:through, changes:[{change:"NEW_LOCAL_PDF",title:"샘플 자료"}] };
      const inbox = { state:"INCOMPLETE", last_complete:{since,through,changed_threads:0} };
      status = { running:false, courses, inbox };
      const help = doc.querySelector(".briefing-help");
      help.open = true;
      help.querySelector("summary").focus();
      await actions.loadActivities();
      const cards = () => [...get("canvas-briefing").querySelectorAll("section")];
      const title = el => el.querySelector("h3").textContent;
      const card = id => cards().find(el => title(el) === "과목 "+id);
      const badge = id => card(id).querySelector(".briefing-badge").textContent;
      assert.deepEqual(cards().map(title), ["과목 4", "과목 2", "과목 3", "과목 1", "Canvas 받은편지함"]);
      assert.equal(badge("4"), "변경 확인");
      assert.match(card("4").textContent, /확인된 변경 1건.*샘플 공지/);
      assert.equal(badge("2"), "최근 확인 미완료");
      assert.match(card("2").textContent, /학교 서버 응답을 받지 못했습니다/);
      assert.match(card("2").textContent, /변경 여부를 확정할 수 없습니다/);
      assert.match(card("2").textContent, /이전에 확인된 변경 1건.*이전 확인에서 보관된 PDF 변경/);
      assert.doesNotMatch(card("2").textContent, /변경이 없습니다|TIMEOUT/);
      assert.equal(badge("3"), "첫 수집 기준");
      assert.doesNotMatch(card("3").textContent, /변경이 없습니다/);
      assert.match(card("1").textContent, /확인한 Canvas 목록에 변경이 없습니다/);
      const localized = new Intl.DateTimeFormat("ko-KR", {dateStyle:"medium", timeStyle:"medium"}).format(Date.parse(through));
      assert.ok(card("1").textContent.includes(localized));
      assert.doesNotMatch(get("canvas-sync-status").textContent, /COMPLETE|TIMEOUT|T03:15/);
      assert.doesNotMatch(cards().at(-1).textContent, /변경된 대화가 없습니다|샘플 공지/);
      assert.equal(help.open, true);
      assert.equal(doc.activeElement, help.querySelector("summary"));

      status = { ...status, error:"PROVIDER_UNAVAILABLE" };
      await actions.loadActivities();
      assert.match(card("4").textContent, /마지막 완료 기록의 변경 1건/);
      assert.doesNotMatch(card("1").textContent, /변경이 없습니다/);
      assert.doesNotMatch(card("4").textContent, /확인된 변경 1건/);
      // A complete list fetch can still fail to create a local assignment.
      for (const [reason, expected] of [["ID_SPACE_EXHAUSTED", /과제 번호/], ["COURSE_CODE_INVALID", /과목 코드/],
          ["UNKNOWN_NOTE", /로컬 반영 결과/]]) {
        const warned = course("5","COMPLETE",delta);
        warned.last.reason = reason;
        status = { running:false, courses:[warned] };
        await actions.loadActivities();
        assert.equal(badge("5"), "로컬 반영 확인 필요");
        assert.ok(!card("5").querySelector(".briefing-changed"));
        assert.match(card("5").textContent, expected);
        assert.match(get("canvas-sync-status").textContent, expected);
        assert.ok(!get("canvas-sync-status").textContent.includes(reason));
        assert.match(card("5").textContent, /확인된 변경 1건/);
      }
      const invalid = [undefined, "2026-02-31T10:00:00Z", since, "not-a-time"];
      for (const end of invalid) {
        status = { running:false, courses:[course("1","COMPLETE",{ ...quiet, since:through, through:end })] };
        await actions.loadActivities();
        assert.doesNotMatch(card("1").textContent, /변경이 없습니다/);
        assert.match(card("1").textContent, /시각 미확인/);
      }
    }
    {
      // Use device-local dates. "Tomorrow" is the next calendar day, not a rolling 24h window.
      const start = now;
      now = new Date(2040, 2, 15, 22, 50).getTime();
      const due = (day, hour) => new Date(2040, 2, day, hour).toISOString();
      activityReply = () => route({ activities:[row("오늘",due(15,23)),row("내일",due(16,23)),row("다음",due(17,10))] });
      await actions.loadActivities();
      const stamps = () => Array.from(get("today-due-list").querySelectorAll(".deadline-stamp"), n => n.textContent);
      assert.match(stamps()[0], /^오늘 마감/);
      assert.match(stamps()[1], /^내일 마감/);
      assert.doesNotMatch(stamps()[2], /^(오늘|내일)/);
      const oldCalls = calls.length;
      now = new Date(2040, 2, 16, 0, 1).getTime();
      w.dispatchEvent(new w.Event("focus"));
      assert.deepEqual(names(), ["내일", "다음"]);
      assert.match(stamps()[0], /^오늘 마감/);
      assert.match(stamps()[1], /^내일 마감/);
      assert.equal(calls.length, oldCalls);
      now = start;
    }
    activityReply = () => route({},503);
    status = { running:false, error:"synthetic", courses:[] };
    await actions.loadActivities();
    assert.deepEqual(names(),[]);
    assert.match(get("today-due-state").textContent,/확인할 수 없습니다/);
    assert.doesNotMatch(get("canvas-briefing").textContent,/연결한 Canvas 과목이 없습니다/);
    activityReply = () => route({});
    await actions.loadActivities();
    assert.match(get("today-due-state").textContent,/확인할 수 없습니다/);
    activityReply = () => route({ activities:[null] });
    await actions.loadActivities();
    assert.match(get("today-due-state").textContent,/확인할 수 없습니다/);
    activityReply = () => route({ activities:[row("시간대 없음","2098-12-28T15:00:00")] });
    await actions.loadActivities();
    assert.match(get("today-due-state").textContent,/확정할 수 없습니다/);
    activityReply = () => route({ activities:[] });
    await actions.loadActivities();
    assert.match(get("today-due-state").textContent,/이 기기에 저장된.*예정된 마감이 없습니다/);
    const state = () => get("today-due-state").textContent;
    const windowReturns = () => w.dispatchEvent(new w.Event("focus"));
    const chooseToday = () => tabs[0].click();
    const start = now;
    const deadlines = [1, 2, 3, 4].map(n => row("예정 " + n, new Date(start + n * 10_000).toISOString()));
    activityReply = () => route({ activities:deadlines });
    await actions.loadActivities();
    const readNote = state(), callsAfterRead = calls.length;
    assert.deepEqual(names(), ["예정 1","예정 2","예정 3"]);
    assert.equal(timers.size, 1);
    let [key, scheduled] = timers.entries().next().value;
    assert.equal(scheduled.delay,10_001);
    now = start + 15_000;
    timers.delete(key);
    scheduled.fn();
    assert.deepEqual(names(),["예정 2","예정 3","예정 4"], "expiry must also reveal the formerly fourth deadline");
    now = start + 25_000;
    chooseToday();
    assert.deepEqual(names(),["예정 3","예정 4"]);
    now = start + 35_000;
    windowReturns();
    assert.deepEqual(names(),["예정 4"]);
    now = start + 41_000;
    doc.dispatchEvent(new w.Event("visibilitychange"));
    assert.deepEqual(names(),[]);
    assert.match(state(),/예정된 마감이 없습니다/);
    assert.equal(state().split(" 조회 ")[1], readNote.split(" 조회 ")[1], "clock update is not a new read");
    assert.equal(calls.length,callsAfterRead, "expiry, return and wake issue no requests");

    // Begin with a populated course-list and Today, then force each uncertain write
    // result through the public form. A stale GET or an already queued timer must
    // not repaint the retired binding. Only an explicit, successful reload may recover it.
    const reload = get("canvas-load");
    const submitLink = () => get("canvas-courses").querySelector("form")
      .dispatchEvent(new w.Event("submit", { cancelable:true }));
    reload.click();
    await tick();
    for (const failure of [
      () => route({ error:"INTERNAL_ERROR" }, 503),
      () => route({ error:"CONNECTION_CHANGED" }, 409),
      () => { throw new Error("synthetic lost reply"); },
    ]) {
      activityReply = () => route({ activities:records });
      await actions.loadActivities();
      assert.ok(names().includes("현지 시각 정렬"));
      let finishOld;
      activityReply = () => new Promise(resolve => { finishOld = resolve; });
      const superseded = actions.loadActivities();
      const staleTimer = [...timers.values()][0].fn;
      mutationReply = failure;
      const beforeMutation = calls.length;
      submitLink();
      await tick();
      assert.deepEqual(calls.slice(beforeMutation), [["/api/canvas/courses/77","PUT"]]);
      assert.deepEqual(names(),[]);
      assert.match(state(),/목록을 숨겼습니다.*Canvas 과목 불러오기/);
      assert.doesNotMatch(state(),/중입니다|예정된 마감이 없습니다/);
      assert.equal(timers.size,0);
      chooseToday();
      windowReturns();
      staleTimer();
      finishOld(route({ activities:records }));
      await superseded;
      assert.deepEqual(names(),[]);
      assert.match(state(),/목록을 숨겼습니다/);

      let finishNew;
      activityReply = () => new Promise(resolve => { finishNew = resolve; });
      reload.click();
      await tick();
      assert.match(state(),/불러오는 중/,"a fresh course reload has actually started a read");
      const newRecords = [row("현재 기록", "2099-01-15T12:00:00Z")];
      finishNew(route({ activities:newRecords }));
      await tick();
      assert.deepEqual(names(),["현재 기록"]);
      assert.match(state(),/가까운 마감/);
      assert.equal(reload.disabled,false);
    }

    // Explicit profile retirement fences both old replies and reads started
    // during the setting change. After disconnect, the local DB can still report
    // USER records but other-profile Canvas history cannot enter Today.
    let releaseDisconnect, finishProfileRead;
    disconnectReply = () => new Promise(resolve => { releaseDisconnect = resolve; });
    activityReply = () => new Promise(resolve => { finishProfileRead = resolve; });
    const oldProfile = actions.loadActivities();
    const allRows = () => [...get("activity-list").children].map(n => n.firstChild.textContent);
    assert.equal(get("activity-filter-clear").hidden, true); // All, not a course filter
    assert.match(allRows()[0], /현재 기록/);
    const oldButton = get("activity-list").querySelector("button");
    oldButton.focus();
    get("canvas-forget").click();
    assert.deepEqual(allRows(), []);
    assert.equal(doc.activeElement, get("activities-heading"));
    const beforeStaleClick = calls.length;
    oldButton.click();
    assert.equal(calls.length, beforeStaleClick);
    assert.deepEqual(names(),[]);
    assert.match(state(),/목록을 숨겼습니다/);
    const beforeTransitionRead = calls.length;
    await actions.loadActivities();
    assert.equal(calls.length,beforeTransitionRead);
    windowReturns();
    assert.deepEqual(names(),[]);
    connection = { connected:false };
    activityReply = () => route({ activities:[
      row("개인 과제", "2099-01-15T12:00:00Z"),
      row("끊은 연결 기록", "2099-01-15T11:00:00Z",{ origin:"CANVAS", canvas_linked:false, canvas_active:false }),
    ] });
    releaseDisconnect(route({ ok:true }));
    await tick();
    finishProfileRead(route({ activities:records }));
    await oldProfile;
    assert.deepEqual(names(),["개인 과제"]);
    assert.deepEqual(allRows(), ["연습 과목 · 개인 과제", "연습 과목 · 끊은 연결 기록"]);
    assert.match(get("canvas-status").textContent,/연결되지 않음/);

    // An activity read failure also removes All rows and fences a previous read.
    const otherFocus = get("notes-body");
    otherFocus.focus();
    let releaseOlderRead;
    activityReply = () => new Promise(resolve => { releaseOlderRead = resolve; });
    const older = actions.loadActivities();
    activityReply = () => route({}, 503);
    await actions.loadActivities();
    assert.deepEqual(allRows(), []);
    assert.equal(doc.activeElement, otherFocus);
    releaseOlderRead(route({ activities: records }));
    await older;
    assert.deepEqual(allRows(), []);
    activityReply = () => route({ activities: [row("최신 과제", null)] });
    await actions.loadActivities();
    assert.deepEqual(allRows(), ["연습 과목 · 최신 과제"]);
    activityReply = () => route({ activities: [row("키 없음", null, { course_key: undefined })] });
    await actions.loadActivities();
    assert.deepEqual(allRows(), []);
    assert.match(get("activity-filter-note").textContent, /목록을 확인하지 못했습니다/);

    // Layout is faked here; real WebKit verifies wrapping and navigation geometry.
    const measuredOffset = () => doc.documentElement.style.getPropertyValue("--sticky-sidebar-block-size");
    sidebar.style.setProperty("--allow-sticky-header", "1");
    w.innerHeight = 780;
    let headerHeight = 175, top = 45;
    sidebar.getBoundingClientRect = () => ({ height:headerHeight });
    resizeSidebar();
    assert.equal(measuredOffset(), "175px");
    assert.equal(sidebar.hasAttribute("data-sticky"), true);
    const field = get("canvas-origin"), adjustments = [];
    field.getBoundingClientRect = () => ({ top,bottom:top+30 });
    field.scrollIntoView = options => { adjustments.push(options.block); top = headerHeight + 14; };
    field.focus({ preventScroll:true });
    assert.deepEqual(adjustments, ["start"]);
    // Compact header cannot cover the currently focused field when it grows.
    headerHeight = 226;
    resizeSidebar();
    assert.deepEqual(adjustments, ["start","start"]);
    assert.equal(measuredOffset(), "226px");
    // Too tall to pin: keep all the content in natural page flow.
    headerHeight = 300;
    resizeSidebar();
    assert.equal(sidebar.hasAttribute("data-sticky"), false);
    assert.equal(measuredOffset(), "0px");
    headerHeight = 115;
    resizeSidebar();
    assert.equal(sidebar.hasAttribute("data-sticky"), true);
    assert.equal(measuredOffset(), "115px");
    sidebar.style.removeProperty("--allow-sticky-header");
    w.dispatchEvent(new w.Event("resize"));
    assert.equal(measuredOffset(), "0px");
    assert.equal(sidebar.hasAttribute("data-sticky"), false);
    process.stdout.write("Today navigation and local activity states passed\n");
  } finally {
    w.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
