// Browser regression for the shared web assets. All data and requests are local fixtures.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { readFile } = require("node:fs/promises");
const { chromium } = require("playwright");

const assets = process.env.WORKBENCH_ASSETS || path.join(__dirname, "../web/prototype");
const files = { "index.html": "text/html", "styles.css": "text/css", "mark.svg": "image/svg+xml",
  "i18n.js": "text/javascript", "app.js": "text/javascript", "workflow.js": "text/javascript", "stage.js": "text/javascript", "data-source.js": "text/javascript" };
const pageOf = items => ({ items, total: items.length, next_cursor: null });
const team = {
  id: "test", name: "待评审", project: "/sample", purpose: "A sample", state: "active", read_at: 1700000000,
  members: [{
    alias: "sample", provider: "codex", state: "active",
    waiting: { unreceived_messages: 2, message_age_seconds: 600, pending_tasks: 0, inbox_waits: 0 },
    availability: { recorded: true, held: false, resume_due: false, status: "ready", posture: "normal", recorded_by: "native quota monitor" },
    native_quota: {
      provider: "codex", association: "verified", observed_at: 1700000000,
      windows: [{ bucket: "codex/primary", remaining: 12, resets_at: 1700086400, duration_minutes: 10080, applies: true, stale: false }]
    }
  }],
  decisions: pageOf([]), task_counts: { review: 1 },
  tasks: pageOf([{ id: "task-1", brief: "待评审", state: "review", owner: "sample", reviewer: "peer", writes: [] }]),
  activity: pageOf([{ id: "event-1", kind: "direct", author: "sample", body: "待评审 {0}", created: 1700000000 }])
};

test("switch workbench language and preserve original records and route", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext();
    const errors = [];
    let scenario = "team";
    let quotaReads = 0;
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") {
        if (scenario === "error") return route.fulfill({ status: 503, json: { error: "无法读取本机团队记录。" } });
        return route.fulfill({ json: { teams: scenario === "empty" ? [] : [team], read_at: team.read_at } });
      }
      if (pathname === "/api/teams/test") return route.fulfill({ json: team });
      if (pathname === "/api/quota") {
        assert.equal(route.request().headers()["x-native-team-quota"], "refresh");
        quotaReads++;
        return route.fulfill({ json: { read_at: team.read_at, providers: {
          codex: { status: "ok", windows: [{ bucket: "codex/primary", remaining: 100 - quotaReads, observed_at: team.read_at }] },
          agy: { status: "ok", model: "gemini", windows: [{ bucket: "gemini-weekly", remaining: 0, stale: true, applies: true, shared_from: "agy-pathology" }] }
        } } });
      }
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("http://127.0.0.1:31234/");
    await page.getByRole("tab", { name: "任务与评审" }).click();
    const english = page.getByRole("group", { name: "界面语言" }).getByRole("button", { name: "English" });
    await english.focus();
    await english.press("Enter");
    await page.getByRole("tab", { name: "Tasks & reviews" }).waitFor();
    assert.equal(new URL(page.url()).hash, "#test/tasks");
    assert.equal(await page.locator("html").getAttribute("lang"), "en");
    assert.equal(await page.getByRole("button", { name: "English" }).getAttribute("aria-pressed"), "true");
    await page.locator(".task-row").getByText("In review", { exact: true }).waitFor();
    assert.equal(await page.locator(".task-row strong").textContent(), "待评审");
    await page.reload();
    for (const [tab, heading] of [["Overview", "Member workstreams"], ["Tasks & reviews", "Task assignments and reviews"],
      ["Activity", "Shared activity"], ["Workflow", "Team workflow"], ["Team memory", "Team memory"]]) {
      await page.getByRole("tab", { name: tab }).click();
      await page.getByRole("tabpanel").getByRole("heading", { name: heading, exact: true }).waitFor();
    }
    assert.equal(await page.locator("#tab-quota").count(), 0);
    assert.equal(await page.locator("#panel-quota").count(), 0);
    await page.getByRole("tab", { name: "Overview" }).click();
    await page.locator(".attention-strip").getByText("Members with active quota alerts: 1. Team work and context are retained.").waitFor();
    await page.locator(".availability-label").getByText(/^Weekly quota reserve · expected reset at /).waitFor();
    assert.equal((await page.locator("#panel-overview").textContent()).includes("12%"), false);
    // Messages wait and no inbox wait runs in the session: the page says they will not wake it.
    // With a wait running, with no evidence, or with nothing unread, it says nothing of the kind.
    const unwoken = "No inbox wait is running in this session, so these messages will not wake it (normal while it is mid-turn)";
    const waitingText = async () => {
      await page.getByRole("tabpanel").getByRole("heading", { name: "Member workstreams", exact: true }).waitFor();
      return (await page.locator(".waiting-label").allTextContents()).join(" ");
    };
    assert.ok((await waitingText()).includes("Important unread messages: 2"));
    assert.ok((await waitingText()).includes(unwoken));
    for (const waiting of [{ inbox_waits: 1 }, { inbox_waits: undefined }, { inbox_waits: 0, unreceived_messages: 0 }]) {
      const before = team.members[0].waiting;
      team.members[0].waiting = { ...before, ...waiting };
      await page.reload();
      assert.equal((await waitingText()).includes("No inbox wait"), false, JSON.stringify(waiting));
      team.members[0].waiting = before;
    }
    await page.reload();
    assert.ok((await waitingText()).includes(unwoken));
    await page.getByRole("button", { name: "View quota alert" }).click();
    await page.getByRole("dialog").getByRole("heading", { name: "Quota alert status" }).waitFor();
    await page.getByRole("button", { name: "Close details" }).click();
    await page.getByRole("tab", { name: "Activity" }).click();
    await page.getByRole("button", { name: "待评审 {0}", exact: true }).click();
    await page.getByRole("dialog").getByRole("heading", { name: "待评审 {0}" }).waitFor();
    await page.getByRole("button", { name: "Close details" }).click();
    await page.setViewportSize({ width: 375, height: 812 });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    scenario = "empty";
    await page.goto("http://127.0.0.1:31235/");
    await page.getByRole("heading", { name: "No teams registered yet" }).waitFor();
    await page.getByRole("button", { name: "About", exact: true }).click();
    await page.getByRole("dialog").getByRole("heading", { name: "About the workbench" }).waitFor();
    await page.keyboard.press("Escape");
    scenario = "error";
    await page.reload();
    await page.getByRole("button", { name: "Retry", exact: true }).waitFor();
    await page.getByRole("group", { name: "Interface language" }).getByRole("button", { name: "中文" }).click();
    await page.getByRole("button", { name: "重新读取" }).waitFor();
    assert.equal(await page.locator("html").getAttribute("lang"), "zh-CN");
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

