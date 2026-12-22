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
let discovered = [selected, { ...selected, canvas_course_id: "5678", name: "Other", create_basis: "b".repeat(64) }];
const calls = [];
const delayed = [];
const delayedLists = [];
let delayNextList = false;
const settings = { connected: true, display_name: "Original", origin: "https://canvas.example.edu",
                   courses: [{ canvas_course_id: "5678", course_key: "NET" }] };
let connection = settings;
const inventory = {
  canvas_course_id: "5678", name: "Other", course_key: "NET", last: { status: "COMPLETE" },
  archive: { saved: 1, total: 1, checked: 1 }, external_tool_count: 2,
  briefing: { since: null, through: "2026-12-01T00:00:00Z", count: 0, changes: [] },
};
let acceptManual = false;
let readStatus = () => route({ running: false, courses: [inventory] });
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
    return route({ courses: discovered });
  }
  if ((init.method === "POST" || init.method === "PUT") && url.startsWith("/api/canvas/courses/")) {
    return new Promise(resolve => delayed.push(resolve));
  }
  if (url === "/api/canvas/sync?automatic=1") return route({ started: true }, 202);
  if (url === "/api/canvas/sync") {
    return acceptManual ? route({ started: true }, 202) : route({ error: "SYNC_RUNNING" }, 409);
  }
  if (url === "/api/canvas/status") return readStatus();
  if (url === "/api/activities") return route({ activities: [{
    activity_id: "NET-A01", course_key: "NET", course_name: "Other", title: "Synthetic assignment",
    submission_status: "SUBMITTED", origin: "USER", due_at: null,
  }] });
  if (url === "/api/library/items") return route({ items: [] });
  if (url === "/api/intake/candidates") return route({ candidates: [] });
  return route({ error: "NOT_FOUND" }, 404);
};
w.eval(fs.readFileSync(path.join(staticDir, "app.js"), "utf8"));
(async () => {
  try {
    await tick();
    const briefing = () => doc.getElementById("canvas-briefing").textContent;
    const external = /외부 도구 항목 2건 · Canvas 목록만 확인 · 원본 미보관/;
    assert.match(briefing(), /첫 수집 기준/);
    assert.match(briefing(), /첨부 원본 보관 1\/1건/);
    assert.match(briefing(), external);
    const list = doc.getElementById("canvas-courses");
    const buttons = () => list.querySelectorAll('button[type="button"]');
    doc.getElementById("canvas-load").click();
    await tick();
    assert.equal(list.querySelector("b"), null);
    assert.equal(buttons().length, 2);
    assert.equal(delayed.length, 0);
    const [one, two] = buttons();
    const [firstForm, secondForm] = list.querySelectorAll("form");
    const fieldNames = () => [...list.querySelectorAll("input")].map(input => {
      const ids = input.getAttribute("aria-labelledby").split(" ");
      assert.equal(ids.length, 3);
      return ids.map(id => {
        const label = doc.getElementById(id);
        assert.ok(label && input.closest("li").contains(label));
        return label.textContent;
      }).join(" ");
    });
    const labels = fieldNames();
    assert.deepEqual(labels, [
      "Canvas 과목 ID 1234 기존 로컬 과목 키 Synthetic <b>course</b> · TEST · Fall",
      "Canvas 과목 ID 5678 기존 로컬 과목 키 Other · TEST · Fall",
    ]);
    assert.equal(new Set([...list.querySelectorAll("[id]")].map(n => n.id)).size, 6);
    assert.equal(list.querySelectorAll(".canvas-course-id-quiet").length, 2);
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
    inventory.briefing.since = inventory.briefing.through;
    delayed[0](route({ course_key: "CV01" }));
    await tick();
    assert.equal(buttons().length, 1);
    assert.deepEqual(fieldNames(), labels); // replacing a successfully linked row retains its accessible name
    assert.match(briefing(), /변경이 없습니다/);
    assert.match(briefing(), /첨부 원본 보관 1\/1건/);
    assert.match(briefing(), external);
    // A relink must retire the previous count even if refreshing the new scope fails.
    readStatus = () => { throw new Error("status unavailable"); };
    delayed[1](route({ courses: [{ canvas_course_id: "5678", course_key: "NET" }] }));
    await tick();
    assert.doesNotMatch(briefing(), /외부 도구 항목|첨부 원본 보관/);
    assert.equal(buttons().length, 0);
    assert.deepEqual(Array.from(list.querySelectorAll("input"), n => n.value), ["CV01", "NET"]);
    assert.equal(doc.getElementById("canvas-load").disabled, false);
    assert.equal(calls.filter(([url]) => url.startsWith("/api/canvas/sync")).length, 0);
    assert.match(doc.getElementById("status").textContent, /지금 동기화/);
    readStatus = () => route({ running: false, courses: [{ ...inventory, last: { status: "INCOMPLETE" } }] });
    w.dispatchEvent(new w.Event("online"));
    await tick();
    assert.equal(calls.filter(([url]) => url === "/api/canvas/sync").length, 0);
    assert.equal(calls.filter(([url]) => url === "/api/canvas/sync?automatic=1").length, 1);
    assert.match(briefing(), /마지막 완료 기준 · 첨부 원본 보관 1\/1건/);
    assert.doesNotMatch(briefing(), /외부 도구 항목/);
    readStatus = () => route({ running: false, courses: [{ ...inventory, external_tool_count: null }] });
    doc.getElementById("canvas-sync").click();
    await tick();
    assert.match(doc.getElementById("status").textContent, /끝난 뒤 지금 동기화를 다시 눌러/);

    assert.doesNotMatch(briefing(), /외부 도구 항목/);
    // The first run already finished server-side, but its terminal GET is in flight
    // when the server admits a second sync. Only the post-admission read is current.
    acceptManual = true;
    const sync = doc.getElementById("canvas-sync");
    let releaseOld;
    readStatus = () => new Promise(resolve => { releaseOld = resolve; });
    sync.click();
    await tick();
    assert.equal(typeof releaseOld, "function");
    readStatus = () => route({ running: false, courses: [{
      ...inventory, last: { status: "FAILED" }, external_tool_count: null,
    }] });
    sync.click();
    await tick();
    releaseOld(route({ running: false, courses: [inventory] }));
    await tick();
    assert.match(briefing(), /최근 확인 미완료/);
    assert.match(briefing(), /마지막 완료 기준 · 첨부 원본 보관 1\/1건/);
    assert.doesNotMatch(briefing(), /외부 도구 항목/);

    // Keep the app's poll scheduling while making its two-second backoff test-fast.
    const setTimeout = w.setTimeout.bind(w);
    w.setTimeout = (resolve, ms) => setTimeout(resolve, ms === 2000 ? 1 : ms);
    const syncWrites = () => calls.filter(([url]) => url === "/api/canvas/sync").length;

    async function pollWith(read, expectedReads, check) {
      let reads = 0;
      const writes = syncWrites();
      readStatus = async () => read(++reads);
      sync.click();
      for (let i = 0; i < 5; i++) await tick();
      assert.equal(syncWrites(), writes + 1);
      assert.equal(reads, expectedReads);
      check();
    }

    // Recover from a server error and a rejected transport without another sync write.
    await pollWith(read => {
      if (read === 1) return route({ error: "UNAVAILABLE" }, 503);
      if (read === 2) throw new Error("synthetic transport rejection");
      return route({ running: false, courses: [inventory] });
    }, 3, () => assert.match(briefing(), external));

    await pollWith(read => read === 1 ? route({ error: "UNAVAILABLE" }, 503)
      : route({ running: false, courses: [{ ...inventory, last: { status: "FAILED" }, external_tool_count: null }] }),
    2, () => {
      assert.match(briefing(), /최근 확인 미완료/);
      assert.match(briefing(), /마지막 완료 기준 · 첨부 원본 보관 1\/1건/);
      assert.doesNotMatch(briefing(), external);
    });

    await pollWith(() => route({ error: "UNAVAILABLE" }, 503), 3, () => {
      assert.match(briefing(), /Canvas 확인 상태를 불러오지 못했습니다/);
      assert.doesNotMatch(briefing(), external);
    });
    await pollWith(() => route({ error: "NOT_AUTHORIZED" }, 401), 1, () => {
      assert.match(briefing(), /Canvas 확인 상태를 불러오지 못했습니다/);
      assert.doesNotMatch(briefing(), external);
    });

    // A regular activity refresh can supersede a running poll read without replacing
    // the poll. The original poll must continue to a terminal read after that refresh.
    let reads = 0, releasePoll;
    const polling = { running: true, courses: [{ ...inventory, last: { status: "RUNNING" } }] };
    readStatus = () => {
      reads++;
      if (reads === 1) return new Promise(resolve => { releasePoll = resolve; });
      return reads === 2 ? route(polling) : route({ running: false, courses: [inventory] });
    };
    sync.click();
    await tick();
    assert.equal(reads, 1);
    assert.equal(doc.getElementById("activity-list").children.length, 0);
    doc.getElementById("course-reload").click();
    await tick();
    assert.equal(reads, 2);
    assert.match(briefing(), /Canvas를 확인하는 중/);
    assert.match(briefing(), /변경 여부를 확정할 수 없습니다/);
    assert.doesNotMatch(briefing(), /확인한 Canvas 목록에 변경이 없습니다/);
    releasePoll(route(polling));
    await tick();
    assert.equal(reads, 3);
    assert.match(briefing(), external);

    readStatus = () => route({ running: false, courses: [] });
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
    const other = list.querySelectorAll("form")[1];
    submit(other); // an empty key on an unlinked row must not dispatch a write
    assert.equal(delayed.length, 3);
    other.querySelector("input").value = "NET";
    submit(other);  // both stale responses must become irrelevant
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

    // A connection change actually retires the old poll rather than letting
    // its superseded response trigger another read or restore the old count.
    let releaseRetired, replacementReads = 0;
    readStatus = () => new Promise(resolve => { releaseRetired = resolve; });
    sync.click();
    await tick();
    assert.equal(typeof releaseRetired, "function");
    readStatus = () => {
      replacementReads++;
      if (replacementReads === 1) return route({ running: false, courses: [] });
      if (replacementReads === 2) return route({ running: true, courses: [] });
      return route({ running: false, courses: [{ ...inventory, archive: null, external_tool_count: 3 }] });
    };
    await changeConnection();
    await tick();
    assert.equal(replacementReads, 3);  // replacement's own poll, not the retired waiter
    assert.match(briefing(), /외부 도구 항목 3건/);
    releaseRetired(route({ running: false, courses: [inventory] }));
    await tick();
    assert.equal(replacementReads, 3);
    assert.match(briefing(), /외부 도구 항목 3건/);
    assert.doesNotMatch(briefing(), /외부 도구 항목 2건|첨부 원본 보관/);

    discovered = [selected, { ...selected, canvas_course_id: "5678" }];
    load.click();
    await tick();
    const duplicateLabels = fieldNames();
    assert.deepEqual(duplicateLabels, [labels[0], labels[0].replace("1234", "5678")]);
    assert.equal(list.querySelectorAll(".canvas-course-id-quiet").length, 0);
    discovered = [...discovered].reverse();
    load.click();
    await tick();
    assert.deepEqual(fieldNames(), [...duplicateLabels].reverse(), "the disambiguator follows the remote course, not row order");

    // Different metadata fields can create the same visible title after joining separators.
    // Even IDs that would collapse to the same JS Number must remain distinct.
    const left = "9007199254740992", right = "9007199254740993";
    discovered = [
      { ...selected, canvas_course_id: left, name: "교양", code: "LAB · 실습", term_name: "2026" },
      { ...selected, canvas_course_id: right, name: "교양", code: "LAB", term_name: "실습 · 2026" },
    ];
    load.click();
    await tick();
    const repeatedTitle = "기존 로컬 과목 키 교양 · LAB · 실습 · 2026";
    assert.deepEqual(fieldNames(), ["Canvas 과목 ID " + left + " " + repeatedTitle,
      "Canvas 과목 ID " + right + " " + repeatedTitle]);
    assert.equal(list.querySelectorAll(".canvas-course-id-quiet").length, 0);
    discovered[1].canvas_course_id = left;
    load.click();
    await tick();
    assert.equal(list.children.length, 0);
    assert.match(doc.getElementById("canvas-course-list-state").textContent, /과목 목록을 조회하지 못했습니다/);
  } finally {
    dom.window.close();
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
