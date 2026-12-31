// SPDX-License-Identifier: Apache-2.0
// Dialogs of the endpoint pages, the firmware pages and Settings. The trigger button carries the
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

  // Fill [data-fleet-field] values and [data-fleet-text] texts from the trigger's data.
  function fill(dialog, data) {
    for (const field of dialog.querySelectorAll("[data-fleet-field]")) {
      if (field.dataset.fleetField in data) {
        field.value = data[field.dataset.fleetField];
      }
    }
    for (const text of dialog.querySelectorAll("[data-fleet-text]")) {
      if (text.dataset.fleetText in data) {
        text.textContent = data[text.dataset.fleetText];
      }
    }
  }

  function showWhen(dialog, when) {
    for (const el of dialog.querySelectorAll("[data-fleet-when]")) {
      el.hidden = el.dataset.fleetWhen !== when;
    }
  }

  // Delete image: blocked while active updates (in any site) use it.
  function fillDelete(dialog, data) {
    fill(dialog, data);
    const active = Number(data.active) || 0;
    showWhen(dialog, active > 0 ? "blocked" : "ok");
    for (const el of dialog.querySelectorAll("[data-fleet-plural]")) {
      el.hidden = el.dataset.fleetPlural !== (active === 1 ? "one" : "other");
    }
    for (const el of dialog.querySelectorAll("[data-fleet-fw-url]")) {
      const url = `${el.dataset.fleetFwUrl}&fw=${encodeURIComponent(data.version || "")}`;
      if (el.tagName === "A") {
        el.href = url;
      } else {
        el.value = url;
      }
    }
  }

  function pickImage(image, wanted) {
    if (wanted !== undefined) {
      pick(image, wanted, image.querySelector("option[selected]")?.value || "");
    }
    if (image.selectedOptions[0]?.disabled || !image.value) {
      image.value = [...image.options].find((o) => !o.disabled)?.value || "";
    }
  }

  // Start update with an endpoint choice: the wake-up/registration hint and the installed
  // image follow the chosen endpoint.
  function syncStart(dialog, wantedImage) {
    const endpoints = dialog.querySelector("select[data-fleet-endpoints]");
    if (!endpoints) {
      return;
    }
    const chosen = endpoints.selectedOptions[0];
    showWhen(dialog, chosen?.dataset.wait || "");
    const image = dialog.querySelector('select[name="firmware"]');
    if (!image) {
      return;
    }
    const installed = chosen?.dataset.installed || "";
    const suffix = image.dataset.fleetInstalledSuffix || "";
    for (const option of image.options) {
      option.disabled = option.value === installed;
      option.textContent = option.disabled ? `${option.value} ${suffix}` : option.value;
    }
    pickImage(image, wantedImage);
    const none = !image.value;
    const note = dialog.querySelector("[data-fleet-all-installed]");
    if (note) {
      note.hidden = !none;
    }
    const submit = dialog.querySelector("[data-fleet-submit]");
    if (submit) {
      submit.disabled = none;
    }
  }

  // Upload: opened from a button, the dialog starts empty, without a previous error.
  function resetUpload(dialog) {
    const form = dialog.querySelector("form[data-fleet-upload]");
    form.reset();
    for (const input of form.querySelectorAll(".is-invalid")) {
      input.classList.remove("is-invalid");
      input.removeAttribute("aria-invalid");
    }
    for (const callout of form.querySelectorAll(".fnx-callout")) {
      callout.remove();
    }
    for (const input of form.querySelectorAll("input[name='version']")) {
      input.value = "";
    }
  }

  function pick(select, wanted, fallback) {
    const option = [...select.options].find((o) => o.value === wanted && !o.disabled);
    select.value = option ? wanted : fallback;
  }

  // A dialog with data-fleet-picked submits the endpoints checked in the selection
  // container of its trigger.
  function fillPicked(dialog, trigger) {
    const form = dialog.querySelector("form");
    for (const input of form.querySelectorAll("input[data-fleet-picked]")) {
      input.remove();
    }
    const root = trigger.closest("[data-ui-selection]") || document;
    const names = [...root.querySelectorAll("input[data-ui-select]:checked")].map((box) => box.value);
    for (const name of names) {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "endpoints";
      input.value = name;
      input.dataset.fleetPicked = "";
      form.append(input);
    }
    for (const text of dialog.querySelectorAll("[data-fleet-picked-count]")) {
      text.textContent = String(names.length);
    }
    const target = form.querySelector("select[name=target]");
    if (target) {
      target.value = "";
      target.classList.remove("is-invalid");
    }
  }

  document.addEventListener("show.bs.modal", (event) => {
    const dialog = event.target;
    const trigger = event.relatedTarget;
    if (!trigger) {
      return;
    }
    if (dialog.matches("[data-fleet-picked]")) {
      fillPicked(dialog, trigger);
    }
    if (dialog.matches("[data-fleet-dialog]") && trigger.dataset.path) {
      fillWrite(dialog, trigger.dataset);
    }
    if (dialog.matches("[data-fleet-fill]")) {
      fill(dialog, trigger.dataset);
    }
    if (dialog.matches("[data-fleet-delete]")) {
      fillDelete(dialog, trigger.dataset);
    }
    if (dialog.querySelector("form[data-fleet-upload]")) {
      resetUpload(dialog);
    }
    const endpoints = dialog.querySelector("select[data-fleet-endpoints]");
    if (endpoints) {
      pick(endpoints, trigger.dataset.fleetEndpoint || "", "");
      endpoints.classList.remove("is-invalid");
      syncStart(dialog, trigger.dataset.fleetImage || "");
    } else {
      const image = dialog.querySelector('select[name="firmware"]');
      if (image) {
        pickImage(image, trigger.dataset.fleetImage);
      }
    }
  });

  document.addEventListener("change", (event) => {
    if (event.target.matches?.("select[data-fleet-endpoints]")) {
      event.target.classList.remove("is-invalid");
      syncStart(event.target.closest(".modal"));
    } else if (event.target.matches?.("input[data-fleet-max-size]")) {
      checkFile(event.target);
    }
  });

  // Upload: reject empty files and files over the limit before sending them.
  function checkFile(input) {
    const file = input.files[0];
    const max = Number(input.dataset.fleetMaxSize);
    let text = "";
    if (file && !file.size) {
      text = input.dataset.fleetEmptyError;
    } else if (file && file.size > max) {
      text = input.dataset.fleetSizeError;
    }
    const error = input.parentElement.querySelector("[data-fleet-file-error]");
    if (error) {
      error.textContent = text;
    }
    input.classList.toggle("is-invalid", Boolean(text));
    input.toggleAttribute("aria-invalid", Boolean(text));
    return !text;
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    const file = form.querySelector?.("input[data-fleet-max-size]");
    if (form.matches("[data-fleet-upload]") && file && !checkFile(file)) {
      event.preventDefault();
      file.focus();
    }
  });

  document.addEventListener("shown.bs.modal", (event) => {
    const field = event.target.querySelector(
      "[data-fleet-input]:not([hidden]), select[name='endpoint'], select[name='firmware'], input[name='version']:not([type='hidden']), input[name='path']:not([type='hidden'])",
    );
    field?.focus();
  });
})();
