"use strict";

document.addEventListener("htmx:configRequest", function (event) {
  const token = document.querySelector('meta[name="csrf-token"]');
  if (token) event.detail.headers["X-CSRF-Token"] = token.content;
});

document.addEventListener("htmx:beforeSwap", function (event) {
  if (event.detail.xhr.getResponseHeader("HX-Retarget") === "#flash") {
    event.detail.shouldSwap = true;
    event.detail.target = document.getElementById("flash");
  }
});

document.addEventListener("htmx:afterRequest", function (event) {
  const source = event.detail.elt;
  const form = source && source.closest("form[data-reset-on-success]");
  if (form && event.detail.successful) form.reset();
});

document.addEventListener("flash", function (event) {
  const target = document.getElementById("flash");
  if (target && event.detail && typeof event.detail.message === "string") {
    target.textContent = event.detail.message;
    target.className = "notice";
  }
});

for (const eventName of ["htmx:sendError", "htmx:timeout"]) {
  document.addEventListener(eventName, function () {
    const target = document.getElementById("flash");
    if (target) {
      target.textContent = "网络连接失败或操作超时。请查看运行历史后决定是否重试。";
      target.className = "error";
    }
  });
}
