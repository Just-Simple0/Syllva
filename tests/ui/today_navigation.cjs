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
const tick = () => new Promise(resolve => setTimeout(resolve, 20));
const route = (data, code = 200) => ({ ok: code < 400, status: code, json: async () => structuredClone(data) });
function row(title, due_at, more = {}) {
  return { activity_id: title, course_name: "연습 과목", title, due_at, origin: "USER",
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
const calls = [];
w.fetch = async (url, init) => {
  calls.push([url,init.method]);
  if (url === "/api/session") return route({ csrf:"unit-only", window_label:"main" });
  if (url === "/api/activities") return activityReply();
  if (url === "/api/canvas/status") return route(status);
  if (url === "/api/settings/canvas") return route({ connected:false });
  if (url === "/api/intake/candidates") return route({ candidates:[] });
  if (url === "/api/library/items") return route({ items:[] });
  return route({}, 404);
};
const actions = w.eval(fs.readFileSync(path.join(dir, "app.js"), "utf8") + "\n;({ loadActivities, retireCanvasBriefing })");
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
    let firstResolve;
    activityReply = () => new Promise(resolve => { firstResolve = resolve; });
    const outdated = actions.loadActivities();
    actions.retireCanvasBriefing();
    assert.match(get("today-due-state").textContent,/확인하는 중/);
    firstResolve(route({ activities:records }));
    await outdated;
    assert.deepEqual(names(),[]);
    process.stdout.write("Today navigation and local activity states passed\n");
  } finally {
    w.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
