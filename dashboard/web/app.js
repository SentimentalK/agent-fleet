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

const state = {
  tab: "board",
  config: null,
  board: null,
  radarWeeks: [],
  radarWeek: "latest",
  radar: null,
  radarLoading: false,
  filters: { host: null, project: "all", search: "", showCanceled: false },
  mobileStatus: "needs_you",
  doneExpanded: false,
  radarFilters: { tier: "all", privacy: "all", search: "", sortKey: "tier", sortDir: 1 },
  expandedModels: new Set(),
  selectedCard: null,
  refreshTimer: null,
};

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
    window.location.assign("/login");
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

/* ---------- data ---------- */

async function loadConfig() {
  state.config = await fetchJSON("/api/config");
  const title = state.config.site_title || "Fleet Board";
  document.title = title;
  document.getElementById("site-title").textContent = title;
  const link = document.getElementById("grafana-link");
  const grafana = isSafeHttpUrl(state.config.grafana_url);
  if (grafana) {
    link.href = grafana;
    link.hidden = false;
  } else {
    link.hidden = true;
  }
  const signout = document.getElementById("signout");
  if (signout) signout.hidden = !state.config.ui_auth_enabled;
}

async function loadBoard() {
  state.board = await fetchJSON("/api/board");
}

async function loadRadarWeeks() {
  const payload = await fetchJSON("/api/radar/weeks");
  state.radarWeeks = Array.isArray(payload.weeks) ? payload.weeks : [];
  if (!state.radarWeeks.length) {
    state.radar = null;
    state.radarWeek = "latest";
    return;
  }
  const requested = state.radarWeek;
  if (requested !== "latest" && state.radarWeeks.some((w) => w.week === requested)) {
    return;
  }
  state.radarWeek = "latest";
}

async function loadRadar(week) {
  const requested = week || state.radarWeek || "latest";
  const wantsLatest = requested === "latest";
  state.radarLoading = true;
  renderRadar();
  try {
    state.radar = await fetchJSON("/api/radar/" + encodeURIComponent(requested));
    state.radarWeek = wantsLatest ? "latest" : requested;
  } catch (err) {
    if (String(err.message).indexOf("HTTP 404") === 0) {
      state.radar = null;
    } else {
      toast("Radar load failed: " + err.message);
    }
  } finally {
    state.radarLoading = false;
    renderRadarWeeks();
    renderRadar();
  }
}

async function refresh() {
  try {
    await Promise.all([loadConfig(), loadBoard()]);
    if (state.tab === "radar") {
      await loadRadarWeeks();
      await loadRadar(state.radarWeek);
    }
    renderBoard();
    renderRadarWeeks();
    if (state.tab === "radar") renderRadar();
  } catch (err) {
    toast("Refresh failed: " + err.message);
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

function renderCard(item) {
  const card = h("article", "card card--" + item.effective_activity_state);
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.setAttribute("aria-label", item.title + " on " + (item.host_label || item.host_id));
  card.addEventListener("click", () => openDrawer(item));
  card.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openDrawer(item);
    }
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
      renderBoard();
    });
    btn.setAttribute("role", "tab");
    btn.setAttribute("aria-selected", state.mobileStatus === status ? "true" : "false");
    wrap.appendChild(btn);
  }
}

