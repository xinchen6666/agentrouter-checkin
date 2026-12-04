"use strict";

// Loaded before CSS: use only a validated display preference, never page data.
(function () {
  const storageKey = "checkin.theme";
  const choices = new Set(["system", "light", "dark"]);
  const root = document.documentElement;
  let preference = "system";

  function apply(value) {
    preference = choices.has(value) ? value : "system";
    if (preference === "system") {
      root.removeAttribute("data-theme");
    } else {
      root.setAttribute("data-theme", preference);
    }
    for (const picker of document.querySelectorAll("[data-theme-picker]")) {
      picker.value = preference;
    }
    for (const button of document.querySelectorAll("[data-theme-choice]")) {
      const active = button.dataset && button.dataset.themeChoice === preference;
      if (button.setAttribute) button.setAttribute("aria-pressed", active ? "true" : "false");
      if (button.classList && button.classList.toggle) button.classList.toggle("is-active", Boolean(active));
    }
  }

  function persist(value) {
    apply(value);
    try {
      if (preference === "system") {
        window.localStorage.removeItem(storageKey);
      } else {
        window.localStorage.setItem(storageKey, preference);
      }
    } catch (_error) {
      // The selected theme still applies to this tab when persistence fails.
    }
  }

  try {
    apply(window.localStorage.getItem(storageKey));
  } catch (_error) {
    // Storage may be blocked. CSS still follows the system, without a flash.
    apply("system");
  }

  document.addEventListener("DOMContentLoaded", function () {
    apply(preference);
    for (const control of document.querySelectorAll("[data-theme-control]")) {
      control.hidden = false;
    }
  });

  document.addEventListener("change", function (event) {
    if (!event.target.matches("[data-theme-picker]")) return;
    persist(event.target.value);
  });

  document.addEventListener("click", function (event) {
    const button = event.target && event.target.closest ? event.target.closest("[data-theme-choice]") : null;
    if (!button || !button.dataset) return;
    persist(button.dataset.themeChoice);
  });

  window.addEventListener("storage", function (event) {
    if (event.key === storageKey || event.key === null) apply(event.newValue);
  });
})();
