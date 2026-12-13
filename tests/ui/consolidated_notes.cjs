"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const root = process.argv[2];
const dom = new JSDOM(fs.readFileSync(path.join(root, "index.html"), "utf8"), {
  url: "http://syllva.localhost/", runScripts: "outside-only",
});
const w = dom.window;
const get = (id) => w.document.getElementById("notes-" + id);
const api = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise((resolve) => setTimeout(resolve, 15));
const loc = { material_id: "NET-M01", unit: "PAGE", start: 2, end: 2, part: 1 };
const saved = [{ section: 1, revision: 1, title: "Original", body: "Initial",
  change_reason: "Initial", citation: loc }, { section: 2, revision: 1, title: "Keep",
  body: "Unaffected", change_reason: "Initial", citation: null }];
let lastPreview, lastSave;
w.fetch = async (url, init) => {
  if (url === "/api/session") return api({ window_label: "main" });
  if (url === "/api/study/exams") return api({ exams: [{ exam_id: "E1", course_key: "NET", title: "Synthetic" }] });
  if (url === "/api/study/notes/E1") return api({ scope_revision: 1, sections: saved, locators: [loc] });
  if (url.endsWith("/preview")) {
    lastPreview = JSON.parse(init.body);
    return api({ preview_token: "synthetic", before: saved[0], after: lastPreview });
  }
  if (url.endsWith("/save")) {
    lastSave = JSON.parse(init.body);
    const prev = saved[0];
    saved[0] = { ...prev, revision: 2, title: lastSave.title, body: lastSave.body, change_reason: lastSave.change_reason };
    return api({ section: 1, revision: 2 }, 201);
  }
  return api({}, 404);
};
function submit() {
  get("edit").dispatchEvent(new w.Event("submit", { cancelable: true }));
}
w.eval(fs.readFileSync(path.join(root, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    get("load").click();
    await tick();
    get("exam").value = "E1";
    get("exam").dispatchEvent(new w.Event("change"));
    await tick();
    assert.equal(get("edit").hidden, false);
    assert.equal(get("body").value, "Initial");
    assert.match(get("document").textContent, /근거 재확인 필요/);
    const text = "<img src=x onerror=alert(1)> 2 × 3";
    get("body").value = text;
    get("reason").value = "Missing lab arrived";
    submit();
    await tick();
    assert.equal(lastPreview.expected_revision, 1);
    assert.equal(get("review").hidden, false);
    assert.equal(get("diff").querySelector("img"), null);
    assert.match(get("diff").textContent, /<img src=x/);
    get("body").dispatchEvent(new w.Event("input", { bubbles: true }));
    assert.equal(get("review").hidden, true);
    get("save").click();
    assert.equal(lastSave, undefined);
    submit();
    await tick();
    get("save").click();
    await tick();
    assert.deepEqual(lastSave, { ...lastPreview, preview_token: "synthetic" });
    assert.match(get("document").textContent, /Unaffected/);
    assert.match(get("document").textContent, /<img src=x/);
    assert.equal(get("document").querySelector("img"), null);
  } finally {
    w.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
