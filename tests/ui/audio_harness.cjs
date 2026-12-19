"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const staticDir = process.argv[2];
const suffix = process.argv[3] || "wav";
const native = process.argv[4] === "syllva";
const startPath = "/api/transcription?language=ko" + (native ? "&bytes=4" : "");
const html = fs.readFileSync(path.join(staticDir, "index.html"), "utf8");
const dom = new JSDOM(html, { url: native ? "syllva://localhost/" : "http://syllva.localhost/", runScripts: "outside-only" });
const w = dom.window;
const originalTimeout = w.setTimeout.bind(w);
const modelTimers = new Set();
const originalClear = w.clearTimeout.bind(w);
w.setTimeout = (fn, delay) => {
  if (delay === 1000) { modelTimers.add(fn); return fn; }
  return originalTimeout(fn, delay === 1500 ? 8 : delay);
};
w.clearTimeout = (handle) => { if (!modelTimers.delete(handle)) originalClear(handle); };
const nextModelPoll = () => {
  assert.equal(modelTimers.size, 1);
  const fn = [...modelTimers][0];
  modelTimers.delete(fn);
  fn();
};
const doc = w.document;
const node = (id) => doc.getElementById("audio-" + id);
const tick = () => new Promise((resolve) => setTimeout(resolve, 15));
const preview = '[00:00:00] TCP <img src=x onerror="alert(1)">';
const calls = [];
const modelReplies = [];
const modelChanged = () => w.dispatchEvent(new w.Event("syllva-transcription-model-changed"));
let owned = false, enabled = false, deletes = 0, imports = 0, importReads = 0;
const route = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const target = { candidate_id: "INT-002", name: "same.md", state: "NEEDS_REVIEW",
  suggested_kind: "TRANSCRIPT", blockers: ["LOCAL_TRANSCRIPT_REVIEW"] };
const sibling = { ...target, candidate_id: "INT-001" };
let importReply = null, reviewReply = route({ candidates: [sibling, target] });
w.fetch = async (url, init) => {
  calls.push([url, init]);
  if (url === "/api/session") return route({ window_label: "main", csrf: "test-csrf" });
  if (url === "/api/transcription") {
    const pending = modelReplies.shift();
    if (pending) return pending;
    return route({ enabled, model_state: enabled ? "SAVED_MODEL" : "MODEL_NOT_SET", max_bytes: 200 * 1048576, max_seconds: 7200, job_id: owned ? "synthetic" : null });
  }
  // Native relay reports HTTP 502, even when dispatch or reply delivery is uncertain.
  if (url === startPath) {
    owned = true;
    return route({ error: "CORE_UNREACHABLE" }, 502);
  }
  if (url === "/api/transcription/synthetic" && init.method === "DELETE") {
    deletes += 1;
    throw new Error("not dispatched");
  }
  if (url === "/api/transcription/synthetic" && imports && !importReply) {
    importReads += 1;
    if (importReads === 1) return route({ state: "IMPORTING" });
    owned = false;
    return route({ error: "NOT_FOUND" }, 404);
  }
  if (url === "/api/transcription/synthetic") return route({ state: "READY", preview, truncated: true });
  if (url === "/api/transcription/synthetic/import") {
    imports += 1;
    if (importReply) {
      owned = false;
      return importReply;
    }
    return route({ error: "CORE_UNREACHABLE" }, 502);
  }
  if (url === "/api/library/items") return route({ items: [] });
  if (url === "/api/intake/candidates") return reviewReply;
  return route({ error: "NOT_FOUND" }, 404);
};
const fixedReply = (model_state) => route({ model_state, enabled: model_state === "FIXED_MODEL_READY",
  job_id: null, max_bytes: 200 * 1048576, max_seconds: 7200 });
