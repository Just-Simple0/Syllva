"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const folder = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(folder, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#bootstrap", runScripts: "outside-only",
});
const w = dom.window, doc = w.document;
const get = (id) => doc.getElementById("practice-" + id);
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const route = "/api/study/practice/N-E01";
const loc = { material_id: "N-M01", unit: "PAGE", start: 1, end: 1, part: 1 };
const locators = [loc, { ...loc, start: 2, end: 2 }, { ...loc, start: 3, end: 3 }];
const reviewed = process.argv[3] === "reviewed" ? [1, 2] : process.argv[3] === "mixed" ? [1] : [];
const seals = [], drafts = [];
const hostile = "<img src=x onerror=alert(1)>";
let authored, pending, submitted, scope = "current", failAttempt = false, scopeReads = 0, requests = 0;

// Pause the exact leg under test; Core responses deliberately retain the pre-change payload.
let holdLeg = null, releaseLeg = null, finishReplacement = null;
async function pause(leg) {
  if (holdLeg === leg) await new Promise((resolve) => { releaseLeg = resolve; });
}
const replaceSource = () => doc.querySelector("#review-list button").click();

w.fetch = async (url, init) => {
  requests++;
  if (url === "/api/session") return response({ csrf: "synthetic", window_label: "main" });
  if (url === "/api/intake/candidates") return response({ candidates: [
    { name: "Synthetic", state: "NEEDS_REVIEW", replaces_material_id: loc.material_id, candidate_id: "replacement" },
  ] });
  if (url === "/api/library/items") return response({ items: [], courses: [] });
  if (url === "/api/library/replacement/canvas-replacement" && init.method === "POST") {
    const status = await new Promise((resolve) => { finishReplacement = resolve; });
    return response({}, status);
  }
  if (url === "/api/study/exams") return response({ exams: [
    { exam_id: "N-E01", title: "Mock", state: "CONFIRMED" },
  ] });
  if (init.method === "GET" && url === route) {
    scopeReads++;
    await pause("scope");
    if (scope === "unavailable") return response({}, 503);
    return response({
      current: scope !== "unconfirmed", revision: scope === "unconfirmed" ? null : scope === "changed" ? 2 : 1,
      authored: !!authored, pending: pending || null,
      locators, attempts: submitted ? [{
        attempt_id: "run", revision: 1, outcome: "WRONG", score: submitted.score,
      }] : [],
    });
  }
  // Return the old payload even after a scope change: the view must independently fail closed.
  if (init.method === "GET" && url === route + "/attempts/run") {
    await pause("result");
    return failAttempt ? response({}, 503) : response(submitted);
  }
  if (init.method !== "POST") return response({}, 404);
  assert.equal(init.headers["X-Syllva-CSRF"], "synthetic");
  const body = JSON.parse(init.body);
  if (url === route + "/draft-context") {
    drafts.push(body);
    const packet = { revision: 1, locator: body.locator, source_version: 1, basis: "page-" + body.locator.start };
    if (!body.draft) return response({ ...packet, excerpt: "Private excerpt" });
    assert.equal(body.basis, packet.basis);
    return response({ ...packet, draft: { ...JSON.parse(body.draft), locator: body.locator } });
  }
  if (url === route + "/author") {
    seals.push(body);
    if (reviewed.length && seals.length === 1) return response({ error: "PRACTICE_REFUSED" }, 409);
    authored = body.questions;
    assert.deepEqual(authored.map((q) => q.question), ["First?", "Second?", "Third?"]);
    assert.ok(authored.every((q) => q.correct_choice === 1 && q.explanation === hostile));
    return response({}, 201);
  }
  if (url === route + "/start") {
    pending = { attempt_id: "run", prompts: authored.map((q, i) => ({
      question_id: "Q" + (i + 1), text: q.question, choices: q.choices,
    })) };
    return response(pending, 201);
  }
  if (url === route + "/attempts/run/submit") {
    assert.deepEqual(body, { choices: { Q1: 1, Q2: 0, Q3: null } });
    const outcomes = ["CORRECT", "WRONG", "UNANSWERED"];
    submitted = { attempt_id: "run", revision: 1, outcome: "WRONG", score: { correct: 1, total: 3 },
      results: Object.entries(body.choices).map(([id, selected_choice], i) => ({
        question_id: id, outcome: outcomes[i], selected_choice,
      })),
      feedback: authored.map((q, i) => ({ question_id: "Q" + (i + 1), question: q.question,
        correct_choice: 1, explanation: q.explanation, locator: loc, evidence: i === 1 ? "Exact excerpt" : null })),
    };
    pending = null;
    await pause("submit");
    return response(submitted);
  }
  return response({}, 404);
};
const submit = (name) => get(name).dispatchEvent(new w.Event("submit", { cancelable: true }));
const mutations = w.eval(fs.readFileSync(path.join(folder, "app.js"), "utf8") + "\n;practiceScopeMutations");

