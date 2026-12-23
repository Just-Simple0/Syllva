"use strict";
// Held in-memory replies exercise only the student's choice of which reader to show.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const dir = process.argv[2];
const html = fs.readFileSync(path.join(dir, "index.html"), "utf8"), app = fs.readFileSync(path.join(dir, "app.js"), "utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));
const sess = id => ({ session_id: id, course_name: "문화사", held_on: "2026-12-10" });
const evidence = text => ({ evidence: [{ locator: "p.7", part: 1, parts: 1, text }] });
async function scenario(kind) {
  const dom = new JSDOM(html, { url: "http://syllva.localhost/", runScripts: "outside-only", pretendToBeVisual: true });
  const { window: w } = dom, doc = w.document, get = id => doc.getElementById(id);
  const item = { course_key: "H", course_name: "문화사", material_id: "H-M01", title: "강의 자료 A",
    kind: "LECTURE", processing_status: "READY", verified: false };
  const course = { course_key: "H", name: "문화사" };
  const peer = { ...item, material_id: "H-M02", title: "다른 강의 자료" };
  const catalog = { courses: [course], items: [item, peer] };
  const listing = "/api/study/sessions", source = listing + "/S1/context", material = "/api/library/H-M01/context";
  const fixture = {
    "/api/session": { window_label: "main" }, "/api/library/items": catalog, "/api/intake/candidates": { candidates: [] },
    "/api/canvas/status": { running: false, courses: [] }, "/api/settings/canvas": { connected: false },
    "/api/activities": { activities: [{ activity_id: "H-A01", title: "과제 B", course_key: "H", course_name: "문화사",
      due_at: null, origin: "USER", submission_status: "NOT_SUBMITTED" }] },
    "/api/activities/H-A01/context": evidence("과제 B 참고 자료"), [listing]: { sessions: [sess("S1")] },
    [listing + "/S1/coverage"]: { materials: [], ranges: [] }, [listing + "/S2/coverage"]: { materials: [], ranges: [] },
    [source]: evidence("차시의 새 원문"), [material]: evidence("자료 A 원문"),
    "/api/library/H-M02/context": evidence("다른 자료 원문"),
    "/api/gate/begin": { nonce_id: "fixture" },
  };
  const pending = new Map(), calls = [];
  let confirmations = 0;
  const hold = url => {
    let deliver, started;
    const result = new Promise(resolve => { deliver = resolve; });
    const arrived = new Promise(resolve => { started = resolve; });
    pending.set(url, () => { pending.delete(url); started(); return result; });
    return { arrived, deliver };
  };
  w.fetch = async (url, init) => {
    calls.push([init.method, url]);
    const row = pending.has(url) ? await pending.get(url)() : fixture[url];
    return { ok: !!row, status: row ? 200 : 404, json: async () => row || {} };
  };
  // No native dialog, authorization or persistent writes: an already-completed synthetic receipt.
  w.__TAURI__ = { core: { invoke: async () => { confirmations++; return { status: "COMMITTED" }; } } };
  w.eval(app);
  const activate = node => { node.focus(); node.click(); };
  const panel = get("material-section"), title = get("material-title"), back = get("material-back"), lines = get("evidence-list");
  const studyOpen = get("study-evidence-open"), load = get("study-load");
  try {
    await settle();
    if (kind.startsWith("sessions-")) {
      activate(load); await settle();
      assert.equal(get("study-session").value, "S1");
      const old = hold(listing), fresh = hold(source);
      activate(load); await old.arrived;
      activate(studyOpen); await fresh.arrived;
      assert.equal(doc.activeElement, title);
      const newerFirst = kind === "sessions-same-newer-first";
      if (newerFirst) { fresh.deliver(evidence("차시의 새 원문")); await settle(); }
      if (kind === "sessions-removed-away") get("course-reload").focus();
      const same = kind.startsWith("sessions-same"), other = kind === "sessions-changed";
      old.deliver({ sessions: same ? [sess("S1")] : other ? [sess("S2")] : [] });
      await settle();
      if (!newerFirst) { fresh.deliver(evidence("차시의 새 원문")); await settle(); }
      if (same) {
        assert.equal(panel.hidden, false, "older unchanged list cannot cancel a newer explicit reader");
        assert.equal(doc.activeElement, title);
        assert.equal(back.textContent, "차시로 돌아가기");
        assert.match(lines.textContent, /차시의 새 원문/);
      } else {
        assert.ok(panel.hidden, "a different or removed selection still invalidates its old source");
        assert.doesNotMatch(lines.textContent, /차시의 새 원문/);
        const focus = kind === "sessions-removed-away" ? get("course-reload") : other ? get("study-session") : load;
        assert.equal(doc.activeElement, focus, "restore only lost reader focus, never an unrelated control");
      }
      assert.ok(calls.every(([method]) => method === "GET"));
    } else {
      const open = () => doc.querySelector("button[data-material='H-M01']");
      activate(open()); await settle();
      const slow = hold("/api/library/items"), check = get("material-actions").querySelector("button");
      let otherControl;
      if (kind === "material-peer") {
        let receipt, waitStarted;
        const waiting = new Promise(resolve => { waitStarted = resolve; });
        w.__TAURI__.core.invoke = async () => { confirmations++; waitStarted(); return new Promise(resolve => { receipt = resolve; }); };
        activate(check); await waiting;
        activate(doc.querySelector("button[data-material='H-M02']")); await settle();
        otherControl = get("material-actions").querySelector("button");
        receipt({ status: "COMMITTED" });
      } else activate(check);
      await slow.arrived;
      let assignment;
      if (kind === "material-other") {
        assignment = [...get("activity-list").querySelectorAll("button")].find(b => b.textContent === "학습 근거");
        activate(assignment); await settle();
      } else if (kind === "material-back" || kind === "material-reopen") activate(back);
      else if (kind === "material-away") activate(doc.querySelector("#workspace-nav [data-jump='study-heading']"));
      if (kind === "material-reopen") { activate(open()); await settle(); }
      // A stale receipt must not leave an actionable control for a return by tab/scroll
      // or for a new A reader opened from the not-yet-refreshed catalog.
      if (["material-reopen", "material-back", "material-away"].includes(kind)) {
        assert.equal([...get("material-actions").querySelectorAll("button")].some(b => b.textContent === "검증됨으로 표시" && !b.disabled), false,
          "obsolete material confirmation remains active after the successful synthetic receipt");
        check.click(); await settle(); assert.equal(confirmations, 1);
      }
      slow.deliver(kind === "material-unknown" ? null : { courses: [course], items: [{ ...item, verified: true }, peer] });
      await settle();
      assert.equal(confirmations, 1);
      assert.deepEqual(calls.filter(([m]) => m !== "GET"), [["POST", "/api/gate/begin"]]);
      assert.equal(calls.filter(([,u]) => u === material).length, ["material-stay", "material-reopen"].includes(kind) ? 2 : 1,
        "refresh the original source only while its reader is still current");
      if (kind === "material-unknown") {
        // The prior row, if still available, does not prove a second action is due.
        activate(open()); await settle(); assert.equal(get("material-actions").querySelector("button"), null);
        // A later, valid snapshot may really make the item eligible again.
        activate(get("course-reload")); await settle(); activate(open()); await settle();
        assert.equal(get("material-actions").querySelector("button").textContent, "검증됨으로 표시");
      } else if (kind === "material-peer") {
        assert.equal(title.textContent, peer.title); assert.match(lines.textContent, /다른 자료 원문/);
        assert.ok(otherControl.isConnected && !otherControl.disabled); assert.equal(doc.activeElement, title);
      } else if (kind === "material-other") {
        assert.equal(title.textContent, "과제 B");
        assert.equal(back.textContent, "과제 목록으로 돌아가기"); assert.equal(doc.activeElement, title);
        assert.match(lines.textContent, /과제 B 참고 자료/); assert.doesNotMatch(lines.textContent, /자료 A 원문/);
        activate(back); assert.equal(doc.activeElement, assignment);
      } else if (kind === "material-back" || kind === "material-away") {
        assert.equal(doc.activeElement, kind === "material-back" ? open() : get("study-heading"));
        assert.equal(back.textContent, "자료 목록으로 돌아가기");
      } else {
        assert.equal(title.textContent, "강의 자료 A"); assert.equal(back.textContent, "자료 목록으로 돌아가기");
        assert.equal(check.isConnected, false); assert.equal(doc.activeElement, title, "older completion must not displace the newer reader");
        assert.equal(get("material-actions").querySelector("button"), null);
      }
    }
    console.log(kind, "passed");
  } finally { dom.window.close(); }
}
(async () => {
  for (const kind of process.argv.length > 3 ? process.argv.slice(3) : ["sessions-same", "sessions-same-newer-first",
    "sessions-removed", "sessions-changed", "sessions-removed-away", "material-other", "material-back", "material-away", "material-stay", "material-reopen", "material-peer", "material-unknown"]) {
    await scenario(kind);
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