function renderBoard() {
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

/* ---------- detail drawer ---------- */

function drawerSection(title) {
  const section = h("section", "drawer-section");
  section.appendChild(h("h3", "", title));
  return section;
}

function metaRow(label, value) {
  const row = h("div", "meta-row");
  row.appendChild(h("span", "meta-label", label));
  row.appendChild(h("span", "meta-value", value));
  return row;
}

function openDrawer(item) {
  state.selectedCard = item;
  const drawer = document.getElementById("drawer");
  clear(drawer);

  const head = h("div", "drawer-head");
  const titleWrap = h("div", "drawer-title-wrap");
  const badges = h("div", "drawer-badges");
  badges.appendChild(hostBadge(item));
  badges.appendChild(h("span", "chip chip--status chip--" + item.status, STATUS_LABELS[item.status] || item.status));
  badges.appendChild(h("span", "card-number", "#" + item.number));
  titleWrap.appendChild(badges);
  titleWrap.appendChild(h("h2", "drawer-title", item.title));
  head.appendChild(titleWrap);
  head.appendChild(button("×", "icon-button", closeDrawer));
  drawer.appendChild(head);

  const activity = h("div", "drawer-activity");
  activity.appendChild(activityBadge(item));
  activity.appendChild(h("span", "muted", "Synced " + fmtRelative(item.host_synced_at_utc) + " · " + fmtLocal(item.host_synced_at_utc)));
  drawer.appendChild(activity);

  const meta = h("div", "drawer-meta");
  meta.appendChild(metaRow("Host", item.host_label || item.host_id));
  meta.appendChild(metaRow("Projects", (item.projects || []).join(", ") || "general"));
  meta.appendChild(metaRow("Created", fmtLocal(item.created_at)));
  meta.appendChild(metaRow("Updated", fmtLocal(item.updated_at)));
  if (item.closed_at) meta.appendChild(metaRow("Closed", fmtLocal(item.closed_at)));
  drawer.appendChild(meta);

  if (item.effective_activity_state === "stale_working") {
    const notice = h("div", "note note--warning");
    notice.appendChild(h("strong", "", "Host offline"));
    notice.appendChild(document.createTextNode(" — the worker was last seen running before this host stopped syncing. Treat it as stale, not live."));
    drawer.appendChild(notice);
  }

  const workers = (item.live_activity && item.live_activity.active_workers) || [];
  if (workers.length) {
    const section = drawerSection("Live Workers");
    const list = h("ul", "worker-list");
    for (const worker of workers) {
      const li = h("li", "worker");
      li.appendChild(h("span", "mono", worker.dispatch_id || "unknown"));
      li.appendChild(h("span", "muted", (worker.agent || "unknown agent") + " · " + (worker.host || "unknown host")));
      if (worker.started_at) li.appendChild(h("span", "muted", "started " + fmtLocal(worker.started_at)));
      list.appendChild(li);
    }
    section.appendChild(list);
    drawer.appendChild(section);
  }

  if (item.question) {
    const note = h("div", "note note--question");
    note.appendChild(h("strong", "", "Needs your decision"));
    note.appendChild(h("p", "", item.question));
    note.appendChild(h("p", "muted", "Reply in Orca on " + (item.host_label || item.host_id) + " to update this item."));
    drawer.appendChild(note);
  }
  if (item.wait_note) {
    const note = h("div", "note note--wait");
    note.appendChild(h("strong", "", "Waiting On"));
    note.appendChild(h("p", "", item.wait_note));
    drawer.appendChild(note);
  }

  if (item.done_means) {
    const section = drawerSection("Done Means");
    section.appendChild(h("p", "", item.done_means));
    drawer.appendChild(section);
  }
  if (item.description) {
    const section = drawerSection("Description");
    section.appendChild(h("p", "pre-wrap", item.description));
    drawer.appendChild(section);
  }

  const links = Array.isArray(item.links) ? item.links : [];
  if (links.length) {
    const section = drawerSection("Linked Work & References");
    for (const link of links) {
      const entry = h("div", "link-entry");
      const line = h("div", "link-line");
      line.appendChild(h("span", "chip chip--kind", link.kind || "link"));
      if (link.url) {
        const anchor = externalLink(link.url, link.title || link.ref || link.url, "link-title");
        line.appendChild(anchor || h("span", "link-title", link.title || link.ref || ""));
      } else {
        line.appendChild(h("span", "link-title", link.title || link.ref || ""));
      }
      const metaBits = [link.state, link.agent, link.host].filter(Boolean).join(" · ");
      if (metaBits) line.appendChild(h("span", "muted", metaBits));
      entry.appendChild(line);
      if (link.ref && link.ref !== link.title) entry.appendChild(h("div", "mono muted small", link.ref));
      if (link.report_body) {
        const details = document.createElement("details");
        details.appendChild(h("summary", "", link.report_subject || "Worker report"));
        details.appendChild(h("pre", "report-body", link.report_body));
        entry.appendChild(details);
      }
      section.appendChild(entry);
    }
    drawer.appendChild(section);
  }

  const comments = Array.isArray(item.recent_comments) ? item.recent_comments : [];
  if (comments.length) {
    const section = drawerSection("Recent Comments");
    for (const comment of comments) {
      const entry = h("div", "comment");
      entry.appendChild(h("div", "comment-head", (comment.author || "unknown") + " · " + fmtLocal(comment.created_at)));
      entry.appendChild(h("p", "pre-wrap", comment.body));
      section.appendChild(entry);
    }
    drawer.appendChild(section);
  }

  const footer = h("div", "drawer-footer");
  footer.appendChild(h("span", "muted", "Read-only view. Edit this item in Orca on " + (item.host_label || item.host_id) + "."));
  drawer.appendChild(footer);

  document.getElementById("drawer-backdrop").hidden = false;
  drawer.hidden = false;
  document.body.classList.add("drawer-open");
  const close = drawer.querySelector(".icon-button");
  if (close) close.focus();
}

function closeDrawer() {
  state.selectedCard = null;
  document.getElementById("drawer").hidden = true;
  document.getElementById("drawer-backdrop").hidden = true;
  document.body.classList.remove("drawer-open");
}

/* ---------- radar ---------- */

function renderRadarWeeks() {
  const select = document.getElementById("radar-week");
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

/* ---------- tabs & events ---------- */

function setTab(tab, updateHash) {
  state.tab = tab === "radar" ? "radar" : "board";
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.tab === state.tab;
    btn.classList.toggle("is-active", active);
    if (active) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });
  document.getElementById("view-board").hidden = state.tab !== "board";
  document.getElementById("view-radar").hidden = state.tab !== "radar";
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
      .catch((err) => toast("Radar load failed: " + err.message));
  }
}

