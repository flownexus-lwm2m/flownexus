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
  const meta = (name) => document.querySelector(`meta[name="${name}"]`)?.content;
  const within = (root, selector) => [
    ...(root.matches?.(selector) ? [root] : []),
    ...(root.querySelectorAll?.(selector) || []),
  ];

  Object.assign(htmx.config, {
    allowEval: false,
    allowScriptTags: false,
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
  // Browser locale and timezone, 24-hour clock. Recency is compact relative under 24 h and
  // compact absolute after; events are absolute to the second. Tooltips give full local time.

  const DAY_MS = 86400000;
  const H23 = { hourCycle: "h23" };
  const pad = (n) => String(n).padStart(2, "0");
  const withYear = (date, options) =>
    date.getFullYear() === new Date().getFullYear() ? options : { ...options, year: "numeric" };

  const fmt = {
    absolute(date) {
      const zone = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
        .formatToParts(date)
        .find((part) => part.type === "timeZoneName")?.value;
      const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
      const time = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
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
      return date.toLocaleDateString(undefined, withYear(date, { month: "short", day: "numeric" }));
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

  // Dynamic widths without inline style attributes (style-src 'self').
  function applyWidths(root) {
    for (const element of within(root, "[data-ui-width]")) {
      const value = Number(element.dataset.uiWidth);
      if (Number.isFinite(value)) {
        element.style.width = `${Math.min(100, Math.max(0, value))}%`;
      }
    }
  }

  // ---------- period filter ----------
  // The custom range is entered in browser-local time and sent as ISO instants (from, to).

  const localInput = (date) =>
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;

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
        }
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
      const hidden = target.form.elements[target.dataset.uiInstant];
      const date = new Date(target.value);
      hidden.value = target.value && !Number.isNaN(date.getTime()) ? date.toISOString() : "";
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
        (input) => (input.name === "from" || input.name === "to") && (!input.value || period?.value !== "custom"),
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

  htmx.onLoad((element) => {
    window.tabler.init(element);
    formatTimes(element);
    applyWidths(element);
    initPeriods(element);
    within(element, "[data-ui-selection]").forEach(syncSelection);
  });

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
  let graceTimer = null;
  let stopTimer = null;
  let pollTimer = null;
  let stopped = false;

  function resync() {
    htmx.trigger(document.body, RESYNC_EVENT);
  }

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

  document.addEventListener("htmx:sseOpen", (event) => {
    const source = event.detail.source;
    sources.set(event.target, source);
    if (stopped) {
      source.close();
      return;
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