(async () => {
  await tick();
  get("load").click();
  await tick();
  get("exam").value = "N-E01";
  get("exam").dispatchEvent(new w.Event("change"));
  await tick();
  assert.equal(get("author").hidden, false);
  assert.match(get("history-state").textContent, /아직 제출한 기록이 없습니다/);
  function fill(text) {
    get("question").value = text;
    get("options").value = "A\nB";
    get("correct").value = "2";
    get("explanation").value = hostile;
    get("locator").value = "0";
  }
  const texts = ["First?", "Second?", "Third?"];
  function select(index) {
    get("locator").value = String(index);
    get("locator").dispatchEvent(new w.Event("change"));
  }
  for (const [i, text] of texts.entries()) {
    if (reviewed.includes(i)) {
      select(i);
      get("draft-context").click();
      await tick();
      assert.ok(get("draft-prompt").value.includes("Private excerpt"));
      get("draft-return").value = JSON.stringify({
        question: "Draft?", choices: ["A", "B"], correct_choice: 1, explanation: hostile,
      });
      get("draft-review").click();
      await tick();
      assert.equal(get("draft-use").hidden, false);
      assert.equal(get("question").value, "", "preview must not apply");
      get("draft-use").click();
      await tick();
      assert.equal(get("question").value, "Draft?");
      assert.equal(get("staged").children.length, i, "apply must not stage");
      get("question").value = text;
      submit("author");
      await tick();
      assert.equal(seals.length, 0, "mixed drafts need explicit staging");
      select(0);
      get("stage").click();
      assert.equal(get("staged").children.length, i, "a reviewed question cannot move to another locator");
      select(i);
    } else {
      fill(text);
    }
    get("stage").click();
    assert.equal(get("staged").children.length, i + 1);
    assert.equal(get("question").value, "");
  }
  assert.equal(drafts.length, 3 * reviewed.length, "context, preview and apply for each reviewed draft");
  assert.equal(seals.length, 0, "staging does not publish");
  const expected = { revision: 1, questions: texts.map((question, i) => ({
    question, choices: ["A", "B"], correct_choice: 1, explanation: hostile,
    ...(reviewed.includes(i) ? { locator: locators[i], draft_basis: "page-" + (i + 1) } : { locator: loc }),
  })) };
  submit("author");
  await tick();
  assert.deepEqual(seals, [expected]);
  if (reviewed.length) {
    assert.equal(get("author").hidden, false);
    assert.equal(get("staged").children.length, 3, "a refused seal keeps the entire staged set");
    assert.ok(get("staged").textContent.includes("검토한 초안"));
    const editLast = () => get("staged").lastElementChild.querySelector("button").click();
    fill("Keep me");
    editLast();
    assert.equal(get("question").value, "Keep me", "editing cannot overwrite the active form");
    get("clear-editor").click();
    editLast();
    assert.equal(get("staged").children.length, 2);
    assert.equal(get("question").value, "Third?");
    assert.equal(get("explanation").value, hostile);
    assert.equal(get("locator").value, reviewed.includes(2) ? "2" : "0");
    get("stage").click();
    submit("author");
    await tick();
    assert.deepEqual(seals, [expected, expected], "edit and restage retain the exact reviewed basis");
  }
  assert.equal(get("staged").children.length, 0);
  assert.equal(get("explanation").value, "");
  assert.equal(get("draft-result").textContent, "");
  get("start").click();
  await tick();
  assert.equal(get("attempt").hidden, false);
  assert.equal(get("choices").querySelectorAll("fieldset").length, 3);
  assert.ok(!get("attempt").textContent.includes(hostile));
  get("choices").querySelector('[name=practice-answer-Q1][value="1"]').click();
  get("choices").querySelector('[name=practice-answer-Q2][value="0"]').click();
  holdLeg = "submit";
  get("submit").focus();
  submit("attempt");
  await tick();
  assert.equal(typeof releaseLeg, "function");
  replaceSource();
  finishReplacement(200);
  await tick();
  holdLeg = null;
  releaseLeg();
  await tick();
  assert.equal(doc.activeElement, get("result-heading"));
  assert.match(get("feedback").textContent, /1 \/ 3/);
  assert.equal(get("feedback").querySelector(".practice-detail"), null, "old submit ACK cannot authorize current details");
  assert.match(get("result-state").textContent, /근거 자료를 다시 확인/);
  get("history").querySelector("button").click();
  await tick();
  assert.match(get("feedback").textContent, /1 \/ 3/);
  for (const word of ["정답", "오답", "미응답", "Exact excerpt"]) assert.ok(get("feedback").textContent.includes(word));
  assert.equal(get("feedback").querySelector("img"), null, "review renders untrusted explanation as text");
  const cards = () => Array.from(get("feedback").querySelectorAll(".practice-question"));
  const checkRecord = () => {
    assert.equal(get("feedback").hidden, false);
    assert.match(get("feedback").querySelector(".practice-score").textContent, /1 \/ 3/);
    assert.deepEqual(cards().map((row) => row.querySelector("h4").textContent),
      ["1번 · 정답", "2번 · 오답", "3번 · 미응답"]);
    assert.deepEqual(cards().map((row) => row.querySelector("p").textContent),
      ["당시 선택: 2번", "당시 선택: 1번", "당시 선택: 선택하지 않음"]);
  };
  checkRecord();
  const toggle = get("feedback").querySelector("button"), beforeFilter = requests;
  toggle.focus();
  toggle.click();
  assert.equal(doc.activeElement, toggle);
  assert.equal(toggle.getAttribute("aria-pressed"), "true");
  assert.deepEqual(cards().map((row) => row.hidden), [true, false, true]);
  assert.equal(get("feedback").querySelector("pre").textContent, "Exact excerpt");
  toggle.click();
  assert.ok(cards().every((row) => !row.hidden));
  get("back").click();
  assert.equal(doc.activeElement, get("history-heading"));
  assert.equal(requests, beforeFilter, "filtering and focus navigation are projections only");

  const stateNode = get("result-state");
  async function open(mode, moveAway = false) {
    scope = mode;
    const button = get("history").querySelector("button");
    button.focus();
    button.click();
    assert.match(stateNode.textContent, /불러오는 중/);
    assert.equal(doc.activeElement, get("result-heading"));
    if (moveAway) get("load").focus();
    await tick();
    assert.equal(doc.activeElement, moveAway ? get("load") : get("result-heading"));
    assert.equal(get("result-state"), stateNode);
  }
  const checkMasked = () => {
    checkRecord();
    assert.equal(get("feedback").querySelector(".practice-detail"), null);
    for (const text of [...texts, hostile, "Exact excerpt"]) assert.ok(!get("feedback").textContent.includes(text));
  };
  await open("current", true);
  assert.equal(get("feedback").querySelectorAll("pre").length, 1);
  replaceSource();
  checkMasked(); // remove question, correct choice, explanation and excerpt from an already mounted result
  assert.match(stateNode.textContent, /근거 자료를 다시 확인/);
  await open("current"); // both reads see a mutation in progress
  checkMasked();
  finishReplacement(503); // unknown outcome must not restore the retained details
  await tick();
  checkMasked();
  await open("current"); // fresh result and summary after the unknown mutation settle
  assert.equal(get("feedback").querySelectorAll("pre").length, 1);
  for (const leg of ["result", "scope"]) {
    holdLeg = leg;
    releaseLeg = null;
    await open("current");
    assert.equal(typeof releaseLeg, "function");
    replaceSource();
    finishReplacement(200);
    await tick();
    holdLeg = null;
    releaseLeg();
    await tick();
    checkMasked();
    assert.match(stateNode.textContent, /근거 자료를 다시 확인/);
    await open("current");
    assert.equal(get("feedback").querySelectorAll("pre").length, 1);
  }
  await open("changed");
  checkMasked();
  assert.match(stateNode.textContent, /제출 당시.*1차.*현재 확정 범위.*2차.*달라/);
  // A failed or skipped fresh read is not a second observation of the previously verified mismatch.
  await open("unavailable");
  checkMasked();
  assert.match(stateNode.textContent, /현재 시험 범위를 확인하지 못/);
  assert.doesNotMatch(stateNode.textContent, /달라|변경|확정된 시험 범위가 없어/);
  const previousReads = scopeReads;
  mutations.add("N-E01");
  await open("current");
  mutations.delete("N-E01");
  assert.equal(scopeReads, previousReads);
  checkMasked();
  assert.match(stateNode.textContent, /현재 시험 범위를 확인하지 못/);
  await open("unconfirmed");
  checkMasked();
  assert.match(stateNode.textContent, /현재 확정된 시험 범위가 없어/);
  failAttempt = true;
  await open("current");
  assert.equal(get("feedback").hidden, true);
  assert.match(stateNode.textContent, /이 제출 결과를 불러오지 못/);
  assert.equal(get("feedback").textContent, "");
  dom.window.close();
})().catch((error) => { console.error(error); dom.window.close(); process.exitCode = 1; });
