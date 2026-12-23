"use strict";
// First-use evidence navigation: local presentation only, synthetic reads.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const staticDir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(staticDir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/", runScripts: "outside-only", pretendToBeVisual: true,
});
const w = dom.window, doc = w.document, get = (id) => doc.getElementById(id);
const courses = [{ course_key: "H", name: "문화사" }, { course_key: "P", name: "심리학" }];
const records = courses.map(c => ({ ...c, material_id: c.course_key + "-M01", course_name: c.name,
  title: "강의자료", kind: "LECTURE", processing_status: "READY", verified: true }));
const assignment = { ...courses[0], course_name: "문화사", activity_id: "H-A01", title: "보고서",
  due_at: null, origin: "USER", submission_status: "NOT_SUBMITTED" };
const evidence = { evidence: [{ locator: "7페이지", parts: 1, part: 1, text: "합성 원문" }] };
const fixture = {
  "/api/session": { window_label: "main" }, "/api/library/items": { courses, items: records },
  "/api/intake/candidates": { candidates: [] }, "/api/activities": { activities: [assignment] },
  "/api/canvas/status": { running: false, courses: [] }, "/api/settings/canvas": { connected: false },
  "/api/activities/H-A01/context": { evidence: [] },
  "/api/study/sessions": { sessions: [{ course_name: "문화사", held_on: "2026-12-10", session_id: "H-S01" }] },
  "/api/study/sessions/H-S01/coverage": { materials: [], ranges: [] },
  "/api/study/sessions/H-S01/context": evidence,
};
const asked = [];
let releaseRead = null;
w.fetch = async (url, init) => {
  asked.push([init.method, url]);
  if (url === "/api/library/H-M01/context") {
    await new Promise(resolve => { releaseRead = resolve; });
    return { ok: true, status: 200, json: async () => evidence };
  }
  const data = fixture[url];
  return { ok: !!data, status: data ? 200 : 404, json: async () => data || {} };
};
const settle = () => new Promise(resolve => setImmediate(resolve));
const read = () => doc.querySelector("button[data-material='H-M01']");
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await settle();
    const heading = get("material-title"), back = get("material-back");
    const expectPanel = (title, where, action) => {
      assert.equal(get("material-section").hidden, false);
      assert.equal(get("material-section").getAttribute("aria-labelledby"), heading.id);
      assert.equal(heading.textContent, title);
      assert.equal(heading.tabIndex, -1);
      assert.equal(doc.activeElement, heading);
      assert.equal(get("material-origin").textContent, where);
      assert.equal(back.textContent, action);
    };
    const first = read(); first.focus(); first.click();
    expectPanel("강의자료", "보관함 · 자료 원문", "자료 목록으로 돌아가기");
    assert.ok(releaseRead);
    back.click();
    assert.equal(doc.activeElement, first, "go back to the exact row even when titles match");
    releaseRead();
    await settle();
    assert.equal(doc.activeElement, first, "a late excerpt must not pull the student back");
    assert.match(get("evidence-list").textContent, /합성 원문/);

    first.click();
    fixture["/api/library/items"] = { courses, items: [...records].reverse() };
    get("course-reload").click();
    await settle();
    assert.notEqual(read(), first);
    assert.equal(doc.activeElement, heading, "a refreshed list should not move focus out of a detail");
    back.click();
    assert.equal(doc.activeElement, get("library-items-heading"), "missing opener returns to list, not its namesake");
    releaseRead(); await settle();

    const selected = read(); selected.click();
    // A different course can hide the old material without replacing its button.
    get("course-choice").selectedIndex = 1;
    get("course-choice").dispatchEvent(new w.Event("change"));
    get("course-materials").click();
    assert.ok(selected.closest("[hidden]"));
    back.click();
    assert.equal(doc.activeElement, get("library-items-heading"));
    releaseRead(); await settle();

    const context = [...get("activity-list").querySelectorAll("button")].find(b => b.textContent === "학습 근거");
    context.focus(); context.click();
    expectPanel("보고서", "과목 · 과제의 학습 근거", "과제 목록으로 돌아가기");
    await settle();
    assert.match(get("evidence-list").textContent, /확인된 학습 근거가 없습니다/);
    back.click(); assert.equal(doc.activeElement, context);

    get("study-load").click(); await settle();
    const study = get("study-evidence-open");
    study.focus(); study.click();
    expectPanel("H-S01 · 확정한 진도 근거", "복습 · 차시 원문", "차시로 돌아가기");
    await settle();
    assert.match(get("evidence-list").textContent, /합성 원문/);
    back.click(); assert.equal(doc.activeElement, study);
    assert.equal(asked.filter(([, url]) => url === "/api/library/H-M01/context").length, 3);
    assert.ok(asked.every(([method]) => method === "GET"), "back and focus never make a write");
    console.log("source opening, same/removed/hidden row return, late result, assignment and session paths passed");
  } finally { w.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
