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
const response = (data, status=200) => ({ ok: status < 400, status, json: async () => data });
w.fetch = async (url, init) => {
  seen.push([url, init.method]);
  if (url === "/api/session") return response({ window_label: "main", csrf: "test" });
  if (url === "/api/transcription") {
    if (failStatus) throw new Error("interrupted read");
    return response({ enabled: phase === "READY", model_state: phase === "READY" ? "FIXED_MODEL_READY" : "FIXED_MODEL_MISSING",
      max_bytes: 209715200, max_seconds: 7200, job_id: "existing",
      model_setup: {state: phase, version, error, received_bytes: received, total_bytes: TOTAL} });
  }
  if (url === "/api/transcription/existing") return response({ state: "READY", preview: "기존 초안", truncated: false });
  if (url === "/api/speech-model/setup") {
    assert.equal(init.method, "POST");
    assert.equal(init.headers["X-Syllva-CSRF"], "test");
    const body = JSON.parse(init.body); assert.deepEqual(Object.keys(body).sort(), ["action", "version"]);
    assert.equal(body.version, version);
    actions.push(body.action);
    phase = {install:"DOWNLOADING",skip:"DEFERRED",cancel:"CANCELLED",retry:"DOWNLOADING"}[body.action];
    version += 1;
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
const click = async id => { const n = node(id); assert.ok(!n.hidden && !n.disabled); n.click(); await tick(); };
(async () => {
  try {
    w.eval(fs.readFileSync(path.join(dir,"app.js"), "utf8"));
    await tick();
    assert.deepEqual(actions, []);
    assert.ok(!node("setup").hidden && !node("setup-info").hidden);
    assert.match(node("setup-info").textContent, /1\.65 GB/);
    assert.equal(node("preview").textContent, "기존 초안");
    const jobQueries = seen.filter(([url]) => url === "/api/transcription/existing").length;
    await click("setup-skip");
    assert.ok(node("setup-info").hidden && !node("setup-install").hidden);
    assert.match(node("setup-status").textContent, /받지 않고 계속/);
    loseReply = true;
    await click("setup-install");
    assert.deepEqual(actions, ["skip","install"]); assert.ok(!node("setup-cancel").hidden);
    received = 720000000;
    await poll();
    assert.equal(node("setup-progress").getAttribute("role"), "progressbar");
    assert.equal(node("setup-progress").getAttribute("aria-valuenow"), String(Math.floor(100 * received / TOTAL)));
    assert.match(node("setup-progress").textContent, /43%/);
    assert.match(node("setup-status").textContent, /720/);
    // No automatic retry on a status/POST failure and no timed stop during a healthy long download.
    for (let i=0;i<32;i++) await poll();
    failStatus = true;
    await poll();
    assert.ok(node("setup-cancel").hidden && !node("model-retry").hidden);
    failStatus = false;
    await click("model-retry");
    await click("setup-cancel");
    assert.match(node("setup-status").textContent, /취소했습니다/);
    await click("setup-install");
    error = "INSUFFICIENT_SPACE"; phase = "FAILED"; version += 1;
    await poll();
    assert.match(node("setup-status").textContent, /저장 공간/);
    await click("setup-install");
    received = TOTAL; phase = "VERIFYING";
    await poll(); assert.match(node("setup-status").textContent, /원본과 대조/);
    phase = "READY"; version += 1;
    await poll(); assert.ok(node("setup").hidden && !node("form").hidden);
    assert.deepEqual(actions, ["skip","install","cancel","retry","retry"]);
    assert.equal(node("preview").textContent, "기존 초안");
    assert.equal(seen.filter(([url]) => url === "/api/transcription/existing").length, jobQueries);
    assert.ok(!seen.some(([url, method]) => method === "POST" && !["/api/session","/api/speech-model/setup"].includes(url)));
    console.log("fixed-setup: explicit first-run controls, progress, cancellation, retry, recovery and existing draft passed");
  } finally { w.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