// The live view: what lies where, and what a drag, a click, a scrub and a zoom do.
const hold = { recorded: true, held: true, resume_due: false, status: "cooldown", posture: "cooldown" };
const ready = { recorded: true, held: false, resume_due: false, status: "ready", posture: "normal", recorded_by: "native quota monitor" };
const hop = (id, target_type, target_id, kind, state, actor, at, recipients) => ({ id, target_type, target_id, kind, state, actor, at, recipients });
const liveTeam = {
  id: "live", name: "Live sample", project: "/sample", purpose: "A sample", state: "active", read_at: 1700000900,
  members: [
    { alias: "ada", provider: "codex", state: "active", current: "Writing", availability: ready, native_quota: { provider: "codex", model: "gpt-sample-1", association: "unverified", observed_at: 1700000800, windows: [], policy: null } },
    { alias: "ben", provider: "agy", state: "active", current: "Reviewing", availability: { ...hold, resume_after: null, recorded_by: "ben" }, native_quota: { provider: "agy", model: "Gem Sample (High)", association: "unverified", observed_at: 1700000800, windows: [], policy: null } },
    { alias: "cho", provider: "claude", state: "active", current: "Waiting", availability: { ...hold, resume_after: null, recorded_by: "native quota monitor" } }
  ],
  decisions: pageOf([{ id: "d2", topic: "Open question", proposal: "Should the sample wait?", state: "disputed", responses: [] }]),
  decision_counts: { agreed: 1 }, task_counts: { working: 1, review: 1, blocked: 1 },
  tasks: pageOf([
    { id: "t1", brief: "First task", state: "review", owner: "ada", reviewer: "cho", requester: "cho", writes: [] },
    { id: "t2", brief: "Second task", state: "blocked", owner: "cho", reviewer: "ada", requester: "ada", writes: [] },
    { id: "t3", brief: "Third task", state: "working", owner: "cho", reviewer: "ben", requester: "ben", writes: [] }
  ]),
  activity: pageOf([{ id: "m1", seq: 1, kind: "direct", author: "ada", body: "# Plan for today\nThe second line stays in the record.", created: 1700000100, recipients: 1, received: 1, acknowledged: 0 }]),
  workflow: { task_ids: ["t1", "t2", "t3"], decision_ids: ["d1"], messages: [], truncated: true, events: [
    { ...hop("member:ben:joined", "member", "join-ben", "joined", "active", "ada", 1700000050), member: "ben", seq: 0, revision: 0 },
    hop("message:1", "message", "m1", "direct", "received", "ada", 1700000100, [{ alias: "ben", received: true }]),
    hop("task:t1:1", "task", "t1", "assigned", "ready", "cho", 1700000200),
    hop("task:t1:2", "task", "t1", "claimed", "working", "ada", 1700000300),
    hop("decision:d1:1", "decision", "d1", "proposed", "proposed", "ada", 1700000400),
    hop("decision:d1:2", "decision", "d1", "decision", "agreed", "ben", 1700000500),
    hop("task:t2:1", "task", "t2", "claimed", "working", "cho", 1700000550),
    hop("task:t2:2", "task", "t2", "released", "blocked", "cho", 1700000580),
    hop("task:t1:3", "task", "t1", "review", "review", "ada", 1700000600)
  ] }
};

