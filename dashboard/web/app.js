"use strict";

/* Fleet Board SPA: all API strings render through textContent/createElement.
   No HTML-string injection is used anywhere, so hostile item titles stay literal text. */

const STATUS_ORDER = ["needs_you", "in_progress", "waiting", "planned", "done"];
const STATUS_LABELS = {
  needs_you: "Needs You",
  in_progress: "In Progress",
  waiting: "Waiting",
  planned: "Planned",
  done: "Done",
};
const TIER_ORDER = { frontier_brain: 0, budget_hands: 1, local: 2 };
const TIER_LABELS = {
  frontier_brain: "Frontier Brain",
  budget_hands: "Budget Hands",
  local: "Local",
};

const BOARD_STATE_KEY = "fleet_board_state_v2";
const ITEM_PATH_RE = /^\/item\/([a-z0-9][a-z0-9_-]{0,31})\/([1-9][0-9]{0,9})$/;

const state = {
  view: "board",
  tab: "board",
  config: null,
  configSignature: "",
  board: null,
  boardLoaded: false,
  boardSignature: "",
  radarWeeks: [],
  radarWeek: "latest",
  radar: null,
  radarLoading: false,
  radarSignature: "",
  radarKey: "",
  radarWeeksSignature: "",
  radarWeeksRenderSignature: null,
  filters: { host: null, project: "all", search: "", showCanceled: false },
  mobileStatus: "needs_you",
  mobileStatusExplicit: false,
  doneExpanded: false,
  radarFilters: { tier: "all", privacy: "all", search: "", sortKey: "tier", sortDir: 1 },
  expandedModels: new Set(),
  item: null,
  itemError: null,
  itemLoading: false,
  itemSignature: "",
  itemRefreshError: "",
  itemRequestSeq: 0,
  itemHost: "",
  itemNumber: 0,
  timelineFilter: "all",
  timelineOrder: "asc",
  gallery: [],
  lightboxIndex: 0,
  refreshTimer: null,
  lastGoodAt: null,
  lastRefreshError: "",
  refreshing: false,
};

let mobileStatusPinned = false;

