"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");
const staticDir = process.argv[2], method = process.argv[3];
const dom = new JSDOM(fs.readFileSync(path.join(staticDir, "index.html"), "utf8"), {
  url: "http://syllva.localhost/", runScripts: "outside-only",
});
const w = dom.window, doc = w.document;
const get = (id) => doc.getElementById("study-" + id);
const api = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise((resolve) => setTimeout(resolve, 15));
let release;
let waiting = new Promise((resolve) => { release = resolve; });
const materials = [{ title: "Synthetic", material_id: "NET-M01", kind: "LECTURE", source_version: 1 }];
const ranges = [{ title: "Synthetic", source_version: 1, first_at: 1, last_at: 2, unit: "PAGE", current: true, id: 1 }];
const sessions = ["NET-S01", "NET-S02"].map((id) => ({ session_id: id, course_name: "Synthetic", held_on: "" }));
w.fetch = async (url, init) => {
  if (url === "/api/session") return api({ window_label: "main" });
  if (url === "/api/study/sessions") return api({ sessions });
  if (url.includes("/coverage") && init.method !== "GET") {
    if (url.includes("NET-S01")) await waiting;
    return api({ ok: true });
  }
  if (url.endsWith("/coverage")) return api({ materials, ranges });
  if (url.endsWith("/context")) return api({ context_id: "synthetic", evidence: [
    { locator: "NET-M01:p1", part: 1, parts: 1, text: "chosen evidence" },
  ] });
  if (url.endsWith("/evidence-preview")) return api({ evidence: [
    { locator: "NET-M01:p1", part: 1, parts: 1, source_version: 1, text: "chosen evidence" },
  ] });
  return api({}, 404);
};
function edit() {
  if (method === "DELETE") get("ranges").querySelector("button").click();
  else {
    get("first").value = "1";
    get("last").value = "1";
    get("range-form").dispatchEvent(new w.Event("submit", { cancelable: true }));
  }
}
async function selectEvidence() {
  get("evidence-open").click();
  await tick();
  get("pick-list").querySelector("input").click();
  get("preview").click();
  await tick();
  assert.equal(get("preview-list").querySelector("pre").textContent, "chosen evidence");
}
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    get("load").click();
    await tick();
    edit();
    get("session").value = "NET-S02";
    get("session").dispatchEvent(new w.Event("change"));
    await tick();
    await selectEvidence();
    release();
    await tick();
    assert.equal(get("pick").hidden, false, "late completion for the old session cleared the active preview");
    assert.equal(get("preview-list").querySelector("pre").textContent, "chosen evidence");
    assert.equal(get("pick-list").querySelector("input").checked, true);
    edit();
    await tick();
    assert.equal(get("pick").hidden, true, "current-session completion must clear old evidence");
    assert.equal(get("preview-list").textContent, "");
  } finally {
    w.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
