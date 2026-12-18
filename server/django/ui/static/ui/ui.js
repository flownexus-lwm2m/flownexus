(() => {
  "use strict";

  const SSE_GRACE_MS = 7000;
  const FALLBACK_POLL_MS = 30000;
  const STOP_AFTER_MS = 5 * 60000;
  const RECENT_REFRESH_MS = 30000;
  const RESYNC_EVENT = "ui:resync";

  const strings = {
    requestFailed: "The request failed. The page shows the last loaded data.",
    permissionDenied: "You do not have permission for this action.",
    networkError: "The server cannot be reached. The page shows the last loaded data.",
    close: "Close",
    justNow: "just now",
    liveStoppedSince: "Live updates stopped since %(time)s",
    ...JSON.parse(document.getElementById("ui-strings")?.textContent || "{}"),
  };
  const config = JSON.parse(document.getElementById("ui-config")?.textContent || "{}");
  const meta = (name) => document.querySelector(`meta[name="${name}"]`)?.content;
  const within = (root, selector) => [
    ...(root.matches?.(selector) ? [root] : []),
    ...(root.querySelectorAll?.(selector) || []),
  ];

  Object.assign(htmx.config, {
    allowEval: false,
    allowScriptTags: false,
    defaultSettleDelay: 0,
    includeIndicatorStyles: false,
    selfRequestsOnly: true,
  });

  const csrfToken = meta("csrf-token");
  document.addEventListener("htmx:configRequest", (event) => {
    if (csrfToken) {
      event.detail.headers["X-CSRFToken"] = csrfToken;
    }
  });

  let disposedRoot = null;
  document.addEventListener("htmx:beforeCleanupElement", (event) => {
    if (disposedRoot?.contains(event.target)) {
      return;
    }
    if (!disposedRoot) {
      queueMicrotask(() => {
        disposedRoot = null;
      });
    }
    disposedRoot = event.target;
    window.tabler.dispose(event.target);
  });

  // ---------- icons ----------

  const SVG_NS = "http://www.w3.org/2000/svg";
  const sprite = meta("ui-icons") || "";

  function icon(name, className = "") {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", className ? `icon ${className}` : "icon");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("focusable", "false");
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", `${sprite}#tabler-${name}`);
    svg.append(use);
    return svg;
  }

  // ---------- formatting ----------
  // Browser locale; the profile time zone, else the browser's. 24-hour clock. Recency is
  // compact relative under 24 h and compact absolute after; events are absolute to the second.
  // Tooltips give the full local time.

  const DAY_MS = 86400000;
  const pad = (n) => String(n).padStart(2, "0");

  function validZone(name) {
    if (!name) {
      return undefined;
    }
    try {
      new Intl.DateTimeFormat(undefined, { timeZone: name });
      return name;
    } catch {
      return undefined;
    }
  }

  const timeZone = validZone(config.timeZone);
  const zoneName = timeZone || Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const H23 = { hourCycle: "h23", timeZone };
  // Numeric wall-clock fields in the display zone; the fixed locale only selects digits.
  const wallFormat = new Intl.DateTimeFormat("en-US", {
    timeZone,
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
    hourCycle: "h23",
  });
  function wall(date) {
    const parts = {};
    for (const part of wallFormat.formatToParts(date)) {
      parts[part.type] = Number(part.value);
    }
    return { ...parts, hour: parts.hour % 24 };
  }
  const withYear = (date, options) =>
    wall(date).year === wall(new Date()).year ? options : { ...options, year: "numeric" };

  const fmt = {
    timeZone: zoneName,
    absolute(date) {
      const zone = new Intl.DateTimeFormat(undefined, { timeZone, timeZoneName: "short" })
        .formatToParts(date)
        .find((part) => part.type === "timeZoneName")?.value;
      const w = wall(date);
      const day = `${w.year}-${pad(w.month)}-${pad(w.day)}`;
      const time = `${pad(w.hour)}:${pad(w.minute)}:${pad(w.second)}`;
      return zone ? `${day} ${time} ${zone}` : `${day} ${time}`;
    },
    event(date) {
      return date.toLocaleString(
        undefined,
        withYear(date, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", ...H23 }),
      );
    },
    recent(date) {
      const delta = date.getTime() - Date.now();
      const abs = Math.abs(delta);
      if (abs >= DAY_MS) {
        return date.toLocaleString(
          undefined,
          withYear(date, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", ...H23 }),
        );
      }
      if (abs < 45000) {
        return strings.justNow;
      }
      const relative = new Intl.RelativeTimeFormat(undefined, { style: "narrow" });
      const sign = Math.sign(delta);
      return abs < 3600000
        ? relative.format(sign * Math.max(1, Math.round(abs / 60000)), "minute")
        : relative.format(sign * Math.round(abs / 3600000), "hour");
    },
    date(date) {
      return date.toLocaleDateString(undefined, withYear(date, { month: "short", day: "numeric", timeZone }));
    },
    clock(date, seconds = true) {
      return date.toLocaleTimeString(undefined, {
        hour: "2-digit",
        minute: "2-digit",
        ...(seconds ? { second: "2-digit" } : {}),
        ...H23,
      });
    },
    time(date, kind = "event") {
      const format = { recent: fmt.recent, event: fmt.event, date: fmt.date, clock: fmt.clock }[kind];
      return (format || fmt.event)(date);
    },
    percent(part, total) {
      if (!total) {
        return "0 %";
      }
      const value = Math.floor((100 * part) / total + 0.5);
      return `${part && !value ? "<1" : value} %`;
    },
  };

  function formatTimes(root, selector = "time[data-ui-time]") {
    for (const element of within(root, selector)) {
      const date = new Date(element.dateTime);
      if (Number.isNaN(date.getTime())) {
        continue;
      }
      element.textContent = fmt.time(date, element.dataset.uiTime);
      element.title = fmt.absolute(date);
    }
  }

  setInterval(() => formatTimes(document.body, 'time[data-ui-time="recent"]'), RECENT_REFRESH_MS);

  // Dynamic sizes without inline style attributes (style-src 'self').
  function applyWidths(root) {
    for (const element of within(root, "[data-ui-width]")) {
      const value = Number(element.dataset.uiWidth);
      if (Number.isFinite(value)) {
        element.style.width = `${Math.min(100, Math.max(0, value))}%`;
      }
    }
    for (const element of within(root, "[data-ui-height]")) {
      const value = Number(element.dataset.uiHeight);
      if (Number.isFinite(value)) {
        element.style.height = `${Math.min(100, Math.max(0, value))}%`;
      }
    }
    for (const element of within(root, "[data-ui-flex]")) {
      const value = Number(element.dataset.uiFlex);
      if (Number.isFinite(value)) {
        element.style.flexGrow = String(Math.max(0, value));
        element.style.flexBasis = "0";
      }
    }
  }

  // ---------- period filter ----------
  // The custom range is entered and sent as local times (from, to) of the display zone (tz);
  // the server reads them in that zone. The server renders instants with offset.

  const localInput = (date) => {
    const w = wall(date);
    return `${w.year}-${pad(w.month)}-${pad(w.day)}T${pad(w.hour)}:${pad(w.minute)}:${pad(w.second)}`;
  };

  function initPeriods(root) {
    for (const select of within(root, "select[data-ui-period]")) {
      const range = select.form?.querySelector("[data-ui-period-range]");
      if (!range) {
        continue;
      }
      for (const input of range.querySelectorAll("[data-ui-instant]")) {
        const hidden = select.form.elements[input.dataset.uiInstant];
        const date = new Date(hidden?.value || "");
        if (!Number.isNaN(date.getTime())) {
          input.value = localInput(date);
          hidden.value = input.value;
        }
      }
      const zone = select.form.elements.tz;
      if (zone) {
        zone.value = zoneName;
      }
    }
  }

  function syncInstant(input) {
    if (!input.form) {
      return;
    }
    const hidden = input.form.elements[input.dataset.uiInstant];
    if (!hidden) {
      return;
    }
    hidden.value = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(input.value) ? input.value : "";
    if (input.form.elements.tz) {
      input.form.elements.tz.value = zoneName;
    }
  }

  function syncPeriods(root) {
    for (const select of within(root, "select[data-ui-period]")) {
      const range = select.form?.querySelector("[data-ui-period-range]");
      if (!range) {
        continue;
      }
      range.hidden = select.value !== "custom";
      for (const input of range.querySelectorAll("[data-ui-instant]")) {
        syncInstant(input);
      }
    }
  }

  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches?.("select[data-ui-period]")) {
      const range = target.form?.querySelector("[data-ui-period-range]");
      if (range) {
        range.hidden = target.value !== "custom";
      }
    }
    if (target.matches?.("[data-ui-instant]") && target.form) {
      syncInstant(target);
    }
    const form = target.closest?.("form[data-ui-autosubmit]");
    const openingCustom = target.matches?.("select[data-ui-period]") && target.value === "custom";
    if (form && !openingCustom && !target.matches("[data-ui-instant], input[type=search]")) {
      form.requestSubmit();
    }
  });

  // Keep empty and unused range values out of the URL.
  document.addEventListener(
    "submit",
    (event) => {
      const form = event.target;
      const period = form.querySelector?.("select[data-ui-period]");
      const unused = [...form.querySelectorAll("input[type=hidden][name]")].filter(
        (input) =>
          ["from", "to", "tz"].includes(input.name) && (!input.value || period?.value !== "custom"),
      );
      unused.forEach((input) => {
        input.disabled = true;
      });
      setTimeout(() => unused.forEach((input) => {
        input.disabled = false;
      }));
    },
    true,
  );

  // Runs before the first paint of new content: on the parsed page (this script is deferred)
  // and, with defaultSettleDelay 0, in the same task as every htmx swap.
  const finished = new WeakSet();
  function finish(element) {
    if (finished.has(element)) {
      return;
    }
    finished.add(element);
    window.tabler.init(element);
    formatTimes(element);
    applyWidths(element);
    initPeriods(element);
    within(element, "[data-ui-selection]").forEach(syncSelection);
  }

  finish(document.body);
  htmx.onLoad(finish);

  // ---------- toasts and request errors ----------

  const shownToasts = new Map();

  function showToast(text) {
    const container = document.getElementById("ui-toasts");
    if (!container || shownToasts.has(text)) {
      return;
    }
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.setAttribute("role", "alert");
    const body = document.createElement("div");
    body.className = "toast-body d-flex align-items-start gap-2";
    const message = document.createElement("span");
    message.className = "flex-fill";
    message.textContent = text;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "btn-close";
    close.dataset.bsDismiss = "toast";
    close.setAttribute("aria-label", strings.close);
    body.append(message, close);
    toast.append(body);
    container.append(toast);
    shownToasts.set(text, toast);
    toast.addEventListener("hidden.bs.toast", () => {
      shownToasts.delete(text);
      toast.remove();
    });
    window.tabler.Toast.getOrCreateInstance(toast).show();
  }

  document.addEventListener("htmx:responseError", (event) => {
    const status = event.detail.xhr.status;
    showToast(status === 403 ? strings.permissionDenied : strings.requestFailed);
  });
  document.addEventListener("htmx:sendError", () => showToast(strings.networkError));
  document.addEventListener("htmx:timeout", () => showToast(strings.networkError));

  const loginUrl = meta("ui-login-url");
  document.addEventListener("htmx:beforeSwap", (event) => {
    const responseUrl = event.detail.xhr.responseURL;
    if (loginUrl && responseUrl && new URL(responseUrl).pathname === loginUrl) {
      event.detail.shouldSwap = false;
      const next = encodeURIComponent(location.pathname + location.search);
      location.assign(`${loginUrl}?next=${next}`);
      return;
    }
    if (modalOpen()) {
      const liveTarget = event.detail.target?.matches?.("[data-ui-live-target]")
        ? event.detail.target
        : event.detail.elt?.closest?.("[data-ui-live-target]") || null;
      if (liveTarget) {
        event.detail.shouldSwap = false;
        deferredRefresh = true;
        if (liveTarget.id) {
          pendingRefreshState.delete(liveTarget.id);
        }
      }
    }
  });

  // ---------- theme ----------

  function syncThemeButtons() {
    const theme = window.uiTheme?.get();
    for (const button of document.querySelectorAll("[data-ui-theme]")) {
      button.setAttribute("aria-pressed", String(button.dataset.uiTheme === theme));
    }
  }

  document.addEventListener("ui:theme", syncThemeButtons);
  syncThemeButtons();

  // ---------- site switcher ----------

  function filterSites(input) {
    const query = input.value.trim().toLowerCase();
    const menu = input.closest("[data-ui-site-switcher]");
    let shown = 0;
    for (const item of menu.querySelectorAll("[data-ui-site-name]")) {
      item.hidden = Boolean(query) && !item.dataset.uiSiteName.includes(query);
      shown += item.hidden ? 0 : 1;
    }
    menu.querySelector("[data-ui-site-none]").hidden = shown > 0;
  }

  document.addEventListener("input", (event) => {
    if (event.target.matches?.("[data-ui-site-filter]")) {
      filterSites(event.target);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.target.matches?.("[data-ui-site-filter]")) {
      return;
    }
    event.preventDefault();
    const menu = event.target.closest("[data-ui-site-switcher]");
    [...menu.querySelectorAll("[data-ui-site-name]")].find((item) => !item.hidden)?.click();
  });

  document.addEventListener("shown.bs.dropdown", (event) => {
    const input = event.target.closest("[data-ui-site-switcher]")?.querySelector("[data-ui-site-filter]");
    if (input && window.matchMedia("(pointer: fine)").matches) {
      input.focus();
    }
  });

  // ---------- live updates ----------
  // Hidden while connected. After SSE_GRACE_MS without a stream: "Reconnecting…" and a resync
  // every FALLBACK_POLL_MS. A 4xx from the stream, or STOP_AFTER_MS of failures, stops all
  // streams and polls; only a reload restarts them.

  const failingStreams = new Set();
  const probingStreams = new Set();
  const sources = new Map();
  const knownSources = new WeakSet();
  const topicSources = new WeakSet();
  const openedStreams = new WeakSet();
  const refreshTimers = new Map();
  const pendingRefreshState = new Map();
  const LIVE_REFRESH_MS = 250;
  let graceTimer = null;
  let stopTimer = null;
  let pollTimer = null;
  let stopped = false;
  let deferredRefresh = false;
  let deferredResync = false;
  const modalOpen = () => Boolean(document.querySelector(".modal.show"));

  function resync() {
    if (modalOpen()) {
      deferredResync = true;
      return;
    }
    htmx.trigger(document.body, RESYNC_EVENT);
  }

  function eventIds(event) {
    if (!event?.data) {
      return null;
    }
    try {
      const payload = JSON.parse(event.data);
      if (Array.isArray(payload?.ids) && payload.ids.length > 0) {
        return new Set(payload.ids.map(String));
      }
    } catch {
      return null;
    }
    return null;
  }

  // Live refresh targets ([data-ui-live-target]) are reloaded after a short burst window.
  // Their form state, valid selections, and focus are restored across the swap.
  function scheduleLiveRefresh(ids = null) {
    if (stopped || document.hidden) {
      return;
    }
    for (const target of document.querySelectorAll("[data-ui-live-target]")) {
      const liveId = target.dataset.uiLiveId;
      if (liveId && ids && !ids.has(liveId)) {
        continue;
      }
      clearTimeout(refreshTimers.get(target));
      refreshTimers.set(
        target,
        setTimeout(() => {
          refreshTimers.delete(target);
          if (!target.isConnected || stopped || document.hidden) {
            return;
          }
          if (modalOpen()) {
            deferredRefresh = true;
            return;
          }
          htmx.trigger(target, "ui:refresh");
        }, LIVE_REFRESH_MS),
      );
    }
  }

  function listenTopics(element, source) {
    if (topicSources.has(source)) {
      return;
    }
    topicSources.add(source);
    let url;
    try {
      const raw = element.getAttribute("sse-connect") || element.getAttribute("data-sse-connect") || "";
      url = new URL(raw, location.href);
    } catch {
      return;
    }
    for (const topic of (url.searchParams.get("topics") || "").split(",")) {
      if (topic) {
        source.addEventListener(topic, (event) => scheduleLiveRefresh(eventIds(event)));
      }
    }
  }

  function controlKey(element) {
    if (element.type === "file" || element.type === "hidden") {
      return "";
    }
    if (element.id) {
      return `id:${element.id}`;
    }
    if (element.dataset?.uiInstant) {
      return `instant:${element.dataset.uiInstant}`;
    }
    if (!element.name) {
      return "";
    }
    const kind = element.type || element.tagName;
    const suffix = element.type === "checkbox" || element.type === "radio" ? `:${element.value}` : "";
    return `name:${element.name}:${kind}${suffix}`;
  }

  function captureLiveState(target) {
    const values = [];
    for (const element of target.querySelectorAll("input, select, textarea")) {
      const key = controlKey(element);
      if (!key) {
        continue;
      }
      if (element.tagName === "SELECT" && element.multiple) {
        values.push({ key, selected: [...element.selectedOptions].map((option) => option.value) });
      } else if (element.type === "checkbox" || element.type === "radio") {
        values.push({ key, checked: element.checked });
      } else {
        values.push({ key, value: element.value });
      }
    }
    let focus = null;
    const active = document.activeElement;
    if (active && target.contains(active)) {
      const key = controlKey(active);
      if (key) {
        focus = { key, start: active.selectionStart, end: active.selectionEnd };
      }
    }
    return { values, focus };
  }

  function restoreLiveState(target, state) {
    const controls = new Map();
    for (const element of target.querySelectorAll("input, select, textarea")) {
      const key = controlKey(element);
      if (key && !controls.has(key)) {
        controls.set(key, element);
      }
    }
    for (const saved of state.values) {
      const element = controls.get(saved.key);
      if (!element) {
        continue;
      }
      if ("selected" in saved) {
        for (const option of element.options) {
          option.selected = saved.selected.includes(option.value);
        }
      } else if ("checked" in saved) {
        element.checked = saved.checked;
      } else {
        element.value = saved.value;
      }
    }
    syncPeriods(target);
    const selectionRoot = target.matches("[data-ui-selection]")
      ? target
      : target.querySelector("[data-ui-selection]");
    if (selectionRoot) {
      syncSelection(selectionRoot);
    }
    if (state.focus) {
      const element = controls.get(state.focus.key);
      if (element) {
        element.focus({ preventScroll: true });
        if (typeof state.focus.start === "number" && element.setSelectionRange) {
          try {
            element.setSelectionRange(state.focus.start, state.focus.end);
          } catch {
            // Input types such as checkboxes do not support text selection.
          }
        }
      }
    }
  }

  document.addEventListener("htmx:beforeRequest", (event) => {
    const target = event.detail.elt?.closest?.("[data-ui-live-target]") || event.detail.elt;
    if (target?.matches?.("[data-ui-live-target]") && target.id) {
      pendingRefreshState.set(target.id, captureLiveState(target));
    }
  });

  document.addEventListener("htmx:afterSettle", (event) => {
    const elt = event.detail.elt;
    const target = elt?.closest?.("[data-ui-live-target]") || elt;
    const id = target?.id || (event.detail.target && event.detail.target.id);
    const state = id ? pendingRefreshState.get(id) : null;
    if (!state) {
      return;
    }
    pendingRefreshState.delete(id);
    const current = document.getElementById(id);
    if (current) {
      restoreLiveState(current, state);
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      scheduleLiveRefresh();
    }
  });

  document.addEventListener("hidden.bs.modal", () => {
    if (modalOpen()) {
      return;
    }
    if (deferredResync) {
      deferredResync = false;
      deferredRefresh = false;
      resync();
    } else if (deferredRefresh) {
      deferredRefresh = false;
      scheduleLiveRefresh();
    }
  });

  function showLive(state) {
    const indicator = document.getElementById("ui-live-status");
    if (!indicator) {
      return;
    }
    indicator.hidden = state === "live";
    for (const part of indicator.querySelectorAll("[data-ui-live]")) {
      part.hidden = part.dataset.uiLive !== state;
    }
  }

  function clearTimers() {
    clearTimeout(graceTimer);
    clearTimeout(stopTimer);
    clearInterval(pollTimer);
    graceTimer = stopTimer = pollTimer = null;
  }

  function reconnecting() {
    showLive("reconnecting");
    clearInterval(pollTimer);
    pollTimer = setInterval(resync, FALLBACK_POLL_MS);
  }

  function stopLiveUpdates() {
    if (stopped) {
      return;
    }
    stopped = true;
    clearTimers();
    for (const element of document.querySelectorAll("[sse-connect], [data-sse-connect]")) {
      element.removeAttribute("sse-connect");
      element.removeAttribute("data-sse-connect");
    }
    for (const timer of refreshTimers.values()) {
      clearTimeout(timer);
    }
    refreshTimers.clear();
    sources.forEach((source) => source.close());
    const since = document.querySelector("[data-ui-live-since]");
    if (since) {
      since.textContent = strings.liveStoppedSince.replace("%(time)s", fmt.clock(new Date(), false));
    }
    showLive("stopped");
  }

  function streamRecovered(element) {
    failingStreams.delete(element);
    if (failingStreams.size === 0 && !stopped) {
      clearTimers();
      showLive("live");
    }
  }

  // EventSource hides the status of a failed response: probe it to tell a 4xx or expired
  // session (login redirect) from a transient 5xx.
  async function probeStream(element) {
    const url = element.getAttribute("sse-connect") || element.getAttribute("data-sse-connect");
    if (!url || probingStreams.has(element)) {
      return;
    }
    probingStreams.add(element);
    const controller = new AbortController();
    try {
      const response = await fetch(url, {
        cache: "no-store",
        headers: { Accept: "text/event-stream" },
        signal: controller.signal,
      });
      controller.abort();
      const redirectedToLogin =
        Boolean(loginUrl) && Boolean(response.url) && new URL(response.url).pathname === loginUrl;
      const contentType = response.headers.get("content-type") || "";
      const notEventStream = response.ok && !contentType.includes("text/event-stream");
      if ((response.status >= 400 && response.status < 500) || redirectedToLogin || notEventStream) {
        stopLiveUpdates();
      }
    } catch {
      // Network errors are transient; the stream retries.
    } finally {
      probingStreams.delete(element);
    }
  }

  window.addEventListener("pagehide", () => {
    sources.forEach((source) => source.close());
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted && sources.size) {
      location.reload();
    }
  });

  document.addEventListener("htmx:sseOpen", (event) => {
    const source = event.detail.source;
    sources.set(event.target, source);
    if (stopped) {
      source.close();
      return;
    }
    listenTopics(event.target, source);
    // Events published between the page render and the first open are lost (no replay).
    if (!openedStreams.has(event.target)) {
      openedStreams.add(event.target);
      scheduleLiveRefresh();
    }
    if (!knownSources.has(source)) {
      knownSources.add(source);
      source.addEventListener("resync", resync);
    }
    if (failingStreams.has(event.target)) {
      streamRecovered(event.target);
      resync();
    }
  });

  document.addEventListener("htmx:sseError", (event) => {
    const source = event.detail.source;
    sources.set(event.target, source);
    if (stopped) {
      source.close();
      return;
    }
    failingStreams.add(event.target);
    graceTimer ??= setTimeout(reconnecting, SSE_GRACE_MS);
    stopTimer ??= setTimeout(stopLiveUpdates, STOP_AFTER_MS);
    if (source.readyState === EventSource.CLOSED) {
      probeStream(event.target);
    }
  });

  document.addEventListener("htmx:sseClose", (event) => {
    sources.delete(event.target);
    if (failingStreams.has(event.target)) {
      streamRecovered(event.target);
    }
  });

  // ---------- row links and selection ----------
  // A row with data-ui-href opens its URL on a click outside its controls; the real link in the
  // row keeps keyboard access and modifier clicks. A [data-ui-selection] container syncs its
  // [data-ui-select] checkboxes with the select-all box, the selection bar, and its count.

  document.addEventListener("click", (event) => {
    const row = event.target.closest?.("tr[data-ui-href]");
    if (
      !row ||
      event.defaultPrevented ||
      event.button !== 0 ||
      event.target.closest("a, button, input, label, select, textarea, .fnx-col-check") ||
      String(window.getSelection())
    ) {
      return;
    }
    if (event.ctrlKey || event.metaKey || event.shiftKey) {
      window.open(row.dataset.uiHref, "_blank", "noopener");
    } else {
      location.assign(row.dataset.uiHref);
    }
  });

  function syncSelection(root) {
    const boxes = [...root.querySelectorAll("input[data-ui-select]")];
    const count = boxes.filter((box) => box.checked).length;
    for (const box of boxes) {
      box.closest("tr")?.classList.toggle("fnx-selected", box.checked);
    }
    const all = root.querySelector("input[data-ui-select-all]");
    if (all) {
      all.checked = boxes.length > 0 && count === boxes.length;
      all.indeterminate = count > 0 && count < boxes.length;
    }
    const bar = root.querySelector("[data-ui-selbar]");
    if (bar) {
      bar.hidden = count === 0;
    }
    const label = root.querySelector("[data-ui-selcount]");
    if (label) {
      label.textContent = label.dataset.uiSelcount.replace("%(count)s", String(count));
    }
  }

  function setSelection(root, checked) {
    for (const box of root.querySelectorAll("input[data-ui-select]")) {
      box.checked = checked;
    }
    syncSelection(root);
  }

  document.addEventListener("change", (event) => {
    const root = event.target.closest?.("[data-ui-selection]");
    if (!root) {
      return;
    }
    if (event.target.matches("input[data-ui-select-all]")) {
      setSelection(root, event.target.checked);
    } else if (event.target.matches("input[data-ui-select]")) {
      syncSelection(root);
    }
  });

  document.addEventListener("click", (event) => {
    const clear = event.target.closest?.("[data-ui-selclear]");
    const root = clear?.closest("[data-ui-selection]");
    if (root) {
      setSelection(root, false);
      root.querySelector("input[data-ui-select-all]")?.focus();
    }
  });

  // Browsers restore checkboxes on back navigation.
  window.addEventListener("pageshow", () => {
    document.querySelectorAll("[data-ui-selection]").forEach(syncSelection);
  });

  // ---------- collapsible groups and dialogs ----------

  // A [data-ui-collapse] button folds the rest of its [data-ui-collapsible] group.
  document.addEventListener("click", (event) => {
    const toggle = event.target.closest?.("[data-ui-collapse]");
    const group = toggle?.closest("[data-ui-collapsible]");
    if (group) {
      const collapsed = group.classList.toggle("fnx-collapsed");
      toggle.setAttribute("aria-expanded", String(!collapsed));
    }
  });

  // A dialog that the server rendered with data-ui-open (for example after a rejected form)
  // opens on load.
  document.addEventListener("DOMContentLoaded", () => {
    const dialog = document.querySelector(".modal[data-ui-open]");
    if (dialog && window.tabler?.Modal) {
      window.tabler.Modal.getOrCreateInstance(dialog).show();
    }
    for (const el of document.querySelectorAll("[data-ui-tz]")) {
      el.textContent = zoneName;
    }
  });

  // ---------- inline SVG history chart hover ----------

  function chartHide(svg) {
    const root = svg.closest("[data-ui-chart-root]");
    svg.querySelector("[data-ui-chart-crosshair]")?.setAttribute("hidden", "");
    svg.querySelector("[data-ui-chart-active]")?.setAttribute("hidden", "");
    const readout = root?.querySelector("[data-ui-chart-readout]");
    if (readout) {
      readout.replaceChildren();
    }
  }

  document.addEventListener("pointermove", (event) => {
    const svg = event.target.closest?.("svg[data-ui-chart]");
    if (!svg) {
      return;
    }
    const points = svg.querySelectorAll(".fnx-history-point");
    if (!points.length) {
      return;
    }
    const matrix = svg.getScreenCTM();
    if (!matrix) {
      return;
    }
    // The viewBox keeps its aspect ratio, so the drawing can be narrower than the element.
    const cursorX = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse()).x;
    let nearest = points[0];
    let best = Math.abs(Number(nearest.dataset.x) - cursorX);
    for (let i = 1; i < points.length; i += 1) {
      const dist = Math.abs(Number(points[i].dataset.x) - cursorX);
      if (dist < best) {
        best = dist;
        nearest = points[i];
      }
    }
    const { x, y, value, time } = nearest.dataset;
    const crosshair = svg.querySelector("[data-ui-chart-crosshair]");
    if (crosshair) {
      crosshair.setAttribute("x1", x);
      crosshair.setAttribute("x2", x);
      crosshair.removeAttribute("hidden");
    }
    const active = svg.querySelector("[data-ui-chart-active]");
    if (active) {
      active.setAttribute("cx", x);
      active.setAttribute("cy", y);
      active.removeAttribute("hidden");
    }
    const readout = svg.closest("[data-ui-chart-root]")?.querySelector("[data-ui-chart-readout]");
    if (readout) {
      const strong = document.createElement("strong");
      strong.textContent = value;
      const date = new Date(time);
      const when = Number.isNaN(date.getTime()) ? "" : ` · ${fmt.event(date)}`;
      readout.replaceChildren(strong, document.createTextNode(when));
    }
  });

  document.addEventListener("pointerout", (event) => {
    const svg = event.target.closest?.("svg[data-ui-chart]");
    if (svg && !svg.contains(event.relatedTarget)) {
      chartHide(svg);
    }
  });

  // ---------- shared clicks ----------

  document.addEventListener("click", (event) => {
    const theme = event.target.closest("[data-ui-theme]");
    if (theme) {
      window.uiTheme?.set(theme.dataset.uiTheme);
    } else if (event.target.closest("[data-ui-reload]")) {
      location.reload();
    }
  });

  window.ui = { fmt, icon, showToast, strings };
})();
