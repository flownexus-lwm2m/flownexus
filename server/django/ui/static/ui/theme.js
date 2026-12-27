// SPDX-License-Identifier: Apache-2.0
// Light/dark theme before first paint: "auto" follows the system; the user menu stores an override.
(() => {
  "use strict";

  const KEY = "fnx-theme";
  const THEMES = ["light", "dark", "auto"];
  const dark = window.matchMedia("(prefers-color-scheme: dark)");
  let unstored = "auto";

  function get() {
    try {
      const value = localStorage.getItem(KEY);
      return THEMES.includes(value) ? value : "auto";
    } catch {
      return unstored;
    }
  }

  function apply() {
    const theme = get();
    const root = document.documentElement;
    root.setAttribute("data-bs-theme", theme === "auto" ? (dark.matches ? "dark" : "light") : theme);
    root.dataset.uiTheme = theme;
    document.dispatchEvent(new CustomEvent("ui:theme", { detail: { theme } }));
  }

  function set(theme) {
    try {
      if (theme === "auto" || !THEMES.includes(theme)) {
        localStorage.removeItem(KEY);
      } else {
        localStorage.setItem(KEY, theme);
      }
    } catch {
      // Without storage the choice lasts until the next page load.
      unstored = THEMES.includes(theme) ? theme : "auto";
    }
    apply();
  }

  apply();
  dark.addEventListener("change", apply);
  window.addEventListener("storage", (event) => {
    if (event.key === KEY) {
      apply();
    }
  });
  window.uiTheme = { get, set };
})();
