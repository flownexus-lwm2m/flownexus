(() => {
  "use strict";

  Object.assign(htmx.config, {
    allowEval: false,
    allowScriptTags: false,
    includeIndicatorStyles: false,
    selfRequestsOnly: true,
  });

  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content;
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

  htmx.onLoad((element) => window.tabler.init(element));
})();
