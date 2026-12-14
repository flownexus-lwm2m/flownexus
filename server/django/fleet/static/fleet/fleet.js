// Dialogs of the endpoint detail and the firmware pages. The trigger button carries the
// values in data attributes; the server enforces every action again.
(() => {
  "use strict";

  const NUMERIC = new Set(["INTEGER", "FLOAT", "TIME"]);

  function fillWrite(dialog, data) {
    for (const field of dialog.querySelectorAll("[data-fleet-field]")) {
      field.value = data[field.dataset.fleetField] || "";
    }
    for (const text of dialog.querySelectorAll("[data-fleet-text]")) {
      const key = text.dataset.fleetText;
      text.textContent = key === "type" ? (data.type || "").toLowerCase() : data[key] || "";
    }
    const isBool = data.type === "BOOLEAN";
    const input = dialog.querySelector('[data-fleet-input="text"]');
    const select = dialog.querySelector('[data-fleet-input="bool"]');
    if (input) {
      input.hidden = input.disabled = isBool;
      input.type = NUMERIC.has(data.type) ? "number" : "text";
      input.step = data.type === "FLOAT" ? "any" : "1";
      input.value = data.value || "";
      input.classList.remove("is-invalid");
      input.removeAttribute("aria-invalid");
    }
    if (select) {
      select.hidden = select.disabled = !isBool;
      select.value = data.value === "true" ? "true" : "false";
      select.classList.remove("is-invalid");
    }
    const error = dialog.querySelector("[data-fleet-error]");
    if (error) {
      error.hidden = true;
      error.textContent = "";
    }
    for (const hint of dialog.querySelectorAll("[data-fleet-hint]")) {
      hint.hidden = hint.dataset.fleetHint !== data.type;
    }
    for (const note of dialog.querySelectorAll("[data-fleet-paths]")) {
      note.hidden = !note.dataset.fleetPaths.split(" ").includes(data.path);
    }
  }

  document.addEventListener("show.bs.modal", (event) => {
    const dialog = event.target;
    const trigger = event.relatedTarget;
    if (!trigger) {
      return;
    }
    if (dialog.matches("[data-fleet-dialog]") && trigger.dataset.path) {
      fillWrite(dialog, trigger.dataset);
    }
    const image = dialog.querySelector('select[name="firmware"]');
    if (image) {
      const wanted = trigger.dataset.fleetImage;
      const option = [...image.options].find((o) => o.value === wanted && !o.disabled);
      image.value = option ? wanted : image.querySelector("option[selected]")?.value || "";
    }
  });

  document.addEventListener("shown.bs.modal", (event) => {
    const field = event.target.querySelector(
      "[data-fleet-input]:not([hidden]), select[name='firmware'], select[name='endpoint']",
    );
    field?.focus();
  });
})();
