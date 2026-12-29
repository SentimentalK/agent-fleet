"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const appModulePath = path.join(__dirname, "app.js");
const {
  pickDefaultMobileStatus,
  signatureOf,
} = require(appModulePath);

test("planned opens first when needs_you is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 3 }, undefined, false), "planned");
});

test("in_progress wins over waiting", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, in_progress: 2, waiting: 5 }, null, false), "in_progress");
});

test("waiting precedes planned", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, waiting: 5, planned: 9 }, "", false), "waiting");
});

test("needs_you wins when it has items", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 2, planned: 30 }, undefined, false), "needs_you");
});

test("empty board falls back to needs_you", () => {
  assert.equal(
    pickDefaultMobileStatus({ needs_you: 0, in_progress: 0, waiting: 0, planned: 0, done: 0 }, undefined, false),
    "needs_you",
  );
});

test("stored explicit tab wins even when its column is empty", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 0 }, "done", true), "done");
});

test("legacy payload without explicit marker does not pin its stored status", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30, done: 3 }, "needs_you", undefined), "planned");
});

test("legacy payload with explicit false does not pin its stored status", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 30 }, "needs_you", false), "planned");
});

test("explicit tab outside the status order falls back to the first non-empty column", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, waiting: 4, planned: 30 }, "bogus", true), "waiting");
});

test("explicit unknown tab on an empty board still leaves an active tab", () => {
  assert.equal(pickDefaultMobileStatus({ needs_you: 0, planned: 0 }, "bogus", true), "needs_you");
});

test("content signature ignores server clock and age fields", () => {
  const a = {
    generated_at_utc: "2026-12-28T10:00:00Z",
    hosts: [{ host_id: "workstation-a", age_seconds: 5, online_state: "online" }],
    items: [{ title: "Same" }],
  };
  const b = {
    generated_at_utc: "2026-12-28T10:05:00Z",
    hosts: [{ host_id: "workstation-a", age_seconds: 305, online_state: "online" }],
    items: [{ title: "Same" }],
  };
  const changed = {
    ...b,
    items: [{ title: "Changed" }],
  };
  assert.equal(signatureOf(a), signatureOf(b));
  assert.notEqual(signatureOf(a), signatureOf(changed));
});

/* ---------- minimal DOM harness for SPA refresh behavior ---------- */

class FakeClassList {
  constructor(el) {
    this.el = el;
    this.tokens = new Set();
  }

  _replace(value) {
    this.tokens = new Set(String(value || "").split(/\s+/).filter(Boolean));
  }

  _string() {
    return Array.from(this.tokens).join(" ");
  }

  add(...names) {
    for (const name of names) if (name) this.tokens.add(String(name));
    this.el._className = this._string();
  }

  remove(...names) {
    for (const name of names) this.tokens.delete(String(name));
    this.el._className = this._string();
  }

  contains(name) {
    return this.tokens.has(String(name));
  }

  toggle(name, force) {
    const token = String(name);
    const on = force === undefined ? !this.tokens.has(token) : Boolean(force);
    if (on) this.tokens.add(token);
    else this.tokens.delete(token);
    this.el._className = this._string();
    return on;
  }
}

class FakeText {
  constructor(text) {
    this.nodeType = 3;
    this._text = String(text);
    this.parentNode = null;
  }

  get textContent() {
    return this._text;
  }

  set textContent(value) {
    this._text = String(value);
  }
}

