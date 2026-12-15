// Settings and Profile: dialog modes, the one-time token display, the Move endpoints
// checklist, and the browser time zone. The server checks every action again.
(() => {
  "use strict";

  const showWhen = (root, when) => {
    for (const el of root.querySelectorAll("[data-st-when]")) {
      el.hidden = el.dataset.stWhen !== when;
    }
  };

  function clearErrors(form) {
    for (const input of form.querySelectorAll(".is-invalid")) {
      input.classList.remove("is-invalid");
      input.removeAttribute("aria-invalid");
    }
    for (const callout of form.querySelectorAll(".fnx-callout.fnx-tone-error")) {
      callout.remove();
    }
  }

  // Reset a dialog that a button opens, so a previous rejected form does not show again.
  function resetForm(form) {
    form.reset();
    clearErrors(form);
    for (const input of form.querySelectorAll("input:not([type=hidden]):not([type=radio]):not([type=checkbox]), textarea")) {
      input.value = "";
    }
    for (const select of form.querySelectorAll("select")) {
      select.selectedIndex = 0;
    }
  }

  function check(form, name, value) {
    for (const radio of form.querySelectorAll(`input[name="${name}"]`)) {
      radio.checked = radio.value === value;
    }
  }

  // Members: one dialog adds a user or changes a membership (trigger with data-membership).
  function openMember(dialog, trigger) {
    const form = dialog.querySelector("form");
    clearErrors(form);
    const data = trigger.dataset;
    const editing = Boolean(data.membership);
    showWhen(dialog, editing ? "edit" : "add");
    form.elements.membership.value = data.membership || "";
    const user = form.elements.user;
    if (user) {
      user.disabled = editing || user.options.length < 2;
      user.value = "";
    }
    const submit = dialog.querySelector("[data-st-submit]");
    if (submit) {
      submit.disabled = !editing && (!user || user.options.length < 2);
    }
    for (const text of dialog.querySelectorAll("[data-st-text=member]")) {
      text.textContent = data.member || "";
    }
    check(form, "role", data.role || "VIEWER");
    form.elements.fleet_access.checked = editing ? data.fleet === "1" : true;
  }

  // API token: a button opens the form; the response of a created token opens the
  // one-time display, whose secret leaves the page when the dialog closes.
  function openToken(dialog) {
    const form = dialog.querySelector("form");
    resetForm(form);
    check(form, "scope", "read");
    form.elements.expires.value = "90";
    showWhen(dialog, "form");
    const submit = dialog.querySelector("[data-st-submit]");
    if (submit) {
      submit.disabled = false;
    }
    syncExpiry(dialog);
  }

  function syncExpiry(dialog) {
    const select = dialog.querySelector("select[name=expires]");
    if (!select) {
      return;
    }
    for (const hint of dialog.querySelectorAll("[data-st-expiry]")) {
      hint.hidden = hint.dataset.stExpiry !== (select.value ? "days" : "never");
    }
  }

  async function copy(button) {
    const input = document.querySelector(button.dataset.stCopy);
    const status = button.closest(".modal-body").querySelector("[data-st-copy-status]");
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = button.dataset.stCopied;
    } catch {
      input.select();
      status.textContent = button.dataset.stSelected;
    }
  }

  // Move endpoints: the checklist shows the endpoints of the chosen source.
  function syncMove(dialog, resetSelection) {
    const from = dialog.querySelector("[data-st-move-from]");
    const to = dialog.querySelector("[data-st-move-to]");
    const q = dialog.querySelector("[data-st-move-q]").value.trim().toLowerCase();
    const source = from.value;
    for (const option of to.options) {
      option.disabled = Boolean(option.value) && option.value === source;
    }
    if (to.selectedOptions[0]?.disabled) {
      to.value = "";
    }
    const labels = [...dialog.querySelectorAll("[data-st-move-list] label")];
    const inSource = labels.filter((label) => label.dataset.from === source);
    for (const label of labels) {
      const box = label.querySelector("input");
      const mine = label.dataset.from === source;
      if (!mine || resetSelection) {
        box.checked = false;
      }
      box.disabled = !mine;
      label.hidden = !mine || (Boolean(q) && !label.textContent.toLowerCase().includes(q));
    }
    const shown = inSource.filter((label) => !label.hidden).map((label) => label.querySelector("input"));
    const checked = inSource.filter((label) => label.querySelector("input").checked).length;
    const all = dialog.querySelector("[data-st-move-all]");
    all.checked = shown.length > 0 && shown.every((box) => box.checked);
    all.indeterminate = !all.checked && shown.some((box) => box.checked);
    dialog.querySelector("[data-st-move-count]").textContent = `${checked} / ${inSource.length}`;
    const names = {
      from: from.selectedOptions[0]?.dataset.name || "",
      to: to.selectedOptions[0]?.dataset.name || "…",
    };
    for (const text of dialog.querySelectorAll("[data-st-move-text]")) {
      text.textContent = names[text.dataset.stMoveText];
    }
    if (checked) {
      dialog.querySelector("[data-st-move-error]").classList.remove("d-block");
    }
  }

  function openMove(dialog, trigger) {
    const from = dialog.querySelector("[data-st-move-from]");
    const wanted = trigger.dataset.from ?? "";
    if ([...from.options].some((option) => option.value === wanted)) {
      from.value = wanted;
    }
    dialog.querySelector("[data-st-move-to]").value = "";
    dialog.querySelector("[data-st-move-to]").classList.remove("is-invalid");
    dialog.querySelector("[data-st-move-q]").value = "";
    dialog.querySelector("[data-st-move-error]").classList.remove("d-block");
    syncMove(dialog, true);
  }

  function syncUserSite(select) {
    const form = select.closest("form");
    for (const field of form.querySelectorAll("[data-st-membership]")) {
      field.disabled = !select.value;
    }
  }

  document.addEventListener("show.bs.modal", (event) => {
    const dialog = event.target;
    const trigger = event.relatedTarget;
    if (!trigger) {
      return;
    }
    if (dialog.matches("[data-st-member]")) {
      openMember(dialog, trigger);
    } else if (dialog.matches("[data-st-token]")) {
      openToken(dialog);
    } else if (dialog.matches("[data-st-move]")) {
      openMove(dialog, trigger);
    } else if (dialog.matches("[data-st-site-edit]")) {
      clearErrors(dialog.querySelector("form"));
    } else if (dialog.matches("[data-st-reset]")) {
      const form = dialog.querySelector("form");
      resetForm(form);
      const site = form.querySelector("[data-st-user-site]");
      if (site) {
        form.querySelector("#st-user-fleet").checked = true;
        syncUserSite(site);
      }
    }
  });

  function firstVisible(root, selector) {
    for (const el of root.querySelectorAll(selector)) {
      if (!el.closest("[hidden]")) {
        return el;
      }
    }
    return null;
  }

  document.addEventListener("shown.bs.modal", (event) => {
    const dialog = event.target;
    const target = firstVisible(dialog, "[data-st-copy]");
    if (target) {
      target.focus();
      return;
    }
    const invalid = firstVisible(dialog, ".is-invalid:not([disabled])");
    const fallback = firstVisible(
      dialog,
      "input:not([type=hidden]):not([disabled]):not([type=radio]):not([type=checkbox]), select:not([disabled])",
    );
    (invalid || fallback)?.focus();
  });

  document.addEventListener("hidden.bs.modal", (event) => {
    for (const secret of event.target.querySelectorAll("[data-st-secret]")) {
      if ("value" in secret && secret.tagName === "INPUT") {
        secret.value = "";
      } else {
        secret.textContent = "";
      }
    }
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-st-copy]");
    if (button) {
      copy(button);
    }
    const all = event.target.closest?.("[data-st-move-all]");
    if (all) {
      const dialog = all.closest(".modal");
      for (const label of dialog.querySelectorAll("[data-st-move-list] label:not([hidden])")) {
        label.querySelector("input").checked = all.checked;
      }
      syncMove(dialog, false);
    }
  });

  document.addEventListener("change", (event) => {
    const target = event.target;
    if (target.matches?.("select[name=expires]")) {
      syncExpiry(target.closest(".modal"));
    } else if (target.matches?.("[data-st-user-site]")) {
      syncUserSite(target);
    } else if (target.matches?.("[data-st-move-from]")) {
      syncMove(target.closest(".modal"), true);
    } else if (target.matches?.("[data-st-move-to], [data-st-move-list] input")) {
      target.classList.remove("is-invalid");
      syncMove(target.closest(".modal"), false);
    }
  });

  document.addEventListener("input", (event) => {
    if (event.target.matches?.("[data-st-move-q]")) {
      syncMove(event.target.closest(".modal"), false);
    }
  });

  document.addEventListener("submit", (event) => {
    const tokenDialog = event.target.closest?.("[data-st-token]");
    if (tokenDialog && firstVisible(tokenDialog, '[data-st-when="done"]')) {
      event.preventDefault();
      return;
    }
    const dialog = event.target.closest?.("[data-st-move]");
    if (!dialog) {
      return;
    }
    const to = dialog.querySelector("[data-st-move-to]");
    const none = !dialog.querySelector("[data-st-move-list] input:checked");
    to.classList.toggle("is-invalid", !to.value);
    dialog.querySelector("[data-st-move-error]").classList.toggle("d-block", none);
    if (!to.value || none) {
      event.preventDefault();
      (!to.value ? to : dialog.querySelector("[data-st-move-q]")).focus();
    }
  });

  document.addEventListener("DOMContentLoaded", () => {
    // A rejected form or a created token renders at the POST URL; show the page's own URL,
    // so a reload is a plain GET.
    const open = document.querySelector(".modal[data-ui-open][data-st-url]");
    if (open) {
      history.replaceState(null, "", open.dataset.stUrl);
    }
    for (const dialog of document.querySelectorAll("[data-st-token]")) {
      syncExpiry(dialog);
    }
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    for (const el of document.querySelectorAll("[data-st-tz]")) {
      el.textContent = zone || "UTC";
    }
  });
})();
