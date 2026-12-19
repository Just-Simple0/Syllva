"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path");
const { JSDOM } = require("jsdom");
const dir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(dir, "index.html"), "utf8"), {
  url: "syllva://localhost/#test-bootstrap", runScripts: "outside-only",
});
const w = dom.window, doc = w.document, node = id => doc.getElementById("audio-" + id);
const timers = new Map(), nativeSet = w.setTimeout.bind(w), nativeClear = w.clearTimeout.bind(w);
w.setTimeout = (fn, ms) => {
  if (ms !== 1000) return nativeSet(fn, ms);
  const key = Symbol(); timers.set(key, fn); return key;
};
w.clearTimeout = handle => { if (typeof handle === "symbol") timers.delete(handle); else nativeClear(handle); };
const tick = () => new Promise(resolve => setTimeout(resolve, 12));
const actions = [], seen = [];
const TOTAL = 1650679458;
let phase = "MISSING", version = 0, received = 0, loseReply = false, failStatus = false, error = null;
let holdAction = null;
const pauseAction = () => {
  let resume;
  holdAction = new Promise(resolve => { resume = resolve; });
  return resume;
};
const showPhase = value => { phase = value; version += 1; };
const response = (data, status=200) => ({ ok: status < 400, status, json: async () => data });
w.fetch = async (url, init) => {
  seen.push([url, init.method]);
  if (url === "/api/session") return response({ window_label: "main", csrf: "test" });
  if (url === "/api/transcription") {
    if (failStatus) throw new Error("interrupted read");
    return response({ enabled: phase === "READY", model_state: ({READY:"FIXED_MODEL_READY",CHECKING:"FIXED_MODEL_CHECKING"})[phase] || "FIXED_MODEL_MISSING",
      max_bytes: 209715200, max_seconds: 7200, job_id: "existing",
      model_setup: {state: phase, version, error, received_bytes: received, total_bytes: TOTAL} });
  }
  if (url === "/api/transcription/existing") return response({ state: "READY", preview: "기존 초안", truncated: false });
  if (url === "/api/speech-model/setup") {
    assert.equal(init.method, "POST");
    assert.equal(init.headers["X-Syllva-CSRF"], "test");
    const body = JSON.parse(init.body);
    assert.deepEqual(Object.keys(body).sort(), ["remove","cleanup"].includes(body.action) ? ["action", "confirmed", "version"] : ["action", "version"]);
    if (["remove","cleanup"].includes(body.action)) assert.equal(body.confirmed, true);
    assert.equal(body.version, version);
    actions.push(body.action);
    const pending = holdAction;
    holdAction = null;
    if (pending) await pending;
    showPhase({install:"DOWNLOADING",skip:"DEFERRING",cancel:"CANCELLING",retry:"DOWNLOADING",remove:"REMOVING",cleanup:"REMOVING"}[body.action]);
    if (loseReply) { loseReply = false; throw new Error("reply dropped, mutation accepted"); }
    return response({ok:true}, 202);
  }
  if (url === "/api/library/items") return response({items:[]});
  if (url === "/api/intake/candidates") return response({candidates:[]});
  return response({error:"NOT_FOUND"}, 404);
};
const poll = async () => {
  assert.equal(timers.size, 1);
  const [key, fn] = [...timers.entries()][0]; timers.delete(key); fn(); await tick();
};
function activate(id) {
  const n = node(id);
  assert.ok(!n.hidden && !n.disabled);
  // jsdom doesn't move focus on click. Explicit focus models a keyboard activation.
  n.focus();
  assert.equal(doc.activeElement, n);
  n.click();
}
const click = async id => { activate(id); await tick(); };
const focusAt = id => {
  assert.equal(doc.activeElement, node(id), "focus should remain in the current setup task: " + id);
  assert.equal(doc.activeElement.closest("[hidden]"), null);
  assert.notEqual(doc.activeElement.disabled, true);
};
const modelChanged = () => w.dispatchEvent(new w.Event("syllva-transcription-model-changed"));
(async () => {
  try {
    w.eval(fs.readFileSync(path.join(dir,"app.js"), "utf8"));
    await tick();
    assert.deepEqual(actions, []);
    assert.ok(!node("setup").hidden && !node("setup-info").hidden);
    assert.match(node("setup-info").textContent, /1\.65 GB/);
    const homeHint = doc.getElementById("today-model-hint");
    assert.equal(homeHint.hidden, false);
    assert.equal(node("preview").textContent, "기존 초안");
    const jobQueries = seen.filter(([url]) => url === "/api/transcription/existing").length;
    assert.equal(node("setup").getAttribute("role"), "group");
    assert.match(node("setup").getAttribute("aria-label"), /음성 모델 설정/);
    assert.equal(node("setup-status").getAttribute("role"), "status");
    assert.equal(node("setup-status").tabIndex, -1);
    const resumeSkip = pauseAction();
    activate("setup-skip");
    focusAt("setup-status");
    resumeSkip();
    await tick();
    focusAt("setup-status");
    showPhase("DEFERRED");
    await poll();
    focusAt("setup-status");
    assert.ok(node("setup-info").hidden && !node("setup-install").hidden);
    assert.match(node("setup-status").textContent, /받지 않고 계속/);
    assert.equal(homeHint.hidden, true, "deferring setup also dismisses the home hint");

    loseReply = true;
    const resumeInstall = pauseAction();
    activate("setup-install");
    focusAt("setup-status");
    resumeInstall();
    await tick();
    assert.deepEqual(actions, ["skip","install"]);
    focusAt("setup-cancel");
    assert.match(node("setup-status").textContent, /다운로드하는 중/);
    const liveMutations = [];
    const live = new w.MutationObserver(records => liveMutations.push(...records));
    for (const id of ["setup-status", "model-status", "setup-feedback"]) {
      live.observe(node(id), {childList: true, subtree: true, characterData: true});
    }
    received = 720000000;
    await poll();
    assert.equal(node("setup-progress").getAttribute("role"), "progressbar");
    assert.equal(node("setup-progress").getAttribute("aria-live"), "off");
    assert.equal(node("setup-progress").getAttribute("aria-valuenow"), String(Math.floor(100 * received / TOTAL)));
    assert.match(node("setup-progress").textContent, /720.*43%/);
    assert.equal(node("setup-progress").getAttribute("aria-valuetext"), node("setup-progress").textContent);
    assert.doesNotMatch(node("setup-status").textContent, /720|MB/);
    // Repeated, changing progress never rewrites the three live status regions
    // and doesn't stop polling during healthy downloads that take many minutes.
    for (let i=0;i<32;i++) { received += 10000000; await poll(); }
    assert.match(node("setup-progress").textContent, /1,040/);
    assert.deepEqual(liveMutations, []);
    focusAt("setup-cancel");

    failStatus = true;
    await poll();
    focusAt("setup-status");
    assert.ok(node("setup-cancel").hidden && !node("model-retry").hidden);
    const disconnectAnnouncements = liveMutations.length;
    assert.ok(disconnectAnnouncements > 0);
    await poll();
    assert.equal(liveMutations.length, disconnectAnnouncements);
    failStatus = false;
    await click("model-retry");
    focusAt("setup-cancel");
    const resumeCancel = pauseAction();
    activate("setup-cancel");
    focusAt("setup-status");
    resumeCancel();
    await tick();
    focusAt("setup-status");
    assert.match(node("setup-status").textContent, /취소하는 중/);
    showPhase("CANCELLED");
    await poll();
    focusAt("setup-install");
    assert.match(node("setup-status").textContent, /취소했습니다/);
    await click("setup-install");
    focusAt("setup-cancel");
    error = "INSUFFICIENT_SPACE"; showPhase("FAILED");
    await poll();
    focusAt("setup-install");
    assert.match(node("setup-status").textContent, /저장 공간/);

    // It's possible to leave setup while a button request is in flight.
    const resumeRetry = pauseAction();
    activate("setup-install");
    focusAt("setup-status");
    const outside = doc.getElementById("study-load");
    outside.focus();
    resumeRetry();
    await tick();
    assert.equal(doc.activeElement, outside, "an async POST/GET cannot take focus back from another section");
    received = TOTAL; showPhase("VERIFYING");
    await poll(); assert.match(node("setup-status").textContent, /원본과 대조/);
    assert.equal(doc.activeElement, outside, "background setup polls must not move outside focus");
    node("setup-cancel").focus();
    showPhase("CHECKING");
    await poll();
    focusAt("setup-status");
    const checkingAnnouncements = liveMutations.length;
    await poll();
    assert.equal(liveMutations.length, checkingAnnouncements);
    showPhase("READY");
    await poll(); assert.ok(!node("setup").hidden && !node("form").hidden);
    focusAt("file");
    const completeAnnouncements = liveMutations.length;
    modelChanged();
    await tick();
    assert.equal(liveMutations.length, completeAnnouncements);
    focusAt("file");

    // A ready state can also appear without the user being in setup at all.
    outside.focus();
    showPhase("CHECKING"); modelChanged(); await tick();
    showPhase("READY"); await poll();
    assert.equal(doc.activeElement, outside);
    assert.ok(node("setup-install").hidden && node("setup-info").hidden);
    w.dispatchEvent(new w.Event("syllva-open-speech-settings")); await tick();
    focusAt("setup-heading");
    await click("setup-remove");
    focusAt("setup-keep");
    assert.equal(node("setup-remove").getAttribute("aria-expanded"), "true");
    assert.match(node("setup-warning").textContent, /학습 자료와 외부 모델 파일은 그대로/);
    await click("setup-keep"); focusAt("setup-remove");
    assert.equal(node("setup-remove").getAttribute("aria-expanded"), "false");
    await click("setup-remove");
    showPhase("READY"); modelChanged(); await tick();
    assert.ok(node("setup-confirmation").hidden); focusAt("setup-remove");
    node("setup-confirm").click(); await tick(); // stale control can't act
    assert.deepEqual(actions, ["skip","install","cancel","retry","retry"]);
    await click("setup-remove");
    const resumeRemove = pauseAction();
    loseReply = true; activate("setup-confirm"); focusAt("setup-status");
    resumeRemove(); await tick();
    assert.ok(node("setup-remove").hidden && node("setup-progress").hidden);
    focusAt("setup-status");
    showPhase("CLEANUP_REQUIRED"); error = "CLEANUP_PENDING"; await poll();
    assert.equal(node("setup-remove").textContent, "남은 모델 파일 정리…");
    assert.ok(node("setup-install").hidden);
    await click("setup-remove"); focusAt("setup-keep");
    assert.match(node("setup-warning").textContent, /다운로드하지 않습니다/);
    await click("setup-confirm");
    showPhase("DEFERRED"); received=0; await poll();
    assert.ok(!node("setup-install").hidden && node("setup-confirmation").hidden);
    focusAt("setup-status");
    live.disconnect();
    assert.deepEqual(actions, ["skip","install","cancel","retry","retry","remove","cleanup"]);
    assert.equal(node("preview").textContent, "기존 초안");
    assert.equal(seen.filter(([url]) => url === "/api/transcription/existing").length, jobQueries);
    assert.ok(!seen.some(([url, method]) => method === "POST" && !["/api/session","/api/speech-model/setup"].includes(url)));
    console.log("fixed-setup: explicit first-run controls, progress, focus transitions, live status, recovery and existing draft passed");
  } finally { w.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
