(() => {
  "use strict";

  const SSE_GRACE_MS = 7000;
  const FALLBACK_POLL_MS = 30000;
  const RESYNC_EVENT = "ui:resync";

  const strings = {
    requestFailed: "The request failed. The page shows the last loaded data.",
    permissionDenied: "You do not have permission for this action.",
    networkError: "The server cannot be reached. The page shows the last loaded data.",
    close: "Close",
    ...JSON.parse(document.getElementById("ui-strings")?.textContent || "{}"),
  };
  const meta = (name) => document.querySelector(`meta[name="${name}"]`)?.content;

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

  const TIME_FORMATS = {
    datetime: { dateStyle: "medium", timeStyle: "short" },
    date: { dateStyle: "medium" },
  };

  function formatTimes(root) {
    const locale = document.documentElement.lang || undefined;
    const elements = root.matches?.("time[data-ui-time]") ? [root] : [];
    elements.push(...root.querySelectorAll("time[data-ui-time]"));
    for (const element of elements) {
      const date = new Date(element.dateTime);
      if (Number.isNaN(date.getTime())) {
        continue;
      }
      const options = TIME_FORMATS[element.dataset.uiTime] || TIME_FORMATS.datetime;
      element.textContent = new Intl.DateTimeFormat(locale, options).format(date);
      element.title = `${date.toISOString().slice(0, 16).replace("T", " ")} UTC`;
    }
  }

  htmx.onLoad((element) => {
    window.tabler.init(element);
    formatTimes(element);
  });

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

  const failingStreams = new Set();
  const knownSources = new WeakSet();
  let graceTimer = null;
  let pollTimer = null;

  function resync() {
    htmx.trigger(document.body, RESYNC_EVENT);
  }

  function setPaused(paused) {
    const indicator = document.getElementById("ui-live-status");
    if (indicator) {
      indicator.hidden = !paused;
    }
    clearInterval(pollTimer);
    pollTimer = paused ? setInterval(resync, FALLBACK_POLL_MS) : null;
  }

  function streamRecovered(element) {
    failingStreams.delete(element);
    if (failingStreams.size === 0) {
      clearTimeout(graceTimer);
      graceTimer = null;
      setPaused(false);
    }
  }

  document.addEventListener("htmx:sseOpen", (event) => {
    const source = event.detail.source;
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
    failingStreams.add(event.target);
    graceTimer ??= setTimeout(() => setPaused(true), SSE_GRACE_MS);
  });

  document.addEventListener("htmx:sseClose", (event) => {
    if (failingStreams.has(event.target)) {
      streamRecovered(event.target);
    }
  });
})();
