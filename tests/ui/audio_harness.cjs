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
const modelTimers = new Set(), jobTimers = new Set();
let manualPoll = false, loseDiscard = false;
const originalClear = w.clearTimeout.bind(w);
w.setTimeout = (fn, delay) => {
  if (delay === 1000) { modelTimers.add(fn); return fn; }
  if (manualPoll && delay === 1500) { jobTimers.add(fn); return fn; }
  return originalTimeout(fn, delay === 1500 ? 8 : delay);
};
w.clearTimeout = (handle) => { if (!modelTimers.delete(handle) && !jobTimers.delete(handle)) originalClear(handle); };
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
const modelReplies = [], jobReplies = [];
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
    if (manualPoll) return route({ job_id: "synthetic" }, 202);
    return route({ error: "CORE_UNREACHABLE" }, 502);
  }
  if (url === "/api/transcription/synthetic" && init.method === "DELETE") {
    deletes += 1;
    if (manualPoll) {
      owned = false;
      return loseDiscard ? route({ error: "CORE_UNREACHABLE" }, 502) : route({ ok: true });
    }
    throw new Error("not dispatched");
  }
  if (url === "/api/transcription/synthetic" && jobReplies.length) return jobReplies.shift();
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
// Fresh page for each definitive permission error: reopening the app, not a
// readiness poll, is the recovery path. These replies do not perform a write.
async function rejectedWrite(action, code) {
  const page = new JSDOM(html, { url: "http://syllva.localhost/#synthetic", runScripts: "outside-only" });
  const win = page.window, get = id => win.document.getElementById("audio-" + id);
  const calls = [];
  try {
    win.fetch = async (url, init) => {
      if (url === "/api/session") return route({ window_label: "main", csrf: "synthetic" });
      if (url === "/api/transcription" && init.method === "GET") return route({
        enabled: true, model_state: "FIXED_MODEL_READY", max_bytes: 200 * 1048576,
        max_seconds: 7200, job_id: action === "start" ? null : "existing"
      });
      if (url === "/api/transcription/existing" && init.method === "GET") {
        return route({ state: "READY", preview, truncated: false });
      }
      if (init.method !== "GET" && url.startsWith("/api/transcription")) {
        calls.push([init.method, url]);
        return route({ error: code === 401 ? "NO_SESSION" : "CSRF" }, code);
      }
      return route({ error: "NOT_FOUND" }, 404);
    };
    win.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
    await tick();
    const submit = () => get("form").dispatchEvent(new win.Event("submit", { cancelable: true }));
    Object.defineProperty(get("file"), "files", { value: [new win.File(["data"], "sample.wav")] });
    if (action === "start") submit();
    else {
      assert.equal(get("preview").textContent, preview);
      get(action).focus(); get(action).click();
    }
    await tick();
    assert.match(get("status").textContent, /이 창에서는.*앱을 다시 열어/);
    assert.doesNotMatch(get("status").textContent, /모델과 녹음|버렸습니다|가져왔습니다/);
    assert.equal(calls.length, 1);
    // A successful config read must not visibly re-enable an already rejected operation.
    win.dispatchEvent(new win.Event("syllva-transcription-model-changed"));
    await tick();
    assert.equal(get("form").hidden, true);
    assert.ok(["run", "import", "discard"].every(id => get(id).disabled));
    if (action !== "start" && code === 403) {
      assert.equal(get("preview-panel").hidden, false);
      assert.equal(get("preview").textContent, preview);
    } else assert.equal(get("preview-panel").hidden, true);
    submit(); get("import").dispatchEvent(new win.Event("click")); get("discard").dispatchEvent(new win.Event("click"));
    await tick();
    assert.equal(calls.length, 1);
  } finally { page.window.close(); }
}
// Chromium drops focus to the document when a focused button is disabled.
// jsdom may retain it, so model the same fallback while the write is pending.
async function retryableFinish(action, navigation) {
  const page = new JSDOM(html, { url: "http://syllva.localhost/#synthetic", runScripts: "outside-only" });
  const win = page.window, doc = win.document, get = id => doc.getElementById("audio-" + id);
  let resolveWrite, writes = 0, reads = 0;
  try {
    win.fetch = async (url, init) => {
      if (url === "/api/session") return route({ window_label: "main", csrf: "synthetic" });
      if (url === "/api/transcription" && init.method === "GET") return route({
        enabled: true, model_state: "FIXED_MODEL_READY", max_bytes: 200 * 1048576,
        max_seconds: 7200, job_id: "existing"
      });
      if (url === "/api/transcription/existing" && init.method === "GET") {
        reads++;
        return route({ state: "READY", preview, truncated: false });
      }
      if (init.method === (action === "import" ? "POST" : "DELETE") &&
          url === "/api/transcription/existing" + (action === "import" ? "/import" : "")) {
        writes++;
        return new Promise(resolve => { resolveWrite = resolve; });
      }
      return route({ error: "NOT_FOUND" }, 404);
    };
    win.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
    await tick();
    const button = get(action);
    button.focus(); button.click();
    assert.ok(button.disabled);
    button.blur();
    if (navigation) {
      doc.querySelector('#workspace-nav [data-jump="study-heading"]').click();
      if (navigation === "then-blur") doc.activeElement.blur();
    }
    const elsewhere = doc.activeElement;
    resolveWrite(route({ error: "BUSY" }, 409));
    await tick();
    assert.equal(writes, 1);
    assert.equal(reads, 2); // initial preview + read-only reconciliation
    assert.equal(button.disabled, false);
    assert.equal(get("preview-panel").hidden, false);
    assert.equal(doc.activeElement, navigation ? elsewhere : button);
  } finally { page.window.close(); }
}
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
    // Follow a job through the real entry point. Repeated status responses
    // must leave the mounted live region alone (even when status reads fail).
    manualPoll = true;
    let mutations = 0;
    const live = node("status");
    const observer = new w.MutationObserver(records => { mutations += records.length; });
    observer.observe(live, { subtree: true, childList: true, characterData: true });
    const advance = async (reply) => {
      assert.equal(jobTimers.size, 1);
      jobReplies.push(reply);
      const next = [...jobTimers][0];
      jobTimers.delete(next);
      next();
      await tick();
      assert.equal(node("status"), live);
    };
    const running = () => route({ state: "RUNNING" });
    const temporary = () => route({ error: "UNREACHABLE" }, 503);
    const beforeStart = starts().length, beforeImport = imports, beforeDiscard = deletes;
    const courseJump = doc.querySelector('.course-tools [data-jump="audio-heading"]');
    courseJump.click();
    assert.equal(doc.activeElement, node("heading"));
    assert.equal(live.getAttribute("role"), "status");
    jobReplies.push(running());
    select(file); submit(); await tick();
    assert.match(live.textContent, /이 기기에서 전사 중/);
    assert.doesNotMatch(live.textContent, /%|예상 시간/);
    assert.equal(node("setup-progress").hidden, true);
    const studyJump = doc.querySelector('#workspace-nav [data-jump="study-heading"]');
    studyJump.click();
    const elsewhere = doc.activeElement, onStart = mutations;
    await advance(running());
    assert.equal(mutations, onStart);
    await advance(temporary());
    assert.match(live.textContent, /다시 시작하지 않고 상태만/);
    assert.doesNotMatch(live.textContent, /실패/);
    const onRetry = mutations;
    await advance(temporary());
    assert.equal(mutations, onRetry);
    await advance(running());
    assert.match(live.textContent, /전사 중/);
    await advance(route({ state: "READY", preview, truncated: false }));
    assert.equal(jobTimers.size, 0);
    assert.equal(doc.activeElement, elsewhere);
    courseJump.click();
    assert.equal(node("preview-panel").hidden, false);
    assert.equal(node("preview").textContent, preview);
    assert.match(live.textContent, /아직 저장되지 않았습니다/);
    assert.deepEqual([starts().length, imports, deletes], [beforeStart + 1, beforeImport, beforeDiscard]);
    reviewReply = sameNames; importReply = route(target);
    node("import").focus(); node("import").click(); await tick();
    assert.equal(imports, beforeImport + 1);
    assert.equal(node("preview-panel").hidden, true);
    assert.match(live.textContent, /가져왔습니다.*직접 확인/);
    assert.equal(node("review").parentElement, node("next-action"));
    assert.equal(live.querySelector("button"), null);
    assert.equal(doc.activeElement, live);
    const follow = node("review");
    reviewReply = temporary(); follow.click(); await tick();
    assert.equal(node("review"), follow);
    assert.equal(follow.disabled, false);
    assert.match(live.textContent, /가져왔습니다.*다시 눌러/);
    let confirmRow;
    reviewReply = new Promise(resolve => { confirmRow = resolve; });
    follow.focus(); follow.click(); follow.click();
    studyJump.click();
    confirmRow(sameNames); await tick();
    assert.equal(doc.activeElement, elsewhere);
    assert.equal(node("review"), follow);
    assert.match(live.textContent, /가져왔습니다.*직접 확인/);
    assert.doesNotMatch(live.textContent, /다시 눌러/);
    reviewReply = sameNames; follow.click(); await tick();
    assert.ok(doc.activeElement.closest("#review-list"));
    assert.equal(imports, beforeImport + 1);
    // Terminal failure does not poll, imply a saved draft, or silently retry
    // the mutation. Clearing it is distinct from importing a transcript.
    jobReplies.push(route({ state: "FAILED", error: "NO_SPEECH" }));
    select(file); submit(); await tick();
    assert.equal(node("review"), null);
    assert.match(live.textContent, /실패.*인식한 음성이 없습니다/);
    assert.equal(jobTimers.size, 0);
    assert.equal(node("preview-panel").hidden, true);
    assert.equal(node("run").disabled, true);
    node("discard").focus(); node("discard").click(); await tick();
    assert.match(live.textContent, /초안을 버렸습니다/);
    assert.equal(node("run").disabled, false);
    assert.equal(imports, beforeImport + 1);
    assert.equal(deletes, beforeDiscard + 1);
    // The delete reached the Core but its reply was lost. A failed read
    // doesn't prove anything; a later successful read proves only absence.
    loseDiscard = true;
    jobReplies.push(route({ state: "READY", preview, truncated: false }));
    select(file); submit(); await tick();
    const previousDeletes = deletes, previousStarts = starts().length;
    let finishRead;
    modelReplies.push(new Promise(resolve => { finishRead = resolve; }));
    node("discard").click(); await tick();
    assert.match(live.textContent, /요청 상태를 확인하는 중/);
    assert.doesNotMatch(live.textContent, /남아 있는 초안이 없|버렸습니다/);
    finishRead(temporary()); await tick();
    assert.match(live.textContent, /상태만 다시 확인/);
    assert.equal(jobTimers.size, 1);
    const checkAgain = [...jobTimers][0];
    jobTimers.delete(checkAgain);
    modelReplies.push(new Promise(resolve => { finishRead = resolve; }));
    checkAgain(); await tick(); submit();
    assert.doesNotMatch(live.textContent, /남아 있는 초안이 없|버렸습니다/);
    assert.equal(starts().length, previousStarts);
    finishRead(fixedReply("FIXED_MODEL_READY")); await tick();
    assert.match(live.textContent, /남아 있는 초안이 없습니다.*완료 여부는 확인할 수 없습니다/);
    assert.doesNotMatch(live.textContent, /버렸습니다|확인하는 중/);
    assert.equal(jobTimers.size, 0);
    assert.equal(node("run").disabled, false);
    assert.equal(deletes, previousDeletes + 1);
    assert.equal(imports, beforeImport + 1);
    observer.disconnect();
    if (!native && suffix === "wav") {
      for (const action of ["import", "discard"]) {
        for (const navigation of [false, true, "then-blur"]) await retryableFinish(action, navigation);
      }
      for (const action of ["start", "import", "discard"]) {
        for (const code of [401, 403]) await rejectedWrite(action, code);
      }
    }
    assert.ok(calls.every(([url, init]) => init.method === "GET" || url.startsWith("/api/transcription")));
  } finally {
    dom.window.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