modelReplies.push(fixedReply("FIXED_MODEL_CHECKING"));
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    assert.equal(node("form").hidden, true);
    assert.match(node("model-status").textContent, /확인하는 중/);
    modelReplies.push(fixedReply("FIXED_MODEL_READY"));
    nextModelPoll();
    await tick();
    assert.equal(node("form").hidden, false);
    assert.equal(modelTimers.size, 0);
    assert.match(node("model-status").textContent, /오프라인 전사/);
    // A late timer response must not revert newer readiness or start more polls.
    modelReplies.push(fixedReply("FIXED_MODEL_CHECKING"));
    modelChanged();
    await tick();
    let finishOldPoll;
    modelReplies.push(new Promise((resolve) => { finishOldPoll = resolve; }));
    nextModelPoll();
    modelReplies.push(fixedReply("FIXED_MODEL_READY"));
    modelChanged();
    await tick();
    finishOldPoll(fixedReply("FIXED_MODEL_CHECKING"));
    await tick();
    assert.equal(node("form").hidden, false);
    assert.equal(modelTimers.size, 0);
    // Polling stops after a bounded number of reads; manual retry recovers.
    modelReplies.push(fixedReply("FIXED_MODEL_CHECKING"));
    modelChanged();
    await tick();
    for (let n = 0; n < 30; n++) {
      modelReplies.push(fixedReply("FIXED_MODEL_CHECKING"));
      nextModelPoll();
      await tick();
    }
    assert.equal(modelTimers.size, 0);
    assert.equal(node("model-retry").hidden, false);
    modelReplies.push(fixedReply("FIXED_MODEL_READY"));
    node("model-retry").click();
    await tick();
    assert.equal(node("form").hidden, false);
    assert.equal(node("model-retry").hidden, true);
    modelChanged();
    await tick();
    assert.equal(node("form").hidden, true);
    assert.equal(modelTimers.size, 0);
    assert.match(node("model-status").textContent, /로컬 모델 폴더 선택/);
    // A stale rejection or non-2xx response must not repaint newer readiness.
    for (const transportReject of [true, false]) {
      let finishOld;
      modelReplies.push(new Promise((resolve, reject) => {
        finishOld = () => transportReject
          ? reject(new Error("late model status failure"))
          : resolve(route({ error: "CORE_UNREACHABLE" }, 502));
      }));
      modelChanged();
      enabled = true;
      modelChanged();
      await tick();
      assert.match(node("model-status").textContent, /설정됐습니다/);
      finishOld();
      await tick();
      assert.equal(node("form").hidden, false);
      assert.match(node("model-status").textContent, /설정됐습니다/);
    }
    assert.match(node("file").accept, /\.mp3/);
    assert.match(node("section").textContent, /200 MiB.*120분/);
    const submit = () => node("form").dispatchEvent(new w.Event("submit", { cancelable: true }));
    const select = (file) => Object.defineProperty(node("file"), "files", { value: [file], configurable: true });
    const starts = () => calls.filter(([url]) => url.startsWith("/api/transcription?"));
    let reads = 0;
    select({ name: "large.mp3", size: 200 * 1048576 + 1, arrayBuffer() { reads++; } });
    submit();
    assert.match(node("status").textContent, /200 MiB/);
    select(new w.File([], "empty." + suffix));
    submit();
    assert.match(node("status").textContent, /비어/);
    if (native) {
      for (const read of [async () => { throw new Error("private file path"); }, async () => new w.ArrayBuffer(1)]) {
        select({ name: "broken." + suffix, size: 4, arrayBuffer: read });
        submit();
        await tick();
        assert.match(node("status").textContent, /다시 선택/);
        assert.doesNotMatch(node("status").textContent, /private file path/);
        assert.equal(node("run").disabled, false);
      }
      for (const field of ["language", "file"]) {
        let releaseRead;
        const pending = new Promise((resolve) => { releaseRead = resolve; });
        select({ name: "slow." + suffix, size: 4, arrayBuffer: () => pending });
        submit();
        if (field === "language") node("language").value = "en";
        else select(new w.File(["next"], "other." + suffix));
        releaseRead(new w.ArrayBuffer(4));
        await tick();
        assert.match(node("status").textContent, /선택이 변경/);
        assert.equal(node("run").disabled, false);
        node("language").value = "ko";
      }
    }
    assert.equal(starts().length, 0);
    const bytes = new w.Uint8Array([0, 1, 128, 255]);
    const file = new w.File([bytes], "합성 음성." + suffix);
    // jsdom's File lacks arrayBuffer(). Model the browser's byte read, not a text conversion.
    file.arrayBuffer = async () => { reads++; return bytes.buffer; };
    select(file);
    submit();
    submit();
    await tick();
    assert.equal(starts().length, 1);
    const [url, request] = starts()[0];
    assert.equal(url, startPath);
    assert.equal(reads, native ? 1 : 0);
    assert.equal(request.headers["Content-Type"], "application/octet-stream");
    assert.equal(request.headers["X-Syllva-Filename"], encodeURIComponent(file.name));
    assert.equal(request.body, native ? bytes.buffer : file);
    assert.equal(node("preview").textContent, preview);
    assert.equal(node("preview").querySelector("img"), null);
    assert.match(node("preview-note").textContent, /앞부분/);
    assert.equal(calls.filter(([url]) => url.endsWith("/import")).length, 0);
    modelReplies.push(Promise.resolve(route({ error: "CORE_UNREACHABLE" }, 502)));
    modelChanged();
    await tick();
    assert.match(node("model-status").textContent, /현재 상태를 확인하지 못했습니다/);
    assert.equal(node("form").hidden, false);
    assert.equal(node("preview").textContent, preview);
    enabled = false;
    modelChanged();
    await tick();
    assert.equal(node("form").hidden, true);
    assert.equal(node("preview-panel").hidden, false);
    assert.equal(node("preview").textContent, preview);
    assert.ok(calls.every(([url]) => !url.includes("/api/desktop/transcription-model")));
    node("discard").click();
    await tick();
    assert.equal(deletes, 1);
    assert.equal(node("preview").textContent, preview);
    assert.equal(node("preview-panel").hidden, false);
    const readsBefore = calls.filter(([url]) => url === "/api/intake/candidates").length;
    node("import").click();
    await tick();
    await tick();
    assert.equal(imports, 1);
    assert.equal(importReads, 2);
    assert.ok(calls.filter(([url]) => url === "/api/intake/candidates").length > readsBefore);
    assert.equal(node("preview-panel").hidden, true);
    assert.equal(node("run").disabled, false);
    assert.match(node("status").textContent, /확인 목록/);
    // A lost response cannot identify the new candidate, even if the list contains a likely match.
    assert.equal(node("review"), null);

    enabled = true;
    modelChanged();
    await tick();
    async function importDraft(candidate, listReply) {
      importReply = route(candidate);
      reviewReply = listReply;
      node("form").dispatchEvent(new w.Event("submit", { cancelable: true }));
      await tick();
      assert.equal(node("review"), null);
      assert.equal(node("preview-panel").hidden, false);
      const before = imports;
      node("import").click();
      await tick();
      assert.equal(imports, before + 1);
      assert.equal(node("preview-panel").hidden, true);
    }
    const sameNames = route({ candidates: [sibling, target] });
    await importDraft(target, sameNames);
    const [other, imported] = doc.querySelectorAll("#review-list form");
    const course = imported.querySelector("input");
    other.querySelector("input").value = "KEEP";
    assert.notEqual(doc.activeElement, course);
    assert.match(node("status").textContent, /과목.*날짜/);
    assert.doesNotMatch(node("status").textContent, /NEEDS_REVIEW/);
    assert.equal(node("review").textContent, "가져온 전사문 확인");
    node("review").click();
    await tick();
    assert.equal(doc.activeElement, course);
    assert.equal(other.querySelector("input").value, "KEEP");
    assert.deepEqual([...imported.querySelectorAll("input")].map((n) => n.value), ["", "TRANSCRIPT", ""]);
    // Another window already handled the candidate. Do not redirect by name.
    other.querySelector("input").focus();
    reviewReply = route({ candidates: [sibling] });
    node("review").click();
    await tick();
    assert.equal(node("review"), null);
    assert.equal(doc.activeElement, other.querySelector("input"));
    // A late read for a previous import cannot move focus during a new job.
    await importDraft(target, sameNames);
    let release;
    reviewReply = new Promise((resolve) => { release = resolve; });
    node("review").click();
    node("form").dispatchEvent(new w.Event("submit", { cancelable: true }));
    node("file").focus();
    release(sameNames);
    await tick();
    assert.equal(doc.activeElement, node("file"));
    assert.equal(node("review"), null);
    reviewReply = sameNames;
    importReply = route({ ...target, state: "DUPLICATE" });
    node("import").click();
    await tick();
    assert.equal(node("review"), null);
    for (const [candidate, list] of [
      [{ ...target, state: "DUPLICATE" }, sameNames],
      [{ ...target, candidate_id: null }, sameNames],
      [target, route({ candidates: [sibling] })],
      [target, route({ candidates: [{ ...target, state: "DUPLICATE" }] })],
      [target, route({ candidates: [target, target] })],
      [target, route({ error: "CORE_UNREACHABLE" }, 502)],
    ]) {
      await importDraft(candidate, list);
      assert.equal(node("review"), null);
      assert.match(node("status").textContent, /확인 목록/);
    }
    assert.ok(calls.every(([url, init]) => init.method === "GET" || url.startsWith("/api/transcription")));
  } finally {
    dom.window.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
