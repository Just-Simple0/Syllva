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
const route = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const selected = { canvas_course_id: "1234", name: "Synthetic <b>course</b>", code: "TEST",
                   term_name: "Fall", linked_course_key: null, create_basis: "a".repeat(64) };
const calls = [];
const delayed = [];
w.fetch = async (url, init) => {
  calls.push([url, init]);
  if (url === "/api/session") return route({ csrf: "test-csrf", window_label: "main" });
  if (url === "/api/settings/canvas") return route({ connected: true, display_name: "Test", origin: "https://canvas.example.edu" });
  if (url === "/api/canvas/courses") return route({ courses: [selected, {
    ...selected, canvas_course_id: "5678", name: "Other", create_basis: "b".repeat(64),
  }] });
  if (init.method === "POST" && url.startsWith("/api/canvas/courses/")) {
    return new Promise(resolve => delayed.push(resolve));
  }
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
    one.click();
    one.click();
    two.click();
    assert.equal(delayed.length, 2);
    const posts = calls.filter(([url, r]) => url.startsWith("/api/canvas/courses/") && r.method === "POST");
    assert.deepEqual(posts.map(([url, r]) => [url, JSON.parse(r.body).basis, r.headers["X-Syllva-CSRF"]]), [
      ["/api/canvas/courses/1234", "a".repeat(64), "test-csrf"],
      ["/api/canvas/courses/5678", "b".repeat(64), "test-csrf"],
    ]);
    delayed[0](route({ course_key: "CV01" }));
    await tick();
    assert.equal(buttons().length, 1);
    delayed[1](route({ course_key: "CV02" }));
    await tick();
    assert.equal(buttons().length, 0);
    assert.deepEqual(Array.from(list.querySelectorAll("input"), n => n.value), ["CV01", "CV02"]);
    assert.equal(calls.filter(([url]) => url === "/api/canvas/sync").length, 0);
    assert.match(doc.getElementById("status").textContent, /지금 동기화/);
  } finally {
    dom.window.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
