"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const root = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(root, "index.html"), "utf8"), {
  url: "http://syllva.localhost/", runScripts: "outside-only",
});
const w = dom.window;
const get = (id) => w.document.getElementById("notes-" + id);
const api = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise((resolve) => setTimeout(resolve, 15));
const loc = { material_id: "NET-M01", unit: "PAGE", start: 2, end: 2, part: 1 };
const saved = [{ section: 1, revision: 1, title: "Original", body: "Initial",
  change_reason: "Initial", citation: loc }, { section: 2, revision: 1, title: "Keep",
  body: "Unaffected", change_reason: "Initial", citation: null }];
let lastPreview, lastSave, scopeCurrent = true, deferPreview = null, deferSnapshot = null, deferSave = null;
let deferLibrary = null, deferIndex = null;
const extraLoc = { ...loc, start: 121, end: 123 };
const timeLoc = { ...loc, unit: "SECOND", start: 3599, end: 3601, part: 2 };
const zeroLoc = { ...timeLoc, start: 0, end: 0 };
const unknownLoc = { ...loc, unit: "UNKNOWN" };
w.fetch = async (url, init) => {
  if (url === "/api/session") return api({ window_label: "main" });
  if (url === "/api/library/items") {
    if (deferLibrary) await deferLibrary;
    return api({ items: [] });
  }
  if (url === "/api/intake/candidates") return api({ candidates: [] });
  if (url.endsWith("/canvas-replacement")) return api({ state: "READY" });
  if (url === "/api/study/notes-index") {
    if (deferIndex) await deferIndex;
    return api({ exams: [{ exam_id: "E1", course_key: "NET", title: "Synthetic" }], next_before: 8 });
  }
  if (url === "/api/study/notes-index?before=8") return api({ exams: [{ exam_id: "E2", course_key: "NET", title: "Older" }] });
  if (url === "/api/study/notes/E1?offset=120") {
    return api({ scope_revision: 1, sections: saved.map((entry) => ({ ...entry })), locators: [extraLoc, timeLoc, zeroLoc, unknownLoc], locator_offset: 120, locators_truncated: false });
  }
  if (url === "/api/study/notes/E1" || url === "/api/study/notes/E2" || url === "/api/study/notes/E1?offset=0") {
    const data = scopeCurrent ? { scope_revision: 1, sections: saved.map((entry) => ({ ...entry })), locators: [loc], locator_offset: 0, locators_truncated: true } :
      { scope_revision: null, sections: saved.map((entry) => ({ ...entry, citation: null })), locators: [] };
    if (deferSnapshot) await deferSnapshot;
    return api(data);
  }
  if (url.endsWith("/preview")) {
    lastPreview = JSON.parse(init.body);
    if (deferPreview) await deferPreview;
    return api({ preview_token: "synthetic", before: saved[0], after: lastPreview });
  }
  if (url.endsWith("/save")) {
    lastSave = JSON.parse(init.body);
    if (deferSave) {
      await deferSave;
      return api({}, 409);
    }
    const prev = saved[0];
    saved[0] = { ...prev, revision: 2, title: lastSave.title, body: lastSave.body, change_reason: lastSave.change_reason };
    return api({ section: 1, revision: 2 }, 201);
  }
  return api({}, 404);
};
function submit() {
  get("edit").dispatchEvent(new w.Event("submit", { cancelable: true }));
}
w.eval(fs.readFileSync(path.join(root, "app.js"), "utf8") +
  "\nwindow.testMutations = { beginPracticeScopeMutation, finishPracticeScopeMutation, beginNoteSourceMutation, observeNoteCanvasStatus, renderReview };");
