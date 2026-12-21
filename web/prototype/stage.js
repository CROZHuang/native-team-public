"use strict";

// The live view: every session is a card on a field the reader can pan and zoom. What passes
// between sessions is drawn between the cards: messages fly, tasks change hands, shared
// decisions gather in the middle. Everything comes from the same read-only record as the
// other tabs; card positions and the camera stay in this browser.
window.nativeTeamStage = ({ esc, mascotKey, mascotLabel, memberAvatar, availabilityLabel, taskStates }) => {
  const { t, locale } = window.nativeTeamI18n;
  const memberLabel = alias => window.nativeTeamSource.memberLabel(view.item, alias);
  const NS = "http://www.w3.org/2000/svg";
  const SEAT = { w: 212, h: 86 };
  const TAG = { w: 180, h: 34 };
  const HUB = { w: 204, h: 76 };
  const GRID = 16;
  const REACH = 2400;
  const ZOOM = { min: 0.3, max: 2.4, rest: 1.15 };
  const layoutKey = "native-team:stage-layout:v2";
  const calm = window.matchMedia("(prefers-reduced-motion: reduce)");
  let layouts = {};
  try { layouts = JSON.parse(localStorage.getItem(layoutKey) || "{}") || {}; } catch { /* Storage can be disabled. */ }
  // The last exchange the reader saw in each team's present, kept in this browser only.
  const seenKey = "native-team:stage-seen:v1";
  let marks = {};
  try { marks = JSON.parse(localStorage.getItem(seenKey) || "{}") || {}; } catch { /* Storage can be disabled. */ }

  const view = {
    teamId: "", root: null, item: null, events: [], roles: new Map(), places: new Map(),
    cursor: 0, playing: false, timer: 0, speed: 1, follow: false, seen: new Set(), queue: [],
    cam: { x: 0, y: 0, k: 1 }, camFrame: 0, resting: true, framed: false,
    pointers: new Map(), gesture: null, lit: "", whisper: 0, reserve: new Map(), hush: 0,
    joins: new Map(), pending: null, seatsDrawn: "",
  };
  const $ = (selector) => view.root?.querySelector(selector);
  const $$ = (selector) => [...(view.root?.querySelectorAll(selector) || [])];
  const svg = (name, attributes = {}) => {
    const node = document.createElementNS(NS, name);
    Object.entries(attributes).forEach(([key, value]) => node.setAttribute(key, value));
    return node;
  };
  const icon = (path) => `<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">${path}</svg>`;
  const icons = {
    out: icon('<path d="M6 12h12"/>'),
    in: icon('<path d="M12 6v12M6 12h12"/>'),
    fit: icon('<rect x="4" y="6.5" width="16" height="11" rx="2"/><circle cx="12" cy="12" r="1.4"/>'),
    full: icon('<path d="M9 4H4v5M15 4h5v5M9 20H4v-5M15 20h5v-5"/>'),
    play: icon('<path class="solid" d="M8 5.5v13l10.5-6.5z"/>'),
    pause: icon('<path d="M8.5 5.5v13M15.5 5.5v13"/>'),
  };
  const clock = (at) => {
    const day = new Date(at * 1000);
    const sameDay = day.toDateString() === new Date().toDateString();
    return day.toLocaleString(locale, sameDay
      ? { hour: "2-digit", minute: "2-digit", hour12: false }
      : { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  };
  const short = (text, limit) => {
    const line = String(text || "").trim().replace(/\s+/g, " ");
    return line.length > limit ? `${line.slice(0, limit - 1)}…` : line;
  };
  const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

  // ---- What happened: turn the record into hops between sessions -------------------------

  function taskRoles(item, events) {
    const roles = new Map();
    const role = (id) => roles.get(id) || roles.set(id, { owner: "", reviewer: "", requester: "", title: "" }).get(id);
    events.forEach((event) => {
      if (event.target_type !== "task") return;
      const entry = role(event.target_id);
      if (event.kind === "assigned") entry.requester ||= event.actor;
      if (event.kind === "claimed" || event.kind === "review") entry.owner = event.actor;
      if (event.kind === "revise" || event.kind === "accept") entry.reviewer = event.actor;
    });
    (item.tasks || []).forEach((task) => {
      const entry = role(task.id);
      entry.owner = task.owner || entry.owner;
      entry.reviewer = task.reviewer || entry.reviewer;
      entry.requester = task.requester || entry.requester;
      entry.title = task.title || task.brief || "";
      entry.loaded = true;
    });
    return roles;
  }

  // One event becomes at most a few hops: who handed what to whom. An empty "to" is the
  // middle of the field, where the team's shared results gather.
  function hops(event, roles) {
    if (event.target_type === "model") return []; // a switch happens inside one seat
    if (event.target_type === "member") {
      return event.actor && event.actor !== event.member ? [{ from: event.actor, to: event.member, type: "member" }] : [];
    }
    if (event.target_type === "message") {
      return (event.recipients || []).map((entry) => ({ from: event.actor, to: entry.alias, type: "message" }));
    }
    if (event.target_type === "decision") return [{ from: event.actor, to: "", type: "decision" }];
    const entry = roles.get(event.target_id) || {};
    if (event.kind === "assigned") return [{ from: event.actor, to: entry.owner, type: "task" }];
    if (event.kind === "review") return [{ from: event.actor, to: entry.reviewer, type: "task" }];
    if (event.kind === "revise") return [{ from: event.actor, to: entry.owner, type: "task" }];
    if (event.kind === "accept") return [{ from: event.actor, to: "", type: "task" }];
    return [];
  }

  function sentence(event, roles) {
    const who = memberLabel(event.actor) || t("某位成员");
    if (event.target_type === "member") {
      return event.actor && event.actor !== event.member ? t("{0} 把 {1} 加入团队", who, memberLabel(event.member)) : t("{0} 加入团队", memberLabel(event.member));
    }
    if (event.target_type === "model") return t("{0} 把模型从 {1} 换成 {2}", memberLabel(event.member), event.previous, event.model);
    const entry = roles.get(event.target_id) || {};
    const others = (event.recipients || []).map((item) => memberLabel(item.alias)).join(t("、"));
    if (event.target_type === "message") {
      if (event.kind === "handoff") return t("{0} 向 {1} 交接工作", who, others || t("团队"));
      if (event.kind === "user_instruction") return t("{0} 转达了用户的方向", who);
      return others ? t("{0} 给 {1} 发了消息", who, others) : t("{0} 向团队发了消息", who);
    }
    if (event.target_type === "decision") {
      if (event.kind === "proposed") return t("{0} 提出一项共同决定", who);
      return event.state === "agreed" ? t("{0} 同意，决定成立", who) : t("{0} 对决定提出异议", who);
    }
    const name = entry.title ? t("「{0}」", short(entry.title, 34)) : t("这项任务");
    return ({
      assigned: t("{0} 把{1}交给 {2}", who, name, memberLabel(entry.owner) || t("执行者")),
      claimed: t("{0} 开始做{1}", who, name),
      review: t("{0} 把{1}交给 {2} 评审", who, name, memberLabel(entry.reviewer) || t("评审者")),
      revise: t("{0} 请 {2} 修改{1}", who, name, memberLabel(entry.owner) || t("执行者")),
      accept: t("{0} 验收了{1}", who, name),
      block: t("{0} 报告{1}受阻", who, name),
      cancelled: t("{0} 取消了{1}", who, name),
      handoff: t("{0} 交接了{1}", who, name),
      released: t("{0} 放下了{1}，等待交接", who, name),
      recovered: t("{0} 收回了{1}，等待交接", who, name),
    })[event.kind] || t("{0} 更新了{1}", who, name);
  }

  // Where every open task lies after the first `count` events.
  function holdings(count) {
    const held = new Map();
    for (let index = 0; index < count; index += 1) {
      const event = view.events[index];
      if (event.target_type !== "task") continue;
      const entry = view.roles.get(event.target_id) || {};
      const at = { assigned: entry.owner, claimed: event.actor, review: entry.reviewer, revise: entry.owner,
        block: entry.owner || event.actor, handoff: entry.owner,
        // A released or recovered task stays with its recorded executor until someone hands it on.
        released: entry.owner || event.actor, recovered: entry.owner }[event.kind];
      if (event.kind === "accept" || event.kind === "cancelled") held.delete(event.target_id);
      else if (at) held.set(event.target_id, { at, state: event.state });
    }
    return held;
  }

  // The record as it stands now: open tasks lie with whoever must act next.
  function liveHoldings() {
    const held = new Map();
    (view.item.tasks || []).forEach((task) => {
      if (["accepted", "cancelled", "done"].includes(task.state)) return;
      const at = task.state === "review" ? task.reviewer : task.owner;
      if (at) held.set(task.id, { at, state: task.state });
    });
    return held;
  }

  // Shared results counted up to the same moment, so a replay can count them in.
  function commonsAt(count) {
    const totals = { agreed: view.item.decision_counts?.agreed || 0, accepted: view.item.task_counts?.accepted || 0 };
    if (count >= view.events.length) return totals;
    // An arrival older than the loaded exchanges is a moment whose totals the page cannot know.
    const firstTalk = view.events.findIndex(isExchange);
    if (view.item.workflow?.truncated && (firstTalk < 0 || count <= firstTalk)) return { agreed: null, accepted: null };
    const seen = { agreed: new Set(), accepted: new Set() }, all = { agreed: new Set(), accepted: new Set() };
    view.events.forEach((event, index) => {
      const key = event.target_type === "decision" && event.state === "agreed" ? "agreed"
        : event.target_type === "task" && event.kind === "accept" ? "accepted" : "";
      if (!key) return;
      all[key].add(event.target_id);
      if (index < count) seen[key].add(event.target_id);
    });
    return {
      agreed: Math.max(0, totals.agreed - all.agreed.size) + seen.agreed.size,
      accepted: Math.max(0, totals.accepted - all.accepted.size) + seen.accepted.size,
    };
  }

  // Arrivals and model switches happen to one member; everything else passes between members.
  const isExchange = (event) => event.target_type !== "member" && event.target_type !== "model";

  // The model a session's own client evidenced at a moment, or "" where nothing is known:
  // before its first reading, between a switch's last old reading and first new one, or
  // before its time in the team. A replay never borrows today's model for such a moment.
  function modelAt(alias, at) {
    const spans = view.item.workflow?.model_spans?.[alias] || [];
    const found = spans.filter((span) => span.from <= at && (span.to == null || at <= span.to)).at(-1);
    return found ? String(found.model || "") : "";
  }

  // The moment the replay shows: the last event already played, or just before the first.
  function momentAt(cursor) {
    if (!view.events.length) return null;
    return cursor > 0 ? view.events[Math.min(cursor, view.events.length) - 1].at : view.events[0].at - 0.001;
  }

  // The words of a message, when the page already holds them. Nothing is fetched for this.
  function firstLine(event) {
    if (event.target_type !== "message") return "";
    const found = (view.item.activity || []).find((entry) => entry.id === event.target_id) || view.item.activityExtra?.[event.target_id];
    const line = String(found?.body || "").split("\n").map((part) => part.replace(/^[\s#>*\-]+/, "").replace(/[`*]/g, "").trim()).find(Boolean);
    return line ? short(line, 72) : "";
  }

  // What a caption can open: only a record the page can show.
  function recordOf(event) {
    const id = event.target_id;
    if (event.target_type === "member" || event.target_type === "model") return view.places.has(event.member) ? { detail: "member", id: event.member } : null;
    if (event.target_type === "message") {
      const known = (view.item.activity || []).some((entry) => entry.id === id) || view.item.activityExtra?.[id]
        || (view.item.workflow?.messages || []).some((entry) => entry.id === id);
      return known ? { detail: "event", id } : null;
    }
    if (event.target_type === "task") return view.roles.get(id)?.loaded ? { detail: "task", id } : null;
    if (event.target_type === "decision") return (view.item.decisions || []).some((entry) => entry.id === id) ? { detail: "decision", id } : null;
    return null;
  }

  function markSeen() {
    const last = view.events.at(-1)?.id;
    if (!last || marks[view.teamId] === last) return;
    marks[view.teamId] = last;
    try { localStorage.setItem(seenKey, JSON.stringify(marks)); } catch { /* The view works without a memory. */ }
  }

  // Exchanges that arrived since the reader last saw this team's present. null: a first visit.
  function unseen() {
    const mark = marks[view.teamId];
    if (!mark) return null;
    const at = view.events.findIndex((event) => event.id === mark);
    return at < 0 ? { count: view.events.length, more: true } : { count: view.events.length - 1 - at, more: false };
  }

  // ---- Where things are (field coordinates; the middle of the field is 0,0) --------------

  function defaultPlaces(members) {
    const places = new Map();
    const count = members.length;
    // A wide oval with a flat top row: the mat is usually wider than it is tall.
    const rx = 420 + Math.max(0, count - 4) * 50, ry = 200 + Math.max(0, count - 4) * 40;
    const first = count === 2 ? Math.PI : -Math.PI / 2 - Math.PI / Math.max(count, 1);
    members.forEach((member, index) => {
      const angle = first + (index * 2 * Math.PI) / Math.max(count, 1);
      places.set(member.id, count === 1 ? { x: 0, y: -150 } : { x: Math.round(rx * Math.cos(angle)), y: Math.round(ry * Math.sin(angle)) });
    });
    return places;
  }

  const reach = (place) => ({ x: clamp(place.x, -REACH, REACH), y: clamp(place.y, -REACH, REACH) });

  function loadPlaces() {
    const members = view.item.members;
    const places = defaultPlaces(members);
    const saved = layouts[view.teamId] || {};
    members.forEach((member) => {
      const entry = saved[member.id];
      if (entry && Number.isFinite(entry.x) && Number.isFinite(entry.y)) places.set(member.id, reach(entry));
    });
    view.places = places;
  }

  function savePlaces() {
    layouts[view.teamId] = Object.fromEntries(view.places);
    try { localStorage.setItem(layoutKey, JSON.stringify(layouts)); } catch { /* Keep the layout for this visit. */ }
  }

  const placeOf = (alias) => (alias ? view.places.get(alias) || null : { x: 0, y: 0 });

  // The point where a line from `inner` towards `outer` leaves the box around `inner`.
  function edgeOf(inner, outer, size, pad = 8) {
    const dx = outer.x - inner.x, dy = outer.y - inner.y;
    if (!dx && !dy) return inner;
    const scale = Math.min((size.w / 2 + pad) / Math.abs(dx || 1e-6), (size.h / 2 + pad) / Math.abs(dy || 1e-6));
    return { x: inner.x + dx * Math.min(scale, 1), y: inner.y + dy * Math.min(scale, 1) };
  }

  // Two sessions that answer each other get two lanes: each direction bows to its own side.
  function arc(fromAlias, toAlias) {
    const from = placeOf(fromAlias), to = placeOf(toAlias);
    const start = edgeOf(from, to, SEAT);
    const end = edgeOf(to, from, toAlias ? SEAT : HUB, toAlias ? 8 : 4);
    const dx = end.x - start.x, dy = end.y - start.y;
    const length = Math.hypot(dx, dy) || 1;
    const nx = -dy / length, ny = dx / length;
    const mx = (start.x + end.x) / 2, my = (start.y + end.y) / 2;
    let bow = toAlias ? Math.min(46, length * 0.16) : 0;
    if (toAlias) {
      // A line that would cut through the middle swings around it; the two directions of
      // a pair keep separate lanes on whichever side they pass.
      const along = -(start.x * dx + start.y * dy) / (length * length);
      const side = mx * nx + my * ny, lane = side + bow / 2;
      const clear = Math.abs(nx) * HUB.w / 2 + Math.abs(ny) * HUB.h / 2 + 18;
      if (along > 0.12 && along < 0.88 && Math.abs(lane) < clear) bow = 2 * ((lane >= 0 ? clear : -(clear + 26)) - side);
    }
    const cx = mx + nx * bow, cy = my + ny * bow;
    return {
      d: `M${start.x.toFixed(1)} ${start.y.toFixed(1)} Q${cx.toFixed(1)} ${cy.toFixed(1)} ${end.x.toFixed(1)} ${end.y.toFixed(1)}`,
      mid: { x: start.x / 4 + cx / 2 + end.x / 4, y: start.y / 4 + cy / 2 + end.y / 4 },
    };
  }

  // ---- The camera -----------------------------------------------------------------------

  const matBox = () => { const mat = $(".mat"); return { w: mat?.clientWidth || 0, h: mat?.clientHeight || 0 }; };

  // The box around some sessions (an empty alias is the middle), or around everything.
  function contentBox(aliases) {
    const box = { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity };
    const grow = (x, y, w, h) => {
      box.x0 = Math.min(box.x0, x - w / 2); box.x1 = Math.max(box.x1, x + w / 2);
      box.y0 = Math.min(box.y0, y - h / 2); box.y1 = Math.max(box.y1, y + h / 2);
    };
    (aliases || [...view.places.keys(), ""]).forEach((alias) => {
      const place = placeOf(alias);
      if (!place) return;
      if (alias) {
        const below = 13 + (TAG.h + 5) * Math.max(1, view.reserve.get(alias) || 0);
        const above = 60; // Clearance for the perched bot and transient speech bubble above top-row cards.
        grow(place.x, place.y + (below - above) / 2, SEAT.w, SEAT.h + above + below);
      }
      else grow(0, 0, HUB.w, HUB.h);
    });
    return Number.isFinite(box.x0) ? box : { x0: -200, y0: -120, x1: 200, y1: 120 };
  }

  // The camera that shows a box inside the part of the mat the controls leave free.
  function frame(box, limit = ZOOM.rest) {
    const size = matBox();
    const inset = { top: 72, right: 28, bottom: size.w < 640 ? 150 : 116, left: 28 };
    const w = Math.max(120, size.w - inset.left - inset.right), h = Math.max(120, size.h - inset.top - inset.bottom);
    const k = clamp(Math.min(w / (box.x1 - box.x0), h / (box.y1 - box.y0)), ZOOM.min, limit);
    return { k, x: inset.left + w / 2 - ((box.x0 + box.x1) / 2) * k, y: inset.top + h / 2 - ((box.y0 + box.y1) / 2) * k };
  }

  // The reader can look away, but not lose the team: part of it always stays in sight.
  function tether(cam) {
    const box = contentBox(), size = matBox(), margin = 96;
    return {
      k: cam.k,
      x: clamp(cam.x, margin - box.x1 * cam.k, size.w - margin - box.x0 * cam.k),
      y: clamp(cam.y, margin - box.y1 * cam.k, size.h - margin - box.y0 * cam.k),
    };
  }

  function applyCamera() {
    const mat = $(".mat");
    if (!mat) return;
    const { x, y, k } = view.cam;
    $(".world").style.transform = `translate(${x.toFixed(1)}px, ${y.toFixed(1)}px) scale(${k.toFixed(4)})`;
    const step = 32 * k * (k < 0.55 ? 2 : 1);
    mat.style.backgroundSize = `${step.toFixed(2)}px ${step.toFixed(2)}px`;
    mat.style.backgroundPosition = `${x.toFixed(1)}px ${y.toFixed(1)}px`;
    mat.dataset.zoom = "near";
    $(".zoom-level").textContent = `${Math.round(k * 100)}%`;
  }

  function glide(target, duration = 480) {
    cancelAnimationFrame(view.camFrame);
    if (calm.matches || !duration) { view.cam = target; applyCamera(); return; }
    const from = { ...view.cam }, started = performance.now();
    const step = (now) => {
      const progress = Math.min(1, (now - started) / duration), eased = 1 - Math.pow(1 - progress, 3);
      view.cam = { x: from.x + (target.x - from.x) * eased, y: from.y + (target.y - from.y) * eased, k: from.k + (target.k - from.k) * eased };
      applyCamera();
      if (progress < 1 && view.root?.isConnected) view.camFrame = requestAnimationFrame(step);
    };
    view.camFrame = requestAnimationFrame(step);
  }

  function zoomAt(point, factor, duration = 0) {
    const k = clamp(view.cam.k * factor, ZOOM.min, ZOOM.max), ratio = k / view.cam.k;
    glide(tether({ k, x: point.x - (point.x - view.cam.x) * ratio, y: point.y - (point.y - view.cam.y) * ratio }), duration);
  }

  function fit(duration = 480) {
    if (!matBox().w) return;
    view.resting = true;
    view.framed = true;
    glide(frame(contentBox()), duration);
  }

  function setFollow(on) {
    view.follow = on;
    $('[data-stage-action="follow"]')?.setAttribute("aria-pressed", String(on));
  }

  // The reader took the camera: it stops following and stops refitting on its own.
  function steered() {
    view.resting = false;
    $(".mat")?.classList.add("mat-steered");
    if (view.follow) setFollow(false);
  }

  // While following, the camera closes in on whoever is exchanging something.
  function attend(event) {
    if (!view.follow) return;
    const names = new Set([event.actor]);
    hops(event, view.roles).forEach((hop) => names.add(hop.to));
    glide(frame(contentBox([...names].filter((alias) => placeOf(alias))), 1.3), 620 / Math.max(1, view.speed / 2));
  }

  // ---- Drawing --------------------------------------------------------------------------

  // One paint palette per stage, even when several sessions use the same provider.
  const botPaint = Object.entries({
    "cat-shell": ["#bfe6ff", "#87b5ff", "#568eff", "#3862d9"],
    "cat-glass": ["#0c193a", "#183265", "#214276"],
    "sun-rays": ["#ffc06b", "#ff9852", "#f46a36", "#ce4d39"],
    "sun-face": ["#fff8da", "#ffedc3", "#ffc890"],
    "sprite-wings": ["#deffe8", "#6ce8c3", "#1baa9c"],
    "sprite-shell": ["#d6ffda", "#6effce", "#2dcba7", "#158c8e"],
    "sprite-glass": ["#08293a", "#08454f", "#0c5960"],
    // DeepSeek Harness whale (accepted T2 art, whale-shell.svg): its stops keep their own offsets.
    "whale-body": [["#bceafe", 0], ["#7dd3fc", .33], ["#69c9fa", .72], ["#53bcfa", 1]],
    "whale-fin": [["#a5e3fe", 0], ["#7dd3fc", .5], ["#4fb5f2", 1]],
    "whale-belly": [["#ffffff", 0], ["#f4fbff", .6], ["#e2f4ff", 1]],
    "whale-spout": [["#ffffff", 0], ["#d4f2ff", .55], ["#7dd3fc", 1]],
    // Families that may join later (owner, 2026-12-18). Original art only, never a vendor's logo.
    "owl-body": ["#ddd2ff", "#a68cff", "#7b5cf0", "#5a3bc8"],
    "owl-wing": ["#b9a5ff", "#7957e4", "#4c2ea9"],
    "owl-face": ["#fdfbff", "#f1ebff", "#dccfff"],
    "moon-fur": ["#ffffff", "#f4f2fb", "#dedaf0", "#bcb6d9"],
    "moon-night": ["#1a1e4a", "#252a64", "#30367f"],
    "moon-gold": ["#fff6c9", "#ffd66b", "#efae35"],
    "ink-skin": ["#50535d", "#2b2d34", "#18191e", "#0d0e11"],
    "ink-face": ["#3a3d46", "#2a2c33", "#202228"],
    "crab-shell": ["#ffd3dc", "#ff8fa9", "#ef5a80", "#c23664"],
    "crab-face": ["#fff6f7", "#ffe3e9", "#ffc9d5"],
    "conch": ["#fffaf3", "#ffe8d2", "#f8c8a0", "#e5a079"],
    "silver-head": ["#ffffff", "#f1f4f8", "#d9dee7", "#b4bccb"],
    "mars-collar-dark": ["#5b616f", "#2f333c", "#1c1e24", "#111216"],
    "mars-dome": ["#ffffff", "#eef4ff", "#d3e2ff"],
    "visitor-body": ["#f3f5fa", "#d9dfea", "#b6c0d2", "#909bb2"],
  }).map(([name, colors]) => `<linearGradient id="stage-${name}" x2="0" y2="1">
    ${colors.map((stop, i) => {
      const [color, offset] = Array.isArray(stop) ? stop : [stop, i / (colors.length - 1)];
      return `<stop offset="${offset}" stop-color="${color}"/>`;
    }).join("")}
  </linearGradient>`).join("");

  // Draw the soft shells at twice the face resolution. The ten expressions below
  // keep the same anchor in the 52 × 46 viewBox for every provider.
  const paired = (part) => `${part}<g transform="translate(104 0) scale(-1 1)">${part}</g>`;
  const edged = (d, paint) => `<path class="bot-rim" d="${d}"/><path d="${d}" fill="url(#stage-${paint})"/>`;
  const paws = paired(`<g class="bot-foot">
    <rect x="24" y="69" width="17" height="14" rx="7" fill="var(--bot-paw)"/>
    <rect x="26" y="70" width="13" height="8" rx="4" fill="var(--bot-pad)" stroke="none"/>
    <path d="M30 72h4" stroke="#fff" stroke-width="2"/>
  </g>`);
  const shells = {
    codex: `${edged("M12 41Q13 34 16 31L14 14Q14 7 20 10L36 20Q52 16 68 20L84 10Q90 7 90 14L88 31Q92 36 92 45V58Q92 74 76 77Q52 80 28 77Q12 75 12 59Z", "cat-shell")}
      ${paired(`<g class="bot-ear">
        <path d="M20 18L31 25L21 30Z" fill="#2756b4" stroke-width="1.7"/>
        <path d="M22 22L27 25L22 27Z" fill="#95f9ff" stroke="none"/>
      </g>
      <rect x="7" y="40" width="9.2" height="20" rx="4.5" fill="#578efe"/>
      <rect x="8.5" y="43" width="5" height="10" rx="2.5" fill="#bceaff" stroke="none"/>`)}
      <path d="M23 34Q25 27 41 26H56M62 26h.2" fill="none" stroke="#edfaff"/>
      <rect x="19" y="32.5" width="66" height="38" rx="14" fill="#d4ebff" stroke="none"/>
      <rect x="19" y="31" width="66" height="37" rx="14" fill="url(#stage-cat-glass)" stroke-width="2.6"/>
      <path d="M22 46Q22 34 34 34H68L64 36L25 52H22Z" fill="#fff" opacity=".07" stroke="none"/>
      ${paired(`<ellipse class="bot-cheek" cx="29" cy="56" rx="4.4" ry="2.4" fill="#7694f9" stroke="none"/>`)}`,
    claude: `${edged("M41 16C43 4 61 4 64 16C75 8 86 17 83 29C97 28 101 44 91 51C101 60 93 75 81 72C80 85 64 86 59 77Q52 84 45 77C39 87 24 84 23 72C9 75 3 60 13 51C3 43 8 28 21 29C18 16 31 8 41 16Z", "sun-rays")}
      <path d="M46 15Q52 9 58 15M13.5 41Q14 35 20 35M26 24Q27 18 34 20" fill="none" stroke="#ffe0a1"/>
      <path d="M29 35Q38 24 52 28Q67 24 75 35C92 53 79 74 52 74C24 74 12 53 29 35Z" fill="url(#stage-sun-face)"/>
      ${paired(`<g class="bot-cheek" stroke="none"><ellipse cx="30" cy="57" rx="4.4" ry="2.4" fill="#fa9471"/><circle cx="29" cy="56" r="1.2" fill="#fff7d0"/></g>`)}
      <path class="bot-crest" d="M45 21h14M52 14v14M47 16l10 10M57 16L47 26"/>`,
    agy: `<g transform="translate(2.08 -.13) scale(.96 .93)">
      ${paired(`<g class="bot-wing">
        ${edged("M28 40C19 40 11 34 6 29C4 43 6 51 13 54Q9 66 26 67Z", "sprite-wings")}
        <path d="M10 41Q12 48 21 51L19 46Z" fill="#ebfff7" stroke="none"/>
        <path d="M13 54L18 57" stroke-width="2.5"/>
      </g>`)}
      ${edged("M52 14C63 14 68 23 76 29C92 41 91 66 73 73Q64 76 60 77Q52 87 44 77C23 75 15 64 17.5 50C20 35 28 32 36 23Q43 14 52 14Z", "sprite-shell")}
      <path d="M33 31Q38 24 44 22" stroke="#eefff9" fill="none"/>
      <path d="M23 53C23 38 36 34 52 34S81 38 81 53S67 70 52 70S23 67 23 53Z" fill="url(#stage-sprite-glass)"/>
      <path class="bot-star" d="M52 11Q54 21 65 24Q54 27 52 37Q50 27 39 24Q50 21 52 11Z" fill="#e3ffc4" stroke-width="2.4"/>
      ${paired(`<ellipse class="bot-cheek" cx="32" cy="57" rx="4" ry="2.4" fill="#39bdaf" stroke="none"/>`)}
    </g>`,
    // The whale: spout (working only), forked tail, body with white belly, right flipper.
    dsh: `<g class="bot-spout">
      <path class="bot-rim" d="M51 23.5C50.5 16.5 47.5 11.5 41.5 11.8M53 23.5C53.5 16.5 56.5 11.5 62.5 11.8" stroke-width="5.6"/>
      <path d="M51 23.5C50.5 16.5 47.5 11.5 41.5 11.8M53 23.5C53.5 16.5 56.5 11.5 62.5 11.8" fill="none" stroke="#0B3B60" stroke-width="3.6"/>
      <path d="M51 23.5C50.5 16.5 47.5 11.5 41.5 11.8M53 23.5C53.5 16.5 56.5 11.5 62.5 11.8" fill="none" stroke="#d4f2ff" stroke-width="1.6"/>
      <circle cx="52" cy="8.2" r="2.2" fill="#e6f7ff" stroke="#0B3B60" stroke-width="1.9"/>
      <circle cx="37.5" cy="14.8" r="2.1" fill="#d4f2ff" stroke="#0B3B60" stroke-width="1.9"/>
      <circle cx="66.5" cy="14.8" r="2.1" fill="#d4f2ff" stroke="#0B3B60" stroke-width="1.9"/>
      </g>
      <g class="bot-tail">
      <path class="bot-rim" d="M27 59.5C22.5 58.5 18.5 57.5 15.8 55.2C13.5 48.2 9.5 41.2 4.8 41.8C1.8 42.2 2.4 48.8 7.8 53.2C9.4 54.4 9.8 55.3 9.8 56C9.8 56.8 8.8 57.6 7.2 58.6C2.8 61.2 2.6 66.8 6.8 68.2C10.8 69.5 14.8 65.8 18.8 65.8C22 65.8 25 67.2 28.5 68.5Z"/>
      <path d="M27 59.5C22.5 58.5 18.5 57.5 15.8 55.2C13.5 48.2 9.5 41.2 4.8 41.8C1.8 42.2 2.4 48.8 7.8 53.2C9.4 54.4 9.8 55.3 9.8 56C9.8 56.8 8.8 57.6 7.2 58.6C2.8 61.2 2.6 66.8 6.8 68.2C10.8 69.5 14.8 65.8 18.8 65.8C22 65.8 25 67.2 28.5 68.5Z" fill="url(#stage-whale-fin)"/>
      <path d="M7.2 46.8Q10.2 50 13.5 53.5" fill="none" stroke="#e6f7ff" stroke-width="2"/>
      </g>
      <path class="bot-rim" d="M24 54C22 36 34 24 53 24C70 24 81 33 85 47C88 58 86 71 75 76.5C66 80.5 42 80.5 31 76.5C24 73.5 22 65 24 54Z"/>
      <path d="M24 54C22 36 34 24 53 24C70 24 81 33 85 47C88 58 86 71 75 76.5C66 80.5 42 80.5 31 76.5C24 73.5 22 65 24 54Z" fill="url(#stage-whale-body)"/>
      <path d="M25.5 67.4Q54 69.6 84.5 63.4C83.8 70.4 79.8 74.6 75 76.5C66 80.5 42 80.5 31 76.5C26.8 74.7 24.8 71.2 25.5 67.4Z" fill="url(#stage-whale-belly)" stroke="none"/>
      <path d="M40.5 70.6V77.2M53 71V78.2M65.5 70.2V77" fill="none" stroke="#bae6fd" stroke-width="2.1"/>
      <path d="M25.5 67.4Q54 69.6 84.5 63.4" fill="none" stroke-width="2.2"/>
      <path d="M24 54C22 36 34 24 53 24C70 24 81 33 85 47C88 58 86 71 75 76.5C66 80.5 42 80.5 31 76.5C24 73.5 22 65 24 54Z" fill="none"/>
      <path d="M34 34Q41 27.5 55 27.5M61 28.2h.2" fill="none" stroke="#f0faff" stroke-width="2.8"/>
      <path d="M49.5 25.8Q52 24.2 54.5 25.8" fill="none" stroke-width="1.9"/>
      <ellipse class="bot-cheek" cx="32.5" cy="57.5" rx="4.2" ry="2.2" fill="#f9a8c9" stroke="none"/>
      <ellipse class="bot-cheek" cx="71.5" cy="57.5" rx="4.2" ry="2.2" fill="#f9a8c9" stroke="none"/>
      <g class="bot-flipper">
      <path class="bot-rim" d="M77.5 64C85.5 62.5 94 66 93 72C92 76.5 84 76.6 77 72.6Z" stroke-width="5.5"/>
      <path d="M77.5 64C85.5 62.5 94 66 93 72C92 76.5 84 76.6 77 72.6Z" fill="url(#stage-whale-fin)"/>
      <path d="M81.5 68Q86.5 68 89 70.4" fill="none" stroke="#e6f7ff" stroke-width="1.9"/>
      </g>`,
    // Qwen owl (千问, the one who asks): ear tufts, a heart-shaped face disc, a curl of a feather on top.
    qwen: `${paired(`<g class="bot-ear">
        ${edged("M31 30C23 26 15 20 9 12C19 11.5 31 15 42 23Z", "owl-wing")}
        <path d="M27 23.5Q20 20 15 15" fill="none" stroke="#e6ddff" stroke-width="2.2"/>
      </g>
      <g class="bot-wing">${edged("M21 45C12 49 8 61 11 70C13 76 19 78 24 75Z", "owl-wing")}
        <path d="M15 56Q14 63 16 69" fill="none" stroke="#cdbdff" stroke-width="2"/></g>`)}
      ${edged("M16 50C16 30 32 21 52 21C72 21 88 30 88 50V58C88 72 74 79 52 79C30 79 16 72 16 58Z", "owl-body")}
      <path d="M28 30Q38 24 49 23.5" fill="none" stroke="#efe9ff" stroke-width="2.8"/>
      <path d="M52 36C45 30 27 31 24.5 45C22 59 34 70 52 70C70 70 82 59 79.5 45C77 31 59 30 52 36Z" fill="url(#stage-owl-face)" stroke-width="2.6"/>
      <path d="M45 74.5l3.5 2.6 3.5-2.6 3.5 2.6 3.5-2.6" fill="none" stroke="#d9ccff" stroke-width="1.8"/>
      ${paired(`<ellipse class="bot-cheek" cx="31" cy="58.5" rx="4.2" ry="2.3" fill="#f7a8d0" stroke="none"/>`)}
      <g class="bot-curl">
        <path class="bot-rim" d="M51 22C48 15 50 9.5 55.5 9.5C61 9.5 62.5 16 57.5 18.5" stroke-width="8"/>
        <path d="M51 22C48 15 50 9.5 55.5 9.5C61 9.5 62.5 16 57.5 18.5" fill="none" stroke="var(--bot-ink)" stroke-width="5.8"/>
        <path d="M51 22C48 15 50 9.5 55.5 9.5C61 9.5 62.5 16 57.5 18.5" fill="none" stroke="#c4b2ff" stroke-width="2.6"/>
      </g>`,
    // Kimi moon rabbit (月之暗面, the dark side of the moon): moon-white fur, a night-sky face, a gold crescent.
    kimi: `${paired(`<g class="bot-ear">
        ${edged("M34 30C26 20 20 7 25 3C30 -1 40 10 44 26Z", "moon-fur")}
        <path d="M34.5 24C29.5 17 26.5 9 28 7C30 5.5 36 13 39 23Z" fill="#ffc6d8" stroke="none"/>
      </g>`)}
      ${edged("M14 50C14 33 30 24 52 24C74 24 90 33 90 50V58C90 73 75 79 52 79C29 79 14 73 14 58Z", "moon-fur")}
      <path d="M26 33Q35 27 46 26.5" fill="none" stroke="#ffffff" stroke-width="2.8"/>
      <path d="M24 53C24 41 36 35 52 35S80 41 80 53S68 70 52 70S24 65 24 53Z" fill="url(#stage-moon-night)"/>
      <path d="M30.5 42h.1M74 63h.1M71 41.5h.1" fill="none" stroke="#fff3c4" stroke-width="1.9" opacity=".8"/>
      <path class="bot-moon" d="M53 24.6A5.4 5.4 0 1 0 57.6 32.4A4.2 4.2 0 0 1 53 24.6Z" fill="url(#stage-moon-gold)" stroke-width="1.8"/>
      ${paired(`<ellipse class="bot-cheek" cx="31" cy="59" rx="4" ry="2.3" fill="#ff9fbf" stroke="none"/>`)}`,
    // GLM chameleon (智谱, a spectrum), black like GLM's logo (owner's pick): a crest of four colours, a curled tail.
    glm: `<g class="bot-tail">
        <path class="bot-rim" d="M84 69C93 71 105 65.5 106 55C107 46 99.5 41.5 94.5 44.5C90 47.5 91 54.5 96 55.5C99.5 56 101.5 52.5 99.5 50.5" stroke-width="11.5"/>
        <path d="M84 69C93 71 105 65.5 106 55C107 46 99.5 41.5 94.5 44.5C90 47.5 91 54.5 96 55.5C99.5 56 101.5 52.5 99.5 50.5" fill="none" stroke="var(--bot-ink)" stroke-width="8.6"/>
        <path d="M84 69C93 71 105 65.5 106 55C107 46 99.5 41.5 94.5 44.5C90 47.5 91 54.5 96 55.5C99.5 56 101.5 52.5 99.5 50.5" fill="none" stroke="#3a3d46" stroke-width="4.6"/>
      </g>
      <g class="bot-spectrum">
        <path class="bot-rim" d="M31 31C29 22 33 17 38 17C42 17 44 21 44 26M42 26C41 16 45 11 50 11C55 11 58 16 57 24M55 24C56 16 60 12 65 13C70 14 72 20 69 28M67 28C70 22 75 21 78 24C80 27 78 31 74 35"/>
        <path d="M30.5 31C29 22 33 17 38 17C42.5 17 45 21.5 44.5 27Z" fill="#ff7f73"/>
        <path d="M42 27C41 16 45 11 50 11C55 11 58 16 57.5 25Z" fill="#ffc83d"/>
        <path d="M55.5 25C56 16 60 12 65 13C70 14 72.5 20 69.5 29Z" fill="#3fc1ff"/>
        <path d="M67.5 29C70 22 75 21 78 24C80.5 27 78.5 31.5 74 35.5Z" fill="#a58bff"/>
      </g>
      ${edged("M14 55C14 39 30 28 52 28C74 28 90 39 90 55V60C90 73 76 79 52 79C28 79 14 73 14 60Z", "ink-skin")}
      <path d="M26 37Q35 31 46 30" fill="none" stroke="#6b7080" stroke-width="2.8"/>
      <path d="M26 51C26 41 38 35 52 35S78 41 78 51S68 70 52 70S26 61 26 51Z" fill="url(#stage-ink-face)" stroke="none"/>
      <path d="M20.5 62h.1M84 47h.1M82.5 56h.1M19.5 50.5h.1" fill="none" stroke="#c9cdd8" stroke-width="2.6"/>
      ${paired(`<ellipse class="bot-cheek" cx="31" cy="58.5" rx="4.2" ry="2.3" fill="#e58aa6" stroke="none"/>`)}`,
    // MiniMax hermit crab carrying a conch (海螺): rose shell, pearl conch, two claws, little legs.
    minimax: `<g class="bot-conch">
        ${edged("M31 15L23.5 7.5Q22 6.5 22.5 8.5L25 19Z", "conch")}
        ${edged("M24 30C24 15 35 8 48 8C62 8 72 18 72 31C72 44 61 50 48 50C35 50 24 44 24 30Z", "conch")}
        <path d="M49 29.5C49 27 52.5 26.5 53.5 29C54.5 32.5 50.5 35 47 33.5C42.5 31.5 43 25 47.5 23C53.5 20.5 60 25 59.5 31.5C59 39 50 42.5 43.5 39.5C35.5 36 35 25 40 19.5" fill="none" stroke="#c97f5b" stroke-width="2.5"/>
        <path d="M33 16Q39 11.5 46 11" fill="none" stroke="#fffaf3" stroke-width="2.6"/>
      </g>
      ${paired(`<path d="M28 73L21 80.5M34.5 76L30.5 84" fill="none" stroke-width="3.4"/>
      <g class="bot-claw">
        ${edged("M22 60C13 62 6 58 5 51C4 46 7.5 43 11.5 44.5L13.5 50L16 45.5C20 46.5 23.5 53 22 60Z", "crab-shell")}
      </g>`)}
      ${edged("M19 57C19 42 32 34 52 34C72 34 85 42 85 57V60C85 72 72 78 52 78C32 78 19 72 19 60Z", "crab-shell")}
      <path d="M27 51C27 43 38 38 52 38S77 43 77 51S68 69 52 69S27 59 27 51Z" fill="url(#stage-crab-face)" stroke="none"/>
      <path d="M27 43Q35 37.5 46 37" fill="none" stroke="#ffe3ea" stroke-width="2.6"/>
      ${paired(`<ellipse class="bot-cheek" cx="32" cy="58.5" rx="4" ry="2.3" fill="#ff7f9f" stroke="none"/>`)}`,
    // Grok Martian ("grok" is a Martian word in Heinlein's novel), glass helmet. Owner 12-18: GLM takes black,
    // so xAI keeps its black and white but leads with white: silver head, dark eyes, dark collar and orbs.
    grok: `<circle class="bot-rim" cx="52" cy="45" r="34"/>
      <circle cx="52" cy="45" r="34" fill="url(#stage-mars-dome)" fill-opacity=".3" stroke="none"/>
      ${paired(`<path d="M43 33L37.5 22" fill="none" stroke-width="2.8"/>
        <circle class="bot-orb" cx="36.5" cy="19.5" r="4.8" fill="url(#stage-mars-collar-dark)" stroke-width="2.4"/>`)}
      <path d="M24 53C24 39 36 31 52 31C68 31 80 39 80 53C80 66 68 74 52 74C36 74 24 66 24 53Z" fill="url(#stage-silver-head)"/>
      <path d="M33 40Q40 35 49 34.5" fill="none" stroke="#ffffff" stroke-width="2.4"/>
      ${edged("M19 71C29 79.5 75 79.5 85 71L86.5 75.5C76 84.5 28 84.5 17.5 75.5Z", "mars-collar-dark")}
      <circle class="bot-dome" cx="52" cy="45" r="34" fill="none" stroke-width="3"/>
      <path d="M28 25Q37 15.5 51 13.5M80.5 33Q84 39.5 84.5 46" fill="none" stroke="#ffffff" stroke-width="3" opacity=".85"/>
      ${paired(`<ellipse class="bot-cheek" cx="32" cy="59.5" rx="4" ry="2.2" fill="#f4a3bb" stroke="none"/>`)}`,
    // A visitor (any family without its own mascot yet): a soft slate body with a lanyard badge.
    other: `${edged("M15 58C13 40 28 24 52 24C76 24 91 40 89 58C88 72 75 79 52 79C29 79 16 72 15 58Z", "visitor-body")}
      <path d="M27 36Q36 29 48 28" fill="none" stroke="#ffffff" stroke-width="2.8"/>
      ${paired(`<ellipse class="bot-cheek" cx="30" cy="57" rx="4.2" ry="2.3" fill="#f2a7b8" stroke="none"/>`)}
      <path d="M39 61L47.5 66.5M65 61L56.5 66.5" fill="none" stroke="#5e6c8c" stroke-width="2.4"/>
      <g class="bot-badge">
        <rect x="43" y="65.5" width="18" height="13.5" rx="3" fill="#ffffff" stroke-width="2.2"/>
        <rect x="44.6" y="67.1" width="14.8" height="3.8" rx="1.4" fill="#7c8db0" stroke="none"/>
        <path d="M47 74.2h10M47 76.6h6" fill="none" stroke="#b6c0d2" stroke-width="1.3"/>
      </g>`,
  };

  function botMarkup(key) {
    // key = app.js mascotKey(member): the declared model family, else the client kind
    // (DeepSeek in Codex CLI shares the DeepSeek whale). Anything without a shell is the visitor.
    const kind = Object.hasOwn(shells, key) ? key : "other";
    const idle = {
      codex: `<path class="bot-mouth" d="M23 27.3q1.5 2 3 0q1.5 2 3 0"/>`,
      claude: `<path class="bot-eye" d="M23.6 27.2q2.4-1.3 4.8 0Q26 31 23.6 27.2"/><path class="bot-mouth" d="M23.2 28.8q1.4 1 2.8-.3q1.4 1.3 2.8.3"/>`,
      agy: `<path class="bot-mouth" d="M24 26.6q2 2 4 0"/>`,
      dsh: `<path class="bot-mouth" d="M23.5 28.2q2.5 2 5 0"/>`,
      qwen: `<path d="M24.5 27.4h3l-1.5 2.1Z" fill="#f6b93b" stroke="var(--bot-ink)" stroke-width=".7" stroke-linejoin="round"/>`,
      kimi: `<ellipse cx="26" cy="27.5" rx="1.05" ry=".75" fill="#ffb8cf"/><path class="bot-mouth" d="M26 28.2v.8M24.5 29.6q1.5.8 1.5-.6q0 1.4 1.5.6"/>`,
      glm: `<path class="bot-mouth" d="M22.4 28.2q3.6 2.3 7.2 0"/>`,
      minimax: `<path class="bot-mouth" d="M23.6 28.3q2.4 2 4.8 0"/>`,
      grok: `<path class="bot-mouth" d="M24.3 28.6q1.7 1.3 3.4 0"/>`,
      other: `<path class="bot-mouth" d="M23.5 29.2q2.5 1.9 5 0"/>`,
    }[kind];
    const gap = { codex: 6.7, claude: 6.75, agy: 5.7, dsh: 6.2, qwen: 6, kimi: 6, glm: 6.4, minimax: 6, grok: 5.8, other: 6 }[kind];
    const eyes = [26 - gap, 26 + gap].map((x) => `
      <rect class="bot-eye" x="${x - 2}" y="21.3" width="4" height="6.4" rx="2"/>
      <circle class="bot-spark" cx="${x - .5}" cy="22.9" r=".85"/>`).join("");
    // Busy dots clear the whale's working spout (dsh). The sprite floats, the whale swims and the
    // crab walks on its own legs, so those three have no paws (below).
    const dots = { dsh: -3.0 }[kind] ?? -1.2;
    return `<span class="bot bot-${kind}" aria-hidden="true">
      <svg class="bot-svg" viewBox="0 0 52 46" focusable="false">
        <ellipse class="bot-shadow" cx="26" cy="41.5" rx="13.5" ry="2.6"/>
        ${kind === "agy" ? '<ellipse class="bot-halo" cx="26" cy="41" rx="7" ry="1.3"/>' : ""}
        <g class="bot-head">
          <g class="bot-shell" transform="scale(.5)">${shells[kind]}</g>
          <g class="bot-face face-idle">
            <g class="bot-blink">${eyes}</g>
            ${idle}
          </g>
          <g class="bot-face face-working">
            <g class="bot-scan">
              <rect class="bot-eye" x="17.4" y="23.2" width="6.2" height="2.7" rx="1.35"/>
              <rect class="bot-eye" x="28.4" y="23.2" width="6.2" height="2.7" rx="1.35"/>
            </g>
            ${kind === "codex" ? '<rect class="bot-cursor" x="23" y="29" width="6" height="1.6" rx=".8"/>' : '<path class="bot-mouth" d="M24 29.2h4"/>'}
            <g class="bot-busy"><circle cx="18.6" cy="${dots}" r="2.7"/><circle cx="26" cy="${dots}" r="2.7"/><circle cx="33.4" cy="${dots}" r="2.7"/></g>
          </g>
          <g class="bot-face face-review">
            <path class="bot-lens" d="M16.6 28.6l-3.4 3.5"/><circle class="bot-lens" cx="20.2" cy="25.2" r="5.1"/>
            <circle class="bot-eye" cx="20.2" cy="25.2" r="2.6"/><circle class="bot-spark" cx="19.1" cy="23.9" r="1.1"/>
            <path class="bot-mouth" d="M28.6 26.6q2.9-1.8 5.8 0M28 20.9q3.2-1.6 6.6 .1M23.8 30.3q2.2 1.1 4.4-.5"/>
          </g>
          <g class="bot-face face-blocked">
            <path class="bot-mouth" d="M18.2 22.5l4.2 2.3-4.2 2.3M33.8 22.5l-4.2 2.3 4.2 2.3M22.5 29.9q1.8-1.4 3.5 0t3.5 0"/>
            <g class="bot-pip"><circle cx="43.5" cy="6" r="5.5"/><path d="M43.5 3.3v3.2M43.5 8.4v.4"/></g>
          </g>
          <g class="bot-face face-conserve">
            <path class="bot-brow" d="M18.2 22.3l4.6-1.9M34.6 22.3l-4.6-1.9"/>
            <circle class="bot-eye" cx="21.4" cy="25.8" r="2"/><circle class="bot-eye" cx="32.4" cy="25.8" r="2"/>
            <path class="bot-mouth" d="M23.5 30.2h5"/>
            <path class="bot-sweat" d="M46.2 8.4c0 3.1-2.6 5-2.6 6.9a2.6 2.6 0 0 0 5.2 0c0-1.9-2.6-3.8-2.6-6.9Z"/>
          </g>
          <g class="bot-face face-sleeping">
            <path class="bot-mouth" d="M17.8 25.4q2.7 2.4 5.4 0M28.8 25.4q2.7 2.4 5.4 0"/>
            <circle class="bot-eye" cx="26" cy="29.7" r="1.1"/>
            <g class="bot-zzz">
              <text class="zzz-a" x="38.5" y="13">z</text>
              <text class="zzz-b" x="44" y="8">Z</text>
            </g>
          </g>
          <g class="bot-face face-off">
            <path class="bot-mouth" d="M18.2 25.2h4.8M29 25.2h4.8M24.2 29.4h3.6"/>
          </g>
          <g class="bot-face face-speaking">
            <path class="bot-mouth" d="M17.8 25.8q2.7-3.4 5.4 0M28.8 25.8q2.7-3.4 5.4 0"/>
            <path class="bot-eye" d="M22.8 28.4h6.4a3.2 2.8 0 0 1-6.4 0Z"/>
          </g>
          <g class="bot-face face-receiving">
            <path class="bot-starry" d="M20.3 20.5l1.25 2.65 2.65 1.25-2.65 1.25-1.25 2.65-1.25-2.65-2.65-1.25 2.65-1.25ZM31.7 20.5l1.25 2.65 2.65 1.25-2.65 1.25-1.25 2.65-1.25-2.65-2.65-1.25 2.65-1.25Z"/>
            <path class="bot-mouth" d="M22.6 29.6q3.4 2.6 6.8 0"/>
            <path class="bot-tick" d="M36 4l1.2-3.2M40.5 5.5l3-2.5M45 8l3.6-1"/>
          </g>
          <g class="bot-face face-lifted">
            <circle class="bot-ring" cx="20.5" cy="24.8" r="2.7"/><circle class="bot-ring" cx="31.5" cy="24.8" r="2.7"/>
            <ellipse class="bot-ring" cx="26" cy="29.6" rx="1.9" ry="2.2"/>
          </g>
        </g>
        ${kind === "agy" || kind === "dsh" || kind === "minimax" ? "" : `<g class="bot-shell" transform="scale(.5)">${paws}</g>`}
      </svg>
    </span>`;
  }

  function seatMarkup(member) {
    const { title, handle, label } = window.nativeTeamSource.identity(member);
    const availability = member.availability || {};
    const held = Boolean(availability.held || availability.quota_hold);
    // Only the quota monitor's own holds are about quota; a pause a member recorded is just a pause.
    const byQuota = Boolean(availability.quota_hold) || availability.recorded_by === "native quota monitor";
    const until = availability.quota_hold?.until || availability.resume_after || (byQuota ? member.native_quota?.policy?.resets_at : null);
    // The model is the one this session's own client last reported; the page never guesses one.
    const model = String(member.native_quota?.model || "").trim();
    const evidenced = (view.item?.workflow?.model_spans?.[member.id] || []).length > 0;
    const note = held
      ? (Number.isFinite(until) && until > 0 ? t("暂停到 {0}", clock(until)) : byQuota ? t("额度受限，暂停中") : t("已暂停"))
      : (availabilityLabel(member, view.item) || mascotLabel(member));
    const unread = member.waiting?.unreceived_messages || 0;
    return `<button type="button" class="seat${held ? " seat-held" : ""}${member.state === "inactive" ? " seat-off" : ""}" data-detail="member" data-id="${esc(member.id)}" data-seat="${esc(member.id)}" data-provider="${esc(mascotKey(member))}" data-mood="idle">
      ${botMarkup(mascotKey(member))}${model || evidenced ? `<span class="seat-model"${model ? ` title="${esc(t("模型：{0}", model))}"` : " hidden"}>${esc(model)}</span>` : ""}
      <span class="seat-card">
        <span class="seat-head">${memberAvatar(member)}<strong class="seat-name" dir="auto" title="${esc(label)}">${esc(title)}</strong>${unread ? `<span class="seat-unread" title="${esc(t("{0} 条消息还没读", unread))}">${unread}</span>` : ""}</span>
        <span class="seat-work">${esc(short(member.current, 80))}</span>
        <span class="seat-foot">${handle ? `<span class="seat-handle" title="${esc(handle)}">${esc(handle)}</span>` : ""}<span class="seat-note" title="${esc(note)}">${esc(note)}</span></span>
      </span>
    </button>`;
  }

  function shell(item) {
    return `<div class="stage" data-stage-team="${esc(item.id)}">
      <div class="mat" tabindex="0" role="group" aria-label="${esc(t("现场画布：方向键平移，加减号缩放，0 看全部"))}">
        <div class="world">
          <svg class="mat-lines" aria-hidden="true" focusable="false">
            <defs>
              ${botPaint}
              ${["message", "task", "decision"].map((type) => `<marker id="stage-tip-${type}" class="tip tip-${type}" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto-start-reverse"><path d="M0 0.8 9.5 5 0 9.2z"/></marker>`).join("")}
            </defs>
            <g class="arcs"></g><g class="flights"></g>
          </svg>
          <button type="button" class="commons" data-go-tab="memory" title="${esc(t("查看团队记忆"))}">
            <span><strong data-commons="agreed">0</strong> ${t("项决定已确定")}</span>
            <span><strong data-commons="accepted">0</strong> ${t("个任务已验收")}</span>
          </button>
          <div class="waiting"></div>
          <div class="seats"></div>
          <div class="tags"></div>
          <div class="bubbles" aria-hidden="true"></div>
        </div>
        <div class="mat-chrome mat-legend">
          <ul>
            <li><span class="swatch swatch-message"></span>${t("消息")}</li>
            <li><span class="swatch swatch-task"></span>${t("任务")}</li>
            <li><span class="swatch swatch-decision"></span>${t("共同决定")}</li>
            <li><span class="swatch swatch-member"></span>${t("加入")}</li>
            <li><span class="swatch swatch-model"></span>${t("换模型")}</li>
          </ul>
          <p class="mat-hint">${t("拖空白处平移，滚轮缩放，卡片也能拖动。")}</p>
        </div>
        <div class="mat-chrome mat-controls" role="group" aria-label="${esc(t("视角"))}">
          <button type="button" data-stage-action="zoom-out" aria-label="${esc(t("缩小"))}" title="${esc(t("缩小"))}">${icons.out}</button>
          <span class="zoom-level" aria-hidden="true">100%</span>
          <button type="button" data-stage-action="zoom-in" aria-label="${esc(t("放大"))}" title="${esc(t("放大"))}">${icons.in}</button>
          <button type="button" data-stage-action="fit" aria-label="${esc(t("看全部"))}" title="${esc(t("看全部"))}">${icons.fit}</button>
          <button type="button" data-stage-action="full" aria-label="${esc(t("全屏"))}" title="${esc(t("全屏"))}" aria-pressed="false">${icons.full}</button>
          <button type="button" class="mat-text-button" data-stage-action="tidy">${t("重新摆放")}</button>
          <button type="button" class="mat-text-button" data-stage-action="auto" aria-pressed="false">${t("自动刷新")}</button>
        </div>
        <div class="mat-chrome transport">
          <button type="button" class="transport-play" data-stage-action="play" aria-pressed="false">${icons.play}<span>${t("重播交流")}</span></button>
          <label class="transport-speed"><span class="sr-only">${t("速度")}</span>
            <select data-stage-action="speed"><option value="0.5">0.5×</option><option value="1" selected>1×</option><option value="2">2×</option><option value="4">4×</option></select>
          </label>
          <button type="button" class="transport-follow" data-stage-action="follow" aria-pressed="false">${t("镜头跟随")}</button>
          <p class="transport-caption" role="status"></p>
          <div class="transport-track">
            <div class="transport-ticks" aria-hidden="true"></div>
            <input class="transport-scrub" type="range" min="0" max="0" value="0" step="1" aria-label="${esc(t("交流时间轴"))}">
          </div>
        </div>
      </div>
    </div>`;
  }

  function moveTo(node, place, size) {
    node.style.transform = `translate(${Math.round(place.x - size.w / 2)}px, ${Math.round(place.y - size.h / 2)}px)`;
  }

  function drawSeats() {
    const box = $(".seats");
    const markup = view.item.members.map(seatMarkup).join("");
    // Unchanged cards stay in place, so a refresh does not restart their mascots' motion.
    if (view.seatsDrawn !== markup || !box.childElementCount) {
      box.innerHTML = markup;
      view.seatsDrawn = markup;
    }
    box.querySelectorAll(".seat").forEach((seat) => moveTo(seat, placeOf(seat.dataset.seat), SEAT));
  }

  // Lines: one arc per direction between two sessions that exchanged something.
  function drawArcs() {
    const stats = new Map();
    view.events.forEach((event) => {
      hops(event, view.roles).forEach((hop) => {
        if (hop.type === "member" || !hop.to || hop.from === hop.to || !placeOf(hop.from) || !placeOf(hop.to)) return;
        const key = `${hop.from}\u0000${hop.to}`;
        const entry = stats.get(key) || stats.set(key, { from: hop.from, to: hop.to, count: 0, last: 0, type: hop.type }).get(key);
        entry.count += 1;
        if (event.at >= entry.last) { entry.last = event.at; entry.type = hop.type; }
      });
    });
    const now = view.item.read_at || Date.now() / 1000;
    const group = $(".arcs");
    const specs = [...stats.values()].map((entry) => {
      const age = now - entry.last;
      const pace = age < 900 ? "fresh" : age < 6 * 3600 ? "recent" : age < 86400 ? "today" : "old";
      return { entry, pace, weight: Math.min(5, 1 + Math.round(Math.log2(entry.count + 1))), shape: arc(entry.from, entry.to) };
    });
    // Unchanged lines stay in place, so a refresh does not restart their flow.
    const sign = specs.map(({ entry, pace, weight, shape }) => [entry.from, entry.to, entry.type, entry.count, entry.last, pace, weight, shape.d].join("\u0001")).join("\u0002");
    if (group.dataset.sign === sign && group.childElementCount === specs.length) {
      hideAbsent();
      paintLight();
      return;
    }
    group.dataset.sign = sign;
    group.replaceChildren();
    specs.forEach(({ entry, pace, weight, shape }) => {
      const holder = svg("g", { class: "arc-group", "data-from": entry.from, "data-to": entry.to, "data-weight": weight, "data-type": entry.type });
      const path = svg("path", { d: shape.d, class: `arc arc-${entry.type} arc-${pace} arc-w${weight}`, "marker-end": `url(#stage-tip-${entry.type})` });
      const label = svg("title");
      label.textContent = t("{0} → {1}：{2} 次，最近 {3}", memberLabel(entry.from), memberLabel(entry.to), entry.count, clock(entry.last));
      path.append(label);
      const count = svg("g", { class: "arc-count", transform: `translate(${shape.mid.x.toFixed(1)} ${shape.mid.y.toFixed(1)})` });
      const text = svg("text", { "text-anchor": "middle", dy: "4" });
      text.textContent = String(entry.count);
      count.append(svg("rect", { x: -15, y: -11, width: 30, height: 22, rx: 11 }), text);
      holder.append(path, count);
      group.append(holder);
    });
    hideAbsent();
    paintLight();
  }

  function tagPlace(alias, index) {
    const seat = placeOf(alias);
    return seat && alias ? { x: seat.x + 12, y: seat.y + SEAT.h / 2 + 12 + TAG.h / 2 + index * (TAG.h + 5) } : null;
  }

  // Task tags lie under the session that has to act on them next.
  function drawTags(held) {
    const box = $(".tags");
    const piles = new Map();
    const wanted = new Set(held.keys());
    box.querySelectorAll(".tag").forEach((node) => { if (!wanted.has(node.dataset.id)) node.remove(); });
    box.querySelectorAll(".tag-more").forEach((node) => node.remove());
    held.forEach((entry, id) => {
      const index = piles.get(entry.at) || 0;
      piles.set(entry.at, index + 1);
      let node = box.querySelector(`.tag[data-id="${CSS.escape(id)}"]`);
      const place = index < 3 ? tagPlace(entry.at, index) : null;
      if (!place) { node?.remove(); return; }
      const role = view.roles.get(id) || {};
      if (!node) {
        node = document.createElement("button");
        node.type = "button";
        node.className = "tag tag-new";
        node.dataset.detail = "task";
        node.dataset.id = id;
        box.append(node);
        moveTo(node, place, TAG);
        const fresh = node;
        requestAnimationFrame(() => requestAnimationFrame(() => fresh.classList.remove("tag-new")));
      }
      const title = role.title || t("这项任务");
      node.disabled = !role.loaded;
      node.dataset.state = entry.state || "ready";
      node.innerHTML = `<span class="tag-title">${esc(short(title, 20))}</span><span class="tag-state">${esc(taskStates[entry.state] || "")}</span>`;
      node.title = title;
      moveTo(node, place, TAG);
    });
    piles.forEach((count, alias) => {
      const place = count > 3 ? tagPlace(alias, 3) : null;
      if (!place) return;
      const more = document.createElement("span");
      more.className = "tag-more";
      more.textContent = t("还有 {0} 项", count - 3);
      box.append(more);
      moveTo(more, { x: place.x, y: place.y - 6 }, TAG);
    });
    // Rows of tags under each card. In the present the room matches what lies there; while
    // looking at the past it only grows, so the camera does not breathe with every handover.
    const rows = new Map([...piles].map(([alias, count]) => [alias, Math.min(count, 4)]));
    const present = view.cursor >= view.events.length && !view.playing;
    let changed = false;
    if (present) {
      changed = [...new Set([...rows.keys(), ...view.reserve.keys()])].some((alias) => (rows.get(alias) || 0) !== (view.reserve.get(alias) || 0));
      view.reserve = rows;
    } else {
      rows.forEach((count, alias) => {
        if (count <= (view.reserve.get(alias) || 0)) return;
        view.reserve.set(alias, count);
        changed = true;
      });
    }
    if (changed && view.resting && view.framed && !view.gesture && !(view.follow && view.playing)) fit(420);
  }

  function drawCommons(values) {
    Object.entries(values).forEach(([key, value]) => {
      const node = $(`[data-commons="${key}"]`);
      const shown = value === null ? "–" : String(value);
      if (!node || node.textContent === shown) return;
      const grew = value !== null && Number(node.textContent) < value && view.framed;
      node.textContent = shown;
      if (!grew || calm.matches) return;
      node.classList.remove("count-pop");
      void node.offsetWidth;
      node.classList.add("count-pop");
    });
  }

  function drawTicks() {
    $(".transport-ticks").innerHTML = view.events.map((event) => `<span class="tick tick-${esc(event.target_type)}"></span>`).join("");
    $(".transport-scrub").max = String(view.events.length);
  }

  // Derive each bot's expression strictly from recorded state at the shown moment.
  // Present holds/postures never bleed onto a scrubbed historical moment.
  // The record does not say whether a session is running. What it does say: who holds a task in
  // progress, and who did something on the team just now (sent a message, moved a task or a
  // decision, wrote their board). Either counts as being at work.
  const BUSY_SECONDS = 300;
  function recentlyActive() {
    const now = view.item?.read_at || Date.now() / 1000, active = new Set();
    const fresh = (at) => Number.isFinite(at) && now - at < BUSY_SECONDS;
    view.events.forEach((event) => { if (fresh(event.at)) active.add(event.actor); });
    (view.item?.members || []).forEach((member) => { if (fresh(member.reported_at)) active.add(member.id); });
    return active;
  }

  function drawMoods(held, live) {
    const active = live ? recentlyActive() : new Set();
    const statesByAlias = new Map();
    held.forEach((entry) => {
      if (!entry.at) return;
      const set = statesByAlias.get(entry.at) || statesByAlias.set(entry.at, new Set()).get(entry.at);
      if (entry.state) set.add(entry.state);
    });
    const byId = new Map((view.item?.members || []).map((member) => [member.id, member]));
    $$(".seat").forEach((seat) => {
      const alias = seat.dataset.seat;
      const member = byId.get(alias);
      const taskStatesHere = statesByAlias.get(alias);
      let mood = "idle";
      if (live && member) {
        const availability = member.availability || {};
        if (member.state === "inactive") mood = "off";
        else if (availability.held || availability.quota_hold) mood = "sleeping";
        else if (taskStatesHere?.has("blocked")) mood = "blocked";
        else if (availability.posture === "conserve") mood = "conserve";
        else if (taskStatesHere?.has("review")) mood = "review";
        else if (taskStatesHere?.has("working") || active.has(alias)) mood = "working";
      } else if (taskStatesHere) {
        if (taskStatesHere.has("blocked")) mood = "blocked";
        else if (taskStatesHere.has("review")) mood = "review";
        else if (taskStatesHere.has("working")) mood = "working";
      }
      seat.dataset.mood = mood;
    });
  }

  // A member who joined later is absent from every moment before the join.
  const presentAt = (alias, cursor) => {
    const joined = view.joins.get(alias);
    return joined === undefined || cursor > joined;
  };

  function hideAbsent() {
    $$(".arc-group").forEach((group) => group.classList.toggle("arc-absent",
      !presentAt(group.dataset.from, view.cursor) || !presentAt(group.dataset.to, view.cursor)));
  }

  function drawPresence() {
    $$(".seat").forEach((seat) => {
      const absent = !presentAt(seat.dataset.seat, view.cursor);
      if (seat.classList.contains("seat-unjoined") === absent) return;
      seat.classList.toggle("seat-unjoined", absent);
      if (absent) {
        seat.setAttribute("aria-hidden", "true");
        seat.setAttribute("tabindex", "-1");
        if (document.activeElement === seat) seat.blur();
      } else {
        seat.removeAttribute("aria-hidden");
        seat.removeAttribute("tabindex");
      }
    });
    hideAbsent();
    if (view.lit && !presentAt(view.lit, view.cursor)) light("");
  }

  // Each seat's model label: the current reading live, the evidenced model in a replay.
  function drawModels(live) {
    const at = live ? null : momentAt(view.cursor);
    const byId = new Map((view.item?.members || []).map((member) => [member.id, member]));
    $$(".seat").forEach((seat) => {
      const label = seat.querySelector(".seat-model");
      if (!label) return;
      const alias = seat.dataset.seat;
      const now = live || at === null;
      const model = now ? String(byId.get(alias)?.native_quota?.model || "").trim() : modelAt(alias, at);
      // A past moment no first-hand reading covers says so instead of guessing.
      const unknown = !now && !model, text = unknown ? t("模型未记录") : model;
      label.hidden = !text;
      label.classList.toggle("seat-model-unknown", unknown);
      if (label.textContent !== text) label.textContent = text;
      label.title = unknown ? t("这一刻没有这个会话自己的客户端报告过模型") : model ? t("模型：{0}", model) : "";
    });
  }

  // Everything that depends on the moment the replay points at.
  function drawMoment() {
    const live = view.cursor >= view.events.length;
    const held = live ? liveHoldings() : holdings(view.cursor);
    // Today's owner of an old task may not have been in the team yet at this moment.
    held.forEach((entry, id) => { if (!presentAt(entry.at, view.cursor)) held.delete(id); });
    drawPresence();
    drawTags(held);
    drawMoods(held, live);
    drawCommons(commonsAt(view.cursor));
    drawModels(live);
    $(".transport-scrub").value = String(view.cursor);
    $$(".tick").forEach((tick, position) => tick.classList.toggle("tick-past", position < view.cursor));
    $(".stage").classList.toggle("stage-past", !live);
  }

  // The caption names what happened. When the page holds the record itself the caption opens
  // it, and a message's own first line follows.
  function caption(text, when, event) {
    const box = $(".transport-caption");
    if (!text) {
      box.innerHTML = `<span class="caption-idle">${view.events.length
        ? esc(t("最近 {0} 次来往，最后一次在 {1}。", view.events.filter(isExchange).length, clock(view.events.at(-1).at)))
        : esc(t("这个团队还没有可以重播的交流。"))}</span>`;
      return;
    }
    const record = event ? recordOf(event) : null, words = event ? firstLine(event) : "";
    box.innerHTML = `${when ? `<time>${esc(when)}</time>` : ""}${record
      ? `<button type="button" class="caption-open" data-detail="${record.detail}" data-id="${esc(record.id)}" title="${esc(t("打开这条记录"))}">${esc(text)}</button>`
      : `<span>${esc(text)}</span>`}${words ? `<span class="caption-words">${esc(t("「{0}」", words))}</span>` : ""}`;
  }

  // Pointing at a session shows who it talks to, and how often.
  function paintLight() {
    const mat = $(".mat");
    if (!mat) return;
    const alias = view.lit;
    const peers = new Set();
    $$(".arc-group").forEach((group) => {
      const on = Boolean(alias) && (group.dataset.from === alias || group.dataset.to === alias);
      group.classList.toggle("arc-lit", on);
      if (on) { peers.add(group.dataset.from); peers.add(group.dataset.to); }
    });
    mat.classList.toggle("mat-lit", Boolean(alias) && peers.size > 0);
    $$(".seat").forEach((seat) => seat.classList.toggle("seat-peer", seat.dataset.seat === alias || peers.has(seat.dataset.seat)));
  }

  function light(alias) {
    if (view.lit === alias || view.gesture?.type === "seat") return;
    view.lit = alias;
    paintLight();
  }

  // Decisions the team has not settled, as the record stands now. They open like any record.
  function drawWaiting() {
    const box = $(".waiting");
    if (!box) return;
    const open = (view.item.decisions || []).filter((entry) => entry.state === "proposed" || entry.state === "disputed");
    const counts = view.item.decision_counts || {};
    const total = Math.max(open.length, (counts.proposed || 0) + (counts.disputed || 0));
    const sign = `${total}\n${open.map((entry) => `${entry.id} ${entry.state} ${entry.title}`).join("\n")}`;
    if (box.dataset.sign === sign) return;
    box.dataset.sign = sign;
    box.innerHTML = open.slice(0, 2).map((entry) => `<button type="button" class="pending" data-detail="decision" data-id="${esc(entry.id)}" data-state="${esc(entry.state)}" title="${esc(entry.title || "")}"><span class="pending-state">${esc(entry.state === "disputed" ? t("有异议") : t("等待回应"))}</span><span class="pending-title">${esc(short(entry.title || "", 26))}</span></button>`).join("")
      + (total > 2 ? `<span class="pending-more">${esc(t("还有 {0} 项", total - 2))}</span>` : "");
  }

  function quiet() {
    clearTimeout(view.hush);
    $(".bubbles")?.replaceChildren();
  }

  // A message's first line appears beside the card that sent it, for a moment.
  function say(event) {
    const box = $(".bubbles");
    if (!box) return;
    clearTimeout(view.hush);
    box.replaceChildren();
    const words = event.target_type === "model" ? t("换成 {0}", short(event.model, 48)) : firstLine(event);
    const seat = event.actor ? placeOf(event.actor) : null;
    if (!words || !seat) return;
    const node = document.createElement("span");
    node.className = "bubble";
    node.textContent = words;
    // The bubble starts beside the mascot and rests above the model label, which sits at the same place.
    node.style.transform = `translate(${Math.round(seat.x - SEAT.w / 2 + 62)}px, ${Math.round(seat.y - SEAT.h / 2 - 26)}px) translateY(-100%)`;
    box.append(node);
    view.hush = setTimeout(() => node.remove(), 3200);
  }

  // The switch mirrors the toolbar's refresh control. It never refreshes anything itself.
  function syncAuto() {
    const button = $('[data-stage-action="auto"]');
    if (!button) return;
    const select = document.querySelector("#refresh-interval");
    const seconds = Number(select?.value) || 0;
    button.hidden = !select || !select.getClientRects().length;
    button.setAttribute("aria-pressed", String(seconds > 0));
    button.textContent = seconds > 0 ? t("自动刷新 · {0} 秒", seconds) : t("自动刷新");
  }

  function redraw() {
    drawSeats();
    drawArcs();
    drawTicks();
    drawMoment();
    drawWaiting();
  }

  // ---- Motion ---------------------------------------------------------------------------

  const pulseTimers = new Map();
  function pulse(alias, name) {
    const seat = $(`.seat[data-seat="${CSS.escape(alias || "")}"]`);
    if (!seat || calm.matches) return;
    const key = `${alias}\u0000${name}`;
    clearTimeout(pulseTimers.get(key));
    seat.classList.remove(name);
    void seat.offsetWidth;
    seat.classList.add(name);
    pulseTimers.set(key, setTimeout(() => {
      seat.classList.remove(name);
      pulseTimers.delete(key);
    }, name === "seat-speaking" ? 950 : 650));
  }

  // Something travels along a line: a spark for a message, a tag for a task, a ring for a
  // decision. It leaves a bright trail that fades once it lands.
  function fly(hop) {
    if (!placeOf(hop.from) || !placeOf(hop.to) || hop.from === hop.to || calm.matches) return;
    const path = svg("path", { d: arc(hop.from, hop.to).d, class: `flight-path flight-${hop.type}` });
    const head = svg("g", { class: `flight-head flight-${hop.type}` });
    head.append(hop.type === "task" ? svg("rect", { x: -8, y: -5.5, width: 16, height: 11, rx: 2 }) : svg("circle", { r: hop.type === "message" ? 5 : 6.5 }));
    $(".flights").append(path, head);
    const length = path.getTotalLength();
    path.style.strokeDasharray = `${length}`;
    path.style.strokeDashoffset = `${length}`;
    const duration = 860 / view.speed;
    const started = performance.now();
    const step = (now) => {
      const progress = Math.min(1, (now - started) / duration);
      const eased = progress < 0.5 ? 2 * progress * progress : 1 - Math.pow(-2 * progress + 2, 2) / 2;
      const point = path.getPointAtLength(length * eased);
      head.setAttribute("transform", `translate(${point.x.toFixed(1)} ${point.y.toFixed(1)})`);
      path.style.strokeDashoffset = `${length * (1 - eased)}`;
      if (progress < 1 && path.isConnected) { requestAnimationFrame(step); return; }
      path.classList.add("flight-done");
      head.remove();
      setTimeout(() => path.remove(), 900);
      if (hop.to) pulse(hop.to, "seat-receiving");
      else {
        const commons = $(".commons");
        commons?.classList.add("commons-lit");
        setTimeout(() => commons?.classList.remove("commons-lit"), 700);
      }
    };
    requestAnimationFrame(step);
  }

  // At rest a faint spark runs along a line now and then; busier lines more often. Lines used
  // in the last hours come first. A team that has gone quiet still stirs, more slowly.
  function whisper(slow = false) {
    clearTimeout(view.whisper);
    view.whisper = setTimeout(() => {
      if (!view.root?.isConnected || !$(".stage")) return;
      const quiet = !view.playing && !view.queue.length && !view.gesture && !view.root.hidden && !document.hidden
        && !calm.matches && view.cursor >= view.events.length && !$(".stage-dealing");
      const drawn = quiet ? $$(".arc-group:not(.arc-absent)") : [];
      const warm = drawn.filter((group) => group.querySelector(".arc-fresh, .arc-recent"));
      const lines = warm.length ? warm : drawn;
      const pool = lines.flatMap((group) => Array(Number(group.dataset.weight) || 1).fill(group));
      const group = pool[Math.floor(Math.random() * pool.length)];
      if (group) {
        const path = group.querySelector(".arc");
        const dot = svg("circle", { r: 3.4, class: `ghost ghost-${group.dataset.type}` });
        $(".flights").append(dot);
        const length = path.getTotalLength(), started = performance.now();
        const step = (now) => {
          const progress = Math.min(1, (now - started) / 1500);
          if (progress >= 1 || !path.isConnected || !dot.isConnected) { dot.remove(); return; }
          const point = path.getPointAtLength(length * progress);
          dot.setAttribute("cx", point.x.toFixed(1));
          dot.setAttribute("cy", point.y.toFixed(1));
          dot.style.opacity = Math.sin(Math.PI * progress).toFixed(2);
          requestAnimationFrame(step);
        };
        requestAnimationFrame(step);
      }
      whisper(quiet && !warm.length);
    }, slow ? 2600 + Math.random() * 3000 : 900 + Math.random() * 1900);
  }

  function showEvent(index) {
    const event = view.events[index];
    if (!event) return;
    attend(event);
    pulse(event.actor, "seat-speaking");
    hops(event, view.roles).filter((hop) => presentAt(hop.from, index + 1) && presentAt(hop.to, index + 1)).forEach(fly);
    view.cursor = index + 1;
    drawMoment();
    caption(sentence(event, view.roles), clock(event.at), event);
    say(event);
    if (event.target_type === "member") pulse(event.member, "seat-arriving");
    if (event.target_type === "model") pulse(event.member, "seat-switching");
  }

  function stop(finished = false) {
    clearTimeout(view.timer);
    view.opening = false;
    const wasPlaying = view.playing;
    view.playing = false;
    view.queue.length = 0;
    if (!view.root?.isConnected || !$(".stage")) return;
    const button = $('[data-stage-action="play"]');
    button.setAttribute("aria-pressed", "false");
    button.innerHTML = `${icons.play}<span>${t("重播交流")}</span>`;
    $(".stage").classList.remove("stage-replaying");
    $(".transport-caption").setAttribute("aria-live", "polite");
    // A replay that ran to its end leaves the last speaker's words up; a pause clears them.
    if (!finished) quiet();
    if (finished) {
      view.cursor = view.events.length;
      drawMoment();
      markSeen();
      view.pending = null;
      view.timer = setTimeout(() => { if (!view.playing && $(".transport-caption")) caption(""); }, 2800);
    }
    if (wasPlaying && view.follow) fit(700);
  }

  // A replay runs from `from` to the present. With `assemble` it first shows the team
  // forming: every earlier arrival in order (those at or after `after`), then on to `from`.
  function play(from, assemble = false, after = 0) {
    if (!view.events.length) return;
    clearTimeout(view.timer);
    view.opening = false;
    view.queue.length = 0;
    view.playing = true;
    const start = clamp(from, 0, view.events.length - 1);
    const arrivals = assemble ? [...view.joins.values()].filter((index) => index >= after && index < start).sort((a, b) => a - b) : [];
    view.pending = arrivals.length ? start : null;
    view.cursor = arrivals.length ? arrivals[0] : start;
    $(".stage").classList.add("stage-replaying");
    $(".transport-caption").setAttribute("aria-live", "off");
    const button = $('[data-stage-action="play"]');
    button.setAttribute("aria-pressed", "true");
    button.innerHTML = `${icons.pause}<span>${t("暂停重播")}</span>`;
    drawMoment();
    const next = () => {
      if (!view.playing || !view.root?.isConnected) return;
      if (arrivals.length) {
        showEvent(arrivals.shift());
        view.timer = setTimeout(next, calm.matches ? 600 : 1000 / view.speed);
        return;
      }
      if (view.pending !== null) { view.cursor = view.pending; view.pending = null; drawMoment(); }
      if (view.cursor >= view.events.length) { stop(true); return; }
      showEvent(view.cursor);
      view.timer = setTimeout(next, calm.matches ? 600 : 1200 / view.speed);
    };
    next();
  }

  // Exchanges that arrive with a refresh are acted out once, in order.
  function announce(fresh) {
    if (!fresh.length || view.playing) return;
    const idle = !view.queue.length;
    view.queue.push(...fresh.slice(-12));
    if (!idle) return;
    const next = () => {
      const index = view.queue.shift();
      if (index === undefined || view.playing || !view.root?.isConnected) return;
      showEvent(index);
      if (!view.queue.length) markSeen();
      view.timer = view.queue.length
        ? setTimeout(next, 950)
        : setTimeout(() => { if (!view.playing && $(".transport-caption")) caption(""); }, 3200);
    };
    next();
  }

  // The opening moment: the cards are dealt out from the middle, then the lines appear.
  function deal(fromMiddle) {
    const stage = $(".stage");
    const seats = $$(".seat");
    const place = () => seats.forEach((seat) => moveTo(seat, placeOf(seat.dataset.seat), SEAT));
    if (calm.matches) { place(); return; }
    if (fromMiddle) {
      stage.classList.add("stage-undealt");
      seats.forEach((seat) => moveTo(seat, { x: 0, y: 0 }, SEAT));
      void stage.offsetWidth;
    }
    stage.classList.add("stage-dealing");
    seats.forEach((seat, index) => { seat.style.transitionDelay = `${index * 70}ms`; });
    place();
    stage.classList.remove("stage-undealt");
    setTimeout(() => {
      stage.classList.remove("stage-dealing");
      seats.forEach((seat) => { seat.style.transitionDelay = ""; });
    }, 820 + seats.length * 70);
  }

  // ---- Hands on: the camera, the cards, the timeline -------------------------------------

  function settle(alias) {
    const seat = $(`.seat[data-seat="${CSS.escape(alias)}"]`);
    if (seat) moveTo(seat, placeOf(alias), SEAT);
    quiet();
    drawArcs();
    drawTags(view.cursor >= view.events.length ? liveHoldings() : holdings(view.cursor));
  }

  const within = (event) => {
    const rect = $(".mat").getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  };

  // One finger or the mouse pans; two fingers pinch.
  function grip() {
    cancelAnimationFrame(view.camFrame);
    const points = [...view.pointers.values()];
    if (points.length >= 2) {
      const [a, b] = points;
      view.gesture = { type: "pinch", from: { ...view.cam }, span: Math.hypot(a.x - b.x, a.y - b.y) || 1, mid: { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }, moved: true };
    } else if (points.length === 1) {
      view.gesture = { type: "pan", from: { ...view.cam }, x: points[0].x, y: points[0].y, moved: false };
    } else view.gesture = null;
  }

  function pointerDown(event) {
    if (event.button !== 0 || !event.target.closest(".mat") || event.target.closest(".mat-chrome")) return;
    const seat = event.target.closest(".seat");
    if (seat) {
      view.gesture = { type: "seat", id: event.pointerId, seat, alias: seat.dataset.seat, x: event.clientX, y: event.clientY, from: { ...placeOf(seat.dataset.seat) }, moved: false };
      return;
    }
    if (event.target.closest(".tag, .commons, .pending")) return;
    view.pointers.set(event.pointerId, within(event));
    $(".mat").setPointerCapture(event.pointerId);
    grip();
  }

  function pointerMove(event) {
    const gesture = view.gesture;
    if (!gesture) return;
    if (gesture.type === "seat") {
      if (event.pointerId !== gesture.id) return;
      const dx = event.clientX - gesture.x, dy = event.clientY - gesture.y;
      if (!gesture.moved && Math.hypot(dx, dy) < 5) return;
      if (!gesture.moved) {
        gesture.moved = true;
        gesture.seat.setPointerCapture(gesture.id);
        gesture.seat.classList.add("seat-lifted");
        $(".stage").classList.remove("stage-dealing");
        $(".mat").classList.add("mat-arranging", "mat-steered");
      }
      view.places.set(gesture.alias, reach({ x: gesture.from.x + dx / view.cam.k, y: gesture.from.y + dy / view.cam.k }));
      if (!gesture.frame) gesture.frame = requestAnimationFrame(() => { gesture.frame = 0; settle(gesture.alias); });
      return;
    }
    if (!view.pointers.has(event.pointerId)) return;
    const point = within(event);
    view.pointers.set(event.pointerId, point);
    if (gesture.type === "pan") {
      const dx = point.x - gesture.x, dy = point.y - gesture.y;
      if (!gesture.moved && Math.hypot(dx, dy) < 4) return;
      if (!gesture.moved) { gesture.moved = true; $(".mat").classList.add("mat-panning"); steered(); }
      view.cam = tether({ k: gesture.from.k, x: gesture.from.x + dx, y: gesture.from.y + dy });
    } else {
      const [a, b] = [...view.pointers.values()];
      const k = clamp(gesture.from.k * (Math.hypot(a.x - b.x, a.y - b.y) || 1) / gesture.span, ZOOM.min, ZOOM.max);
      const ratio = k / gesture.from.k, mid = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
      view.cam = tether({ k, x: mid.x - (gesture.mid.x - gesture.from.x) * ratio, y: mid.y - (gesture.mid.y - gesture.from.y) * ratio });
      steered();
    }
    applyCamera();
  }

  function pointerUp(event) {
    const gesture = view.gesture;
    if (gesture?.type === "seat") {
      if (event.pointerId !== gesture.id) return;
      view.gesture = null;
      if (!gesture.moved) return;
      const place = placeOf(gesture.alias);
      view.places.set(gesture.alias, reach({ x: Math.round(place.x / GRID) * GRID, y: Math.round(place.y / GRID) * GRID }));
      gesture.seat.classList.remove("seat-lifted");
      $(".mat").classList.remove("mat-arranging");
      settle(gesture.alias);
      savePlaces();
      if (view.resting) fit(360);
      // The release ends an arrangement; it is not a request to open the session's details.
      const swallow = (click) => { click.stopPropagation(); click.preventDefault(); };
      gesture.seat.addEventListener("click", swallow, { capture: true, once: true });
      setTimeout(() => gesture.seat.removeEventListener("click", swallow, { capture: true }), 0);
      return;
    }
    if (!view.pointers.delete(event.pointerId)) return;
    $(".mat")?.classList.remove("mat-panning");
    grip();
  }

  function wheel(event) {
    if (!event.target.closest?.(".mat") || event.target.closest(".mat-chrome")) return;
    event.preventDefault();
    const delta = event.deltaMode === 1 ? event.deltaY * 16 : event.deltaY;
    zoomAt(within(event), Math.exp(-delta * (event.ctrlKey ? 0.01 : 0.0016)));
    steered();
  }

  function keyDown(event) {
    if (!event.target.closest?.(".mat") || event.target.closest(".mat-chrome") || event.altKey || event.ctrlKey || event.metaKey) return;
    const seat = event.target.closest(".seat");
    const size = matBox(), middle = { x: size.w / 2, y: size.h / 2 };
    const direction = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
    if (direction && seat && event.shiftKey) {
      const place = placeOf(seat.dataset.seat);
      view.places.set(seat.dataset.seat, reach({ x: place.x + direction[0] * GRID * 2, y: place.y + direction[1] * GRID * 2 }));
      settle(seat.dataset.seat);
      savePlaces();
    } else if (direction) {
      glide(tether({ k: view.cam.k, x: view.cam.x - direction[0] * 96, y: view.cam.y - direction[1] * 96 }), 140);
      steered();
    } else if (event.key === "+" || event.key === "=") { zoomAt(middle, 1.25, 180); steered(); }
    else if (event.key === "-" || event.key === "_") { zoomAt(middle, 0.8, 180); steered(); }
    else if (event.key === "0") fit();
    else return;
    event.preventDefault();
  }

  function fullScreen() {
    const stage = $(".stage");
    if (document.fullscreenElement) void document.exitFullscreen();
    else if (stage.requestFullscreen) stage.requestFullscreen().catch(() => {});
  }

  const replayFrom = () => (view.cursor >= view.events.length ? Math.max(0, view.events.length - 24) : view.cursor);

  // A replay from the present starts with the team forming. One paused during that opening
  // picks up where it stopped instead of running through everything in between.
  function resume() {
    if (view.pending !== null && view.cursor < view.pending) play(view.pending, true, view.cursor);
    else play(replayFrom(), view.cursor >= view.events.length);
  }

  function clicked(event) {
    // Opening a record pauses the replay, so the caption stays on what was opened.
    if (event.target.closest(".caption-open") && view.playing) stop();
    const action = event.target.closest("[data-stage-action]")?.dataset.stageAction;
    if (!action) return;
    if (action === "auto") {
      const select = document.querySelector("#refresh-interval");
      if (!select) return;
      select.value = Number(select.value) > 0 ? "0" : "10";
      select.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }
    const size = matBox(), middle = { x: size.w / 2, y: size.h / 2 };
    if (action === "play") {
      if (view.playing) stop();
      else resume();
    }
    if (action === "zoom-in") { zoomAt(middle, 1.25, 180); steered(); }
    if (action === "zoom-out") { zoomAt(middle, 0.8, 180); steered(); }
    if (action === "fit") fit();
    if (action === "full") fullScreen();
    if (action === "follow") {
      setFollow(!view.follow);
      if (view.follow && !view.playing) resume();
      else if (!view.follow) fit(600);
    }
    if (action === "tidy") {
      delete layouts[view.teamId];
      try { localStorage.setItem(layoutKey, JSON.stringify(layouts)); } catch { /* Nothing to forget. */ }
      loadPlaces();
      deal(false);
      drawArcs();
      drawMoment();
      fit();
    }
  }

  function changed(event) {
    if (event.target.matches('[data-stage-action="speed"]')) view.speed = Number(event.target.value) || 1;
  }

  function scrubbed(event) {
    if (!event.target.matches(".transport-scrub")) return;
    stop();
    view.pending = null;
    view.cursor = Number(event.target.value);
    drawMoment();
    if (view.cursor >= view.events.length) markSeen();
    const shown = view.events[view.cursor - 1];
    if (view.cursor >= view.events.length || !shown) caption("");
    else caption(sentence(shown, view.roles), clock(shown.at), shown);
  }

  function pointed(event) {
    const seat = event.target.closest?.(".seat");
    if (event.type === "pointerover" || event.type === "focusin") { if (seat) light(seat.dataset.seat); return; }
    if (seat && !seat.contains(event.relatedTarget)) light("");
  }

  function bind(panel) {
    panel.addEventListener("pointerdown", pointerDown);
    panel.addEventListener("pointermove", pointerMove);
    panel.addEventListener("pointerup", pointerUp);
    panel.addEventListener("pointercancel", pointerUp);
    panel.addEventListener("wheel", wheel, { passive: false });
    panel.addEventListener("keydown", keyDown);
    panel.addEventListener("click", clicked);
    panel.addEventListener("change", changed);
    panel.addEventListener("input", scrubbed);
    ["pointerover", "pointerout", "focusin", "focusout"].forEach((name) => panel.addEventListener(name, pointed));
  }

  // First sight of a team: frame it, deal the cards, then act out the latest exchanges.
  function open() {
    view.opening = false;
    caption("");
    if (!matBox().w) return;
    fit(0);
    deal(true);
    if (!view.events.length) return;
    const news = unseen();
    // Nothing new since the last visit: the field stays at rest.
    if (news && !news.count) { markSeen(); return; }
    if (news) caption(news.more ? t("上次来过之后有 {0} 次以上新的来往", news.count) : t("上次来过之后有 {0} 次新的来往", news.count));
    if (calm.matches) { markSeen(); return; }
    const from = Math.max(0, view.events.length - (news ? Math.min(news.count, 12) : 5));
    // A first visit opens on the team as it was formed; later members arrive in the replay.
    const first = news ? undefined : [...view.joins.values()].filter((index) => index < from).sort((a, b) => a - b)[0];
    // `pending` says where the opening is headed, so pressing play before it starts continues it.
    if (first !== undefined) { view.cursor = first; view.pending = from; drawMoment(); }
    view.opening = true;
    view.timer = setTimeout(() => { view.opening = false; if (!view.playing && view.root?.isConnected && !view.root.hidden && $(".stage")) play(from, !news); }, news ? 1800 : 1100);
  }

  function resized() {
    if (!view.root?.isConnected || !view.item || !matBox().w) return;
    if (!view.framed) open();
    else if (view.resting) fit(0);
    else { view.cam = tether(view.cam); applyCamera(); }
  }

  let bound = null;
  document.addEventListener("change", (event) => { if (event.target?.id === "refresh-interval") syncAuto(); });
  document.addEventListener("fullscreenchange", () => {
    const button = $('[data-stage-action="full"]');
    if (!button) return;
    const on = Boolean(document.fullscreenElement);
    button.setAttribute("aria-pressed", String(on));
    button.setAttribute("aria-label", on ? t("退出全屏") : t("全屏"));
    button.title = on ? t("退出全屏") : t("全屏");
    setTimeout(resized, 80);
  });

  function render(item, panel) {
    const mounted = bound === panel && panel.querySelector(".stage")?.dataset.stageTeam === item.id;
    if (!mounted) {
      stop();
      if (bound !== panel) { bind(panel); bound = panel; }
      view.root = panel;
      view.teamId = item.id;
      view.item = item;
      panel.innerHTML = shell(item);
      Object.assign(view, { seen: new Set(), places: new Map(), pointers: new Map(), reserve: new Map(), gesture: null, lit: "", framed: false, resting: true, follow: false, cursor: 0, joins: new Map(), pending: null });
    }
    if (view.gesture?.moved) return;
    view.item = item;
    const before = view.events.length;
    const roster = new Set(item.members.map((member) => member.id));
    view.events = (item.workflow?.events || []).filter((event) => event && event.actor && ((event.target_type !== "member" && event.target_type !== "model") || roster.has(event.member)));
    view.joins = new Map();
    view.events.forEach((event, index) => { if (event.target_type === "member") view.joins.set(event.member, index); });
    view.roles = taskRoles(item, view.events);
    const fresh = [];
    view.events.forEach((event, index) => {
      if (view.seen.has(event.id)) return;
      if (mounted) fresh.push(index);
      view.seen.add(event.id);
    });
    if (!mounted || item.members.some((member) => !view.places.has(member.id))) loadPlaces();
    const wasLive = !mounted || view.cursor >= before;
    if (!view.playing && wasLive) view.cursor = view.events.length - fresh.length;
    redraw();
    if (!view.framed) open();
    else if (fresh.length && wasLive) announce(fresh);
    syncAuto();
    whisper();
  }

  return {
    render, resized,
    rest: () => {
      clearTimeout(view.whisper);
      quiet();
      if (view.playing || view.queue.length) stop();
      else if (view.opening) {
        // The reader left before the opening replay began. Nothing was shown, so nothing is
        // marked as seen, and the opening starts again when they come back.
        clearTimeout(view.timer);
        view.opening = false;
        view.pending = null;
        view.framed = false;
        view.cursor = view.events.length;
      }
    },
    busy: () => view.playing || Boolean(view.gesture?.moved) || view.queue.length > 0,
  };
};
