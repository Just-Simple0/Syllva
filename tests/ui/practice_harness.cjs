"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const staticDir = process.argv[2];
const revisionChange = process.argv[3] === "revision-change";
const loseDraftResponse = process.argv[3] === "lose-draft-response";
const dom = new JSDOM(fs.readFileSync(path.join(staticDir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#bootstrap", runScripts: "outside-only",
});
const w = dom.window, doc = w.document;
const get = (id) => doc.getElementById("practice-" + id);
const draft = (id) => doc.getElementById("exam-" + id);
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const loc = { material_id: "N-M01", unit: "SECOND", start: 4080, end: 4139, part: 2 };
const position = "N-M01 · 전사 01:08:00–01:08:59 (시:분:초) · 구간 2";
const secret = "<img src=x onerror=alert(1)>";
const longChoice = "🙂".repeat(251);
const history = [];
let draftPending, finishDraft, replacementPending, finishReplacement, canvasStamp = "first", draftFetches = 0;
let authored = false, next = 0, release, delayRead = false, pending = null;
let failSummary = false, dropStart = true, submitCount = 0, stale = false;
let examRevision = 2, rejectDraft = true, heldSave = null, releaseSave = null;
const active = "/api/study/practice/N-E01", archived = "/api/study/practice/N-E02";
const prior = { attempt_id: "old", retry_of: null, outcome: "WRONG", selected_choice: 1, revision: 1 };
const submitted = (id, pick) => ({
  attempt_id: id, revision: 2, retry_of: id === "run2" ? "run1" : null, selected_choice: pick,
  outcome: pick === null ? "UNANSWERED" : "WRONG",
  feedback: { correct_choice: 1, explanation: secret, locator: loc, evidence: pick === null ? null : secret },
});
w.fetch = async (url, init) => {
  const route = init.method + " " + url;
  if (url === "/api/session") return response({ csrf: "synthetic", window_label: "main" });
  if (route === "GET /api/study/exams") return response({
    courses: [{ course_key: "N", name: "Network" }],
    exams: [
      { exam_id: "N-E01", title: "Current", course_key: "N", notice_revision: "first",
        state: stale ? "PROVISIONAL" : "CONFIRMED", revision: examRevision, ranges: [{ ...loc, source_version: 1 }] },
      { exam_id: "N-E02", title: "Archived", course_key: "N", notice_revision: "first",
        state: "STALE", revision: 1, ranges: [{ ...loc, source_version: 1 }] },
    ],
  });
  if (route === "GET /api/study/exams/materials?course=N") return response({ materials: [] });
  if (route === "POST /api/library/test-replacement/canvas-replacement") {
    await replacementPending;
    return response({ ok: true });
  }
  if (route === "GET /api/intake/candidates") return response({ candidates: [
    {name:"replacement", state:"NEEDS_REVIEW", replaces_material_id:"N-M01", candidate_id:"test-replacement"},
  ] });
  if (route === "PUT /api/settings/canvas/token") return response({}, 409);
  if (route === "GET /api/activities") return response({ activities: [] });
  if (route === "GET /api/canvas/status") {
    return response({ running: false, courses: [{canvas_course_id: "01", last: {status: "COMPLETE", run_id: canvasStamp}}] });
  }
  const body = init.body ? JSON.parse(init.body) : null;
  if (route === "POST /api/study/exams") {
    assert.equal(body.exam_id, "N-E01");
    assert.equal(body.expected_revision, 2);
    if (rejectDraft) {
      if (heldSave) await heldSave;
      return response({error: "PRACTICE_REFUSED"}, 409);
    }
    stale = true;
    examRevision += 1;
    if (loseDraftResponse) return response({ error: "RELAY_UNAVAILABLE" }, 502);
    return response({ exam_id: body.exam_id, revision: examRevision }, 201);
  }
  if (!url.startsWith("/api/study/practice")) return response({}, 404);
  if (init.method === "POST") assert.equal(init.headers["X-Syllva-CSRF"], "synthetic");
  if (route === "GET " + active) {
    if (failSummary) {
      failSummary = false;
      return response({}, 502);
    }
    return response({ current: !stale, revision: stale ? null : examRevision, authored: !stale && authored, pending,
      locators: [loc], locators_truncated: true, attempts: history, attempts_truncated: true });
  }
  if (route === "GET " + archived) return response({
    current: false, revision: 1, authored: true, locators: [], pending: null, attempts: [prior],
  });
  if (route === "POST " + active + "/draft-context") {
    draftFetches++;
    const packet = JSON.parse(init.body);
    if (packet.draft !== undefined) {
      assert.equal(packet.basis, "example");
      return response({draft: {...JSON.parse(packet.draft), locator: loc}});
    }
    assert.deepEqual(packet, { revision: 2, locator: loc });
    if (draftPending) await draftPending;
    return response({revision: 2, locator: loc, source_version: 1, excerpt: secret, basis: "example"});
  }
  if (route === "POST " + active + "/author") {
    assert.deepEqual(body, { revision: revisionChange ? 3 : 2, question: "Which?", choices: [longChoice, "Second"],
      correct_choice: 1, explanation: secret, locator: loc, ...(revisionChange ? {} : {draft_basis: "example"}) });
    authored = true;
    failSummary = true;
    return response({});
  }
  if (route === "POST " + active + "/start") {
    assert.deepEqual(body, { revision: 2, retry_of: next ? "run1" : null });
    next += 1;
    pending = { attempt_id: "run" + next,
      prompt: { question_id: "q", text: "Which?", choices: [longChoice, "Second"] } };
    if (dropStart) {
      dropStart = false;
      throw new Error("lost start response after commit");
    }
    return response(pending);
  }
  if (route === "POST " + active + "/attempts/run1/submit" || route === "POST " + active + "/attempts/run2/submit") {
    assert.ok(pending);
    const id = pending.attempt_id;
    assert.equal(url, active + "/attempts/" + id + "/submit");
    assert.equal(body.selected_choice, id === "run1" ? 0 : null);
    submitCount += 1;
    if (submitCount <= 2) {
      if (submitCount === 1) failSummary = true;
      throw new Error("lost before grading");
    }
    const graded = submitted(id, body.selected_choice);
    const row = { ...graded };
    delete row.feedback;
    history.push(row);
    pending = null;
    if (submitCount === 3) throw new Error("lost after grading");
    failSummary = true;
    return response(graded);
  }
  if (route === "GET " + archived + "/attempts/old") return response({ ...prior, feedback: null });
  if (route === "GET " + active + "/attempts/run1") {
    if (pending?.attempt_id === "run1") return response({ error: "PRACTICE_REFUSED" }, 409);
    const result = submitted("run1", 0);
    if (delayRead) await new Promise((resolve) => { release = resolve; });
    return response(result); // capture pre-edit response even if revision advances while blocked
  }
  return response({}, 404);
};
function submit(id) { get(id).dispatchEvent(new w.Event("submit", { cancelable: true })); }
function select(id) {
  get("exam").value = id;
  get("exam").dispatchEvent(new w.Event("change"));
}
async function beginDraftSave() {
  draft("load").click();
  await tick();
  draft("revise").value = "N-E01";
  draft("revise").dispatchEvent(new w.Event("change"));
  await tick();
  draft("notice").value = "replacement";
  draft("form").dispatchEvent(new w.Event("submit", { cancelable: true }));
  await tick();
}
function openRun1Review() {
  [...get("history").querySelectorAll("li")].find((li) => li.textContent.includes("오답"))
    .querySelector("button").click();
}
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    get("load").click();
    await tick();
    select("N-E01");
    await tick();
    assert.equal(get("author").hidden, false);
    assert.equal(get("locator-limit").hidden, false);
    assert.equal(get("locator").options[1].textContent, position);
    get("question").value = "Which?";
    get("options").value = longChoice + "\nSecond";
    get("correct").value = "2";
    get("explanation").value = secret;
    get("locator").value = "0";
    get("draft-context").click();
    await tick();
    assert.equal(get("draft-preview").hidden, false);
    assert.ok(get("draft-prompt").value.includes(JSON.stringify(secret)));
    assert.ok(get("draft-prompt").value.includes(position));
    assert.equal(get("draft-preview").querySelector("img"), null);
    assert.equal(authored, false);
    for (const bad of [["A", "\ufeff", "B"], ["A", "\ufeffA", "B"]]) {
      get("draft-return").value = JSON.stringify({question: "Draft?", choices: bad, correct_choice: 1, explanation: secret});
      get("draft-review").click();
      await tick();
      assert.equal(get("draft-use").hidden, true, "empty and duplicate normalized choices are refused");
    }
    get("draft-return").value = JSON.stringify({question: "Draft?", choices: [" \ufeffA ", "B"],
      correct_choice: 1, explanation: secret});
    get("draft-review").click();
    await tick();
    assert.equal(get("draft-use").hidden, false);
    get("draft-use").click();
    await tick();
    assert.equal(get("question").value, "Which?", "manual editor input survives fill");
    get("question").value = get("options").value = get("correct").value = get("explanation").value = "";
    get("draft-use").click();
    await tick();
    assert.equal(get("question").value, "Draft?");
    assert.equal(get("options").value, "A\nB");
    assert.equal(get("correct").value, "2");
    assert.equal(authored, false, "fill does not publish");
    get("question").value = "Which?";
    get("options").value = longChoice + "\nSecond";
    get("correct").value = "2";
    get("explanation").value = secret;
    draftPending = new Promise((resolve) => { finishDraft = resolve; });
    get("draft-context").click();
    await tick();
    get("locator").value = "";
    get("locator").dispatchEvent(new w.Event("change"));
    finishDraft();
    await tick();
    assert.equal(get("draft-preview").hidden, true);
    assert.equal(get("draft-prompt").value, "");
    get("locator").value = "0";
    draftPending = null;
    get("draft-context").click();
    await tick();
    assert.equal(get("draft-preview").hidden, false);
    // A status read can discover a run completed by another window.
    canvasStamp = "external";
    doc.getElementById("canvas-form").dispatchEvent(new w.Event("submit", { cancelable: true }));
    await tick();
    assert.equal(get("draft-preview").hidden, true);
    assert.equal(get("draft-prompt").value, "");

    draftPending = new Promise((resolve) => { finishDraft = resolve; });
    replacementPending = new Promise((resolve) => { finishReplacement = resolve; });
    get("draft-context").click();
    await tick();
    doc.querySelector("#review-list button").click();
    assert.equal(get("draft-context").disabled, true);
    finishDraft();
    await tick();
    const requestsBefore = draftFetches;
    get("draft-context").click();
    assert.equal(draftFetches, requestsBefore);
    assert.equal(get("draft-preview").hidden, true, "replacement fences a late excerpt");
    assert.equal(get("draft-prompt").value, "");
    assert.equal(get("question").value, "Which?");
    assert.equal(get("locator").value, "0");
    finishReplacement();
    await tick();
    assert.equal(get("draft-context").disabled, false);
    heldSave = new Promise((resolve) => { releaseSave = resolve; });
    await beginDraftSave();
    assert.equal(get("author").hidden, true, "practice must be suspended while the scope write is pending");
    assert.equal(get("feedback").hidden, true);
    releaseSave();
    heldSave = null;
    await tick();
    assert.equal(get("question").value, "Which?");
    assert.equal(get("options").value, longChoice + "\nSecond");
    assert.equal(get("correct").value, "2");
    assert.equal(get("explanation").value, secret);
    assert.equal(get("locator").value, "0");
    assert.equal(examRevision, 2);
    if (revisionChange) {
      examRevision = 3;
      get("load").click();
      await tick();
      assert.equal(get("question").value, "");
      assert.equal(get("options").value, "");
      get("question").value = "Which?";
      get("options").value = longChoice + "\nSecond";
      get("correct").value = "2";
      get("explanation").value = secret;
      get("locator").value = "0";
      submit("author");
      await tick();
      assert.equal(authored, true, "new revision manual authoring must not send the old draft basis");
      return;
    }
    submit("author");
    await tick();
    assert.match(get("status").textContent, /문제를 저장했습니다.*새로 고치지 못했습니다/);
    assert.equal(get("author").hidden, true);
    assert.equal(get("explanation").value, "");
    get("load").click();
    await tick();
    get("start").focus();
    get("start").click();
    if (loseDraftResponse) get("load").focus();
    await tick();
    assert.equal(get("attempt").hidden, false, "recover the pending prompt after the lost start response");
    assert.equal(doc.activeElement, loseDraftResponse ? get("load") : get("prompt"));
    assert.equal(next, 1, "recovery never repeats the start POST");
    assert.equal(get("feedback").hidden, true);
    get("choices").querySelectorAll("input")[0].click();
    get("load").click();
    await tick();
    assert.equal(get("choices").querySelector("input:checked").value, "0", "same-exam refresh preserves checked answer");
    failSummary = true; // scope save is refused, but the first read also fails
    await beginDraftSave();
    assert.equal(get("attempt").hidden, true);
    assert.equal(get("feedback").hidden, true);
    assert.equal(examRevision, 2);
    get("load").click();
    await tick();
    assert.equal(get("choices").querySelector("input:checked").value, "0", "restore the matching pending answer only after a fresh read");
    submit("attempt");
    await tick();
    assert.equal(submitCount, 1, "never auto-replay failed POST");
    assert.match(get("status").textContent, /제출 결과를 확인하지 못했습니다/);
    submit("attempt");
    await tick();
    assert.equal(submitCount, 1, "block resubmission until a safe read confirms it is pending");
    get("load").click();
    await tick();
    assert.equal(get("choices").querySelector("input:checked").value, "0");
    submit("attempt");
    await tick();
    assert.equal(submitCount, 2);
    assert.match(get("status").textContent, /제출되지 않았습니다/);
    assert.equal(get("choices").querySelector("input:checked").value, "0");
    delayRead = true;
    release = null;
    submit("attempt");
    await tick();
    assert.equal(submitCount, 3, "never auto-replay a committed but lost POST");
    assert.equal(typeof release, "function", "committed result GET is still pending");
    replacementPending = new Promise((resolve) => { finishReplacement = resolve; });
    doc.querySelector("#review-list button").click();
    finishReplacement();
    await tick();
    release();
    delayRead = false;
    await tick();
    assert.equal(get("attempt").hidden, true);
    assert.match(get("feedback").textContent, /오답.*당시 선택: 1번/);
    assert.equal(get("feedback").querySelector(".practice-detail"), null);
    assert.match(get("result-state").textContent, /근거 자료를 다시 확인/);
    openRun1Review();
    await tick();
    assert.equal(get("feedback").querySelector("pre").textContent, secret);
    assert.ok(get("feedback").textContent.includes(position));
    assert.equal(get("feedback").querySelector("img"), null);
    const retry = [...get("history").querySelectorAll("button")].find((b) => b.textContent.includes("재시도"));
    dropStart = true;
    retry.focus();
    retry.click();
    if (!loseDraftResponse) get("load").focus();
    await tick();
    assert.equal(doc.activeElement, loseDraftResponse ? get("prompt") : get("load"));
    assert.equal(next, 2, "recover a retry without issuing a third start");
    submit("attempt");
    await tick();
    assert.match(get("status").textContent, /채점 결과를 저장했습니다.*새로 고치지 못했습니다/);
    assert.match(get("feedback").textContent, /미응답.*당시 선택: 선택하지 않음/);
    assert.match(get("result-state").textContent, /현재 시험 범위를 확인하지 못/);
    assert.equal(get("feedback").querySelector(".practice-detail"), null);
    get("load").click();
    await tick();
    assert.match(get("history-state").textContent, /최근 제출한 결과 50건만 표시합니다/);
    assert.match(get("history").textContent, /미응답 · 재시도/);

    delayRead = true;
    openRun1Review();
    await tick();
    assert.equal(typeof release, "function");
    select("N-E02");
    await tick();
    release();
    await tick();
    assert.equal(get("feedback").hidden, true);
    assert.equal(get("start").hidden, true);
    assert.equal(get("author").hidden, true);
    assert.equal(get("history").querySelectorAll("button").length, 1);
    get("history").querySelector("button").click();
    await tick();
    assert.match(get("feedback").textContent, /오답.*당시 선택: 2번/);
    assert.match(get("result-state").textContent, /현재 확정된 시험 범위가 없어/);
    assert.ok(!get("feedback").textContent.includes(position));
    assert.equal(get("feedback").querySelector(".practice-detail"), null);

    select("N-E01");
    await tick();
    release = null;
    openRun1Review();
    await tick();
    assert.equal(typeof release, "function");
    rejectDraft = false;
    await beginDraftSave();
    assert.equal(examRevision, 3);
    release();
    await tick();
    assert.equal(get("feedback").hidden, true, "old feedback cannot return after saving a new draft");
    if (loseDraftResponse) {
      assert.match(draft("status").textContent, /저장 결과를 받지 못했습니다/);
      get("load").click();
      await tick();
    }
    assert.match(get("history").textContent, /오답/);
    assert.equal(get("start").hidden, true);
  } finally { w.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
