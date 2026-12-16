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
let authored, pending, submitted, stale = false;

w.fetch = async (url, init) => {
  if (url === "/api/session") return response({ csrf: "synthetic", window_label: "main" });
  if (url === "/api/study/exams") return response({ exams: [
    { exam_id: "N-E01", title: "Mock", state: "CONFIRMED" },
  ] });
  if (init.method === "GET" && url === route) return response({
    current: !stale, revision: stale ? null : 1, authored: !!authored, pending: pending || null,
    locators, attempts: submitted ? [{
      attempt_id: "run", revision: 1, outcome: "WRONG", score: submitted.score,
    }] : [],
  });
  if (init.method === "GET" && url === route + "/attempts/run") return response(submitted);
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
    return response(submitted);
  }
  return response({}, 404);
};
const submit = (name) => get(name).dispatchEvent(new w.Event("submit", { cancelable: true }));
w.eval(fs.readFileSync(path.join(folder, "app.js"), "utf8"));

(async () => {
  await tick();
  get("load").click();
  await tick();
  get("exam").value = "N-E01";
  get("exam").dispatchEvent(new w.Event("change"));
  await tick();
  assert.equal(get("author").hidden, false);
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
  submit("attempt");
  await tick();
  assert.match(get("feedback").textContent, /1 \/ 3/);
  for (const word of ["정답", "오답", "미응답", "Exact excerpt"]) assert.ok(get("feedback").textContent.includes(word));
  assert.equal(get("feedback").querySelector("img"), null, "review renders untrusted explanation as text");
  stale = true;
  get("history").querySelector("button").click();
  await tick();
  assert.match(get("feedback").textContent, /1 \/ 3/);
  assert.ok(!get("feedback").textContent.includes("Exact excerpt"));
  assert.ok(!get("feedback").textContent.includes(hostile));
  dom.window.close();
})().catch((error) => { console.error(error); dom.window.close(); process.exitCode = 1; });