function h(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function add(parent, ...children) {
  for (const child of children) {
    if (child !== null && child !== undefined) parent.appendChild(child);
  }
  return parent;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function button(label, className, onClick) {
  const b = h("button", className, label);
  b.type = "button";
  if (onClick) b.addEventListener("click", onClick);
  return b;
}

function isSafeHttpUrl(raw) {
  if (typeof raw !== "string" || raw.length === 0) return null;
  try {
    const parsed = new URL(raw, window.location.origin);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.href;
  } catch (err) {
    return null;
  }
}

function externalLink(raw, label, className) {
  const href = isSafeHttpUrl(raw);
  if (!href) return null;
  const a = h("a", className || "", label || href);
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function truncate(text, max) {
  const value = String(text || "").replace(/\s+/g, " ").trim();
  if (value.length <= max) return value;
  return value.slice(0, max - 1).trimEnd() + "…";
}

function fmtNumber(value, digits) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return value.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtCAD(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return "$" + fmtNumber(value, 2) + " CAD";
}

function fmtUSD(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return "$" + fmtNumber(value, 2);
}

function parseDate(raw) {
  if (!raw) return null;
  const d = new Date(raw);
  return Number.isNaN(d.getTime()) ? null : d;
}

function fmtLocal(raw) {
  const d = parseDate(raw);
  if (!d) return "—";
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(d);
}

function fmtRelative(raw) {
  const d = parseDate(raw);
  if (!d) return "—";
  const seconds = Math.round((Date.now() - d.getTime()) / 1000);
  if (seconds < 45) return "just now";
  if (seconds < 3600) return Math.max(1, Math.round(seconds / 60)) + "m ago";
  if (seconds < 86400) return Math.round(seconds / 3600) + "h ago";
  if (seconds < 86400 * 30) return Math.round(seconds / 86400) + "d ago";
  return fmtLocal(raw);
}

async function fetchJSON(path) {
  const resp = await fetch(path, {
    headers: { Accept: "application/json" },
    cache: "no-store",
  });
  if (resp.status === 401) {
    const next = window.location.pathname + window.location.search;
    const safeNext = next === "/" || ITEM_PATH_RE.test(window.location.pathname) ? next : "/";
    window.location.assign("/login?next=" + encodeURIComponent(safeNext));
    throw new Error("HTTP 401: sign in required");
  }
  if (!resp.ok) {
    let detail = "";
    try {
      const body = await resp.json();
      detail = body && body.error ? body.error.message : "";
    } catch (err) {
      detail = "";
    }
    throw new Error("HTTP " + resp.status + (detail ? ": " + detail : ""));
  }
  return resp.json();
}

function toast(message) {
  const node = document.getElementById("toast");
  node.textContent = message;
  node.hidden = false;
  window.clearTimeout(toast.timer);
  toast.timer = window.setTimeout(() => {
    node.hidden = true;
  }, 5000);
}

/* ---------- silent background refresh (SWR) ---------- */

/* Server clock/age fields change on every request even when the underlying
   snapshot did not change. Ignore them when deciding whether to re-render. */
const VOLATILE_SIGNATURE_KEYS = new Set(["generated_at_utc", "age_seconds"]);

function signatureOf(payload) {
  return JSON.stringify(payload, (key, value) =>
    VOLATILE_SIGNATURE_KEYS.has(key) ? undefined : value,
  );
}

function fmtClock(ms) {
  const date = new Date(ms);
  const hours = String(date.getHours()).padStart(2, "0");
  const minutes = String(date.getMinutes()).padStart(2, "0");
  return hours + ":" + minutes;
}

function updateRefreshIndicator() {
  const node = document.getElementById("refresh-status");
  if (!node) return;
  if (!state.lastGoodAt) {
    node.hidden = true;
    node.textContent = "";
    node.title = "";
    node.setAttribute("aria-live", "off");
    node.classList.remove("is-stale");
    return;
  }
  node.hidden = false;
  const clock = fmtClock(state.lastGoodAt);
  if (state.lastRefreshError) {
    node.textContent = "Stale · updated " + clock;
    node.title = "Background refresh failed: " + state.lastRefreshError;
    node.setAttribute("aria-live", "polite");
    node.classList.add("is-stale");
  } else {
    node.textContent = "Updated " + clock;
    node.title = "Last successful refresh";
    node.setAttribute("aria-live", "off");
    node.classList.remove("is-stale");
  }
}

function markRefreshSuccess() {
  state.lastGoodAt = Date.now();
  state.lastRefreshError = "";
  updateRefreshIndicator();
}

function markRefreshFailure(err) {
  state.lastRefreshError = err && err.message ? err.message : String(err || "request failed");
  updateRefreshIndicator();
}

function resetRefreshIndicator() {
  state.lastGoodAt = null;
  state.lastRefreshError = "";
  updateRefreshIndicator();
}

function isRefreshHidden() {
  return document.hidden === true || document.visibilityState === "hidden";
}

function captureOpenDetailKeys() {
  const keys = [];
  document.querySelectorAll("details[data-detail-key]").forEach((details) => {
    if (details.open && details.dataset.detailKey) keys.push(details.dataset.detailKey);
  });
  return keys;
}

function restoreOpenDetailKeys(keys) {
  if (!keys || !keys.length) return;
  document.querySelectorAll("details[data-detail-key]").forEach((details) => {
    if (details.dataset.detailKey && keys.indexOf(details.dataset.detailKey) >= 0) {
      details.open = true;
    }
  });
}

function captureBoardScroll() {
  const columnScroll = {};
  document.querySelectorAll(".column[data-status]").forEach((column) => {
    const body = column.querySelector(".column-body");
    if (body) columnScroll[column.dataset.status] = body.scrollTop;
  });
  return { scrollY: window.scrollY || 0, columnScroll };
}

function restoreBoardScroll(snapshot) {
  if (!snapshot) return;
  document.querySelectorAll(".column[data-status]").forEach((column) => {
    const body = column.querySelector(".column-body");
    const top = snapshot.columnScroll[column.dataset.status];
    if (body && typeof top === "number") body.scrollTop = top;
  });
  if (typeof snapshot.scrollY === "number") window.scrollTo(0, snapshot.scrollY);
}

/* ---------- data ---------- */

function applyConfig(cfg) {
  const sig = signatureOf(cfg);
  if (state.config && state.configSignature === sig) return false;
  state.config = cfg;
  state.configSignature = sig;
  const title = cfg.site_title || "Fleet Board";
  document.title = title;
  document.getElementById("site-title").textContent = title;
  const link = document.getElementById("grafana-link");
  const grafana = isSafeHttpUrl(cfg.grafana_url);
  if (grafana) {
    link.href = grafana;
    link.hidden = false;
  } else {
    link.hidden = true;
  }
  const signout = document.getElementById("signout");
  if (signout) signout.hidden = !cfg.ui_auth_enabled;
  return true;
}

async function loadConfig() {
  const cfg = await fetchJSON("/api/config");
  applyConfig(cfg);
  return cfg;
}

async function loadBoard() {
  const payload = await fetchJSON("/api/board");
  state.board = payload;
  state.boardLoaded = true;
  state.boardSignature = signatureOf(payload);
  return payload;
}

function applyBoardPayload(payload) {
  const sig = signatureOf(payload);
  if (state.boardLoaded && sig === state.boardSignature) {
    state.board = payload;
    return false;
  }
  const onBoard = state.view === "board";
  const snapshot = onBoard && state.boardLoaded ? captureBoardScroll() : null;
  state.board = payload;
  state.boardLoaded = true;
  state.boardSignature = sig;
  if (onBoard) {
    renderBoard();
    restoreBoardScroll(snapshot);
  }
  return true;
}

async function loadRadarWeeks() {
  const payload = await fetchJSON("/api/radar/weeks");
  const weeks = Array.isArray(payload.weeks) ? payload.weeks : [];
  const sig = signatureOf(weeks);
  if (sig !== state.radarWeeksSignature) {
    state.radarWeeks = weeks;
    state.radarWeeksSignature = sig;
  }
  if (!state.radarWeeks.length) {
    if (state.radar) {
      state.radar = null;
      state.radarSignature = "";
      state.radarKey = "";
    }
    state.radarWeek = "latest";
    return;
  }
  const requested = state.radarWeek;
  if (requested !== "latest" && !state.radarWeeks.some((w) => w.week === requested)) {
    state.radarWeek = "latest";
  }
}

async function loadRadar(week, options) {
  const opts = options || {};
  const background = opts.background === true;
  const notifyError = opts.notifyError !== undefined ? opts.notifyError === true : !background;
  const requested = week || state.radarWeek || "latest";
  const wantsLatest = requested === "latest";
  const hadRadar = Boolean(state.radar);
  const cold = !hadRadar && !background;
  if (cold) {
    state.radarLoading = true;
    renderRadar();
  }
  let rendered = false;
  try {
    const payload = await fetchJSON("/api/radar/" + encodeURIComponent(requested));
    const sig = signatureOf(payload);
    if (hadRadar && sig === state.radarSignature && state.radarKey === requested) {
      state.radarWeek = wantsLatest ? "latest" : requested;
      markRefreshSuccess();
      return true;
    }
    const scrollY = hadRadar ? window.scrollY || 0 : null;
    const openDetails = hadRadar ? captureOpenDetailKeys() : [];
    state.radar = payload;
    state.radarSignature = sig;
    state.radarKey = requested;
    state.radarWeek = wantsLatest ? "latest" : requested;
    renderRadarWeeks();
    renderRadar();
    if (hadRadar) {
      restoreOpenDetailKeys(openDetails);
      if (scrollY !== null) window.scrollTo(0, scrollY);
    }
    rendered = true;
    markRefreshSuccess();
    return true;
  } catch (err) {
    if (String(err.message).indexOf("HTTP 404") === 0) {
      const scrollY = hadRadar ? window.scrollY || 0 : null;
      state.radar = null;
      state.radarSignature = "";
      state.radarKey = "";
      state.radarWeek = "latest";
      rendered = true;
      if (hadRadar || cold) {
        renderRadarWeeks();
        renderRadar();
        if (scrollY !== null) window.scrollTo(0, scrollY);
      }
      markRefreshSuccess();
      return true;
    }
    markRefreshFailure(err);
    if (!background) {
      state.radarWeeksRenderSignature = null;
      renderRadarWeeks();
    }
    if (notifyError) toast("Radar load failed: " + err.message);
    return false;
  } finally {
    state.radarLoading = false;
    if (cold && !rendered) {
      renderRadarWeeks();
      renderRadar();
    }
  }
}

async function refresh(options) {
  if (state.refreshing) return;
  if (state.view === "item" && state.itemLoading) return;
  const opts = options || {};
  const userInitiated = opts.userInitiated === true;
  state.refreshing = true;
  try {
    if (state.view === "item") {
      await loadItem(state.itemHost, state.itemNumber, { background: true, notifyError: userInitiated });
      return;
    }
    const [configPayload, boardPayload] = await Promise.all([
      fetchJSON("/api/config"),
      fetchJSON("/api/board"),
    ]);
    applyConfig(configPayload);
    applyBoardPayload(boardPayload);
    if (state.tab === "radar") {
      await loadRadarWeeks();
      renderRadarWeeks();
      const radarOK = await loadRadar(state.radarWeek, { background: true, notifyError: userInitiated });
      if (!radarOK) return;
    }
    markRefreshSuccess();
  } catch (err) {
    markRefreshFailure(err);
    if (userInitiated) toast("Refresh failed: " + err.message);
  } finally {
    state.refreshing = false;
  }
}

/* ---------- shared rendering ---------- */

function hostBadge(item) {
  const online = item.host_online_state === "online";
  return h(
    "span",
    "host-badge " + (online ? "is-online" : "is-offline"),
    online ? item.host_label || item.host_id : (item.host_label || item.host_id) + " · Offline",
  );
}

function activityBadge(item) {
  const activity = item.live_activity || {};
  const count = activity.active_count || (activity.active_workers || []).length || 0;
  switch (item.effective_activity_state) {
    case "working": {
      const worker = (activity.active_workers || [])[0];
      const agent = worker && worker.agent ? String(worker.agent).split("/").pop() : "";
      return h("span", "activity is-working", "● Working" + (count ? " (" + count + (agent ? " · " + agent : "") + ")" : ""));
    }
    case "idle":
      return h("span", "activity is-idle", "○ Idle");
    case "stale_working":
      return h("span", "activity is-stale", "⏸ Last seen working · host offline");
    default:
      return h("span", "activity is-offline", "☾ Host offline");
  }
}

function projectChips(projects) {
  const wrap = h("span", "card-projects");
  for (const project of projects || []) {
    wrap.appendChild(h("span", "chip chip--project", project));
  }
  return wrap;
}

function linkSummary(item) {
  const links = Array.isArray(item.links) ? item.links : [];
  const wrap = h("span", "card-links");
  let shown = 0;
  for (const link of links) {
    if (link.kind === "pr") {
      const ref = String(link.ref || "");
      const number = ref.includes("#") ? ref.split("#").pop() : "";
      wrap.appendChild(h("span", "chip chip--link", "PR" + (number ? " #" + number : "")));
      shown += 1;
    }
    if (shown >= 2) break;
  }
  if (links.length > shown) {
    wrap.appendChild(h("span", "chip chip--link", "🔗 " + links.length));
  }
  return wrap;
}

/* ---------- board ---------- */

function itemMatchesFilters(item, opts) {
  const options = opts || {};
  if (!state.filters.showCanceled && item.status === "canceled") return false;
  if (state.filters.host && item.host_id !== state.filters.host) return false;
  if (state.filters.project !== "all" && !(item.projects || []).includes(state.filters.project)) return false;
  if (options.search === false) return true;
  const query = state.filters.search.trim().toLowerCase();
  if (!query) return true;
  const haystack = [
    item.title,
    item.done_means,
    item.description,
    item.host_id,
    item.host_label,
    "#" + item.number,
    ...(item.projects || []),
    ...(item.links || []).map((l) => (l.title || "") + " " + (l.ref || "")),
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(query);
}

function filteredItems() {
  const items = (state.board && state.board.items) || [];
  return items.filter((item) => itemMatchesFilters(item));
}

function renderHostStrip() {
  const strip = document.getElementById("host-strip");
  clear(strip);
  const hosts = (state.board && state.board.hosts) || [];
  const total = (state.board && state.board.items && state.board.items.length) || 0;

  const all = button("", "host-pill host-pill--all" + (state.filters.host === null ? " is-active" : ""), () => {
    state.filters.host = null;
    renderBoard();
  });
  all.appendChild(h("span", "host-pill-title", "All Hosts"));
  all.appendChild(h("span", "host-pill-meta", total + " cards"));
  strip.appendChild(all);

  for (const host of hosts) {
    const online = host.online_state === "online";
    const pill = button(
      "",
      "host-pill " + (online ? "is-online" : "is-offline") + (state.filters.host === host.host_id ? " is-active" : ""),
      () => {
        state.filters.host = state.filters.host === host.host_id ? null : host.host_id;
        renderBoard();
      },
    );
    const title = h("span", "host-pill-title");
    title.appendChild(h("span", "status-dot", online ? "●" : "☾"));
    title.appendChild(document.createTextNode(" " + (host.host_label || host.host_id)));
    pill.appendChild(title);
    const meta = h("span", "host-pill-meta");
    if (online) {
      meta.textContent = (host.active_workers_total > 0 ? host.active_workers_total + " active" : "Idle") + " · " + fmtRelative(host.synced_at_utc);
    } else {
      meta.textContent = "Offline / Sleeping · last seen " + fmtLocal(host.synced_at_utc);
    }
    pill.appendChild(meta);
    strip.appendChild(pill);
  }

  const onlineCount = hosts.filter((hst) => hst.online_state === "online").length;
  const summary = document.getElementById("host-summary");
  clear(summary);
  const dot = h("span", "status-dot " + (onlineCount === hosts.length && hosts.length ? "is-online" : "is-warn"), "●");
  summary.appendChild(dot);
  summary.appendChild(document.createTextNode(" " + onlineCount + "/" + hosts.length + " Hosts Online"));
}

function renderProjectFilters() {
  const wrap = document.getElementById("project-filters");
  clear(wrap);
  const projects = (state.board && state.board.projects) || [];
  const all = button("All", "chip chip--filter" + (state.filters.project === "all" ? " is-active" : ""), () => {
    state.filters.project = "all";
    renderBoard();
  });
  wrap.appendChild(all);
  for (const project of projects) {
    wrap.appendChild(
      button(project, "chip chip--filter" + (state.filters.project === project ? " is-active" : ""), () => {
        state.filters.project = state.filters.project === project ? "all" : project;
        renderBoard();
      }),
    );
  }
}

function renderCanceledCount() {
  const items = (state.board && state.board.items) || [];
  document.getElementById("canceled-count").textContent = String(items.filter((i) => i.status === "canceled").length);
}

function visibleItemsForStatus(status) {
  return filteredItems().filter((item) => item.status === status);
}

function currentStatusCounts() {
  const counts = {};
  for (const status of STATUS_ORDER) counts[status] = visibleItemsForStatus(status).length;
  return counts;
}

function pickDefaultMobileStatus(counts, storedStatus, explicit) {
  if (explicit === true && STATUS_ORDER.includes(storedStatus)) return storedStatus;
  for (const status of STATUS_ORDER) {
    if (counts && counts[status] > 0) return status;
  }
  return "needs_you";
}

function renderCard(item) {
  const card = h("a", "card card-link card--" + item.effective_activity_state);
  card.href = "/item/" + encodeURIComponent(item.host_id) + "/" + item.number;
  card.setAttribute("aria-label", item.title + " on " + (item.host_label || item.host_id));
  card.addEventListener("click", (event) => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigateToItem(item.host_id, item.number);
  });

  const head = h("div", "card-head");
  head.appendChild(hostBadge(item));
  head.appendChild(h("span", "card-number", "#" + item.number));
  head.appendChild(h("span", "card-age", fmtRelative(item.last_activity_at || item.updated_at)));
  card.appendChild(head);

  if (item.effective_activity_state !== "idle" || item.status === "in_progress" || item.status === "needs_you" || item.status === "waiting") {
    card.appendChild(activityBadge(item));
  }

  card.appendChild(projectChips(item.projects));
  card.appendChild(h("h3", "card-title", item.title));

  if (item.done_means) {
    const done = h("p", "card-done");
    done.appendChild(h("span", "muted", "Done: "));
    done.appendChild(document.createTextNode(truncate(item.done_means, 140)));
    card.appendChild(done);
  }

  const footer = h("div", "card-footer");
  const summary = h("span", "card-summary");
  if (item.question) {
    summary.textContent = "❓ " + truncate(item.question, 90);
  } else if (item.wait_note) {
    summary.textContent = "⏳ " + truncate(item.wait_note, 90);
  } else if (item.live_activity && item.live_activity.latest_summary) {
    summary.textContent = truncate(item.live_activity.latest_summary, 90);
  } else {
    summary.textContent = "";
    summary.hidden = true;
  }
  footer.appendChild(summary);
  footer.appendChild(linkSummary(item));
  card.appendChild(footer);
  return card;
}

function renderColumn(status) {
  const column = h("section", "column column--" + status);
  column.dataset.status = status;
  if (status === state.mobileStatus) column.classList.add("is-mobile-active");

  const items = visibleItemsForStatus(status);
  const head = h("header", "column-head");
  head.appendChild(h("h2", "column-title", STATUS_LABELS[status]));
  head.appendChild(h("span", "column-count", String(items.length)));
  column.appendChild(head);

  const body = h("div", "column-body");
  let shown = items;
  if (status === "done" && !state.doneExpanded && items.length > 12) {
    shown = items.slice(0, 12);
  }
  for (const item of shown) {
    body.appendChild(renderCard(item));
  }
  if (!items.length) {
    body.appendChild(h("p", "column-empty", "Nothing here."));
  }
  column.appendChild(body);

  if (status === "done" && items.length > 12 && !state.doneExpanded) {
    column.appendChild(
      button("Show all " + items.length + " done", "link-button", () => {
        state.doneExpanded = true;
        renderBoard();
      }),
    );
  }
  return column;
}

function renderMobileStatus() {
  const wrap = document.getElementById("mobile-status");
  clear(wrap);
  for (const status of STATUS_ORDER) {
    const count = visibleItemsForStatus(status).length;
    const btn = button(STATUS_LABELS[status] + " " + count, "mobile-tab" + (state.mobileStatus === status ? " is-active" : ""), () => {
      state.mobileStatus = status;
      state.mobileStatusExplicit = true;
      mobileStatusPinned = true;
      renderBoard();
      saveBoardState();
    });
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-selected", state.mobileStatus === status ? "true" : "false");
    wrap.appendChild(btn);
  }
}

function renderBoard() {
  if (!mobileStatusPinned) {
    state.mobileStatus = pickDefaultMobileStatus(currentStatusCounts(), state.mobileStatus, state.mobileStatusExplicit);
    mobileStatusPinned = true;
  }
  renderHostStrip();
  renderProjectFilters();
  renderCanceledCount();
  renderMobileStatus();

  const columns = document.getElementById("board-columns");
  clear(columns);
  for (const status of STATUS_ORDER) {
    columns.appendChild(renderColumn(status));
  }

  const boardEmpty = document.getElementById("board-empty");
  const anyVisible = filteredItems().length > 0;
  boardEmpty.hidden = anyVisible || !state.board;
}

/* ---------- standalone item page ---------- */

function metaRow(label, value) {
  const row = h("div", "meta-row");
  row.appendChild(h("span", "meta-label", label));
  row.appendChild(h("span", "meta-value", value));
  return row;
}

function markdownNode(text, className) {
  const wrap = h("div", className || "md");
  if (window.FleetMarkdown) {
    wrap.appendChild(window.FleetMarkdown.render(text || ""));
  } else {
    wrap.textContent = text || "";
  }
  return wrap;
}

function itemSection(className, title, subtitle) {
  const section = h("section", "item-card " + (className || ""));
  if (title) {
    const head = h("div", "item-card-head");
    head.appendChild(h("h2", "item-card-title", title));
    if (subtitle) head.appendChild(h("span", "muted small", subtitle));
    section.appendChild(head);
  }
  return section;
}

function navigateToItem(host, number) {
  saveBoardState();
  window.history.pushState({ view: "item" }, "", "/item/" + encodeURIComponent(host) + "/" + number);
  showItemView(host, number);
}

function copyItemLink() {
  const url = window.location.origin + window.location.pathname;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(url).then(
      () => toast("Link copied"),
      () => toast("Copy failed — select the address bar"),
    );
  } else {
    toast("Copy failed — select the address bar");
  }
}

function backToBoard() {
  window.history.pushState({ view: "board" }, "", "/");
  showBoardView();
}

function itemMatchesRoute(host, number) {
  return Boolean(
    state.item &&
      state.item.item &&
      state.item.item.host_id === host &&
      Number(state.item.item.number) === number &&
      !state.itemError,
  );
}

function captureItemViewState() {
  const lightbox = document.getElementById("lightbox");
  return {
    scrollY: window.scrollY || 0,
    openDetails: captureOpenDetailKeys(),
    lightboxOpen: Boolean(lightbox && !lightbox.hidden),
    lightboxSha: state.gallery[state.lightboxIndex] ? state.gallery[state.lightboxIndex].sha256 : "",
  };
}

function restoreItemViewState(snapshot) {
  if (!snapshot) return;
  restoreOpenDetailKeys(snapshot.openDetails);
  if (snapshot.lightboxOpen) {
    if (!state.gallery.length) {
      closeLightbox();
    } else {
      let index = state.gallery.findIndex((ref) => ref.sha256 === snapshot.lightboxSha);
      if (index < 0) index = Math.min(state.lightboxIndex, state.gallery.length - 1);
      openLightbox(index);
    }
  }
  if (typeof snapshot.scrollY === "number") window.scrollTo(0, snapshot.scrollY);
}

function setItemViewBodyClass(active) {
  if (document.body && document.body.classList) {
    document.body.classList.toggle("is-item-view", Boolean(active));
  }
}

function showItemView(host, number) {
  setItemViewBodyClass(true);
  state.view = "item";
  state.itemHost = host;
  state.itemNumber = number;
  document.getElementById("view-board").hidden = true;
  document.getElementById("view-radar").hidden = true;
  document.getElementById("view-item").hidden = false;
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.classList.remove("is-active");
    btn.removeAttribute("aria-current");
  });
  return loadItem(host, number);
}

