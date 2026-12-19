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
    for (const button of [...tabs, ...doc.querySelectorAll(".jump-row button"), doc.querySelector(".section-head button")]) {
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