test("session titles are display-only, searchable and refreshed without moving identities", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext({ reducedMotion: "reduce", viewport: { width: 1280, height: 900 } });
    const fixture = structuredClone(liveTeam);
    const title = "模型 review <img src=x> {0}";
    fixture.members[0].session_title = fixture.members[1].session_title = title;
    fixture.members[2].session_title = "cho";
    fixture.activity.items[0].deliveries = [{ alias: "ben", state: "pending" }];
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [fixture], read_at: fixture.read_at } });
      if (pathname === "/api/teams/live") return route.fulfill({ json: fixture });
      if (pathname === "/api/quota") return route.fulfill({ json: { providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", err => errors.push(err.message));
    await page.goto("http://127.0.0.1:31243/");
    const seat = page.locator('.seat[data-seat="ada"]');
    const name = seat.locator(".seat-name");
    assert.equal(await name.textContent(), title);
    assert.equal(await seat.locator(".seat-handle").textContent(), "@ada");
    assert.equal(await page.locator('.seat[data-seat="ben"] .seat-handle').textContent(), "@ben");
    assert.equal(await page.locator('.seat[data-seat="cho"] .seat-name').textContent(), "@cho");
    assert.equal(await page.locator('.seat[data-seat="cho"] .seat-handle').count(), 0);
    assert.equal(await page.locator(".seat img").count(), 0);
    const position = await seat.evaluate(node => node.style.transform);
    await seat.click();
    assert.equal(await page.locator("#detail-title").textContent(), title + " (@ada)");
    await page.locator("#close-detail").click();
    await page.locator("#tab-overview").click();
    const query = page.locator("#member-query");
    await query.fill("REVIEW");
    assert.equal(await page.locator(".member-row").count(), 2);
    await query.fill("@ben");
    assert.equal(await page.locator(".member-row").getAttribute("data-id"), "ben");
    await query.fill("missing");
    assert.equal(await page.locator(".member-row").count(), 0);
    await query.fill("");
    assert.equal(await page.locator(".member-row").count(), 3);
    await page.locator("#tab-tasks").click();
    await page.locator("#task-query").fill("模型");
    assert.ok((await page.locator(".task-people").first().textContent()).includes(title + " (@ada)"));
    await page.locator("#task-query").fill("@ben");
    assert.equal(await page.locator(".task-row").getAttribute("data-id"), "t3");
    await page.locator("#tab-activity").click();
    await page.locator("#activity-query").fill("@ben");
    await page.locator(".event-title").click();
    assert.equal(await page.locator(".delivery-list strong").textContent(), title + " (@ben)");
    await page.locator("#close-detail").click();
    await page.locator("#tab-workflow").click();
    assert.ok((await page.locator('.workflow-node[data-id="ada"]').getAttribute("aria-label")).includes(title + " (@ada)"));
    await page.locator("#tab-stage").click();
    fixture.members[0].session_title = "New title";
    await page.locator("#refresh-button").click();
    await name.filter({ hasText: "New title" }).waitFor();
    assert.equal(await seat.evaluate(node => node.style.transform), position);
    delete fixture.members[0].session_title;
    await page.locator("#refresh-button").click();
    await page.locator('.seat[data-seat="ada"] .seat-name', { hasText: "@ada" }).waitFor();
    assert.equal(await seat.locator(".seat-handle").count(), 0);
    assert.equal(await page.evaluate(() => JSON.stringify(localStorage).includes("New title")), false);
    await page.setViewportSize({ width: 390, height: 810 });
    await page.locator("#tab-overview").click();
    await page.locator('.member-row[data-id="ben"]').waitFor();
    assert.ok(await page.locator(".member-row").evaluateAll(rows => rows.every(node => node.scrollWidth <= node.clientWidth + 1)));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

let liveReads = 0;
test("live view shows the record and keeps a drag apart from a click", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext({ reducedMotion: "reduce", viewport: { width: 1280, height: 900 } });
    const errors = [];
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [liveTeam], read_at: liveTeam.read_at } });
      if (pathname === "/api/teams/live") { liveReads++; return route.fulfill({ json: liveTeam }); }
      if (pathname === "/api/quota") return route.fulfill({ json: { read_at: liveTeam.read_at, providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("http://127.0.0.1:31236/");
    await page.locator(".stage .seat").first().waitFor();
    assert.equal(await page.getByRole("tab", { name: "现场" }).getAttribute("aria-selected"), "true");
    assert.equal(await page.locator(".seat").count(), 3);
    assert.equal(await page.locator(".seat.seat-unjoined").count(), 0);
    // One line per direction that carried something: ada → ben, cho → ada, ada → cho.
    assert.equal(await page.locator(".arc-group").count(), 3);
    // Lines are dashed whatever their age; with reduced motion they stand still.
    assert.ok(await page.locator(".arc").evaluateAll(nodes => nodes.every(node => getComputedStyle(node).strokeDasharray !== "none" && getComputedStyle(node).animationName === "none")));
    // A card names the model its session's own client last reported; cho's has reported none.
    assert.equal(await page.locator('.seat[data-seat="ada"] .seat-model').textContent(), "gpt-sample-1");
    assert.equal(await page.locator('.seat[data-seat="ben"] .seat-model').textContent(), "Gem Sample (High)");
    assert.equal(await page.locator('.seat[data-seat="cho"] .seat-model').count(), 0);
    // A pause a member recorded is not a quota claim; only the monitor's hold is.
    assert.equal(await page.locator('.seat[data-seat="ben"] .seat-note').textContent(), "已暂停");
    assert.equal(await page.locator('.seat[data-seat="cho"] .seat-note').textContent(), "额度受限，暂停中");
    assert.equal((await page.locator(".seats").textContent()).includes("%"), false);
    // Perched mini-bots match provider silhouettes, reflect present holds neutrally, and do not animate under reduced motion.
    assert.equal(await page.locator('.seat[data-seat="ada"] .bot.bot-codex').count(), 1);
    assert.equal(await page.locator('.seat[data-seat="ben"] .bot.bot-agy').count(), 1);
    assert.equal(await page.locator('.seat[data-seat="cho"] .bot.bot-claude').count(), 1);
    assert.equal(await page.locator('.seat[data-seat="ada"]').getAttribute("data-mood"), "idle");
    assert.equal(await page.locator('.seat[data-seat="ben"]').getAttribute("data-mood"), "sleeping");
    assert.equal(await page.locator('.seat[data-seat="cho"]').getAttribute("data-mood"), "sleeping");
    assert.equal(await page.evaluate(() => [...document.querySelectorAll(".bot, .bot *")].reduce((n, el) => n + el.getAnimations().length, 0)), 0);
    const matBounds = await page.locator(".mat").boundingBox();
    for (const bot of await page.locator(".bot").all()) {
      const box = await bot.boundingBox();
      assert.ok(box.y >= matBounds.y, "a perched bot clips past the top of the canvas");
    }
    // Open tasks lie with whoever acts next, and stay clear of the replay bar.
    assert.equal(await page.locator(".tag").count(), 3);
    const bar = await page.locator(".transport").boundingBox();
    for (const tag of await page.locator(".tag").all()) {
      const box = await tag.boundingBox();
      assert.ok(box.y + box.height <= bar.y, "a task tag is hidden behind the replay bar");
    }
    assert.equal((await page.locator(".commons").textContent()).replace(/\s+/g, " ").trim(), "1 项决定已确定 0 个任务已验收");
    // A drag rearranges and is remembered; it does not open the session's details.
    const seat = page.locator('.seat[data-seat="ada"]');
    const before = await seat.boundingBox();
    await page.mouse.move(before.x + 40, before.y + 20);
    await page.mouse.down();
    await page.mouse.move(before.x + 140, before.y + 70, { steps: 6 });
    await page.mouse.up();
    assert.equal(await page.locator("#detail-dialog[open]").count(), 0);
    assert.notDeepEqual(await seat.boundingBox(), before);
    assert.ok(await page.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-layout:v2")).live.ada));
    await seat.click();
    await page.locator("#detail-dialog[open]").waitFor();
    await page.keyboard.press("Escape");
    // The scrubber shows an earlier moment: the first task has only been assigned to ada.
    await page.locator(".transport-scrub").evaluate(element => { element.value = "3"; element.dispatchEvent(new Event("input", { bubbles: true })); });
    await page.locator(".stage.stage-past").waitFor();
    assert.ok((await page.locator(".transport-caption").textContent()).includes("First task"));
    assert.equal(await page.locator(".tag").count(), 1);
    assert.equal((await page.locator(".commons").textContent()).replace(/\s+/g, " ").trim(), "0 项决定已确定 0 个任务已验收");
    await page.locator(".transport-scrub").evaluate(element => { element.value = element.max; element.dispatchEvent(new Event("input", { bubbles: true })); });
    assert.equal(await page.locator(".stage.stage-past").count(), 0);
    // A message's caption opens the record and quotes its first line.
    const scrubTo = value => page.locator(".transport-scrub").evaluate((element, to) => { element.value = String(to); element.dispatchEvent(new Event("input", { bubbles: true })); }, value);
    // Before ben was added, ben's card and the lines to it are absent; the arrival is an event of its own.
    await scrubTo(0);
    assert.equal(await page.locator('.seat[data-seat="ben"].seat-unjoined[aria-hidden="true"][tabindex="-1"]').count(), 1);
    assert.equal(await page.locator(".seat.seat-unjoined").count(), 1);
    assert.equal(await page.locator('.arc-group[data-to="ben"]').isVisible(), false);
    await scrubTo(1);
    assert.equal(await page.locator(".seat.seat-unjoined").count(), 0);
    assert.equal(await page.locator('.arc-group[data-to="ben"]').isVisible(), true);
    assert.equal(await page.locator(".caption-open").textContent(), "@ada 把 @ben 加入团队");
    assert.equal(await page.locator(".caption-open").getAttribute("data-detail"), "member");
    assert.equal(await page.locator(".tick-member").count(), 1);
    // Older history is not loaded, so the shared totals of that moment are not claimed.
    assert.equal((await page.locator(".commons").textContent()).replace(/\s+/g, " ").trim(), "– 项决定已确定 – 个任务已验收");
    await scrubTo(2);
    assert.equal(await page.locator(".caption-words").textContent(), "「Plan for today」");
    await page.locator(".caption-open").click();
    await page.locator("#detail-dialog[open]").waitFor();
    assert.ok((await page.locator("#detail-dialog").textContent()).includes("The second line stays in the record."));
    await page.keyboard.press("Escape");
    // Scrubbing to event 3 shows ada working; present holds do not bleed onto past moments.
    await scrubTo(4);
    assert.equal(await page.locator('.seat[data-seat="ada"]').getAttribute("data-mood"), "working");
    assert.equal(await page.locator('.seat[data-seat="ben"]').getAttribute("data-mood"), "idle");
    // The agreed decision is not among the loaded records, so its caption is plain text.
    await scrubTo(6);
    assert.equal(await page.locator(".caption-open").count(), 0);
    assert.equal(await page.locator(".caption-words").count(), 0);
    // A released task stays with its executor, marked as blocked; the past shows no waiting decisions.
    await scrubTo(8);
    assert.ok((await page.locator(".transport-caption").textContent()).includes("放下了「Second task」"));
    assert.equal(await page.locator('.tag[data-id="t2"]').getAttribute("data-state"), "blocked");
    assert.equal(await page.locator('.seat[data-seat="cho"]').getAttribute("data-mood"), "blocked");
    assert.equal(await page.locator(".waiting").isVisible(), false);
    await scrubTo(9);
    assert.equal(await page.locator('.seat[data-seat="ben"]').getAttribute("data-mood"), "sleeping");
    assert.equal(await page.locator('.seat[data-seat="cho"]').getAttribute("data-mood"), "sleeping");
    // A decision that still waits is shown in the present, and opens.
    assert.equal(await page.locator(".pending").count(), 1);
    assert.ok((await page.locator(".pending").textContent()).includes("Open question"));
    await page.locator(".pending").click();
    await page.locator("#detail-dialog[open]").waitFor();
    await page.keyboard.press("Escape");
    // The refresh switch mirrors the toolbar control, and nothing is read while it says manual.
    const auto = page.locator('[data-stage-action="auto"]');
    assert.equal(await auto.getAttribute("aria-pressed"), "false");
    const quiet = liveReads;
    await page.waitForTimeout(400);
    assert.equal(liveReads, quiet);
    await auto.click();
    assert.equal(await page.locator("#refresh-interval").inputValue(), "10");
    assert.equal(await auto.getAttribute("aria-pressed"), "true");
    await page.selectOption("#refresh-interval", "0");
    assert.equal(await auto.getAttribute("aria-pressed"), "false");
    // The wheel zooms, model labels stay visible even when zoomed out (<50%), and 0 fits everything again.
    const zoom = await page.locator(".zoom-level").textContent();
    const mat = await page.locator(".mat").boundingBox();
    await page.mouse.move(mat.x + 60, mat.y + 120);
    await page.mouse.wheel(0, 1400);
    assert.equal(await page.locator('.seat[data-seat="ada"] .seat-model').isVisible(), true);
    await page.mouse.wheel(0, -400);
    assert.notEqual(await page.locator(".zoom-level").textContent(), zoom);
    await page.locator(".mat").focus();
    await page.keyboard.press("0");
    // Since the last visit: the first visit left a mark, nothing new stays quiet, and new exchanges are counted.
    const mark = () => page.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-seen:v1") || "{}").live);
    assert.equal(await mark(), "task:t1:3");
    await page.reload();
    await page.locator(".stage .seat").first().waitFor();
    assert.equal(await page.locator(".caption-idle").count(), 1);
    liveTeam.workflow.events.push(
      hop("message:2", "message", "m2", "direct", "received", "ben", 1700000800, [{ alias: "ada", received: true }]),
      hop("message:3", "message", "m3", "direct", "received", "cho", 1700000850, [{ alias: "ada", received: false }]));
    await page.reload();
    await page.locator(".stage .seat").first().waitFor();
    assert.equal((await page.locator(".transport-caption").textContent()).trim(), "上次来过之后有 2 次新的来往");
    assert.equal(await mark(), "message:3");
    // The workflow tab lists the arrival as what it is, not as a decision.
    await page.getByRole("tab", { name: "协作图" }).click();
    await page.locator('[data-workflow-mode="timeline"]').click();
    assert.ok((await page.locator(".workflow-timeline").textContent()).includes("ben 加入团队"));
    // Another tab keeps working, and the default tab does not capture team navigation.
    await page.getByRole("tab", { name: "任务与评审" }).click();
    assert.equal(new URL(page.url()).hash, "#live/tasks");
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

// Leaving the tab before the opening replay starts must not count the new exchanges as seen.
test("an opening the reader never saw is not marked as seen", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [liveTeam], read_at: liveTeam.read_at } });
      if (pathname === "/api/teams/live") return route.fulfill({ json: liveTeam });
      if (pathname === "/api/quota") return route.fulfill({ json: { read_at: liveTeam.read_at, providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const events = liveTeam.workflow.events;
    const seen = events.at(-3).id, last = events.at(-1).id;
    await page.addInitScript(mark => {
      if (sessionStorage.getItem("marked")) return;
      sessionStorage.setItem("marked", "1");
      localStorage.setItem("native-team:stage-seen:v1", JSON.stringify({ live: mark }));
    }, seen);
    const mark = () => page.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-seen:v1") || "{}").live);
    await page.goto("http://127.0.0.1:31236/");
    await page.locator(".stage .seat").first().waitFor();
    assert.ok((await page.locator(".transport-caption").textContent()).includes("2"));
    // Away before the replay begins: it must not run unseen, and the mark must not move.
    await page.getByRole("tab", { name: "任务与评审" }).click();
    await page.waitForTimeout(5200);
    assert.equal(await mark(), seen);
    // Back on the tab the opening starts again, and only its end moves the mark.
    await page.getByRole("tab", { name: "现场" }).click();
    await page.locator(".stage.stage-replaying").waitFor();
    assert.equal(await mark(), seen);
    await page.locator(".stage:not(.stage-replaying)").waitFor({ timeout: 12000 });
    assert.equal(await mark(), last);
    // An idle mascot drifts gently.
    await page.locator(".seat-speaking, .seat-receiving").first().waitFor({ state: "detached" });
    assert.equal(await page.locator('.seat[data-seat="ada"]').getAttribute("data-mood"), "idle");
    assert.equal(await page.locator('.seat[data-seat="ada"] .bot-head').evaluate(node => getComputedStyle(node).animationName), "bot-float");
    // The model is also named in the overview row and in the member's panel.
    await page.getByRole("tab", { name: "工作进展" }).click();
    assert.ok((await page.locator('.member-row[data-id="ada"]').textContent()).includes("gpt-sample-1"));
    assert.equal(await page.locator('.member-row[data-id="cho"] .member-model').count(), 0);
    await page.locator('.member-row[data-id="ada"]').click();
    assert.equal((await page.locator(".detail-model").textContent()).includes("gpt-sample-1"), true);
    // Scrubbing straight to the present is seeing it: the mark moves and no opening follows.
    const second = await context.newPage();
    second.setDefaultTimeout(5000);
    second.on("pageerror", error => errors.push(error.message));
    await second.addInitScript(mark => localStorage.setItem("native-team:stage-seen:v1", JSON.stringify({ live: mark })), seen);
    await second.goto("http://127.0.0.1:31236/");
    await second.locator(".stage .seat").first().waitFor();
    assert.equal(await second.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-seen:v1")).live), seen);
    const scrub = value => second.locator(".transport-scrub").evaluate((node, to) => {
      node.value = to === "end" ? node.max : to;
      node.dispatchEvent(new Event("input", { bubbles: true }));
    }, value);
    // A scrub into the past ends the pending opening for good, also across a tab change.
    await scrub("1");
    await second.getByRole("tab", { name: "任务与评审" }).click();
    await second.getByRole("tab", { name: "现场" }).click();
    await second.waitForTimeout(2400);
    assert.equal(await second.locator(".stage.stage-replaying").count(), 0);
    assert.equal(await second.locator(".transport-scrub").inputValue(), "1");
    assert.equal(await second.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-seen:v1")).live), seen);
    await scrub("end");
    assert.equal(await second.evaluate(() => JSON.parse(localStorage.getItem("native-team:stage-seen:v1")).live), last);
    // A first visit opens on the team forming. Pressing play before that opening starts
    // continues it (the arrival, then the latest exchanges) and does not run through everything.
    const third = await context.newPage();
    third.setDefaultTimeout(5000);
    third.on("pageerror", error => errors.push(error.message));
    await third.addInitScript(() => localStorage.removeItem("native-team:stage-seen:v1"));
    await third.goto("http://127.0.0.1:31236/");
    await third.locator(".stage .seat-unjoined").waitFor({ state: "attached" });
    const play = third.locator('[data-stage-action="play"]');
    if (await play.getAttribute("aria-pressed") !== "true") await play.click();
    await third.waitForFunction(() => Number(document.querySelector(".transport-scrub").value) > 1);
    assert.equal(await third.locator(".transport-scrub").inputValue(), String(events.length - 4));
    const visit = async readAt => {
      const fresh = await context.newPage();
      fresh.setDefaultTimeout(5000);
      fresh.on("pageerror", error => errors.push(error.message));
      await fresh.addInitScript(mark => localStorage.setItem("native-team:stage-seen:v1", JSON.stringify({ live: mark })), last);
      await fresh.route(url => url.pathname === "/api/teams/live", route => route.fulfill({ json: { ...liveTeam, read_at: readAt } }));
      await fresh.goto("http://127.0.0.1:31236/");
      await fresh.locator(".stage .seat").first().waitFor();
      return fresh;
    };
    // A session that did something on the team a moment ago is shown at work: it bobs, its eyes
    // scan and three dots run. A paused session sleeps whatever it did last.
    const busy = await visit(1700000700);
    await busy.locator('.seat[data-seat="ada"][data-mood="working"]').waitFor();
    const look = seat => busy.locator(`.seat[data-seat="${seat}"]`).evaluate(node => ({
      head: getComputedStyle(node.querySelector(".bot-head")).animationName,
      scan: getComputedStyle(node.querySelector(".bot-scan")).animationName,
      dots: getComputedStyle(node.querySelector(".face-working")).display !== "none" && getComputedStyle(node.querySelector(".bot-busy circle")).animationName,
    }));
    assert.deepEqual(await look("ada"), { head: "bot-work", scan: "bot-scan", dots: "bot-busy" });
    assert.equal(await busy.locator('.seat[data-seat="ben"]').getAttribute("data-mood"), "sleeping");
    assert.equal((await look("ben")).dots, false);
    // What moves at work keeps one beat: the dots run once per bob, the eyes sweep once per two.
    const beat = await busy.locator('.seat[data-seat="ada"]').evaluate(node => [".bot-head", ".bot-busy circle", ".bot-scan"].map(part => parseFloat(getComputedStyle(node.querySelector(part)).animationDuration)));
    assert.ok(beat[0] > 0 && beat[1] === beat[0] && beat[2] === 2 * beat[0], beat.join());
    // The dots are large enough to see at the zoom the view opens with, and stay clear of the model label.
    const dots = await busy.locator('.seat[data-seat="ada"]').evaluate(node => {
      const zoom = node.getBoundingClientRect().width / node.offsetWidth, label = node.querySelector(".seat-model").getBoundingClientRect();
      const boxes = [...node.querySelectorAll(".bot-busy circle")].map(dot => dot.getBoundingClientRect());
      return { size: Math.min(...boxes.map(box => box.width)) / zoom, clear: boxes.every(box => box.right + 6 * zoom <= label.left || box.bottom + 6 * zoom <= label.top) };
    });
    assert.ok(dots.size >= 4.5 && dots.clear, JSON.stringify(dots));
    // A member who is switched off loses every bright colour, the crest included.
    const crest = await busy.locator('.seat[data-seat="cho"]').evaluate(node => {
      const paint = () => [getComputedStyle(node.querySelector(".bot-crest")).stroke, getComputedStyle(node.querySelector(".face-off .bot-mouth")).stroke];
      const awake = paint(), mood = node.dataset.mood;
      node.dataset.mood = "off";
      const off = paint();
      node.dataset.mood = mood;
      return { awake, off };
    });
    assert.notEqual(crest.awake[0], crest.awake[1]);
    assert.equal(crest.off[0], crest.off[1]);
    // Whatever state a card is in, its mascot wears exactly one face, and no two states share one.
    const faces = await busy.locator('.seat[data-seat="cho"]').evaluate(node => {
      const mood = node.dataset.mood, shown = () => [...node.querySelectorAll(".bot-face")].filter(face => getComputedStyle(face).display !== "none").map(face => face.classList[1]).join("+");
      const seen = ["idle", "working", "review", "blocked", "conserve", "sleeping", "off"].map(name => { node.dataset.mood = name; return shown(); });
      node.dataset.mood = "idle";
      ["seat-speaking", "seat-receiving", "seat-lifted"].forEach(name => { node.classList.add(name); seen.push(shown()); node.classList.remove(name); });
      node.dataset.mood = mood;
      return seen;
    });
    assert.ok(new Set(faces).size === 10 && faces.every(face => /^face-[a-z]+$/.test(face)), faces.join());
    // Receiving is told from idle by its "noticed" marks, saving quota by its worried brows.
    assert.equal(await busy.locator('.seat[data-seat="cho"] .face-receiving .bot-tick').count(), 1);
    assert.equal(await busy.locator('.seat[data-seat="cho"] .face-idle .bot-tick').count(), 0);
    assert.equal(await busy.locator('.seat[data-seat="cho"] .face-conserve .bot-brow').count(), 1);
    // A speech bubble rests above the model label of the card that speaks, never across it.
    await busy.locator(".transport-scrub").evaluate(element => { element.value = "0"; element.dispatchEvent(new Event("input", { bubbles: true })); });
    const replay = busy.locator('[data-stage-action="play"]');
    if (await replay.getAttribute("aria-pressed") !== "true") await replay.click();
    await busy.locator(".bubble").waitFor({ state: "attached", timeout: 9000 });
    const rest = await busy.evaluate(() => {
      const bubble = document.querySelector(".bubble").getBoundingClientRect(), label = document.querySelector('.seat[data-seat="ada"] .seat-model').getBoundingClientRect();
      return { across: Math.min(bubble.right, label.right) - Math.max(bubble.left, label.left), above: label.top - bubble.bottom };
    });
    assert.ok(rest.across > 0 && rest.above >= 2, JSON.stringify(rest));
    // Days later every line is still dashed and flowing, only slower, and a quiet team still stirs.
    const later = await visit(1700500000);
    const lines = await later.locator(".arc").evaluateAll(nodes => nodes.map(node => {
      const style = getComputedStyle(node);
      return [node.classList.contains("arc-old"), style.strokeDasharray !== "none", style.animationName].join();
    }));
    assert.ok(lines.length >= 3 && lines.every(line => line === "true,true,arc-flow"), lines.join(" | "));
    const paces = await later.locator(".arc").first().evaluate(node => ["arc-fresh", "arc-recent", "arc-today", "arc-old"].map(pace => {
      node.classList.remove("arc-fresh", "arc-recent", "arc-today", "arc-old");
      node.classList.add(pace);
      return parseFloat(getComputedStyle(node).animationDuration);
    }));
    assert.ok(paces[0] < paces[1] && paces[1] < paces[2] && paces[2] < paces[3], paces.join());
    await later.locator(".flights .ghost").first().waitFor({ state: "attached", timeout: 9000 });
    // A refresh that changes nothing leaves cards and lines in place, so their motion does not restart.
    await later.evaluate(() => { document.querySelector(".arc").kept = true; document.querySelector(".seat").kept = true; });
    await Promise.all([
      later.waitForResponse(response => new URL(response.url()).pathname === "/api/teams/live"),
      later.evaluate(() => document.querySelector("#refresh-button").click()),
    ]);
    await later.waitForTimeout(300);
    assert.deepEqual(await later.evaluate(() => [document.querySelector(".arc").kept, document.querySelector(".seat").kept]), [true, true]);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

// Model history: ada switched from gpt-a to gpt-b between 1700000250 and 1700000300; ben's
// client first reported a model at 1700000350. Earlier moments have no first-hand model.
const switchEvent = { ...hop("model:7", "model", "model:7", "switched", "", "ada", 1700000300), member: "ada", previous: "gpt-a", model: "gpt-b", since: 1700000250, revision: 7, seq: 7 };
const modelTeam = {
  ...liveTeam, id: "models", name: "Model sample", read_at: 1700000900,
  members: [
    { alias: "ada", provider: "codex", state: "active", current: "Writing", availability: ready, native_quota: { provider: "codex", model: "gpt-b", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
    { alias: "ben", provider: "agy", state: "active", current: "Reviewing", availability: ready, native_quota: { provider: "agy", model: "Gem C", association: "verified", observed_at: 1700000800, windows: [], policy: null } }
  ],
  tasks: pageOf([]), task_counts: {}, decisions: pageOf([]), decision_counts: {},
  activity: pageOf([
    { id: "m1", seq: 1, kind: "direct", author: "ada", body: "First", created: 1700000100, recipients: 1, received: 1, acknowledged: 0 },
    { id: "m2", seq: 2, kind: "direct", author: "ben", body: "Second", created: 1700000280, recipients: 1, received: 1, acknowledged: 0 },
    { id: "m3", seq: 3, kind: "direct", author: "ben", body: "Third", created: 1700000400, recipients: 1, received: 1, acknowledged: 0 }
  ]),
  workflow: { task_ids: [], decision_ids: [], messages: [], truncated: false, events: [
    hop("message:1", "message", "m1", "direct", "received", "ada", 1700000100, [{ alias: "ben", received: true }]),
    hop("message:2", "message", "m2", "direct", "received", "ben", 1700000280, [{ alias: "ada", received: true }]),
    switchEvent,
    hop("message:3", "message", "m3", "direct", "received", "ben", 1700000400, [{ alias: "ada", received: true }])
  ], model_spans: {
    ada: [{ model: "gpt-a", from: 1700000050, to: 1700000250 }, { model: "gpt-b", from: 1700000300, to: null }],
    ben: [{ model: "Gem C", from: 1700000350, to: null }]
  } }
};

test("a replay shows the model each session used then, and says when none was recorded", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext({ reducedMotion: "reduce", viewport: { width: 1280, height: 900 } });
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [modelTeam], read_at: modelTeam.read_at } });
      if (pathname === "/api/teams/models") return route.fulfill({ json: modelTeam });
      if (pathname === "/api/quota") return route.fulfill({ json: { read_at: modelTeam.read_at, providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    // The reader has seen the present, so no opening replay runs.
    await page.addInitScript(() => localStorage.setItem("native-team:stage-seen:v1", JSON.stringify({ models: "message:3" })));
    await page.goto("http://127.0.0.1:31237/");
    await page.locator(".stage .seat").first().waitFor();
    const labels = () => page.evaluate(() => Object.fromEntries([...document.querySelectorAll(".seat")].map(seat => {
      const label = seat.querySelector(".seat-model");
      return [seat.dataset.seat, label && !label.hidden ? (label.classList.contains("seat-model-unknown") ? "?" : label.textContent) : ""];
    })));
    const scrub = to => page.locator(".transport-scrub").evaluate((node, value) => {
      node.value = String(value);
      node.dispatchEvent(new Event("input", { bubbles: true }));
    }, to);
    assert.deepEqual(await labels(), { ada: "gpt-b", ben: "Gem C" }); // the present: current readings
    assert.equal(await page.locator(".tick-model").count(), 1);
    assert.ok((await page.locator(".mat-legend").textContent()).includes("换模型"));
    await scrub(1);
    assert.deepEqual(await labels(), { ada: "gpt-a", ben: "?" }); // ben's client had reported nothing yet
    assert.equal(await page.locator('.seat[data-seat="ben"] .seat-model').textContent(), "模型未记录");
    await scrub(2);
    assert.deepEqual(await labels(), { ada: "?", ben: "?" }); // between ada's last gpt-a and first gpt-b reading
    await scrub(3);
    assert.deepEqual(await labels(), { ada: "gpt-b", ben: "?" });
    assert.ok((await page.locator(".transport-caption").textContent()).includes("ada 把模型从 gpt-a 换成 gpt-b"));
    await scrub(4);
    assert.deepEqual(await labels(), { ada: "gpt-b", ben: "Gem C" });
    // A switch is not an exchange between members: the idle caption counts three.
    assert.ok((await page.locator(".transport-caption").textContent()).includes("最近 3 次来往"));
    // The member's panel and the workflow timeline name the switch too.
    await page.locator('.seat[data-seat="ada"]').click();
    assert.ok((await page.locator(".detail-switches").textContent()).includes("gpt-a → gpt-b"));
    await page.keyboard.press("Escape");
    await page.getByRole("tab", { name: "协作图" }).click();
    await page.locator('[data-workflow-mode="timeline"]').click();
    assert.ok((await page.locator(".workflow-timeline").textContent()).includes("ada · 换模型"));
    assert.ok((await page.locator(".workflow-timeline").textContent()).includes("gpt-a → gpt-b"));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

// Soft-vinyl provider mascots: distinctive silhouettes, safe label clearance, reduced motion and duplicate providers.
test("live mascots render distinctive provider parts, stay clear of model labels, and share stage paint", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const context = await browser.newContext({ reducedMotion: "reduce", viewport: { width: 1280, height: 900 } });
    const mascotTeam = {
      ...liveTeam,
      id: "mascots",
      name: "Mascot sample",
      members: [
        { ...liveTeam.members[0], alias: "ada", provider: "codex", availability: ready, native_quota: { provider: "codex", model: "gpt-sample-1", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
        { ...liveTeam.members[1], alias: "ben", provider: "agy", availability: ready, native_quota: { provider: "agy", model: "Gem Sample (High)", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
        { ...liveTeam.members[2], alias: "cho", provider: "claude", availability: ready, native_quota: { provider: "claude", model: "Claude Sample", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
        { ...liveTeam.members[0], alias: "dan", provider: "codex", availability: ready, native_quota: { provider: "codex", model: "gpt-sample-2", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
        { ...liveTeam.members[1], alias: "eva", provider: "agy", availability: ready, native_quota: { provider: "agy", model: "Gem Sample (Low)", association: "verified", observed_at: 1700000800, windows: [], policy: null } },
        { ...liveTeam.members[2], alias: "fay", provider: "claude", availability: ready, native_quota: { provider: "claude", model: "Claude Sample 2", association: "verified", observed_at: 1700000800, windows: [], policy: null } }
      ],
      tasks: pageOf([]),
      task_counts: {},
      decisions: pageOf([]),
      decision_counts: {},
      activity: pageOf([]),
      workflow: { task_ids: [], decision_ids: [], messages: [], truncated: false, events: [] }
    };
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [mascotTeam], read_at: mascotTeam.read_at } });
      if (pathname === "/api/teams/mascots") return route.fulfill({ json: mascotTeam });
      if (pathname === "/api/quota") return route.fulfill({ json: { read_at: mascotTeam.read_at, providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("http://127.0.0.1:31238/");
    await page.locator(".stage .seat").first().waitFor();
    assert.equal(await page.locator(".seat").count(), 6);
    // Provider-specific parts: Codex ears + feet, Claude crest + feet, agy wings + halo with no feet.
    for (const seat of ["ada", "dan"]) {
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-codex .bot-ear`).count() >= 1);
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-codex .bot-foot`).count() >= 1);
      assert.equal(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-codex :is(.bot-wing, .bot-halo)`).count(), 0);
    }
    for (const seat of ["cho", "fay"]) {
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-claude .bot-crest`).count() >= 1);
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-claude .bot-foot`).count() >= 1);
      assert.equal(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-claude :is(.bot-wing, .bot-halo)`).count(), 0);
    }
    for (const seat of ["ben", "eva"]) {
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-agy .bot-wing`).count() >= 1);
      assert.ok(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-agy .bot-halo`).count() >= 1);
      assert.equal(await page.locator(`.seat[data-seat="${seat}"] .bot.bot-agy .bot-foot`).count(), 0);
    }
    // Every provider keeps all 10 mutually exclusive .bot-face layers and zero animations under reduced motion.
    for (const seat of ["ada", "ben", "cho"]) {
      const check = await page.locator(`.seat[data-seat="${seat}"]`).evaluate(node => {
        const mood = node.dataset.mood;
        const sample = () => ({
          face: [...node.querySelectorAll(".bot-face")].filter(face => getComputedStyle(face).display !== "none").map(face => face.classList[1]).join("+"),
          anims: [...node.querySelectorAll(".bot, .bot *")].reduce((n, el) => n + el.getAnimations().length, 0)
        });
        const seen = ["idle", "working", "review", "blocked", "conserve", "sleeping", "off"].map(name => { node.dataset.mood = name; return sample(); });
        node.dataset.mood = "idle";
        ["seat-speaking", "seat-receiving", "seat-lifted"].forEach(name => { node.classList.add(name); seen.push(sample()); node.classList.remove(name); });
        node.dataset.mood = mood;
        return seen;
      });
      assert.ok(new Set(check.map(entry => entry.face)).size === 10 && check.every(entry => /^face-[a-z]+$/.test(entry.face)), `${seat}: ${check.map(entry => entry.face).join()}`);
      assert.ok(check.every(entry => entry.anims === 0), `${seat}: reduced motion animations ${JSON.stringify(check)}`);
    }
    // Duplicate providers render without ID collisions, unresolved url(#...) refs, or empty boxes.
    const paint = await page.evaluate(() => {
      const ids = [...document.querySelectorAll(".stage [id]")].map(node => node.id);
      const refs = [];
      for (const node of document.querySelectorAll(".bot-svg *")) {
        for (const attr of ["fill", "stroke", "clip-path", "mask", "filter"]) {
          const match = /^url\(#([^)]+)\)$/.exec((node.getAttribute(attr) || "").trim());
          if (match) refs.push(match[1]);
        }
      }
      const boxes = [...document.querySelectorAll(".bot-svg")].map(svg => {
        const rect = svg.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      });
      return {
        totalIds: ids.length,
        uniqueIds: new Set(ids).size,
        missingRefs: refs.filter(id => !document.getElementById(id)),
        allVisible: boxes.length === 6 && boxes.every(Boolean)
      };
    });
    assert.equal(paint.uniqueIds, paint.totalIds, `duplicate stage IDs: ${JSON.stringify(paint)}`);
    assert.deepEqual(paint.missingRefs, []);
    assert.equal(paint.allVisible, true);
    // Every mascot (box, visible shell graphics, and working dots) keeps a safe gap from its card's .seat-model pill.
    const matBounds = await page.locator(".mat").boundingBox();
    const clearance = await page.evaluate(() => [...document.querySelectorAll(".seat")].map(seat => {
      const zoom = seat.getBoundingClientRect().width / seat.offsetWidth;
      const bot = seat.querySelector(".bot").getBoundingClientRect();
      const label = seat.querySelector(".seat-model").getBoundingClientRect();
      const shapes = [...seat.querySelectorAll(".bot-shell path, .bot-shell rect, .bot-shell circle, .bot-shell ellipse, .bot-halo")].map(el => el.getBoundingClientRect()).filter(r => r.width > 0 && r.height > 0);
      const clear = shapes.every(r => r.right + 2 * zoom <= label.left || r.bottom + 2 * zoom <= label.top || r.top >= label.bottom);
      const mood = seat.dataset.mood;
      seat.dataset.mood = "working";
      const dots = [...seat.querySelectorAll(".bot-busy circle")].map(dot => dot.getBoundingClientRect());
      const dotsClear = dots.length === 3 && dots.every(dot => dot.right + 6 * zoom <= label.left || dot.bottom + 6 * zoom <= label.top);
      seat.dataset.mood = mood;
      return { seat: seat.dataset.seat, botTop: bot.top, botClear: bot.right + 2 * zoom <= label.left, shapesClear: shapes.length > 0 && clear, dotsClear };
    }));
    for (const item of clearance) {
      assert.ok(item.botTop >= matBounds.y, `mascot clips past canvas top: ${JSON.stringify(item)}`);
      assert.ok(item.botClear && item.shapesClear && item.dotsClear, `mascot crowds model label: ${JSON.stringify(item)}`);
    }
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

// A family declared in the connection config (`--model-provider`, decision a39903cc) picks the mascot and
// label; the client kind keeps quota and wake. An undeclared member and an explicit default look as before.
test("a declared model family draws its mascot and keeps the client's quota rules", async () => {
  const browser = await chromium.launch({ executablePath: process.env.WORKBENCH_BROWSER });
  try {
    const free = { recorded: false, held: false, resume_due: false, status: "ready", posture: "unknown" };
    const declared = (value, fallback = "deepseek") => ({ value, declared: true, default: fallback });
    const familyTeam = {
      id: "family", name: "Families", project: "/sample", purpose: "A sample", state: "active", read_at: 1700000000,
      members: [
        { alias: "owl", session_title: "Planning", provider: "deepseek", state: "active", availability: free, model_provider: declared("qwen") },
        { alias: "hub", provider: "deepseek", state: "active", availability: free, model_provider: declared("relay") },
        { alias: "whale", provider: "deepseek", state: "active", availability: free },
        { alias: "cat", provider: "codex", state: "active", availability: free, model_provider: declared("openai", "openai") }
      ],
      decisions: pageOf([]), task_counts: {}, tasks: pageOf([]), activity: pageOf([])
    };
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.route("**/*", async route => {
      const { hostname, pathname } = new URL(route.request().url());
      assert.equal(hostname, "127.0.0.1");
      if (pathname === "/config.js") return route.fulfill({ contentType: "text/javascript", body: 'window.nativeTeamMode = "live";' });
      if (pathname === "/api/teams") return route.fulfill({ json: { teams: [familyTeam], read_at: familyTeam.read_at } });
      if (pathname === "/api/teams/family") return route.fulfill({ json: familyTeam });
      if (pathname === "/api/quota") return route.fulfill({ json: { read_at: familyTeam.read_at, providers: {} } });
      const file = pathname === "/" ? "index.html" : pathname.slice(1);
      if (!Object.hasOwn(files, file)) return route.fulfill({ status: 404, body: "" });
      return route.fulfill({ body: await readFile(path.join(assets, file)), contentType: files[file] + "; charset=utf-8" });
    });
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("http://127.0.0.1:31237/?lang=en#family/overview");
    await page.locator('.member-row[data-id="cat"]').waitFor();
    const look = async alias => {
      const row = page.locator(`.member-row[data-id="${alias}"]`);
      const label = await row.locator(".provider").evaluate(node => node.childNodes[0].textContent.trim());
      return `${await row.locator(".avatar").getAttribute("data-provider")}:${label}`;
    };
    assert.deepEqual(
      [await look("owl"), await look("hub"), await look("whale"), await look("cat")],
      ["qwen:Qwen", "other:API relay", "dsh:DeepSeek", "codex:Codex"]
    );
    await page.locator('.member-row[data-id="owl"]').click();
    assert.equal(await page.locator("#detail-title").textContent(), "Planning (@owl)");
    const detail = await page.locator("#detail-content").textContent();
    assert.ok(detail.includes("Qwen is declared in the connection config, not read from the model; connected through Codex CLI (API key)."), detail);
    // No quota policy travels with a declared family, so the drawer makes no claim about weekly limits.
    assert.ok(detail.includes("Native Team reads no quota for this API connection."), detail);
    assert.equal(detail.includes("no weekly limit"), false, detail);
    await page.getByRole("button", { name: "Close details" }).click();
    await page.locator('.member-row[data-id="whale"]').click();
    assert.ok((await page.locator("#detail-content").textContent()).includes("This client works through an API key. It has no weekly limit"));
    await page.getByRole("button", { name: "Close details" }).click();
    await page.locator('.member-row[data-id="cat"]').click();
    assert.equal((await page.locator("#detail-content").textContent()).includes("declared in the connection config"), false);
    await page.getByRole("button", { name: "Close details" }).click();
    await page.locator("#tab-workflow").click();
    const node = page.locator('.workflow-node[data-id="owl"]');
    assert.match(await node.getAttribute("aria-label"), /Planning \(@owl\) · Qwen/);
    await page.getByRole("tab", { name: "Live view" }).click();
    await page.locator('.seat[data-seat="hub"] .bot').waitFor();
    assert.equal(await page.locator('.seat[data-seat="owl"] .seat-name').textContent(), "Planning");
    assert.equal(await page.locator('.seat[data-seat="owl"] .seat-handle').textContent(), "@owl");
    for (const [alias, kind] of [["owl", "qwen"], ["hub", "other"], ["whale", "dsh"], ["cat", "codex"]]) {
      const seat = page.locator(`.seat[data-seat="${alias}"]`);
      assert.equal(await seat.getAttribute("data-provider"), kind, alias);
      assert.equal(await seat.locator(`.bot.bot-${kind}`).count(), 1, alias);
    }
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