async function loadItem(host, number, options) {
  const opts = options || {};
  const background = opts.background === true;
  const notifyError = opts.notifyError === true;
  const seq = ++state.itemRequestSeq;
  const cached = itemMatchesRoute(host, number);
  const cold = !cached && !background;
  if (cold) {
    state.itemLoading = true;
    state.itemError = null;
    state.item = null;
    state.itemSignature = "";
    state.itemRefreshError = "";
    state.gallery = [];
    resetRefreshIndicator();
    renderItem();
  }
  try {
    if (!state.config) await loadConfig();
    const payload = await fetchJSON("/api/items/" + encodeURIComponent(host) + "/" + number);
    if (seq !== state.itemRequestSeq || state.view !== "item") return;
    const sig = signatureOf(payload);
    if (cached && sig === state.itemSignature) {
      state.itemRefreshError = "";
      markRefreshSuccess();
      return;
    }
    const snapshot = cached ? captureItemViewState() : null;
    state.item = payload;
    state.itemError = null;
    state.itemRefreshError = "";
    state.itemSignature = sig;
    state.gallery = ((payload.detail && payload.detail.media) || []).filter((m) => m.available && m.sha256);
    const item = payload.item || {};
    document.title = "#" + (item.number !== undefined ? item.number : number) + " · " + (item.title || "");
    if (snapshot) {
      renderItem();
      restoreItemViewState(snapshot);
    } else if (!cold) {
      renderItem();
    }
    markRefreshSuccess();
  } catch (err) {
    if (seq !== state.itemRequestSeq || state.view !== "item") return;
    if (cached || background) {
      state.itemRefreshError = String(err.message);
      markRefreshFailure(err);
      if (notifyError) toast("Item load failed: " + err.message);
      return;
    }
    if (String(err.message).indexOf("HTTP 404") === 0) {
      state.itemError = "not_found";
      document.title = "Item not found · Fleet Board";
    } else {
      state.itemError = String(err.message);
      toast("Item load failed: " + err.message);
    }
    markRefreshFailure(err);
  } finally {
    if (seq === state.itemRequestSeq && cold) {
      state.itemLoading = false;
      renderItem();
    }
  }
}

