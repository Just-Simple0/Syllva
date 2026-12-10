"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const staticDir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(staticDir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#bootstrap", runScripts: "outside-only",
});
const w = dom.window, doc = w.document;
const get = (id) => doc.getElementById("practice-" + id);
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const loc = { material_id: "N-M01", unit: "PAGE", start: 1, end: 1, part: 2 };
const secret = "<img src=x onerror=alert(1)>";
const history = [];
let authored = false, next = 0, release, delayed = false;
const exams = [
  { exam_id: "N-E01", title: "Current", state: "CONFIRMED" },
  { exam_id: "N-E02", title: "Archived", state: "STALE" },
];
const prior = { attempt_id: "old", retry_of: null, outcome: "WRONG", selected_choice: 1, revision: 1 };
const submitted = (id, pick) => ({
  attempt_id: id, revision: 2, retry_of: null, selected_choice: pick,
  outcome: pick === null ? "UNANSWERED" : "WRONG",
  feedback: { correct_choice: 1, explanation: secret, locator: loc, evidence: pick === null ? null : secret },
});
w.fetch = async (url, init) => {
  if (url === "/api/session") return response({ csrf: "synthetic", window_label: "main" });
  if (url === "/api/study/exams") return response({ exams });
  if (!url.startsWith("/api/study/practice")) return response({}, 404);
  const body = init.body ? JSON.parse(init.body) : null;
  if (init.method === "POST") assert.equal(init.headers["X-Syllva-CSRF"], "synthetic");
  if (url.endsWith("/N-E01")) return response({
    current: true, revision: 2, authored, locators: [loc], locators_truncated: true, attempts: history,
  });
  if (url.endsWith("/N-E02")) return response({
    current: false, revision: 1, authored: true, locators: [], attempts: [prior],
  });
  if (url.endsWith("/author")) {
    assert.deepEqual(body, {
      revision: 2, question: "Which?", choices: ["First", "Second"], correct_choice: 1,
      explanation: secret, locator: loc,
    });
    authored = true;
    return response({});
  }
  if (url.endsWith("/start")) {
    assert.deepEqual(body, { revision: 2, retry_of: next ? "run1" : null });
    next += 1;
    return response({ attempt_id: "run" + next, prompt: { question_id: "q", text: "Which?", choices: ["First", "Second"] } });
  }
  if (url.endsWith("/submit")) {
    const id = url.split("/").at(-2);
    assert.equal(body.selected_choice, id === "run1" ? 0 : null);
    const graded = submitted(id, body.selected_choice);
    const row = { ...graded };
    delete row.feedback;
    if (id === "run2") row.retry_of = "run1";
    history.push(row);
    return response(graded);
  }
  if (url.endsWith("/old")) return response({ ...prior, feedback: null });
  if (url.endsWith("/run1")) {
    delayed = true;
    await new Promise((resolve) => { release = resolve; });
    return response(submitted("run1", 0));
  }
  return response({}, 404);
};
function submit(id) {
  get(id).dispatchEvent(new w.Event("submit", { cancelable: true }));
}
function select(id) {
  get("exam").value = id;
  get("exam").dispatchEvent(new w.Event("change"));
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
    get("question").value = "Which?";
    get("options").value = "First\nSecond";
    get("correct").value = "2";
    get("explanation").value = secret;
    get("locator").value = "0";
    submit("author");
    await tick();
    assert.equal(get("author").hidden, true);
    assert.equal(get("explanation").value, "");
    get("start").click();
    await tick();
    assert.equal(get("attempt").hidden, false);
    assert.equal(get("feedback").hidden, true);
    get("choices").querySelectorAll("input")[0].click();
    submit("attempt");
    await tick();
    assert.match(get("feedback").textContent, /오답/);
    assert.equal(get("feedback").querySelector("pre").textContent, secret);
    assert.equal(get("feedback").querySelector("img"), null);
    get("history").querySelectorAll("button")[1].click();
    await tick();
    assert.equal(get("feedback").hidden, true);
    submit("attempt");
    await tick();
    assert.match(get("history").textContent, /미응답 · 재시도/);
    assert.match(get("feedback").textContent, /미응답/);
    assert.equal(get("feedback").querySelector("pre"), null);
    get("history").querySelector("button").click();
    await tick();
    assert.equal(delayed, true);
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
    assert.equal(get("feedback").textContent, "오답");
  } finally { w.close(); }
})().catch((error) => { console.error(error); process.exitCode = 1; });
