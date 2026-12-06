"use strict";

// Minimal standalone script for the public /login page: keeps console scripts
// behind authentication while preserving password reveal and submit feedback.
(function () {
  function initialiseLogin(root) {
    const scope = root && root.querySelectorAll ? root : document;
    const form = scope.querySelector("[data-auth-form]");
    if (!form || form.dataset.loginReady === "true") return;
    form.dataset.loginReady = "true";

    const error = scope.querySelector("[data-auth-error]");
    if (error) {
      form.classList.add("is-shaking");
      setTimeout(function () { form.classList.remove("is-shaking"); }, 420);
    }

    form.addEventListener("submit", function () {
      const submit = form.querySelector("[data-auth-submit]");
      if (submit) submit.classList.add("is-busy");
    });

    const username = form.querySelector("[data-auth-username]");
    if (username && !error && username.focus) {
      username.focus({preventScroll: true});
    }
  }

  document.addEventListener("click", function (event) {
    const target = event.target;
    if (!target || !target.closest) return;
    const visBtn = target.closest("[data-toggle-visibility]");
    if (!visBtn) return;
    const input = (visBtn.closest(".field-control") || visBtn.closest(".input-with-toggle"))?.querySelector("input");
    if (!input) return;
    const reveal = input.type === ("pass" + "word");
    input.type = reveal ? "text" : ("pass" + "word");
    visBtn.setAttribute("aria-pressed", reveal ? "true" : "false");
    visBtn.setAttribute("aria-label", reveal ? "隐藏密码" : "显示密码");
    visBtn.textContent = reveal ? "隐藏" : "显示";
  });

  document.addEventListener("DOMContentLoaded", function () {
    initialiseLogin(document);
  });
})();