function renderItem() {
  const root = document.getElementById("item-root");
  clear(root);

  if (state.itemLoading) {
    root.appendChild(h("p", "empty-state", "Loading ticket…"));
    return;
  }
  if (state.itemError || !state.item) {
    const missing = h("div", "item-not-found");
    missing.appendChild(h("h1", "item-title", state.itemError === "not_found" ? "Item not found" : "Unable to load item"));
    missing.appendChild(h("p", "muted", state.itemError === "not_found"
      ? "This ticket is not present on that host, or it was removed."
      : "The detail request failed. Try again from the board."));
    missing.appendChild(button("← Back to Board", "button primary", backToBoard));
    root.appendChild(missing);
    return;
  }

  const payload = state.item;
  const item = payload.item || {};
  const detail = payload.detail || null;
  const summary = document.getElementById("host-summary");
  if (summary) {
    clear(summary);
    const online = item.host_online_state === "online";
    summary.appendChild(h("span", "status-dot " + (online ? "is-online" : "is-warn"), "●"));
    summary.appendChild(document.createTextNode(" " + (item.host_label || item.host_id) + (online ? " · Online" : " · Offline")));
  }
  const report = detail ? detail.delivery_report : null;
  const fallbackReport = !report ? completionFallback(item) : null;

  const breadcrumb = h("div", "item-breadcrumb");
  breadcrumb.appendChild(button("← Back to Board", "link-button breadcrumb-back", backToBoard));
  const crumbActions = h("div", "breadcrumb-actions");
  crumbActions.appendChild(button("Copy link", "button ghost small-button", copyItemLink));
  crumbActions.appendChild(h("span", "muted small", "Synced " + fmtRelative(item.host_synced_at_utc)));
  breadcrumb.appendChild(crumbActions);
  root.appendChild(breadcrumb);

  root.appendChild(renderHero(item, detail));

  const attention = renderAttention(item);
  if (attention) root.appendChild(attention);

  const layout = h("div", "item-layout");
  const main = h("div", "item-main");
  const sidebar = h("aside", "item-sidebar", "");

  const pinned = report || fallbackReport;
  if (pinned) main.appendChild(renderDeliveryReport(pinned));
  if (detail && (detail.media || []).length) main.appendChild(renderGallery(detail.media));
  main.appendChild(renderGoal(item));
  main.appendChild(renderTimeline(item, detail));
  if (!detail) {
    const degraded = h("p", "note note--warning degraded-note", "Detailed timeline not yet synced from this host.");
    main.appendChild(degraded);
  }

  sidebar.appendChild(renderWorkers(item, detail));
  sidebar.appendChild(renderReferences(item, detail));
  sidebar.appendChild(renderMetadata(item, detail));

  layout.appendChild(main);
  layout.appendChild(sidebar);
  root.appendChild(layout);
}

function renderHero(item, detail) {
  const hero = h("header", "item-hero item-card");
  const badges = h("div", "item-badges");
  badges.appendChild(h("span", "chip chip--status chip--" + item.status, STATUS_LABELS[item.status] || item.status));
  badges.appendChild(h("span", "card-number", "#" + item.number));
  badges.appendChild(hostBadge(item));
  badges.appendChild(activityBadge(item));
  for (const project of item.projects || []) {
    badges.appendChild(h("span", "chip chip--project", project));
  }
  hero.appendChild(badges);
  hero.appendChild(h("h1", "item-title", item.title || "Untitled item"));

  const parts = [];
  if (item.created_at) parts.push("Created " + fmtLocal(item.created_at));
  if (item.updated_at) parts.push("Updated " + fmtRelative(item.updated_at));
  if (item.closed_at) parts.push("Closed " + fmtLocal(item.closed_at));
  parts.push("v" + (detail ? detail.version : item.version || 0));
  if (detail) parts.push((detail.events || []).length + " events");
  if (detail) parts.push((detail.media || []).filter((m) => m.available).length + " screenshots");
  hero.appendChild(h("p", "item-meta muted", parts.join(" · ")));
  return hero;
}

function renderAttention(item) {
  let kind = "";
  let title = "";
  let body = "";
  if (item.question && (item.status === "needs_you" || item.status === "waiting")) {
    kind = "is-question";
    title = "Needs Your Decision";
    body = item.question;
  } else if (item.effective_activity_state === "stale_working") {
    kind = "is-stale";
    title = "Stale Working";
    body = "The worker was last seen running before this host stopped syncing. Treat it as stale, not live.";
  } else if (item.wait_note) {
    kind = "is-waiting";
    title = "Waiting On";
    body = item.wait_note;
  }
  if (!title) return null;
  const banner = h("div", "attention-banner " + kind);
  banner.appendChild(h("strong", "", title));
  banner.appendChild(h("p", "", body));
  return banner;
}

function completionFallback(item) {
  if (item.status !== "done") return null;
  if (item.close_note) {
    return { source: "close_note", body: item.close_note, author_label: "Owner", at: item.closed_at, images: [] };
  }
  const dispatches = (item.links || [])
    .filter((link) => link.kind === "dispatch" && link.report_body)
    .sort((a, b) => String(b.settled_at || "").localeCompare(String(a.settled_at || "")));
  if (dispatches.length) {
    const link = dispatches[0];
    return {
      source: "dispatch_report",
      body: link.report_body,
      author_label: link.agent || link.title || "Worker",
      at: link.settled_at,
      images: [],
    };
  }
  return null;
}

function renderDeliveryReport(report) {
  const card = itemSection("delivery-report", "", "");
  const head = h("div", "delivery-head");
  head.appendChild(h("span", "delivery-tag", report.source === "comment" ? "Delivery Report" : "Completion Summary"));
  head.appendChild(h("span", "muted small", (report.author_label || "Unknown") + (report.at ? " · " + fmtLocal(report.at) : "")));
  card.appendChild(head);
  card.appendChild(markdownNode(report.body || "", "md delivery-body"));
  if (report.images && report.images.length) {
    card.appendChild(renderThumbRow(report.images));
  }
  return card;
}

function renderThumbRow(refs) {
  const row = h("div", "thumb-row");
  for (const ref of refs) {
    if (!ref.available || !ref.sha256) {
      row.appendChild(h("span", "thumb-missing small muted", "Screenshot unavailable · " + (ref.name || "attachment")));
      continue;
    }
    const btn = h("button", "thumb-button");
    btn.type = "button";
    btn.setAttribute("aria-label", "Open screenshot " + (ref.name || ""));
    const img = h("img", "thumb-image");
    img.src = "/api/media/" + encodeURIComponent(ref.sha256);
    img.alt = ref.name || "screenshot";
    img.loading = "lazy";
    btn.appendChild(img);
    btn.addEventListener("click", () => openLightboxBySha(ref.sha256));
    row.appendChild(btn);
  }
  return row;
}

function renderGallery(media) {
  const card = itemSection("gallery-card", "Evidence Screenshots", media.filter((m) => m.available).length + " available");
  const grid = h("div", "gallery-grid");
  for (const ref of media) {
    if (!ref.available || !ref.sha256) {
      const missing = h("div", "gallery-tile gallery-tile--missing");
      missing.appendChild(h("span", "gallery-missing-icon", "—"));
      missing.appendChild(h("span", "small muted", "Screenshot unavailable · " + (ref.name || "attachment")));
      grid.appendChild(missing);
      continue;
    }
    const btn = h("button", "gallery-tile");
    btn.type = "button";
    btn.setAttribute("aria-label", "Open screenshot " + (ref.name || ""));
    const img = h("img", "gallery-image");
    img.src = "/api/media/" + encodeURIComponent(ref.sha256);
    img.alt = ref.name || "screenshot";
    img.loading = "lazy";
    img.addEventListener("error", () => {
      img.remove();
      btn.appendChild(h("span", "gallery-missing-icon", "—"));
      btn.appendChild(h("span", "small muted", "Screenshot unavailable · " + (ref.name || "")));
    });
    btn.appendChild(img);
    btn.appendChild(h("span", "gallery-caption", ref.name || "screenshot"));
    btn.addEventListener("click", () => openLightboxBySha(ref.sha256));
    grid.appendChild(btn);
  }
  card.appendChild(grid);
  return card;
}

function renderGoal(item) {
  const card = itemSection("goal-card", "Original Goal & Done Means", "");
  if (item.description) {
    card.appendChild(h("h3", "subhead", "Goal / Description"));
    card.appendChild(markdownNode(item.description));
  }
  if (item.done_means) {
    card.appendChild(h("h3", "subhead", "Done Means / Oracle"));
    card.appendChild(markdownNode(item.done_means));
  }
  if (!item.description && !item.done_means) {
    card.appendChild(h("p", "muted", "No goal text was published for this ticket."));
  }
  return card;
}

function eventTime(ev) {
  return parseDate(ev.at);
}

function renderTimeline(item, detail) {
  const card = itemSection("timeline-card", "Activity & Approval Timeline", "");
  const toolbar = h("div", "timeline-toolbar");
  const filters = [
    ["all", "All"],
    ["talk", "Comments & Q&A"],
    ["system", "Status & Links"],
  ];
  for (const [value, label] of filters) {
    toolbar.appendChild(button(label, "chip chip--filter" + (state.timelineFilter === value ? " is-active" : ""), () => {
      state.timelineFilter = value;
      renderItem();
    }));
  }
  toolbar.appendChild(button(state.timelineOrder === "asc" ? "Oldest → Newest" : "Newest → Oldest", "button ghost small-button", () => {
    state.timelineOrder = state.timelineOrder === "asc" ? "desc" : "asc";
    renderItem();
  }));
  card.appendChild(toolbar);

  let events = detail ? (detail.events || []).slice() : [];
  if (!detail) {
    events = (item.recent_comments || []).map((comment, index) => ({
      id: "comment-" + index,
      kind: "commented",
      actor_kind: "unknown",
      actor_label: comment.author || "unknown",
      at: comment.created_at,
      text: comment.body,
      images: [],
    }));
  }
  events = events.filter((ev) => {
    if (state.timelineFilter === "all") return true;
    const talk = ev.kind === "commented";
    return state.timelineFilter === "talk" ? talk : !talk;
  });
  if (state.timelineOrder === "asc") {
    events.sort((a, b) => {
      const at = eventTime(a);
      const bt = eventTime(b);
      if (at && bt && at.getTime() !== bt.getTime()) return at.getTime() - bt.getTime();
      return String(a.id || "").localeCompare(String(b.id || ""), undefined, { numeric: true });
    });
  } else {
    events.reverse();
  }

  if (!events.length) {
    card.appendChild(h("p", "muted", "No activity matches this filter."));
    return card;
  }

  const pinnedId = detail && detail.delivery_report ? detail.delivery_report.event_id : "";
  const answers = {};
  for (const ev of (detail ? detail.events || [] : [])) {
    if (ev.answers_id) answers[ev.answers_id] = ev;
  }
  for (const ev of events) {
    card.appendChild(renderEvent(ev, pinnedId, answers));
  }
  return card;
}