(async () => {
  try {
    await tick();
    get("load").click();
    await tick();
    get("exam").value = "E1";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("edit").hidden, false);
    assert.equal(get("body").value, "Initial");
    assert.equal(get("citation").selectedOptions[0].textContent, "NET-M01 · 2페이지 · 구간 1");
    assert.match(get("document").textContent, /근거: NET-M01 · 2페이지 · 구간 1/);
    assert.match(get("document").textContent, /근거 재확인 필요/);
    const text = "<img src=x onerror=alert(1)> 2 × 3";
    get("body").value = text;
    get("reason").value = "Missing lab arrived";
    submit();
    await tick();
    assert.equal(lastPreview.expected_revision, 1);
    assert.deepEqual(lastPreview.citation, loc);
    assert.equal(get("review").hidden, false);
    assert.equal(get("diff").querySelector("img"), null);
    assert.match(get("diff").textContent, /<img src=x/);
    get("body").dispatchEvent(new w.Event("input", { bubbles: true }));
    assert.equal(get("review").hidden, true);
    get("save").click();
    assert.equal(lastSave, undefined);
    submit();
    await tick();
    get("save").click();
    await tick();
    assert.deepEqual(lastSave, { ...lastPreview, preview_token: "synthetic" });
    assert.match(get("document").textContent, /Unaffected/);
    assert.match(get("document").textContent, /<img src=x/);
    assert.equal(get("document").querySelector("img"), null);
    get("next-source").click();
    await tick();
    assert.deepEqual([...get("citation").options].slice(1).map(o => o.textContent), [
      "NET-M01 · 121–123페이지 · 구간 1", "NET-M01 · 전사 00:59:59–01:00:01 (시:분:초) · 구간 2",
      "NET-M01 · 전사 00:00:00 (시:분:초) · 구간 2", "위치 미확인",
    ]);
    get("prev-source").click();
    await tick();
    get("citation").value = "0";
    let releasePreview;
    deferPreview = new Promise((resolve) => { releasePreview = resolve; });
    get("reason").value = "Another edit";
    submit();
    await tick();
    w.testMutations.beginPracticeScopeMutation("E1");
    assert.doesNotMatch(get("document").textContent, /NET-M01/);
    assert.equal(get("review").hidden, true);
    assert.equal(get("edit").hidden, true);
    scopeCurrent = false;
    w.testMutations.finishPracticeScopeMutation("E1", true);
    await tick();
    releasePreview();
    await tick();
    assert.equal(get("review").hidden, true, "late preview for stale scope reopened approval");
    assert.match(get("document").textContent, /근거 재확인 필요/);
    assert.match(get("document").textContent, /Unaffected/);

    scopeCurrent = true;
    let releaseSnapshot;
    deferSnapshot = new Promise((resolve) => { releaseSnapshot = resolve; });
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    const finishSource = w.testMutations.beginNoteSourceMutation();
    scopeCurrent = false;
    const old = deferSnapshot;
    deferSnapshot = null;
    finishSource(true);
    await tick();
    releaseSnapshot();
    await old;
    await tick();
    assert.doesNotMatch(get("document").textContent, /NET-M01/, "late source snapshot repainted outdated evidence");
    assert.match(get("document").textContent, /근거 재확인 필요/);
    scopeCurrent = true;
    get("load").click();
    await tick();
    assert.match(get("document").textContent, /NET-M01/);
    w.testMutations.beginPracticeScopeMutation("E1");
    w.testMutations.finishPracticeScopeMutation("E1", false);
    await tick();
    assert.doesNotMatch(get("document").textContent, /NET-M01/);
    assert.match(get("status").textContent, /결과를 확인하지 못했습니다/);
    assert.equal(get("edit").hidden, true);
    const finishUnknownSource = w.testMutations.beginNoteSourceMutation();
    finishUnknownSource(false);
    await tick();
    assert.doesNotMatch(get("document").textContent, /NET-M01/);
    get("older").click();
    await tick();
    get("exam").value = "E2";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("edit").hidden, true, "uncertain source must fence all exam selections");
    get("exam").value = "E1";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("edit").hidden, true, "switching back cannot erase uncertainty");
    scopeCurrent = false;
    get("load").click();
    await tick();
    assert.match(get("document").textContent, /근거 재확인 필요/);

    scopeCurrent = true;
    get("load").click();
    await tick();
    get("section").value = "2";
    get("section").dispatchEvent(new w.Event("change"));
    get("citation").value = "0";
    get("body").value = "Submitted section two, preserve this";
    get("reason").value = "Synthetic edit";
    submit();
    await tick();
    let releaseSave;
    deferSave = new Promise((resolve) => { releaseSave = resolve; });
    get("save").click();
    await tick();
    assert.equal(lastSave.section, 2);
    w.testMutations.observeNoteCanvasStatus({ running: true, courses: [] });
    assert.doesNotMatch(get("document").textContent, /NET-M01/);
    assert.match(get("recovery").textContent, /Submitted section two/);
    scopeCurrent = false;
    w.testMutations.observeNoteCanvasStatus({ running: false, courses: [] });
    releaseSave();
    await tick();
    assert.match(get("document").textContent, /근거 재확인 필요/);
    assert.match(get("recovery").textContent, /Submitted section two/);
    scopeCurrent = true;
    get("load").click();
    await tick();
    assert.equal(get("section").value, "2");
    assert.equal(get("body").value, "Submitted section two, preserve this");
    assert.equal(get("citation").value, "");

    let releaseLibrary;
    deferLibrary = new Promise((_, reject) => { releaseLibrary = reject; });
    scopeCurrent = false;
    w.testMutations.renderReview([{ candidate_id: "NEW", name: "Synthetic PDF", state: "NEEDS_REVIEW",
      replaces_material_id: "NET-M01" }]);
    const replace = [...w.document.querySelectorAll("#review-list button")]
      .find((b) => b.textContent === "이 원본으로 교체");
    assert.ok(replace);
    replace.click();
    await tick();
    assert.match(get("document").textContent, /근거 재확인 필요/, "notes must settle without the pending list refresh");
    releaseLibrary(new Error("Synthetic network failure"));
    await tick();
    assert.match(w.document.getElementById("status").textContent, /새 원본으로 교체했습니다/);
    assert.doesNotMatch(w.document.getElementById("status").textContent, /교체 결과를 확인하지 못했습니다/);

    scopeCurrent = true;
    get("load").click();
    await tick();
    assert.equal(get("body").value, "Submitted section two, preserve this");
    get("body").value = "Unaffected";
    get("reason").value = "";
    get("load").click();
    await tick();
    assert.doesNotMatch(get("recovery").textContent, /Submitted section two/, "explicitly reverted text must not be resurrected");
    assert.doesNotMatch(get("body").value, /Submitted section two/);

    assert.match(get("document").textContent, /NET-M01/);
    let releaseIndex;
    deferIndex = new Promise((resolve) => { releaseIndex = resolve; });
    get("load").click();
    await tick();
    assert.match(get("document").textContent, /Unaffected/);
    assert.doesNotMatch(get("document").textContent, /NET-M01/, "reload must mute citations before the exam list returns");
    w.testMutations.beginNoteSourceMutation()(false);
    releaseIndex();
    deferIndex = null;
    await tick();
    assert.equal(get("edit").hidden, true);
    assert.doesNotMatch(get("document").textContent, /NET-M01/);

    // A conflicting newer revision is clean but does not represent a user revert.
    get("load").click();
    await tick();
    get("section").value = "2";
    get("section").dispatchEvent(new w.Event("change"));
    get("citation").value = "0";
    get("body").value = "Rejected local text after a concurrent change";
    get("reason").value = "Keep it for recovery";
    submit();
    await tick();
    let finishConflict;
    deferSave = new Promise((resolve) => { finishConflict = resolve; });
    get("save").click();
    await tick();
    saved[1] = { ...saved[1], revision: 2, body: "Newer saved text from a second window" };
    finishConflict();
    await tick();
    for (let i = 0; i < 2; i++) {
      get("load").click();
      await tick();
      assert.equal(get("section").value, "2");
      assert.equal(get("body").value, "Newer saved text from a second window");
      assert.match(get("recovery").textContent, /Rejected local text after a concurrent change/);
    }

    get("body").value = "Separate new text on the newer revision";
    get("reason").value = "Second draft";
    const settleOther = w.testMutations.beginNoteSourceMutation();
    settleOther(true);
    await tick();
    assert.match(get("recovery").textContent, /Rejected local text after a concurrent change/);
    assert.equal(get("body").value, "Separate new text on the newer revision");

    get("section").value = "1";
    get("section").dispatchEvent(new w.Event("change"));
    get("body").value = "Unsaved section one in first exam";
    get("reason").value = "First draft";
    get("section").value = "2";
    get("section").dispatchEvent(new w.Event("change"));
    assert.equal(get("body").value, "Separate new text on the newer revision");
    get("section").value = "1";
    get("section").dispatchEvent(new w.Event("change"));
    assert.equal(get("body").value, "Unsaved section one in first exam");

    get("older").click();
    await tick();
    get("exam").value = "E2";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.doesNotMatch(get("recovery").textContent, /Unsaved section one in first exam/);
    get("body").value = "Independent second exam draft";
    get("reason").value = "Exam two";
    get("exam").value = "E1";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("body").value, "Unsaved section one in first exam");
    assert.match(get("recovery").textContent, /Rejected local text after a concurrent change/);
    get("exam").value = "E2";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("body").value, "Independent second exam draft");

    get("load").click();
    await tick();
    assert.equal(get("body").value, "Independent second exam draft");
    get("body").value = "Newer typing survives discarding the old recovery";
    get("reason").value = "New typing";
    const oldRecovery = [...get("recovery").querySelectorAll("div")]
      .find((item) => item.textContent.includes("Independent second exam draft"));
    oldRecovery.querySelector("button").click();
    assert.equal(get("body").value, "Newer typing survives discarding the old recovery");
    assert.doesNotMatch(get("recovery").textContent, /Independent second exam draft/);
    get("load").click();
    await tick();
    assert.equal(get("body").value, "Newer typing survives discarding the old recovery");
  } finally {
    w.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