function parseHash() {
  const raw = window.location.hash.replace(/^#/, "");
  const [tab, query] = raw.split("?");
  const params = new URLSearchParams(query || "");
  return { tab: tab === "radar" ? "radar" : "board", params };
}

function bindEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => setTab(btn.dataset.tab));
  });
  const search = document.getElementById("search");
  search.addEventListener("input", () => {
    state.filters.search = search.value;
    renderBoard();
  });
  const canceled = document.getElementById("show-canceled");
  canceled.addEventListener("change", () => {
    state.filters.showCanceled = canceled.checked;
    renderBoard();
  });
  document.getElementById("refresh").addEventListener("click", refresh);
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
  document.getElementById("drawer-backdrop").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDrawer();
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
  window.addEventListener("hashchange", () => {
    const parsed = parseHash();
    if (parsed.tab !== state.tab) setTab(parsed.tab, false);
  });
}

function scheduleRefresh() {
  window.clearInterval(state.refreshTimer);
  state.refreshTimer = window.setInterval(() => {
    if (document.visibilityState === "visible") refresh();
  }, 60000);
}

async function init() {
  bindEvents();
  const parsed = parseHash();
  try {
    await Promise.all([loadConfig(), loadBoard()]);
  } catch (err) {
    toast("Initial load failed: " + err.message);
  }
  renderBoard();
  renderRadarWeeks();
  if (parsed.tab === "radar") {
    const week = parsed.params.get("week");
    if (week) state.radarWeek = week;
    setTab("radar", false);
  } else {
    setTab("board", false);
    const host = parsed.params.get("host");
    if (host) state.filters.host = host;
    renderBoard();
  }
  scheduleRefresh();
}

document.addEventListener("DOMContentLoaded", init);