function renderEvent(ev, pinnedId, answers) {
  if (ev.ask) return renderAskEvent(ev, pinnedId, answers);
  if (ev.answers_id) return renderAnswerEvent(ev, pinnedId);
  if (ev.kind === "status") return renderStatusEvent(ev);
  if (ev.kind === "linked") return renderLinkedEvent(ev);
  if (ev.kind === "made") return renderGenericEvent(ev, "Item created");
  if (ev.kind === "wait_ended") return renderGenericEvent(ev, "Wait ended");
  return renderCommentEvent(ev, pinnedId);
}

function renderCommentEvent(ev, pinnedId) {
  const entry = h("article", "event event--comment");
  const head = h("div", "event-head");
  head.appendChild(h("span", "event-actor", ev.actor_label || "Unknown"));
  if (pinnedId && ev.id === pinnedId) head.appendChild(h("span", "chip chip--pinned", "Pinned above"));
  if (ev.at) head.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(head);
  if (ev.text) entry.appendChild(markdownNode(ev.text, "md event-body"));
  if (ev.images && ev.images.length) entry.appendChild(renderThumbRow(ev.images));
  return entry;
}

function renderAskEvent(ev, pinnedId, answers) {
  const entry = h("article", "event event--ask");
  const head = h("div", "event-head");
  head.appendChild(h("span", "event-actor", ev.actor_label || "Unknown"));
  head.appendChild(h("span", "chip chip--ask", "Approval Request"));
  if (pinnedId && ev.id === pinnedId) head.appendChild(h("span", "chip chip--pinned", "Pinned above"));
  if (ev.at) head.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(head);
  if (ev.ask.context) entry.appendChild(markdownNode(ev.ask.context, "md event-body"));
  const list = h("ol", "ask-questions");
  for (const question of ev.ask.questions || []) {
    const li = h("li", "ask-question");
    li.appendChild(h("p", "ask-prompt", question.prompt || ""));
    const options = h("ul", "ask-options");
    (question.options || []).forEach((option, index) => {
      const opt = h("li", "ask-option");
      if (typeof question.recommended === "number" && question.recommended === index) {
        opt.classList.add("is-recommended");
        opt.appendChild(h("span", "chip chip--recommended", "Recommended"));
      }
      opt.appendChild(document.createTextNode(option));
      options.appendChild(opt);
    });
    li.appendChild(options);
    const answer = answers[ev.id];
    if (answer) {
      li.appendChild(h("p", "ask-answer", "Answer: " + (answer.text || "recorded")));
    }
    list.appendChild(li);
  }
  entry.appendChild(list);
  return entry;
}

function renderAnswerEvent(ev, pinnedId) {
  const entry = h("article", "event event--answer");
  const head = h("div", "event-head");
  head.appendChild(h("span", "event-actor", ev.actor_label || "Owner"));
  head.appendChild(h("span", "chip chip--answer", "Owner Decision"));
  if (pinnedId && ev.id === pinnedId) head.appendChild(h("span", "chip chip--pinned", "Pinned above"));
  if (ev.at) head.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(head);
  if (ev.text) entry.appendChild(markdownNode(ev.text, "md event-body"));
  if (ev.skipped && ev.skipped.length) {
    const skipped = h("ul", "skipped-answers");
    for (const text of ev.skipped) skipped.appendChild(h("li", "", "Skipped: " + text));
    entry.appendChild(skipped);
  }
  return entry;
}

function renderStatusEvent(ev) {
  const entry = h("article", "event event--status");
  const line = h("div", "status-line");
  line.appendChild(h("span", "event-actor", ev.actor_label || "Orca"));
  line.appendChild(h("span", "chip chip--kind", "Status"));
  if (ev.status_from || ev.status_to) {
    line.appendChild(h("span", "status-transition", (STATUS_LABELS[ev.status_from] || ev.status_from || "?") + " → " + (STATUS_LABELS[ev.status_to] || ev.status_to || "?")));
  }
  if (ev.cause) line.appendChild(h("span", "muted small", "cause: " + ev.cause));
  if (ev.at) line.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(line);
  if (ev.text) entry.appendChild(markdownNode(ev.text, "md event-note"));
  return entry;
}

function renderLinkedEvent(ev) {
  const entry = h("article", "event event--linked");
  const head = h("div", "event-head");
  head.appendChild(h("span", "event-actor", ev.actor_label || "Orca"));
  head.appendChild(h("span", "chip chip--kind", "Linked"));
  if (ev.at) head.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(head);
  const list = h("div", "linked-pills");
  for (const link of ev.links || []) list.appendChild(h("span", "chip chip--link", link));
  if (ev.text) entry.appendChild(markdownNode(ev.text, "md event-note"));
  entry.appendChild(list);
  return entry;
}

function renderGenericEvent(ev, fallbackLabel) {
  const entry = h("article", "event event--generic");
  const head = h("div", "event-head");
  head.appendChild(h("span", "event-actor", ev.actor_label || "Orca"));
  head.appendChild(h("span", "chip chip--kind", ev.kind === "wait_ended" ? "Wait" : "Event"));
  if (ev.at) head.appendChild(h("span", "event-time muted small", fmtLocal(ev.at)));
  entry.appendChild(head);
  const text = ev.text || fallbackLabel;
  if (text) entry.appendChild(markdownNode(text, "md event-note"));
  return entry;
}

function renderWorkers(item, detail) {
  const card = itemSection("workers-card", "Live & Linked Workers", "");
  const workers = (item.live_activity && item.live_activity.active_workers) || [];
  if (workers.length) {
    const list = h("ul", "worker-list");
    for (const worker of workers) {
      const li = h("li", "worker worker--live");
      li.appendChild(h("span", "mono", worker.dispatch_id || "unknown"));
      li.appendChild(h("span", "muted small", (worker.agent || "unknown agent") + " · " + (worker.host || "unknown host")));
      if (worker.started_at) li.appendChild(h("span", "muted small", "started " + fmtLocal(worker.started_at)));
      list.appendChild(li);
    }
    card.appendChild(list);
  } else {
    card.appendChild(h("p", "muted", "No live worker attached."));
  }
  const dispatches = (item.links || []).filter((link) => link.kind === "dispatch" && link.report_body);
  dispatches.forEach((link, index) => {
    const details = document.createElement("details");
    details.className = "worker-report";
    details.dataset.detailKey = "worker-report:" + index + ":" + (link.ref || link.title || "");
    details.appendChild(h("summary", "", link.report_subject || link.title || "Worker report"));
    details.appendChild(markdownNode(link.report_body, "md report-body-md"));
    if (link.settled_at) details.appendChild(h("p", "muted small", "Settled " + fmtLocal(link.settled_at)));
    card.appendChild(details);
  });
  return card;
}

function classifyUrl(url, hint) {
  const label = hint || url;
  try {
    const parsed = new URL(url);
    if (parsed.host === "github.com") {
      const parts = parsed.pathname.split("/").filter(Boolean);
      if (parts.length >= 4 && parts[2] === "pull") {
        return { kind: "github_pr", label: parts[0] + "/" + parts[1] + "#" + parts[3], url: parsed.href };
      }
      if (parts.length >= 4 && parts[2] === "commit") {
        return { kind: "github_commit", label: parts[0] + "/" + parts[1] + "@" + parts[3].slice(0, 7), url: parsed.href };
      }
      if (parts.length >= 5 && parts[2] === "releases" && parts[3] === "tag") {
        return { kind: "github_tag", label: parts[0] + "/" + parts[1] + "@" + parts.slice(4).join("/"), url: parsed.href };
      }
    }
  } catch (err) {
    return null;
  }
  return { kind: hint === "live_url" ? "live_url" : "url", label: label, url: url };
}

