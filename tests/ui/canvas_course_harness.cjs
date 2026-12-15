"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const staticDir = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(staticDir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/#bootstrap", runScripts: "outside-only",
});
const w = dom.window;
const doc = w.document;
const tick = () => new Promise((resolve) => setTimeout(resolve, 10));
const route = (data, status = 200) => ({ ok: status < 400, status, json: async () => structuredClone(data) });
const selected = { canvas_course_id: "1234", name: "Synthetic <b>course</b>", code: "TEST",
                   term_name: "Fall", linked_course_key: null, create_basis: "a".repeat(64) };
const calls = [];
const delayed = [];
const delayedLists = [];
let delayNextList = false;
const settings = { connected: true, display_name: "Original", origin: "https://canvas.example.edu",
                   courses: [{ canvas_course_id: "5678", course_key: "NET" }] };
let connection = settings;
w.fetch = async (url, init) => {
  calls.push([url, init]);
  if (url === "/api/session") return route({ csrf: "test-csrf", window_label: "main" });
  if (url === "/api/settings/canvas" && init.method === "DELETE") {
    connection = { connected: false };
    return route({ ok: true });
  }
  if (url === "/api/settings/canvas/token") {
    connection = { ...settings, display_name: "Replacement",
                   courses: connection.connected ? settings.courses : [] };
    return route(connection);
  }
  if (url === "/api/settings/canvas") return route(connection);
  if (url === "/api/canvas/courses") {
    if (delayNextList) {
      delayNextList = false;
      return new Promise(resolve => delayedLists.push(resolve));
    }
    return route({ courses: [selected, {
      ...selected, canvas_course_id: "5678", name: "Other", create_basis: "b".repeat(64),
    }] });
  }
  if ((init.method === "POST" || init.method === "PUT") && url.startsWith("/api/canvas/courses/")) {
    return new Promise(resolve => delayed.push(resolve));
  }
  if (url === "/api/canvas/sync?automatic=1") return route({ started: true }, 202);
  if (url === "/api/canvas/sync") return route({ error: "SYNC_RUNNING" }, 409);
  if (url === "/api/canvas/status") return route({ running: false, courses: [] });
  if (url === "/api/activities") return route({ activities: [] });
  if (url === "/api/library/items") return route({ items: [] });
  if (url === "/api/intake/candidates") return route({ candidates: [] });
  return route({ error: "NOT_FOUND" }, 404);
};
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    const list = doc.getElementById("canvas-courses");
    const buttons = () => list.querySelectorAll('button[type="button"]');
    doc.getElementById("canvas-load").click();
    await tick();
    assert.equal(list.querySelector("b"), null);
    assert.equal(buttons().length, 2);
    assert.equal(delayed.length, 0);
    const [one, two] = buttons();
    const [firstForm, secondForm] = list.querySelectorAll("form");
    const submit = (form) => form.dispatchEvent(new w.Event("submit", { cancelable: true }));
    one.click();
    one.click();
    submit(firstForm);  // even a programmatic submit must not race the create
    assert.equal(firstForm.querySelector("input").disabled, true);
    secondForm.querySelector("input").value = "NET";
    submit(secondForm); // another course is independent
    two.click();        // opposite direction: create cannot race an existing-link update
    assert.equal(two.disabled, true);
    assert.equal(doc.getElementById("canvas-load").disabled, true);
    assert.equal(delayed.length, 2);
    const writes = calls.filter(([url, r]) => url.startsWith("/api/canvas/courses/") && r.method !== "GET");
    assert.deepEqual(writes.map(([url, r]) => [url, r.method, JSON.parse(r.body), r.headers["X-Syllva-CSRF"]]), [
      ["/api/canvas/courses/1234", "POST", { basis: "a".repeat(64) }, "test-csrf"],
      ["/api/canvas/courses/5678", "PUT", { course_key: "NET" }, "test-csrf"],
    ]);
    delayed[0](route({ course_key: "CV01" }));
    await tick();
    assert.equal(buttons().length, 1);
    delayed[1](route({ courses: [{ canvas_course_id: "5678", course_key: "NET" }] }));
    await tick();
    assert.equal(buttons().length, 0);
    assert.deepEqual(Array.from(list.querySelectorAll("input"), n => n.value), ["CV01", "NET"]);
    assert.equal(doc.getElementById("canvas-load").disabled, false);
    assert.equal(calls.filter(([url]) => url.startsWith("/api/canvas/sync")).length, 0);
    assert.match(doc.getElementById("status").textContent, /지금 동기화/);
    w.dispatchEvent(new w.Event("online"));
    await tick();
    assert.equal(calls.filter(([url]) => url === "/api/canvas/sync").length, 0);
    assert.equal(calls.filter(([url]) => url === "/api/canvas/sync?automatic=1").length, 1);
    doc.getElementById("canvas-sync").click();
    await tick();
    assert.match(doc.getElementById("status").textContent, /끝난 뒤 지금 동기화를 다시 눌러/);

    const load = doc.getElementById("canvas-load");
    const forget = doc.getElementById("canvas-forget");
    const connect = doc.getElementById("canvas-form");
    const notice = doc.getElementById("status");
    async function changeConnection() {
      forget.click();
      assert.equal(list.children.length, 0);  // retire visible rows before any response
      assert.equal(load.disabled, true);
      await tick();
      doc.getElementById("canvas-token").value = "fake-token";
      submit(connect);
      await tick();
      assert.match(doc.getElementById("canvas-status").textContent, /Replacement/);
      assert.equal(doc.getElementById("canvas-token").value, "");
      assert.equal(load.disabled, false);
    }

    load.click();
    await tick();
    buttons()[0].click();
    submit(list.querySelectorAll("form")[1]);  // both stale responses must become irrelevant
    assert.equal(delayed.length, 4);
    await changeConnection();
    const messageAfterConnect = notice.textContent;
    assert.match(messageAfterConnect, /Canvas 과목 불러오기를 눌러 가져올 과목을 연결/);
    assert.doesNotMatch(messageAfterConnect, /지금 동기화/);
    delayed[2](route({ course_key: "CVSTALE" }));
    delayed[3](route({ error: "CONNECTION_CHANGED" }, 409));
    await tick();
    assert.equal(list.children.length, 0);
    assert.equal(notice.textContent, messageAfterConnect);

    delayNextList = true;
    load.click();
    await tick();
    assert.equal(delayedLists.length, 1);
    await changeConnection();
    load.click();
    await tick();
    assert.equal(buttons().length, 2);
    delayedLists[0](route({ courses: [{ ...selected, name: "Retired list", linked_course_key: "CVSTALE" }] }));
    await tick();
    assert.equal(buttons().length, 2);
    assert.doesNotMatch(list.textContent, /Retired list/);
    assert.equal(load.disabled, false);

    // Replacing a token without disconnecting can retain links.
    doc.getElementById("canvas-token").value = "fake-replacement-token";
    submit(connect);
    await tick();
    assert.match(notice.textContent, /지금 동기화를 눌러 연결된 과목의 수집 결과를 확인/);
    assert.doesNotMatch(notice.textContent, /과목 불러오기/);
  } finally {
    dom.window.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