class FakeElement {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc;
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = {};
    this.dataset = {};
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    this.selected = false;
    this.checked = false;
    this.open = false;
    this.value = "";
    this.scrollTop = 0;
    this.href = "";
    this.src = "";
    this.alt = "";
    this._className = "";
    this.classList = new FakeClassList(this);
  }

  get id() {
    return this.attributes.id || "";
  }

  set id(value) {
    this.attributes.id = String(value);
    if (this.ownerDocument) this.ownerDocument._byId.set(this.attributes.id, this);
  }

  get className() {
    return this._className;
  }

  set className(value) {
    this._className = String(value || "");
    this.classList._replace(value);
  }

  get firstChild() {
    return this.childNodes[0] || null;
  }

  get textContent() {
    if (!this.childNodes.length) return "";
    return this.childNodes.map((child) => child.textContent || "").join("");
  }

  set textContent(value) {
    this.childNodes = [];
    const text = value === undefined || value === null ? "" : String(value);
    if (text !== "") {
      const node = new FakeText(text);
      node.parentNode = this;
      this.childNodes.push(node);
    }
  }

  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.childNodes.push(child);
    if (child.id && this.ownerDocument) this.ownerDocument._byId.set(child.id, child);
    return child;
  }

  removeChild(child) {
    const index = this.childNodes.indexOf(child);
    if (index >= 0) {
      this.childNodes.splice(index, 1);
      child.parentNode = null;
    }
    return child;
  }

  setAttribute(name, value) {
    const key = String(name);
    this.attributes[key] = String(value);
    if (key === "open") this.open = true;
    if (key === "id") this.ownerDocument._byId.set(String(value), this);
  }

  getAttribute(name) {
    const key = String(name);
    return Object.prototype.hasOwnProperty.call(this.attributes, key) ? this.attributes[key] : null;
  }

  removeAttribute(name) {
    const key = String(name);
    delete this.attributes[key];
    if (key === "open") this.open = false;
    if (key === "src") this.src = "";
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this.attributes, String(name));
  }

  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }

  removeEventListener(type, fn) {
    const list = this.listeners[type] || [];
    const index = list.indexOf(fn);
    if (index >= 0) list.splice(index, 1);
  }

  dispatch(type, extra) {
    const event = Object.assign(
      {
        type,
        target: this,
        currentTarget: this,
        preventDefault() {},
        stopPropagation() {},
      },
      extra || {},
    );
    for (const fn of (this.listeners[type] || []).slice()) fn.call(this, event);
  }

  click() {
    this.dispatch("click", { button: 0 });
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  querySelectorAll(selector) {
    return this.ownerDocument._queryAll(this, selector, false);
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function matchesSelector(el, selector) {
  if (!(el instanceof FakeElement)) return false;
  let rest = String(selector || "").trim();
  const tag = /^[A-Za-z][A-Za-z0-9-]*/.exec(rest);
  if (tag) {
    if (el.tagName !== tag[0].toUpperCase()) return false;
    rest = rest.slice(tag[0].length);
  }
  while (rest.length) {
    let match = /^\.([A-Za-z0-9_-]+)/.exec(rest);
    if (match) {
      if (!el.classList.contains(match[1])) return false;
      rest = rest.slice(match[0].length);
      continue;
    }
    match = /^\[([A-Za-z0-9_-]+)(?:="([^"]*)")?\]/.exec(rest);
    if (match) {
      const attr = match[1];
      if (attr.indexOf("data-") === 0) {
        const key = attr.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        if (!Object.prototype.hasOwnProperty.call(el.dataset, key)) return false;
        if (match[2] !== undefined && String(el.dataset[key]) !== match[2]) return false;
      } else if (match[2] !== undefined) {
        if (el.getAttribute(attr) !== match[2]) return false;
      } else if (!el.hasAttribute(attr)) {
        return false;
      }
      rest = rest.slice(match[0].length);
      continue;
    }
    return false;
  }
  return true;
}

class FakeDocument {
  constructor() {
    this.title = "";
    this.hidden = false;
    this.visibilityState = "visible";
    this.listeners = {};
    this.activeElement = null;
    this._byId = new Map();
    this.body = new FakeElement("body", this);
    this.documentElement = new FakeElement("html", this);
    this.documentElement.appendChild(this.body);
  }

  createElement(tag) {
    return new FakeElement(tag, this);
  }

  createTextNode(text) {
    return new FakeText(text);
  }

  getElementById(id) {
    return this._byId.get(String(id)) || null;
  }

  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }

  removeEventListener(type, fn) {
    const list = this.listeners[type] || [];
    const index = list.indexOf(fn);
    if (index >= 0) list.splice(index, 1);
  }

  _walk(node, visit) {
    for (const child of node.childNodes) {
      if (child instanceof FakeElement) {
        visit(child);
        this._walk(child, visit);
      }
    }
  }

  _queryAll(root, selector, includeRoot) {
    const out = [];
    if (includeRoot && root instanceof FakeElement && matchesSelector(root, selector)) out.push(root);
    this._walk(root, (el) => {
      if (matchesSelector(el, selector)) out.push(el);
    });
    return out;
  }

  querySelectorAll(selector) {
    return this._queryAll(this.body, selector, false);
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

class FakeWindow {
  constructor(doc) {
    this.document = doc;
    this.location = {
      origin: "http://localhost",
      pathname: "/",
      search: "",
      hash: "",
      assign(target) {
        this.assigned = target;
      },
    };
    this.history = {
      pushState: (state, title, url) => this._applyUrl(url),
      replaceState: (state, title, url) => this._applyUrl(url),
    };
    this.listeners = {};
    this.intervals = new Map();
    this.timeouts = [];
    this.rafQueue = [];
    this.scrollY = 0;
    this.scrollCalls = [];
    this._timerId = 0;
    this.sessionStorage = {
      _data: {},
      getItem(key) {
        return Object.prototype.hasOwnProperty.call(this._data, key) ? this._data[key] : null;
      },
      setItem(key, value) {
        this._data[key] = String(value);
      },
      removeItem(key) {
        delete this._data[key];
      },
    };
  }

  _applyUrl(url) {
    if (!url) return;
    let rest = String(url);
    const hashIndex = rest.indexOf("#");
    if (hashIndex >= 0) {
      this.location.hash = rest.slice(hashIndex);
      rest = rest.slice(0, hashIndex);
    }
    if (rest) {
      const queryIndex = rest.indexOf("?");
      this.location.search = queryIndex >= 0 ? rest.slice(queryIndex) : "";
      this.location.pathname = queryIndex >= 0 ? rest.slice(0, queryIndex) : rest;
    }
  }

  scrollTo(x, y) {
    this.scrollCalls.push([x, y]);
    this.scrollY = y;
  }

  requestAnimationFrame(fn) {
    this.rafQueue.push(fn);
    return this.rafQueue.length;
  }

  setTimeout(fn, ms) {
    this._timerId += 1;
    this.timeouts.push({ id: this._timerId, fn, ms });
    return this._timerId;
  }

  clearTimeout() {}

  setInterval(fn, ms) {
    this._timerId += 1;
    this.intervals.set(this._timerId, fn);
    this.intervalMs = ms;
    return this._timerId;
  }

  clearInterval(id) {
    this.intervals.delete(id);
  }

  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }

  removeEventListener(type, fn) {
    const list = this.listeners[type] || [];
    const index = list.indexOf(fn);
    if (index >= 0) list.splice(index, 1);
  }

  fireInterval() {
    for (const fn of Array.from(this.intervals.values())) fn();
  }
}

const HARNESS_IDS = [
  ["site-title", "h1"],
  ["host-summary", "span"],
  ["refresh-status", "span"],
  ["grafana-link", "a"],
  ["signout", "button"],
  ["refresh", "button"],
  ["view-board", "section"],
  ["view-item", "section"],
  ["view-radar", "section"],
  ["host-strip", "div"],
  ["search", "input"],
  ["project-filters", "div"],
  ["show-canceled", "input"],
  ["canceled-count", "span"],
  ["mobile-status", "div"],
  ["board-columns", "div"],
  ["board-empty", "div"],
  ["item-root", "div"],
  ["radar-week", "select"],
  ["radar-generated", "span"],
  ["radar-fx", "span"],
  ["radar-verified", "span"],
  ["radar-decision", "div"],
  ["radar-tiers", "div"],
  ["radar-privacy", "select"],
  ["radar-search", "input"],
  ["radar-table-wrap", "div"],
  ["radar-changes", "ul"],
  ["radar-sources", "div"],
  ["lightbox", "div"],
  ["lightbox-close", "button"],
  ["lightbox-prev", "button"],
  ["lightbox-image", "img"],
  ["lightbox-next", "button"],
  ["lightbox-caption", "p"],
  ["toast", "div"],
];

const HIDDEN_BY_DEFAULT = new Set([
  "grafana-link",
  "signout",
  "refresh-status",
  "view-item",
  "view-radar",
  "board-empty",
  "radar-verified",
  "lightbox",
  "toast",
]);

function setupDocument() {
  const doc = new FakeDocument();
  for (const [id, tag] of HARNESS_IDS) {
    const el = doc.createElement(tag);
    el.id = id;
    if (HIDDEN_BY_DEFAULT.has(id)) el.hidden = true;
    doc.body.appendChild(el);
  }
  for (const tab of ["board", "radar"]) {
    const btn = doc.createElement("button");
    btn.className = "tab" + (tab === "board" ? " is-active" : "");
    btn.dataset.tab = tab;
    doc.body.appendChild(btn);
  }
  return doc;
}

function httpResponse(payload, status) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

async function createHarness(options) {
  const doc = setupDocument();
  const win = new FakeWindow(doc);
  if (options && options.pathname) win.location.pathname = options.pathname;
  if (options && options.search) win.location.search = options.search;
  const routes = Object.assign({}, (options && options.routes) || {});
  const calls = [];

  const fetchImpl = async (url) => {
    const pathname = String(url);
    calls.push(pathname);
    const handler = routes[pathname];
    if (!handler) {
      return httpResponse({ error: { code: "not_found", message: "not found" } }, 404);
    }
    const value = await (typeof handler === "function" ? handler(pathname) : handler);
    if (value && value.__httpError) {
      return httpResponse(
        { error: { code: value.__httpError.code || "error", message: value.__httpError.message || "error" } },
        value.__httpError.status || 500,
      );
    }
    return httpResponse(value, 200);
  };

  const previous = {
    document: global.document,
    window: global.window,
    history: global.history,
    fetch: global.fetch,
  };
  global.document = doc;
  global.window = win;
  global.history = win.history;
  global.fetch = fetchImpl;

  delete require.cache[require.resolve(appModulePath)];
  const app = require(appModulePath);

  return {
    doc,
    win,
    app,
    routes,
    calls,
    restore() {
      global.document = previous.document;
      global.window = previous.window;
      global.history = previous.history;
      global.fetch = previous.fetch;
      delete require.cache[require.resolve(appModulePath)];
    },
  };
}

const HOST_ID = "workstation-a";

function configPayload() {
  return {
    site_title: "Fleet Board",
    grafana_url: "",
    version: "test",
    host_count: 1,
    online_host_count: 1,
    latest_radar_week: "",
    offline_threshold_seconds: 600,
    ui_auth_enabled: true,
  };
}

function boardItem(overrides) {
  return Object.assign(
    {
      card_key: HOST_ID + ":uid-1",
      host_id: HOST_ID,
      host_label: "Workstation A",
      host_online_state: "online",
      host_synced_at_utc: "2026-12-28T10:00:00Z",
      effective_activity_state: "idle",
      uid: "uid-1",
      number: 107,
      title: "Original board title",
      description: "Goal text",
      done_means: "Done means text",
      status: "in_progress",
      projects: ["fleet-ops"],
      question: null,
      wait_note: null,
      close_note: null,
      live_activity: { is_working: false, active_count: 0, active_workers: [], latest_summary: null },
      links: [
        {
          kind: "dispatch",
          ref: "dispatch:ctx_test",
          title: "Worker report",
          report_subject: "Worker report",
          report_body: "Worker report details",
          state: "settled",
          settled_at: "2026-12-28T09:55:00Z",
        },
      ],
      recent_comments: [],
      version: 1,
      created_at: "2026-12-28T09:00:00Z",
      updated_at: "2026-12-28T09:30:00Z",
      last_activity_at: "2026-12-28T09:30:00Z",
      closed_at: null,
    },
    overrides || {},
  );
}

function boardPayload(opts) {
  const o = opts || {};
  return {
    schema_version: 1,
    generated_at_utc: o.generatedAt || "2026-12-28T10:00:00Z",
    offline_threshold_seconds: 600,
    hosts: [
      {
        host_id: HOST_ID,
        host_label: "Workstation A",
        bot_name: "Bot",
        synced_at_utc: "2026-12-28T09:59:00Z",
        sync_interval_seconds: 120,
        age_seconds: o.ageSeconds === undefined ? 60 : o.ageSeconds,
        online_state: "online",
        active_workers_total: 0,
        counts: { needs_you: 0, in_progress: 1, waiting: 0, planned: 0, done: 0, canceled: 0, total: 1 },
      },
    ],
    counts: { needs_you: 0, in_progress: 1, waiting: 0, planned: 0, done: 0, canceled: 0, total: 1 },
    projects: ["fleet-ops"],
    items: [boardItem(o.itemOverrides)],
  };
}

function itemPayload(opts) {
  const o = opts || {};
  const item = boardItem(o.itemOverrides);
  return {
    schema_version: 1,
    generated_at_utc: o.generatedAt || "2026-12-28T10:00:00Z",
    detail_available: true,
    item,
    detail: {
      schema_version: 1,
      host_id: HOST_ID,
      uid: "uid-1",
      number: 107,
      version: 2,
      fetched_at_utc: "2026-12-28T09:55:00Z",
      delivery_report: {
        source: "comment",
        event_id: "e2",
        author_label: "Worker",
        at: "2026-12-28T09:50:00Z",
        body: o.reportBody || "Delivery report body",
        images: [],
      },
      references: [],
      media: [
        {
          sha256: "a".repeat(64),
          name: "evidence.png",
          mime: "image/png",
          bytes: 1234,
          available: true,
        },
      ],
      events: [
        {
          id: "e1",
          kind: "made",
          actor_kind: "orca",
          actor_label: "Orca",
          at: "2026-12-28T09:00:00Z",
          text: "Made",
        },
        {
          id: "e2",
          kind: "commented",
          actor_kind: "bot",
          actor_label: "Worker",
          at: "2026-12-28T09:50:00Z",
          text: o.commentBody || "Delivery report body",
        },
      ],
    },
  };
}

test("board background refresh skips unchanged renders and preserves scroll on change", async (t) => {
  const harness = await createHarness({
    pathname: "/",
    routes: {
      "/api/config": configPayload,
      "/api/board": boardPayload({ generatedAt: "t1", ageSeconds: 1 }),
    },
  });
  t.after(() => harness.restore());
  await harness.app.init();

  const doc = harness.doc;
  const win = harness.win;
  win.scrollY = 480;
  const boardColumns = doc.getElementById("board-columns");
  const firstColumn = boardColumns.firstChild;
  const columnBody = doc.querySelector('.column[data-status="in_progress"]').querySelector(".column-body");
  columnBody.scrollTop = 140;
  const card = columnBody.querySelector(".card");
  assert.ok(card, "initial board card rendered");
  assert.match(columnBody.textContent, /Original board title/);

  // Same data, changed server clock/age -> zero re-render.
  harness.routes["/api/board"] = boardPayload({ generatedAt: "t2", ageSeconds: 99 });
  await harness.app.refresh();
  assert.equal(boardColumns.firstChild, firstColumn, "unchanged board must not re-render columns");
  assert.equal(doc.querySelector('.column[data-status="in_progress"]').querySelector(".column-body"), columnBody);
  assert.equal(win.scrollY, 480);
  assert.equal(columnBody.scrollTop, 140);
  assert.match(doc.getElementById("refresh-status").textContent, /^Updated \d{2}:\d{2}$/);
  assert.equal(doc.getElementById("refresh-status").hidden, false);
  assert.equal(doc.body.textContent.includes("Loading"), false);

  // Changed board -> clean in-place update with scroll preserved.
  harness.app.state.filters.search = "";
  harness.routes["/api/board"] = boardPayload({
    generatedAt: "t3",
    ageSeconds: 100,
    itemOverrides: { title: "Updated board title" },
  });
  await harness.app.refresh();
  const newColumn = doc.querySelector('.column[data-status="in_progress"]');
  assert.notEqual(newColumn, firstColumn);
  const newBody = newColumn.querySelector(".column-body");
  assert.match(newBody.textContent, /Updated board title/);
  assert.equal(win.scrollY, 480, "window scroll preserved across board re-render");
  assert.equal(newBody.scrollTop, 140, "column scroll preserved across board re-render");
  assert.equal(doc.querySelector(".card-title").textContent, "Updated board title");
  assert.equal(doc.body.textContent.includes("Loading"), false);
});

test("scheduled refresh is skipped while the document is hidden", async (t) => {
  const harness = await createHarness({
    pathname: "/",
    routes: {
      "/api/config": configPayload,
      "/api/board": boardPayload(),
    },
  });
  t.after(() => harness.restore());
  await harness.app.init();
  const before = harness.calls.length;

  harness.doc.hidden = true;
  harness.doc.visibilityState = "hidden";
  harness.win.fireInterval();
  await settle();
  assert.equal(harness.calls.length, before, "hidden tab must not poll");

  harness.doc.hidden = false;
  harness.doc.visibilityState = "visible";
  harness.win.fireInterval();
  await settle();
  assert.ok(harness.calls.slice(before).includes("/api/board"));
});

test("item auto-refresh stays silent, preserves scroll/modal/state, and degrades to a stale badge", async (t) => {
  let deferred = null;
  let current = itemPayload({ itemOverrides: { title: "Original ticket title" } });
  const routes = {
    "/api/config": configPayload,
    ["/api/items/" + HOST_ID + "/107"]: () => (deferred ? deferred.promise : current),
  };
  const harness = await createHarness({
    pathname: "/item/" + HOST_ID + "/107",
    routes,
  });
  t.after(() => harness.restore());

  deferred = {};
  deferred.promise = new Promise((resolve) => {
    deferred.resolve = resolve;
  });
  const initPromise = harness.app.init();
  await settle();

  const doc = harness.doc;
  const win = harness.win;
  const root = doc.getElementById("item-root");
  assert.match(root.textContent, /Loading ticket…/, "cold load shows the skeleton");
  deferred.resolve(current);
  await initPromise;
  deferred = null;
  assert.match(root.textContent, /Original ticket title/);
  assert.equal(root.textContent.includes("Loading ticket…"), false);

  // Put the page into an active reading state: timeline filter, open details, open lightbox, scroll.
  const talkChip = doc.querySelectorAll(".chip--filter").find((node) => node.textContent === "Comments & Q&A");
  assert.ok(talkChip, "timeline filter rendered");
  talkChip.click();
  assert.equal(harness.app.state.timelineFilter, "talk");
  const details = doc.querySelector("details");
  assert.ok(details, "worker report details rendered");
  details.open = true;
  const tile = doc.querySelector(".gallery-tile");
  assert.ok(tile, "gallery tile rendered");
  tile.click();
  assert.equal(doc.getElementById("lightbox").hidden, false);
  win.scrollY = 360;

  const firstSection = root.firstChild;

  // Unchanged payload (only generated_at_utc differs) -> zero DOM re-render.
  current = itemPayload({ itemOverrides: { title: "Original ticket title" }, generatedAt: "later" });
  await harness.app.refresh();
  assert.equal(root.firstChild, firstSection, "unchanged item must not re-render");
  assert.equal(win.scrollY, 360);
  assert.equal(doc.getElementById("lightbox").hidden, false);
  assert.equal(root.textContent.includes("Loading ticket…"), false);

  // Pending background refresh must never flip back to the loading skeleton.
  deferred = {};
  deferred.promise = new Promise((resolve) => {
    deferred.resolve = resolve;
  });
  const refreshPromise = harness.app.refresh();
  await settle();
  assert.match(root.textContent, /Original ticket title/);
  assert.equal(root.textContent.includes("Loading ticket…"), false);
  assert.equal(harness.app.state.itemLoading, false);
  assert.equal(win.scrollY, 360);
  assert.equal(doc.getElementById("lightbox").hidden, false);

  current = itemPayload({
    itemOverrides: { title: "Updated ticket title" },
    reportBody: "Updated report body",
  });
  deferred.resolve(current);
  await refreshPromise;
  deferred = null;
  assert.match(root.textContent, /Updated ticket title/);
  assert.equal(root.textContent.includes("Loading ticket…"), false);
  assert.equal(win.scrollY, 360, "item scroll preserved across in-place update");
  assert.equal(doc.getElementById("lightbox").hidden, false, "open lightbox stays open");
  assert.equal(doc.querySelector("details").open, true, "open details stays open");
  assert.equal(harness.app.state.timelineFilter, "talk");

  // Transient background error keeps last good content + subtle stale badge, never an error screen.
  harness.routes["/api/items/" + HOST_ID + "/107"] = () => {
    throw new Error("network down");
  };
  await harness.app.refresh();
  assert.match(root.textContent, /Updated ticket title/);
  assert.equal(root.textContent.includes("Unable to load item"), false);
  assert.equal(doc.getElementById("toast").hidden, true);
  const status = doc.getElementById("refresh-status");
  assert.equal(status.classList.contains("is-stale"), true);
  assert.match(status.textContent, /^Stale · updated \d{2}:\d{2}$/);
  assert.equal(win.scrollY, 360);
  assert.equal(doc.getElementById("lightbox").hidden, false);

  // Next successful background refresh clears the stale badge.
  harness.routes["/api/items/" + HOST_ID + "/107"] = () => current;
  await harness.app.refresh();
  assert.equal(status.classList.contains("is-stale"), false);
  assert.match(status.textContent, /^Updated \d{2}:\d{2}$/);
  assert.equal(root.textContent.includes("Loading ticket…"), false);

  // Manual refresh still reports failures to the user.
  harness.routes["/api/items/" + HOST_ID + "/107"] = () => {
    throw new Error("still down");
  };
  await harness.app.refresh({ userInitiated: true });
  assert.equal(doc.getElementById("toast").hidden, false);
  assert.match(doc.getElementById("toast").textContent, /Item load failed: still down/);
});

test("background retry after an initial error stays silent and replaces the error screen on success", async (t) => {
  let deferred = null;
  const routes = {
    "/api/config": configPayload,
    ["/api/items/" + HOST_ID + "/107"]: () =>
      deferred
        ? deferred.promise
        : { __httpError: { status: 500, code: "store_error", message: "host down" } },
  };
  const harness = await createHarness({
    pathname: "/item/" + HOST_ID + "/107",
    routes,
  });
  t.after(() => harness.restore());
  await harness.app.init();
  const doc = harness.doc;
  const root = doc.getElementById("item-root");
  assert.match(root.textContent, /Unable to load item/);
  doc.getElementById("toast").hidden = true;

  deferred = {};
  deferred.promise = new Promise((resolve) => {
    deferred.resolve = resolve;
  });
  const retry = harness.app.refresh();
  await settle();
  assert.match(root.textContent, /Unable to load item/, "background retry keeps the existing error screen without a loading flash");
  assert.equal(root.textContent.includes("Loading ticket…"), false);
  assert.equal(doc.getElementById("toast").hidden, true);

  deferred.resolve(itemPayload({ itemOverrides: { title: "Recovered ticket title" } }));
  await retry;
  deferred = null;
  assert.match(root.textContent, /Recovered ticket title/);
  assert.equal(root.textContent.includes("Loading ticket…"), false);
  assert.equal(doc.getElementById("toast").hidden, true);
  assert.equal(doc.getElementById("refresh-status").classList.contains("is-stale"), false);
});

test("leaving the item view cancels an in-flight background refresh and restores board context", async (t) => {
  let itemDeferred = null;
  const routes = {
    "/api/config": configPayload,
    "/api/board": boardPayload(),
    ["/api/items/" + HOST_ID + "/107"]: () =>
      itemDeferred ? itemDeferred.promise : itemPayload({ itemOverrides: { title: "Original ticket title" } }),
  };
  const harness = await createHarness({
    pathname: "/item/" + HOST_ID + "/107",
    routes,
  });
  t.after(() => harness.restore());
  await harness.app.init();
  const doc = harness.doc;

  itemDeferred = {};
  itemDeferred.promise = new Promise((resolve) => {
    itemDeferred.resolve = resolve;
  });
  const pendingRefresh = harness.app.refresh();
  await settle();

  const backButton = doc.querySelectorAll("button").find((node) => node.textContent.includes("Back to Board"));
  assert.ok(backButton, "back button rendered");
  backButton.click();
  await settle();
  assert.equal(doc.getElementById("view-board").hidden, false);
  assert.equal(doc.getElementById("view-item").hidden, true);
  assert.equal(doc.title, "Fleet Board");
  assert.match(doc.getElementById("host-summary").textContent, /Hosts Online/);

  itemDeferred.resolve(itemPayload({ itemOverrides: { title: "Late changed title" } }));
  await pendingRefresh;
  assert.equal(doc.title, "Fleet Board", "late item response must not overwrite board title");
  assert.match(doc.getElementById("host-summary").textContent, /Hosts Online/, "late item response must not overwrite board host summary");
  assert.equal(doc.getElementById("view-board").hidden, false);
});

test("is-item-view body class tracks item view, SWR refresh, board return and radar switch", async (t) => {
  let current = itemPayload({ itemOverrides: { title: "Body class ticket" } });
  const routes = {
    "/api/config": configPayload,
    "/api/board": boardPayload(),
    ["/api/items/" + HOST_ID + "/107"]: () => current,
  };
  const harness = await createHarness({
    pathname: "/item/" + HOST_ID + "/107",
    routes,
  });
  t.after(() => harness.restore());
  await harness.app.init();
  const doc = harness.doc;

  assert.equal(doc.body.classList.contains("is-item-view"), true, "direct item route sets is-item-view");

  current = itemPayload({ itemOverrides: { title: "Body class updated" }, generatedAt: "refresh-1" });
  await harness.app.refresh();
  assert.match(doc.getElementById("item-root").textContent, /Body class updated/);
  assert.equal(doc.body.classList.contains("is-item-view"), true, "Item 110 SWR refresh keeps is-item-view");

  const backButton = doc.querySelectorAll("button").find((node) => node.textContent.includes("Back to Board"));
  assert.ok(backButton, "back button rendered");
  backButton.click();
  await settle();
  assert.equal(doc.getElementById("view-board").hidden, false);
  assert.equal(doc.body.classList.contains("is-item-view"), false, "returning to board clears is-item-view");

  await harness.app.showItemView(HOST_ID, 107);
  assert.equal(doc.body.classList.contains("is-item-view"), true, "showItemView sets is-item-view");

  const radarTab = doc.querySelectorAll(".tab").find((node) => node.dataset.tab === "radar");
  assert.ok(radarTab, "radar tab rendered");
  radarTab.click();
  await settle();
  await settle();
  assert.equal(harness.app.state.view, "radar");
  assert.equal(doc.body.classList.contains("is-item-view"), false, "switching to radar clears is-item-view");
});

const WEB_DIR = __dirname;

function readWebFile(name) {
  return fs.readFileSync(path.join(WEB_DIR, name), "utf8");
}

function extractMediaBlocks(css, query) {
  const blocks = [];
  let index = 0;
  while (true) {
    const start = css.indexOf(query, index);
    if (start < 0) break;
    const open = css.indexOf("{", start);
    if (open < 0) break;
    let depth = 0;
    let end = -1;
    for (let i = open; i < css.length; i += 1) {
      if (css[i] === "{") depth += 1;
      else if (css[i] === "}") {
        depth -= 1;
        if (depth === 0) {
          end = i;
          break;
        }
      }
    }
    if (end < 0) break;
    blocks.push(css.slice(open + 1, end));
    index = end + 1;
  }
  return blocks;
}

function parseCssRules(cssText) {
  const clean = cssText.replace(/\/\*[\s\S]*?\*\//g, "");
  const rules = [];
  const ruleRe = /([^{}]+)\{([^{}]*)\}/g;
  let match;
  while ((match = ruleRe.exec(clean))) {
    const declarations = {};
    for (const part of match[2].split(";")) {
      const colon = part.indexOf(":");
      if (colon < 0) continue;
      const prop = part.slice(0, colon).trim().toLowerCase();
      const value = part.slice(colon + 1).trim();
      if (prop) declarations[prop] = value;
    }
    for (const rawSelector of match[1].split(",")) {
      const selector = rawSelector.trim().replace(/\s+/g, " ");
      if (selector) rules.push({ selector, declarations });
    }
  }
  return rules;
}

function mobileRules() {
  const css = readWebFile("styles.css");
  return parseCssRules(extractMediaBlocks(css, "@media (max-width: 767px)").join("\n"));
}

function mobileDecl(rules, selector, prop) {
  const target = selector.replace(/\s+/g, " ").trim();
  let value;
  for (const rule of rules) {
    if (rule.selector === target && Object.prototype.hasOwnProperty.call(rule.declarations, prop)) {
      value = rule.declarations[prop];
    }
  }
  return value;
}

function lengthPx(value) {
  const text = String(value || "").trim();
  const rem = /^(-?[0-9.]+)rem$/.exec(text);
  if (rem) return parseFloat(rem[1]) * 16;
  const px = /^(-?[0-9.]+)px$/.exec(text);
  if (px) return parseFloat(px[1]);
  assert.fail("expected a rem or px length, got " + JSON.stringify(value));
}

test("board and login pages include responsive viewport meta", () => {
  for (const file of ["index.html", "login.html"]) {
    const html = readWebFile(file);
    assert.match(
      html,
      /<meta\s+name="viewport"\s+content="width=device-width,\s*initial-scale=1"/,
      file + " must declare width=device-width, initial-scale=1",
    );
  }
});

test("styles.css keeps monochrome polar frame and mobile topbar layout", () => {
  const css = readWebFile("styles.css");
  assert.match(css, /:root\s*\{[^}]*--bg:\s*#fafafa;/);
  assert.match(css, /@media \(prefers-color-scheme: dark\)\s*\{[\s\S]*?--bg:\s*#09090b;/);
  assert.match(css, /\.button\.primary\s*\{[^}]*background:\s*var\(--ink\);/);
  assert.doesNotMatch(css, /\.login-page\s*\{[^}]*radial-gradient/);

  const allRules = parseCssRules(css);
  const lightRoot = allRules.find(
    (rule) => rule.selector === ":root" && rule.declarations["--bg"] === "#fafafa",
  );
  assert.ok(lightRoot, "light :root token block present");
  assert.equal(lightRoot.declarations["--green"], "#15803d");
  assert.equal(lightRoot.declarations["--accent"], "#1d4ed8");
  const darkRoot = allRules.find(
    (rule) => rule.selector === ":root" && rule.declarations["--bg"] === "#09090b",
  );
  assert.ok(darkRoot, "dark :root token block present");
  assert.equal(darkRoot.declarations["--green"], "#4ade80");
  assert.equal(darkRoot.declarations["--accent"], "#60a5fa");

  const rules = mobileRules();
  assert.equal(mobileDecl(rules, ".topbar", "position"), "static");
  assert.equal(mobileDecl(rules, ".topbar", "box-shadow"), "none");
  assert.equal(mobileDecl(rules, ".topbar", "display"), "flex");
  assert.equal(mobileDecl(rules, ".topbar-status", "display"), "flex");
  assert.equal(mobileDecl(rules, ".topbar-actions", "display"), "flex");
  assert.equal(mobileDecl(rules, "body.is-item-view .tabs", "display"), "none");
  assert.equal(mobileDecl(rules, ".column", "background"), "transparent");
  assert.equal(mobileDecl(rules, ".column", "border"), "0");
  assert.equal(mobileDecl(rules, ".column-head", "display"), "none");
  assert.equal(mobileDecl(rules, ".column-body", "padding"), "0");
  assert.equal(mobileDecl(rules, ".card .activity.is-idle", "display"), "none");
  assert.equal(mobileDecl(rules, ".filter-bar .chip-row", "flex-wrap"), "nowrap");
  assert.equal(mobileDecl(rules, ".filter-bar .chip-row", "overflow-x"), "auto");
  assert.equal(mobileDecl(rules, ".item-card", "border-radius"), "0");
  assert.equal(mobileDecl(rules, ".item-card", "box-shadow"), "none");
  assert.equal(mobileDecl(rules, ".timeline-card .event", "border-radius"), "0");
});

test("styles.css prevents radar and linked-pill long-token clipping", () => {
  const css = readWebFile("styles.css");
  const allRules = parseCssRules(css);
  const wideRules = parseCssRules(
    extractMediaBlocks(css, "@media (max-width: 1099px)").join("\n"),
  );

  assert.equal(
    mobileDecl(wideRules, ".decision-card", "grid-template-columns"),
    "minmax(0, 1fr)",
  );
  assert.equal(mobileDecl(wideRules, ".decision-card", "grid-template-columns").includes("minmax(0, 1fr)"), true);

  for (const selector of [
    ".decision-left",
    ".rationale",
    ".decision-right",
    ".stack-line",
    ".stack-value",
    ".totals dd",
    ".change-line",
    ".source-list li",
  ]) {
    assert.equal(mobileDecl(allRules, selector, "min-width"), "0", selector + " needs min-width: 0");
    assert.equal(mobileDecl(allRules, selector, "overflow-wrap"), "anywhere", selector + " must wrap long tokens");
    assert.equal(mobileDecl(allRules, selector, "word-break"), "break-word", selector + " must break long words");
  }

  assert.equal(mobileDecl(allRules, ".policy-diff pre", "max-width"), "100%");
  assert.equal(mobileDecl(allRules, ".policy-diff pre", "overflow-x"), "auto");
  assert.equal(mobileDecl(allRules, ".policy-diff pre", "white-space"), "pre-wrap");
  assert.equal(mobileDecl(allRules, ".policy-diff pre", "overflow-wrap"), "anywhere");

  assert.equal(mobileDecl(allRules, ".linked-pills", "min-width"), "0");
  assert.equal(mobileDecl(allRules, ".linked-pills", "max-width"), "100%");
  assert.equal(mobileDecl(allRules, ".linked-pills .chip", "white-space"), "normal");
  assert.equal(mobileDecl(allRules, ".linked-pills .chip", "overflow-wrap"), "anywhere");
  assert.equal(mobileDecl(allRules, ".linked-pills .chip", "max-width"), "100%");
  assert.equal(mobileDecl(allRules, ".card-projects .chip", "white-space"), "normal");
  assert.equal(mobileDecl(allRules, ".card-projects .chip", "overflow-wrap"), "anywhere");
  assert.equal(mobileDecl(allRules, ".card-projects .chip", "max-width"), "100%");
});

test("styles.css wraps approval text and item badges and meets mobile table/link floors", () => {
  const css = readWebFile("styles.css");
  const allRules = parseCssRules(css);

  for (const selector of [
    ".ask-questions",
    ".ask-question",
    ".ask-options",
    ".ask-prompt",
    ".ask-option",
    ".ask-answer",
    ".skipped-answers",
    ".worker",
    ".worker-report summary",
    ".status-transition",
    ".event-actor",
  ]) {
    assert.equal(mobileDecl(allRules, selector, "min-width"), "0", selector + " needs min-width: 0");
    assert.equal(mobileDecl(allRules, selector, "max-width"), "100%", selector + " needs max-width: 100%");
    assert.equal(mobileDecl(allRules, selector, "overflow-wrap"), "anywhere", selector + " must wrap long URLs");
    assert.equal(mobileDecl(allRules, selector, "word-break"), "break-word", selector + " must break long words");
  }
  assert.equal(mobileDecl(allRules, ".ask-option", "flex-wrap"), "wrap");
  assert.equal(mobileDecl(allRules, ".ask-option .chip", "flex"), "0 0 auto");
  assert.equal(mobileDecl(allRules, ".ask-option .chip", "max-width"), "100%");

  assert.equal(mobileDecl(allRules, ".item-badges", "min-width"), "0");
  assert.equal(mobileDecl(allRules, ".item-badges", "max-width"), "100%");
  assert.equal(mobileDecl(allRules, ".item-badges .chip", "white-space"), "normal");
  assert.equal(mobileDecl(allRules, ".item-badges .chip", "overflow-wrap"), "anywhere");
  assert.equal(mobileDecl(allRules, ".item-badges .chip", "max-width"), "100%");

  const rules = mobileRules();
  assert.ok(lengthPx(mobileDecl(rules, ".md-table thead th", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".delivery-body .md-table thead th", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, "#grafana-link", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, "#grafana-link", "min-height")) >= 40);
});

test("styles.css enforces zero-page-overflow guards", () => {
  const css = readWebFile("styles.css");
  const clean = css.replace(/\/\*[\s\S]*?\*\//g, "");
  assert.match(clean, /html\s*,\s*body\s*\{[^}]*overflow-x:\s*clip\s*;/);
  assert.match(clean, /\.md-table-wrap\s*\{[^}]*overflow-x:\s*auto\s*;/);
  assert.match(clean, /\.md pre,\s*\.md-code\s*\{[^}]*overflow-x:\s*auto\s*;/);
  assert.doesNotMatch(
    clean,
    /(?:^|[},])\s*(?:html|body)\s*(?:,|\{)[^{}]*\{[^{}]*overflow-x:\s*hidden/im,
    "html/body must use overflow-x: clip, never hidden (hidden breaks desktop sticky)",
  );

  const rules = mobileRules();
  assert.equal(mobileDecl(rules, ".md-table-wrap", "overflow-x"), "auto");
  assert.equal(mobileDecl(rules, ".md-code", "overflow-x"), "auto");
  assert.equal(mobileDecl(rules, ".md-table td code", "white-space"), "normal");
  assert.equal(mobileDecl(rules, ".md-table td code", "overflow-wrap"), "anywhere");
});

test("styles.css enforces mobile typography floors and touch targets", () => {
  const rules = mobileRules();

  assert.ok(lengthPx(mobileDecl(rules, ".delivery-body", "font-size")) >= 17);
  assert.ok(lengthPx(mobileDecl(rules, ".delivery-body p", "font-size")) >= 17);
  assert.ok(lengthPx(mobileDecl(rules, ".delivery-body li", "font-size")) >= 17);
  assert.ok(lengthPx(mobileDecl(rules, ".md", "font-size")) >= 16);
  const mdIndex = rules.reduce(
    (last, rule, index) =>
      rule.selector === ".md" && rule.declarations["font-size"] ? index : last,
    -1,
  );
  const deliveryIndex = rules.reduce(
    (last, rule, index) =>
      rule.selector === ".delivery-body" && rule.declarations["font-size"] ? index : last,
    -1,
  );
  assert.ok(mdIndex >= 0, ".md mobile font-size rule present");
  assert.ok(
    deliveryIndex > mdIndex,
    ".delivery-body must come after .md so .md.delivery-body resolves to 17px",
  );
  assert.ok(lengthPx(mobileDecl(rules, ".event-body", "font-size")) >= 16);
  assert.ok(lengthPx(mobileDecl(rules, ".item-title", "font-size")) >= 24);
  assert.ok(lengthPx(mobileDecl(rules, ".login-title", "font-size")) >= 24);
  assert.ok(lengthPx(mobileDecl(rules, ".brand h1", "font-size")) >= 18);
  assert.ok(lengthPx(mobileDecl(rules, ".card-title", "font-size")) >= 17);
  assert.ok(lengthPx(mobileDecl(rules, ".card-summary", "font-size")) >= 15);

  assert.ok(lengthPx(mobileDecl(rules, ".delivery-body .md-table", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".md-table th", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".md-table td", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".md-table th", "padding").split(/\s+/)[0]) >= 8);
  for (const rule of rules) {
    if (rule.selector.includes(".md-table") && rule.declarations["font-size"]) {
      assert.ok(lengthPx(rule.declarations["font-size"]) >= 15, rule.selector + " must not shrink below 15px on mobile");
    }
  }

  assert.ok(lengthPx(mobileDecl(rules, ".search input", "font-size")) >= 16);
  assert.ok(lengthPx(mobileDecl(rules, ".login-input", "font-size")) >= 16);
  assert.ok(lengthPx(mobileDecl(rules, ".radar-toolbar select", "font-size")) >= 16);
  assert.ok(lengthPx(mobileDecl(rules, ".search input", "min-height")) >= 44);
  assert.ok(lengthPx(mobileDecl(rules, ".login-input", "min-height")) >= 48);
  assert.ok(lengthPx(mobileDecl(rules, ".login-submit", "min-height")) >= 48);

  for (const selector of [
    ".button",
    ".tab",
    ".mobile-tab",
    ".chip--filter",
    ".topbar .button",
    ".small-button",
    ".toggle",
    "#grafana-link",
  ]) {
    assert.ok(lengthPx(mobileDecl(rules, selector, "min-height")) >= 40, selector + " needs a 40px touch target");
  }
  assert.ok(lengthPx(mobileDecl(rules, ".button", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".topbar .button", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".small-button", "font-size")) >= 15);
  assert.ok(lengthPx(mobileDecl(rules, ".toggle", "font-size")) >= 15);
  assert.equal(mobileDecl(rules, ".lightbox-close", "width"), "2.75rem");
  assert.equal(mobileDecl(rules, ".lightbox-nav", "height"), "2.75rem");

  assert.ok(lengthPx(mobileDecl(rules, ".chip", "font-size")) >= 13);
  for (const variant of [
    ".chip--status",
    ".chip--project",
    ".chip--link",
    ".chip--kind",
    ".chip--tier",
    ".chip--pinned",
    ".chip--recommended",
    ".chip--answer",
    ".chip--ask",
    ".chip--new",
    ".chip--needs_you",
    ".chip--in_progress",
    ".chip--done",
  ]) {
    const ownSize = mobileDecl(rules, variant, "font-size");
    assert.ok(
      ownSize === undefined || lengthPx(ownSize) >= 13,
      variant + " must resolve to at least 13px on mobile",
    );
  }
  assert.ok(lengthPx(mobileDecl(rules, ".chip--filter", "font-size")) >= 15);

  const tinySelectors = [
    ".host-badge",
    ".chip--status",
    ".card-number",
    ".card-age",
    ".activity",
    ".meta-label",
    ".login-label",
    ".host-summary",
    ".refresh-status",
    ".host-pill-meta",
    ".gallery-caption",
    ".status-transition",
    ".small",
    ".item-card-title",
    ".subhead",
    ".delivery-tag",
  ];
  for (const selector of tinySelectors) {
    assert.ok(lengthPx(mobileDecl(rules, selector, "font-size")) >= 13, selector + " must be at least 13px on mobile");
  }
});