function fallbackReferences(item) {
  const out = [];
  const seen = new Set();
  const push = (ref) => {
    if (!ref || !ref.url || seen.has(ref.url)) return;
    seen.add(ref.url);
    out.push(ref);
  };
  for (const link of item.links || []) {
    if (link.url) {
      const hint = link.kind === "pr" ? "github_pr" : link.kind === "url" ? "live_url" : null;
      push(classifyUrl(link.url, hint));
    } else if (link.kind === "pr" && link.ref) {
      const match = /^([^/]+)\/([^#]+)#(\d+)$/.exec(link.ref);
      if (match) push({ kind: "github_pr", label: match[1] + "/" + match[2] + "#" + match[3], url: "https://github.com/" + match[1] + "/" + match[2] + "/pull/" + match[3] });
    }
  }
  const texts = [item.description, item.done_means, item.close_note, item.question, (item.recent_comments || []).map((c) => c.body).join("\n")];
  if (window.FleetMarkdown) {
    for (const text of texts) {
      for (const url of window.FleetMarkdown.extractUrls(text || "")) {
        push(classifyUrl(url));
      }
    }
  }
  return out;
}

function renderReferences(item, detail) {
  const card = itemSection("references-card", "Clickable References", "");
  const refs = detail && (detail.references || []).length ? detail.references : fallbackReferences(item);
  if (!refs.length) {
    card.appendChild(h("p", "muted", "No external references recorded."));
    return card;
  }
  const groups = [
    ["Live URLs", ["live_url", "url"]],
    ["Pull Requests", ["github_pr"]],
    ["Commits & Tags", ["github_commit", "github_tag"]],
  ];
  const grouped = new Set();
  for (const [label, kinds] of groups) {
    const items = refs.filter((ref) => kinds.includes(ref.kind));
    if (!items.length) continue;
    items.forEach((ref) => grouped.add(ref));
    card.appendChild(h("h3", "subhead", label));
    const list = h("ul", "reference-list");
    for (const ref of items) {
      const li = document.createElement("li");
      const anchor = externalLink(ref.url, ref.label || ref.url, "reference-link");
      li.appendChild(anchor || h("span", "", ref.label || ref.url));
      list.appendChild(li);
    }
    card.appendChild(list);
  }
  const rest = refs.filter((ref) => !grouped.has(ref));
  if (rest.length) {
    card.appendChild(h("h3", "subhead", "Other"));
    const list = h("ul", "reference-list");
    for (const ref of rest) {
      const li = document.createElement("li");
      const anchor = externalLink(ref.url, ref.label || ref.url, "reference-link");
      li.appendChild(anchor || h("span", "", ref.label || ref.url));
      list.appendChild(li);
    }
    card.appendChild(list);
  }
  return card;
}

function renderMetadata(item, detail) {
  const card = itemSection("metadata-card", "Ticket Metadata", "");
  const meta = h("div", "item-meta-grid");
  meta.appendChild(metaRow("Host", item.host_label || item.host_id));
  meta.appendChild(metaRow("Card key", item.card_key || item.host_id + ":" + item.uid));
  meta.appendChild(metaRow("Version", String(detail ? detail.version : item.version || 0)));
  meta.appendChild(metaRow("Created", fmtLocal(item.created_at)));
  meta.appendChild(metaRow("Updated", fmtLocal(item.updated_at)));
  if (item.closed_at) meta.appendChild(metaRow("Closed", fmtLocal(item.closed_at)));
  if (detail) meta.appendChild(metaRow("Fetched", fmtLocal(detail.fetched_at_utc)));
  card.appendChild(meta);
  card.appendChild(h("p", "muted small", "Read-only view. Edit this item in Orca on " + (item.host_label || item.host_id) + "."));
  return card;
}

/* ---------- screenshot lightbox ---------- */

function openLightboxBySha(sha) {
  const index = state.gallery.findIndex((ref) => ref.sha256 === sha);
  openLightbox(index >= 0 ? index : 0);
}

function openLightbox(index) {
  if (!state.gallery.length) return;
  state.lightboxIndex = (index + state.gallery.length) % state.gallery.length;
  const ref = state.gallery[state.lightboxIndex];
  const img = document.getElementById("lightbox-image");
  img.src = "/api/media/" + encodeURIComponent(ref.sha256);
  img.alt = ref.name || "screenshot";
  document.getElementById("lightbox-caption").textContent = (ref.name || "Screenshot") + " · " + (state.lightboxIndex + 1) + " / " + state.gallery.length;
  document.getElementById("lightbox").hidden = false;
  document.body.classList.add("lightbox-open");
  document.getElementById("lightbox-close").focus();
}

function closeLightbox() {
  document.getElementById("lightbox").hidden = true;
  document.getElementById("lightbox-image").removeAttribute("src");
  document.body.classList.remove("lightbox-open");
}

function stepLightbox(delta) {
  if (!state.gallery.length) return;
  openLightbox(state.lightboxIndex + delta);
}

/* ---------- radar ---------- */

function renderRadarWeeks() {
  const select = document.getElementById("radar-week");
  const sig = signatureOf({ weeks: state.radarWeeks, week: state.radarWeek });
  if (select.firstChild && sig === state.radarWeeksRenderSignature) return;
  state.radarWeeksRenderSignature = sig;
  clear(select);
  if (!state.radarWeeks.length) {
    const option = document.createElement("option");
    option.value = "latest";
    option.textContent = "No weeks published";
    select.appendChild(option);
    select.disabled = true;
    return;
  }
  select.disabled = false;
  state.radarWeeks.forEach((entry, index) => {
    const option = document.createElement("option");
    option.value = entry.week;
    option.textContent = entry.week + (index === 0 ? " (Latest)" : "");
    if (entry.week === state.radarWeek || (index === 0 && state.radarWeek === "latest")) {
      option.selected = true;
    }
    select.appendChild(option);
  });
}

function decisionBadgeClass(action) {
  if (action === "switch") return "is-switch";
  if (action === "ab_test") return "is-test";
  return "is-keep";
}

function stackLine(label, role) {
  const row = h("div", "stack-line");
  row.appendChild(h("span", "stack-label", label));
  row.appendChild(h("span", "stack-value", role.plan || "—"));
  if (Array.isArray(role.models) && role.models.length) {
    row.appendChild(h("span", "mono muted small", role.models.join(", ")));
  }
  return row;
}

function renderDecision() {
  const wrap = document.getElementById("radar-decision");
  clear(wrap);
  if (state.radarLoading && !state.radar) {
    wrap.appendChild(h("p", "empty-state", "Loading weekly radar…"));
    return;
  }
  if (!state.radar) {
    wrap.appendChild(h("p", "empty-state", "No radar snapshots published yet. Run bin/fleet publish-radar to populate this view."));
    return;
  }
  const radar = state.radar;
  const decision = radar.decision || {};
  const stack = radar.active_stack || {};

  const card = h("section", "decision-card");
  const left = h("div", "decision-left");
  left.appendChild(h("span", "decision-badge " + decisionBadgeClass(decision.action), (decision.badge_label || "Decision").toUpperCase()));
  left.appendChild(h("h2", "decision-headline", decision.headline || ""));
  const rationale = h("ul", "rationale");
  for (const reason of decision.rationale || []) {
    rationale.appendChild(h("li", "", reason));
  }
  left.appendChild(rationale);
  if (decision.policy_diff_summary) {
    const details = document.createElement("details");
    details.className = "policy-diff";
    details.dataset.detailKey = "radar-policy-diff";
    details.appendChild(h("summary", "", "Proposed policy diff"));
    details.appendChild(h("pre", "report-body", decision.policy_diff_summary));
    left.appendChild(details);
  }
  card.appendChild(left);

  const right = h("aside", "decision-right");
  const stackBlock = h("div", "stack-block");
  stackBlock.appendChild(h("h3", "", "Active Stack"));
  stackBlock.appendChild(stackLine("Brain", stack.brain || {}));
  stackBlock.appendChild(stackLine("Hands", stack.hands || {}));
  if (stack.local) {
    const local = h("div", "stack-line");
    local.appendChild(h("span", "stack-label", "Local"));
    local.appendChild(h("span", "stack-value", stack.local.active_model || "No active local model"));
    stackBlock.appendChild(local);
    if (stack.local.hardware_profile) {
      stackBlock.appendChild(h("p", "muted small", stack.local.hardware_profile + (stack.local.upgrade_target ? " · upgrade target: " + stack.local.upgrade_target : "")));
    }
  }
  right.appendChild(stackBlock);

  const totals = h("dl", "totals");
  const addTotal = (label, value, cls) => {
    totals.appendChild(h("dt", "", label));
    const dd = h("dd", cls || "", value);
    totals.appendChild(dd);
  };
  addTotal("Est. spend", fmtCAD(stack.total_monthly_cad), "total-strong");
  addTotal("USD equivalent", fmtUSD(stack.total_monthly_usd));
  const delta = typeof decision.monthly_delta_cad === "number" ? decision.monthly_delta_cad : 0;
  addTotal("Monthly delta", (delta > 0 ? "+" : "") + fmtCAD(delta), delta > 0 ? "delta-up" : delta < 0 ? "delta-down" : "muted");
  addTotal("FX", "1 USD = " + fmtNumber(radar.fx_rate_usd_to_cad, 4) + " CAD" + (radar.fx_date ? " (" + radar.fx_date + ")" : ""));
  addTotal("Confidence", decision.confidence || "—");
  right.appendChild(totals);

  const grafana = isSafeHttpUrl(state.config && state.config.grafana_url);
  if (grafana) {
    const link = externalLink(grafana, "View curves in Grafana ↗", "button primary");
    link.classList.add("button", "primary");
    right.appendChild(link);
  }
  card.appendChild(right);
  wrap.appendChild(card);
}

function radarModels() {
  if (!state.radar) return [];
  const filters = state.radarFilters;
  const query = filters.search.trim().toLowerCase();
  let models = (state.radar.models || []).slice();
  if (filters.tier !== "all") models = models.filter((m) => m.tier === filters.tier);
  if (filters.privacy !== "all") models = models.filter((m) => m.privacy_scope === filters.privacy);
  if (query) {
    models = models.filter((m) =>
      [m.name, m.id, m.provider, m.notes, m.tier, m.privacy_scope].join(" ").toLowerCase().includes(query),
    );
  }
  const dir = filters.sortDir;
  const key = filters.sortKey;
  models.sort((a, b) => {
    let result = 0;
    if (key === "tier") {
      result = (TIER_ORDER[a.tier] ?? 9) - (TIER_ORDER[b.tier] ?? 9);
    } else if (key === "score") {
      result = (a.capabilities?.coding_score ?? -1) - (b.capabilities?.coding_score ?? -1);
    } else if (key === "cad") {
      result = (a.pricing?.estimated_monthly_cad ?? -1) - (b.pricing?.estimated_monthly_cad ?? -1);
    } else if (key === "speed") {
      result = (a.capabilities?.speed_tok_per_s ?? -1) - (b.capabilities?.speed_tok_per_s ?? -1);
    } else {
      result = String(a.name || "").localeCompare(String(b.name || ""));
    }
    if (result === 0) result = String(a.name || "").localeCompare(String(b.name || ""));
    return result * dir;
  });
  return models;
}

function priceCell(model) {
  const pricing = model.pricing || {};
  const wrap = h("div", "price-cell");
  if (pricing.billing_type === "local_hardware") {
    wrap.appendChild(h("span", "mono", "Local HW"));
    if (model.local_fit && typeof model.local_fit.min_vram_gb === "number") {
      wrap.appendChild(h("span", "muted small", model.local_fit.min_vram_gb + " GB VRAM"));
    }
    return wrap;
  }
  if (typeof pricing.subscription_usd_monthly === "number") {
    wrap.appendChild(h("span", "mono", fmtUSD(pricing.subscription_usd_monthly) + "/mo sub"));
  } else {
    wrap.appendChild(h("span", "muted", "No subscription"));
  }
  if (typeof pricing.input_usd_per_1m === "number" || typeof pricing.output_usd_per_1m === "number") {
    wrap.appendChild(
      h("span", "muted small", fmtUSD(pricing.input_usd_per_1m) + " in / " + fmtUSD(pricing.output_usd_per_1m) + " out per 1M"),
    );
  }
  return wrap;
}

function hardwareCell(model) {
  if (model.tier === "local" && model.local_fit) {
    const fit = model.local_fit;
    const wrap = h("div", "hw-cell");
    wrap.appendChild(h("span", fit.fits_current_6gb_vram ? "ok" : "bad", fit.fits_current_6gb_vram ? "✓ current GPU" : "✗ current GPU"));
    wrap.appendChild(h("span", fit.fits_mac_mini_24gb ? "ok" : "muted", fit.fits_mac_mini_24gb ? "✓ 24 GB" : "✗ 24 GB"));
    wrap.appendChild(h("span", fit.fits_mac_mini_64gb ? "ok" : "muted", fit.fits_mac_mini_64gb ? "✓ 64 GB" : "✗ 64 GB"));
    return wrap;
  }
  const caps = model.capabilities || {};
  const wrap = h("div", "hw-cell");
  if (typeof caps.speed_tok_per_s === "number") wrap.appendChild(h("span", "mono", fmtNumber(caps.speed_tok_per_s, 0) + " tok/s"));
  if (typeof caps.context_k === "number") wrap.appendChild(h("span", "muted small", caps.context_k + "k ctx"));
  if (!wrap.childNodes.length) wrap.appendChild(h("span", "muted", "—"));
  return wrap;
}

function sortHeader(label, key, className) {
  const th = document.createElement("th");
  if (className) th.className = className;
  const active = state.radarFilters.sortKey === key;
  const btn = button(label + (active ? (state.radarFilters.sortDir === 1 ? " ↕" : " ↕") : ""), "sort-button" + (active ? " is-active" : ""), () => {
    if (state.radarFilters.sortKey === key) {
      state.radarFilters.sortDir *= -1;
    } else {
      state.radarFilters.sortKey = key;
      state.radarFilters.sortDir = 1;
    }
    renderRadarTable();
  });
  btn.setAttribute("aria-label", "Sort by " + label);
  th.appendChild(btn);
  if (active) th.setAttribute("aria-sort", state.radarFilters.sortDir === 1 ? "ascending" : "descending");
  return th;
}

function modelDetailRow(model) {
  const row = document.createElement("tr");
  row.className = "model-detail";
  const cell = document.createElement("td");
  cell.colSpan = 7;
  const grid = h("div", "model-detail-grid");
  const facts = [
    ["Status", model.status],
    ["ID", model.id],
    ["Release", model.release_date || "—"],
    ["Pricing verified", model.pricing?.pricing_verified_at || "—"],
    ["Benchmark", model.capabilities?.benchmark_name || "—"],
    ["Privacy scope", model.privacy_scope],
  ];
  for (const [label, value] of facts) {
    factsRow(grid, label, value);
  }
  cell.appendChild(grid);
  if (model.notes) cell.appendChild(h("p", "pre-wrap", model.notes));
  if (model.local_fit && model.local_fit.verdict) {
    cell.appendChild(h("p", "note-inline", "Hardware verdict: " + model.local_fit.verdict));
  }
  const source = model.pricing && model.pricing.source_url ? externalLink(model.pricing.source_url, "Pricing source ↗", "small-link") : null;
  if (source) cell.appendChild(source);
  row.appendChild(cell);
  return row;
}

function factsRow(grid, label, value) {
  const wrap = h("div", "fact");
  wrap.appendChild(h("span", "meta-label", label));
  wrap.appendChild(h("span", "meta-value", value));
  grid.appendChild(wrap);
}

function renderRadarTable() {
  const wrap = document.getElementById("radar-table-wrap");
  clear(wrap);
  if (!state.radar) return;
  const models = radarModels();
  if (!models.length) {
    wrap.appendChild(h("p", "empty-state", "No models match the current filters."));
    return;
  }
  const table = h("table", "model-table");
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  headRow.appendChild(sortHeader("Model", "name", "col-model"));
  headRow.appendChild(sortHeader("Tier", "tier"));
  headRow.appendChild(h("th", "", "Privacy"));
  headRow.appendChild(h("th", "", "Price (USD)"));
  headRow.appendChild(sortHeader("CAD/mo", "cad"));
  headRow.appendChild(sortHeader("Score", "score"));
  headRow.appendChild(sortHeader("Speed / HW", "speed"));
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  for (const model of models) {
    const row = document.createElement("tr");
    row.className = "model-row" + (model.status === "avoid" ? " is-avoid" : "");

    const nameCell = document.createElement("td");
    const nameWrap = h("div", "model-name");
    nameWrap.appendChild(h("strong", "", model.name || model.id));
    nameWrap.appendChild(h("span", "muted small", model.provider || ""));
    if (model.is_new_this_week) nameWrap.appendChild(h("span", "chip chip--new", "NEW"));
    if (model.status) nameWrap.appendChild(h("span", "chip chip--status chip--" + model.status, model.status));
    nameCell.appendChild(nameWrap);
    const toggle = button(state.expandedModels.has(model.id) ? "Hide details" : "Details", "link-button", (event) => {
      event.stopPropagation();
      if (state.expandedModels.has(model.id)) state.expandedModels.delete(model.id);
      else state.expandedModels.add(model.id);
      renderRadarTable();
    });
    toggle.setAttribute("aria-expanded", state.expandedModels.has(model.id) ? "true" : "false");
    nameCell.appendChild(toggle);
    nameCell.dataset.label = "Model";
    row.appendChild(nameCell);

    const tierTd = h("td", "", TIER_LABELS[model.tier] || model.tier);
    tierTd.dataset.label = "Tier";
    row.appendChild(tierTd);
    const privacyTd = h("td", "mono small", model.privacy_scope || "—");
    privacyTd.dataset.label = "Privacy";
    row.appendChild(privacyTd);
    const priceTd = document.createElement("td");
    priceTd.dataset.label = "Price (USD)";
    priceTd.appendChild(priceCell(model));
    row.appendChild(priceTd);

    const cad = model.pricing && typeof model.pricing.estimated_monthly_cad === "number" ? fmtCAD(model.pricing.estimated_monthly_cad) : "—";
    const cadTd = h("td", "mono", cad);
    cadTd.dataset.label = "CAD/mo";
    row.appendChild(cadTd);

    const score = model.capabilities && typeof model.capabilities.coding_score === "number" ? fmtNumber(model.capabilities.coding_score, 1) : "—";
    const scoreTd = document.createElement("td");
    scoreTd.dataset.label = "Score";
    scoreTd.appendChild(h("span", "mono", score));
    if (model.capabilities && model.capabilities.benchmark_name) {
      scoreTd.appendChild(h("span", "muted small", model.capabilities.benchmark_name));
    }
    row.appendChild(scoreTd);

    const hwTd = document.createElement("td");
    hwTd.dataset.label = "Speed / HW";
    hwTd.appendChild(hardwareCell(model));
    row.appendChild(hwTd);
    tbody.appendChild(row);

    if (state.expandedModels.has(model.id)) {
      tbody.appendChild(modelDetailRow(model));
    }
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
}

function renderRadarTiers() {
  const wrap = document.getElementById("radar-tiers");
  clear(wrap);
  const options = [["all", "All tiers"], ["frontier_brain", "Frontier Brain"], ["budget_hands", "Budget Hands"], ["local", "Local"]];
  for (const [value, label] of options) {
    wrap.appendChild(
      button(label, "chip chip--filter" + (state.radarFilters.tier === value ? " is-active" : ""), () => {
        state.radarFilters.tier = value;
        renderRadar();
      }),
    );
  }
}

function renderRadarMeta() {
  const generated = document.getElementById("radar-generated");
  const fx = document.getElementById("radar-fx");
  const verified = document.getElementById("radar-verified");
  const radar = state.radar;
  if (!radar) {
    generated.textContent = "";
    fx.textContent = "";
    verified.hidden = true;
    return;
  }
  generated.textContent = "Generated " + fmtLocal(radar.generated_at);
  fx.textContent = "FX: 1 USD = " + fmtNumber(radar.fx_rate_usd_to_cad, 4) + " CAD";
  verified.hidden = !(radar.decision && radar.decision.verified_by_brain);
}

function renderRadarChanges() {
  const list = document.getElementById("radar-changes");
  clear(list);
  const changes = (state.radar && state.radar.notable_changes) || [];
  if (!changes.length) {
    list.appendChild(h("li", "muted", "No notable changes recorded this week."));
  }
  for (const change of changes) {
    const li = document.createElement("li");
    const line = h("div", "change-line");
    line.appendChild(h("span", "mono muted", change.date || "—"));
    line.appendChild(h("span", "chip chip--tier", TIER_LABELS[change.tier] || change.tier || "market"));
    line.appendChild(h("span", "", change.summary));
    const source = change.source_url ? externalLink(change.source_url, "Source ↗", "small-link") : null;
    if (source) line.appendChild(source);
    li.appendChild(line);
    list.appendChild(li);
  }
}

function renderRadarSources() {
  const wrap = document.getElementById("radar-sources");
  clear(wrap);
  const sources = (state.radar && state.radar.sources) || [];
  if (!sources.length) return;
  wrap.appendChild(h("h3", "", "Sources checked"));
  const list = h("ul", "source-list");
  for (const source of sources) {
    const li = document.createElement("li");
    const anchor = externalLink(source.url, source.name + " ↗", "small-link");
    if (anchor) {
      li.appendChild(anchor);
    } else {
      li.appendChild(h("span", "", source.name));
    }
    if (source.checked_at) li.appendChild(h("span", "muted small", " checked " + source.checked_at));
    list.appendChild(li);
  }
  wrap.appendChild(list);
}

function renderRadar() {
  renderRadarMeta();
  renderDecision();
  renderRadarTiers();
  renderRadarTable();
  renderRadarChanges();
  renderRadarSources();
}

/* ---------- board state, routing & events ---------- */

function saveBoardState() {
  if (state.view !== "board") return;
  const columnScroll = {};
  document.querySelectorAll(".column[data-status]").forEach((column) => {
    const body = column.querySelector(".column-body");
    if (body) columnScroll[column.dataset.status] = body.scrollTop;
  });
  const payload = {
    filters: { ...state.filters },
    mobileStatus: state.mobileStatus,
    mobileStatusExplicit: state.mobileStatusExplicit === true,
    doneExpanded: state.doneExpanded,
    scrollY: window.scrollY,
    columnScroll,
  };
  try {
    window.sessionStorage.setItem(BOARD_STATE_KEY, JSON.stringify(payload));
  } catch (err) {
    /* storage may be unavailable in private contexts */
  }
}

function applyBoardStateFromStorage() {
  let payload = null;
  try {
    const raw = window.sessionStorage.getItem(BOARD_STATE_KEY);
    if (raw) payload = JSON.parse(raw);
  } catch (err) {
    payload = null;
  }
  if (!payload) return false;
  const filters = payload.filters || {};
  state.filters = {
    host: filters.host === undefined ? null : filters.host,
    project: filters.project || "all",
    search: filters.search || "",
    showCanceled: Boolean(filters.showCanceled),
  };
  const storedStatus = payload.mobileStatus;
  const explicit = payload.mobileStatusExplicit === true;
  state.mobileStatusExplicit = explicit;
  state.mobileStatus = pickDefaultMobileStatus(currentStatusCounts(), storedStatus, explicit);
  mobileStatusPinned = explicit;
  state.doneExpanded = Boolean(payload.doneExpanded);

  const search = document.getElementById("search");
  if (search) search.value = state.filters.search;
  const canceled = document.getElementById("show-canceled");
  if (canceled) canceled.checked = state.filters.showCanceled;

  renderBoard();
  window.requestAnimationFrame(() => {
    window.scrollTo(0, payload.scrollY || 0);
    const columnScroll = payload.columnScroll || {};
    document.querySelectorAll(".column[data-status]").forEach((column) => {
      const body = column.querySelector(".column-body");
      const top = columnScroll[column.dataset.status];
      if (body && typeof top === "number") body.scrollTop = top;
    });
  });
  return true;
}

function cancelItemLoad() {
  if (state.view !== "item") return;
  state.itemRequestSeq += 1;
  state.itemLoading = false;
}

function setTab(tab, updateHash) {
  cancelItemLoad();
  setItemViewBodyClass(false);
  state.tab = tab === "radar" ? "radar" : "board";
  state.view = state.tab;
  document.title = (state.config && state.config.site_title) || "Fleet Board";
  document.getElementById("view-item").hidden = true;
  document.getElementById("view-board").hidden = state.tab !== "board";
  document.getElementById("view-radar").hidden = state.tab !== "radar";
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.tab === state.tab;
    btn.classList.toggle("is-active", active);
    if (active) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });
  if (updateHash !== false) {
    const hash = state.tab === "radar" ? "#radar" : "#board";
    if (window.location.hash !== hash) history.replaceState(null, "", hash);
  }
  if (state.tab === "radar") {
    loadRadarWeeks()
      .then(() => {
        renderRadarWeeks();
        return loadRadar(state.radarWeek);
      })
      .catch((err) => {
        markRefreshFailure(err);
        toast("Radar load failed: " + err.message);
      });
    return;
  }
  if (!state.boardLoaded) {
    loadBoard()
      .then(() => {
        markRefreshSuccess();
        if (!applyBoardStateFromStorage()) renderBoard();
      })
      .catch((err) => {
        markRefreshFailure(err);
        toast("Board load failed: " + err.message);
      });
    return;
  }
  if (!applyBoardStateFromStorage()) renderBoard();
}

function selectTab(tab) {
  if (state.view === "item") {
    window.history.pushState({ view: "board" }, "", "/");
  }
  setTab(tab, true);
}

function showBoardView() {
  cancelItemLoad();
  setItemViewBodyClass(false);
  state.view = "board";
  setTab("board", false);
}

function parseHash() {
  const raw = window.location.hash.replace(/^#/, "");
  const [tab, query] = raw.split("?");
  const params = new URLSearchParams(query || "");
  return { tab: tab === "radar" ? "radar" : "board", params };
}

function parseLocation() {
  const match = ITEM_PATH_RE.exec(window.location.pathname);
  if (match) return { view: "item", host: match[1], number: Number(match[2]) };
  return { view: "board" };
}

function handleRoute() {
  const route = parseLocation();
  if (route.view === "item") {
    showItemView(route.host, route.number);
    return;
  }
  state.item = null;
  const parsed = parseHash();
  if (parsed.tab === "radar") {
    setTab("radar", false);
  } else {
    showBoardView();
  }
}

function bindEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => selectTab(btn.dataset.tab));
  });
  const search = document.getElementById("search");
  search.addEventListener("input", () => {
    state.filters.search = search.value;
    renderBoard();
    saveBoardState();
  });
  const canceled = document.getElementById("show-canceled");
  canceled.addEventListener("change", () => {
    state.filters.showCanceled = canceled.checked;
    renderBoard();
    saveBoardState();
  });
  document.getElementById("refresh").addEventListener("click", () => refresh({ userInitiated: true }));
  const signout = document.getElementById("signout");
  if (signout) {
    signout.addEventListener("click", async () => {
      try {
        await fetch("/auth/logout", { method: "POST", headers: { Accept: "application/json" } });
      } finally {
        window.location.assign("/login");
      }
    });
  }

  document.getElementById("lightbox-close").addEventListener("click", closeLightbox);
  document.getElementById("lightbox-prev").addEventListener("click", () => stepLightbox(-1));
  document.getElementById("lightbox-next").addEventListener("click", () => stepLightbox(1));
  document.getElementById("lightbox").addEventListener("click", (event) => {
    if (event.target === event.currentTarget) closeLightbox();
  });
  document.addEventListener("keydown", (event) => {
    const lightbox = document.getElementById("lightbox");
    if (lightbox.hidden) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeLightbox();
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      stepLightbox(-1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      stepLightbox(1);
    }
  });

  document.getElementById("radar-week").addEventListener("change", (event) => {
    loadRadar(event.target.value);
  });
  document.getElementById("radar-privacy").addEventListener("change", (event) => {
    state.radarFilters.privacy = event.target.value;
    renderRadarTable();
  });
  const radarSearch = document.getElementById("radar-search");
  radarSearch.addEventListener("input", () => {
    state.radarFilters.search = radarSearch.value;
    renderRadarTable();
  });
  window.addEventListener("popstate", handleRoute);
  window.addEventListener("hashchange", () => {
    if (parseLocation().view === "item") return;
    const parsed = parseHash();
    if (parsed.tab !== state.tab || state.view === "item") setTab(parsed.tab, false);
  });
  window.addEventListener("beforeunload", saveBoardState);
  window.addEventListener("pagehide", saveBoardState);
}

function scheduleRefresh() {
  window.clearInterval(state.refreshTimer);
  state.refreshTimer = window.setInterval(() => {
    if (isRefreshHidden()) return;
    refresh();
  }, 60000);
}

async function init() {
  bindEvents();
  const route = parseLocation();
  try {
    await loadConfig();
    if (route.view === "item") {
      await showItemView(route.host, route.number);
      scheduleRefresh();
      return;
    }
    await loadBoard();
    renderRadarWeeks();
    markRefreshSuccess();
    const parsed = parseHash();
    if (parsed.tab === "radar") {
      const week = parsed.params.get("week");
      if (week) state.radarWeek = week;
      setTab("radar", false);
    } else {
      const host = parsed.params.get("host");
      setTab("board", false);
      if (host) {
        state.filters.host = host;
        renderBoard();
      }
    }
  } catch (err) {
    markRefreshFailure(err);
    toast("Initial load failed: " + err.message);
  }
  scheduleRefresh();
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", init);
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    pickDefaultMobileStatus,
    signatureOf,
    isRefreshHidden,
    refresh,
    loadItem,
    showItemView,
    init,
    state,
  };
}
