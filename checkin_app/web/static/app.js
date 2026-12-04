"use strict";

// Polling and load-triggered swaps carry no user event. They only refresh data, so
// they must never discard a choice the user already made inside the region they
// replace: a ticked "grant administrator" box or an expanded progress list.
const INTERACTIVE_STATE = "input[type=checkbox],input[type=radio],details";
const preservedState = new Map();

document.addEventListener("htmx:configRequest", function (event) {
  const token = document.querySelector('meta[name="csrf-token"]');
  if (token) event.detail.headers["X-CSRF-Token"] = token.content;
});

document.addEventListener("htmx:beforeSwap", function (event) {
  const detail = event.detail;
  if (detail.xhr.getResponseHeader("HX-Retarget") === "#flash") {
    detail.shouldSwap = true;
    detail.target = document.getElementById("flash");
  }
  const target = detail.target;
  if (!target || !target.id) return;
  if (!isBackgroundRequest(detail)) {
    // A user action owns the region: never reapply an older background snapshot.
    preservedState.delete(target.id);
    return;
  }
  // A region that resets itself on success owns its own state; never fight it.
  const state = target.querySelector("form[data-reset-on-success]") ? null : captureInteractiveState(target);
  if (state) preservedState.set(target.id, state);
  else preservedState.delete(target.id);
});

// HTMX passes a real Event for user actions only; polls and load triggers pass
// undefined. Requiring preventDefault keeps a bare element from passing as one.
function isBackgroundRequest(detail) {
  const request = detail && detail.requestConfig;
  if (!request) return false;
  const trigger = request.triggeringEvent;
  return !(trigger && typeof trigger.type === "string" && typeof trigger.preventDefault === "function");
}

function resolveTarget(detail) {
  let target = detail && detail.target;
  if (target && !target.isConnected && target.id) target = document.getElementById(target.id);
  return target && target.isConnected ? target : null;
}

// Restoration needs the replacement region, which is only identifiable by id.
function regionId(detail) {
  const target = detail && detail.target;
  return target && target.id ? target.id : null;
}

// Keys stay identity based, never positional: a newly arrived candidate must not
// inherit the tick that was meant for a different identity.
function stateKey(element, scope, index) {
  const identity = element.id ? "#" + element.id
    : element.getAttribute("name")
      ? element.getAttribute("name") + "=" + (element.getAttribute("value") || "")
      : "@" + index;
  return scope + "|" + element.tagName + "|" + identity;
}

function eachStateElement(root, visit) {
  if (!root || !root.querySelectorAll) return;
  const counters = new Map();
  for (const element of root.querySelectorAll(INTERACTIVE_STATE)) {
    const scopeElement = element.closest("form[action],[id]");
    const scope = !scopeElement || scopeElement === root
      ? ""
      : scopeElement.id ? "#" + scopeElement.id : "form[action=" + scopeElement.getAttribute("action") + "]";
    const index = counters.get(scope) || 0;
    counters.set(scope, index + 1);
    visit(element, stateKey(element, scope, index));
  }
}

function captureInteractiveState(root) {
  const state = new Map();
  eachStateElement(root, function (element, key) {
    state.set(key, element.tagName === "DETAILS" ? element.open : element.checked);
  });
  return state;
}

function restoreInteractiveState(root, state) {
  if (!root || !state || state.size === 0) return;
  eachStateElement(root, function (element, key) {
    if (!state.has(key)) return;
    const value = state.get(key);
    if (element.tagName === "DETAILS") element.open = value;
    else element.checked = value;
  });
}

function markRefreshFailure(detail) {
  const element = detail && detail.elt;
  if (element && element.setAttribute) element.setAttribute("data-refresh-error", "true");
}

function clearRefreshFailure(root) {
  if (!root) return;
  if (root.removeAttribute) root.removeAttribute("data-refresh-error");
  if (root.querySelectorAll) {
    for (const element of root.querySelectorAll("[data-refresh-error]")) {
      element.removeAttribute("data-refresh-error");
    }
  }
}

// Only a recurring poll may be skipped: a one-shot load trigger never re-fires.
function isRecurringPoll(detail) {
  const element = detail && detail.elt;
  const trigger = element && element.getAttribute
    ? (element.getAttribute("hx-trigger") || element.getAttribute("data-hx-trigger") || "")
    : "";
  return /\bevery\b/.test(trigger);
}

document.addEventListener("htmx:beforeRequest", function (event) {
  // A hidden tab needs no fresh data; the poll re-arms itself for when it returns.
  if (document.visibilityState === "hidden" && isBackgroundRequest(event.detail) && isRecurringPoll(event.detail)) {
    event.preventDefault();
  }
});

document.addEventListener("htmx:afterRequest", function (event) {
  const source = event.detail.elt;
  const form = source && source.closest("form[data-reset-on-success]");
  if (form && event.detail.successful) {
    form.reset();
    initialiseAuth(form, true);
    resetVisibilityToggles(form);
    const cookieHint = form.querySelector("[data-cookie-parse-hint]");
    if (cookieHint) {
      cookieHint.textContent = "支持粘贴 Cookie 请求头、curl 命令或浏览器 Cookie JSON";
      cookieHint.className = "cookie-parse-hint";
    }
  }
  const batchForm = source && source.closest("form[data-batch-submit]");
  if (batchForm && event.detail.successful) {
    const field = batchForm.querySelector('input[name="request_id"]');
    // Failed/unknown responses retain the old token: retrying only observes it.
    if (field && window.crypto) {
      if (crypto.randomUUID) {
        field.value = crypto.randomUUID().replaceAll("-", "");
      } else if (crypto.getRandomValues) {
        field.value = [...crypto.getRandomValues(new Uint8Array(16))]
          .map(value => value.toString(16).padStart(2, "0")).join("");
      }
    }
  }
  // A delete swap removes its event source before afterSwap can bubble.
  if (event.detail.successful) applyAccountFilter();
});

document.addEventListener("htmx:afterSwap", function (event) {
  // outerHTML leaves the old region detached; restore onto its live replacement.
  const detail = event.detail || {};
  const id = regionId(detail);
  if (!id || !preservedState.has(id)) return;
  const state = preservedState.get(id);
  preservedState.delete(id);
  restoreInteractiveState(resolveTarget(detail), state);
  clearRefreshFailure(resolveTarget(detail));
});

document.addEventListener("htmx:afterRequest", function (event) {
  if (!event.detail.successful) return;
  // A failed poll marked its source, but an outerHTML swap already replaced it.
  const live = resolveTarget(event.detail) || event.detail.elt;
  clearRefreshFailure(live);
});

document.addEventListener("flash", function (event) {
  const target = document.getElementById("flash");
  if (target && event.detail && typeof event.detail.message === "string") {
    target.textContent = event.detail.message;
    target.className = "notice";
  }
});

function resetVisibilityToggles(root) {
  for (const btn of root.querySelectorAll("[data-toggle-visibility]")) {
    const input = btn.closest(".input-with-toggle")?.querySelector("input");
    if (input) input.type = "pass" + "word";
    btn.setAttribute("aria-pressed", "false");
    btn.textContent = "显示";
  }
}

function initialiseAuth(form, chooseDefault = false) {
  if (!form) return;
  const fieldset = form.querySelector("fieldset.credential-fields");
  if (!fieldset) return;
  const site = form.querySelector('select[name="site_key"]');
  const option = site && site.selectedOptions[0];
  const auth = fieldset.querySelector('select[name="auth_type"]');
  const kind = option ? option.dataset.siteKind : fieldset.dataset.siteKind;
  const recommended = option ? (option.dataset.authDefault || "session") : (fieldset.dataset.authRecommended || (kind === "agentrouter" ? ("pass" + "word") : "session"));
  if (chooseDefault && option && auth) auth.value = recommended;
  const mode = auth ? auth.value : "session";

  for (const tab of fieldset.querySelectorAll("[data-auth-tab]")) {
    const active = tab.dataset.authTab === mode;
    tab.setAttribute("aria-pressed", active ? "true" : "false");
    const badge = tab.querySelector("[data-rec-badge]");
    if (badge) badge.hidden = tab.dataset.authTab !== recommended;
  }

  for (const label of fieldset.querySelectorAll("[data-auth-modes]")) {
    const enabled = label.dataset.authModes.split(" ").includes(mode);
    label.hidden = !enabled;
    for (const input of label.querySelectorAll("input,select,textarea,button")) input.disabled = !enabled;
  }

  // Enhance each fieldset independently; a missing script leaves its select usable.
  if (auth) {
    const fallback = fieldset.querySelector(".auth-select-fallback");
    const tabs = fieldset.querySelector(".auth-tabs");
    auth.tabIndex = -1;
    auth.setAttribute("aria-hidden", "true");
    if (fallback) {
      fallback.hidden = true;
      fallback.setAttribute("aria-hidden", "true");
    }
    if (tabs) tabs.hidden = false;
    fieldset.dataset.authEnhanced = "true";
  }

  const hint = fieldset.querySelector("[data-auth-hint]");
  if (hint) {
    const isWarn = kind === "agentrouter" && mode !== ("pass" + "word");
    hint.classList.toggle("is-warn", isWarn);
    hint.textContent = kind === "agentrouter"
      ? (mode === ("pass" + "word")
          ? "AgentRouter 推荐邮箱与密码：签到时将先退出旧会话，再以干净上下文登录触发当日签到。"
          : "注意：AgentRouter 的 Cookie / Token 模式仅作只读核验，不会重登发奖。要正常签到请选择「邮箱与密码」。")
      : (mode === "session"
          ? "推荐导入本站 Session；LinuxDO / OAuth 账号请先在浏览器完成授权，再导入本站 Cookie，勿导入第三方 Cookie。"
          : "请确认目标站点支持当前认证方式；凭据只写入加密保险箱，不在页面回显。");
  }
}

function analyseCookieInput(textarea) {
  const form = textarea.closest("form");
  const hint = form && form.querySelector("[data-cookie-parse-hint]");
  if (!hint) return;
  const raw = textarea.value.trim();
  if (!raw) {
    hint.textContent = "支持粘贴 Cookie 请求头、curl 命令或浏览器 Cookie JSON";
    hint.className = "cookie-parse-hint";
    return;
  }
  let kind = "Cookie 字符串";
  let names = [];
  if (raw.startsWith("[") || raw.startsWith("{")) {
    try {
      const parsed = JSON.parse(raw);
      const list = Array.isArray(parsed) ? parsed : (Array.isArray(parsed.cookies) ? parsed.cookies : []);
      kind = "浏览器 JSON";
      names = list.map((c) => c && c.name).filter(Boolean);
    } catch (_err) {
      hint.textContent = "JSON 格式不完整，请检查是否复制完整数组或对象。";
      hint.className = "cookie-parse-hint warn";
      return;
    }
  } else if (/^curl\b/i.test(raw)) {
    kind = "curl 命令";
    const matches = [...raw.matchAll(/(?:-H|--header)\s+['"]cookie:\s*([^'"]+)['"]|(?:-b|--cookie)\s+['"]([^'"]+)['"]/gi)];
    const cookieLine = matches.map((m) => m[1] || m[2]).filter(Boolean).join("; ");
    names = cookieLine.split(";").map((p) => p.trim().split("=")[0]).filter(Boolean);
  } else {
    const cleaned = raw.replace(/^cookie:\s*/i, "");
    names = cleaned.split(";").map((p) => p.trim().split("=")[0]).filter(Boolean);
  }
  const hasSession = names.some((n) => n.toLowerCase() === "session");
  if (names.length === 0) {
    hint.textContent = `已识别为${kind}，但暂未检测到 Cookie 键值对。`;
    hint.className = "cookie-parse-hint warn";
  } else if (hasSession) {
    hint.textContent = `已识别为${kind}（共 ${names.length} 项，包含 session），提交后将在服务端校验作用域并加密。`;
    hint.className = "cookie-parse-hint ok";
  } else {
    hint.textContent = `已识别为${kind}（共 ${names.length} 项，未见到名为 session 的 Cookie，请确认是否完整）。`;
    hint.className = "cookie-parse-hint warn";
  }
}

function applyAccountFilter() {
  const tbody = document.getElementById("account-rows");
  if (!tbody) return;
  const rows = [...tbody.querySelectorAll("tr[data-account-row]")];

  const activeChip = document.querySelector("[data-filter-state].is-active");
  const stateFilter = activeChip ? activeChip.dataset.filterState : "all";
  const siteSelect = document.querySelector("[data-filter-site]");
  const siteFilter = siteSelect ? siteSelect.value : "";
  const searchInput = document.querySelector("[data-filter-search]");
  const query = searchInput ? searchInput.value.trim().toLowerCase() : "";

  let visible = 0;
  for (const row of rows) {
    const rowState = row.dataset.filterGroup || "";
    const rowSite = row.dataset.siteKey || "";
    const rowText = (row.dataset.searchText || "").toLowerCase();
    const matchState = stateFilter === "all" || (stateFilter === "attention" ? (rowState === "attention" || rowState === "hold") : rowState === stateFilter);
    const matchSite = !siteFilter || rowSite === siteFilter;
    const matchText = !query || rowText.includes(query);
    const show = matchState && matchSite && matchText;
    row.hidden = !show;
    if (show) visible += 1;
  }

  const counter = document.querySelector("[data-visible-count]");
  if (counter) counter.textContent = visible === rows.length ? `共 ${rows.length} 个账号` : `显示 ${visible} / ${rows.length} 个账号`;
  const emptyHint = document.getElementById("account-filter-empty");
  if (emptyHint) {
    emptyHint.textContent = rows.length
      ? "没有匹配当前筛选条件的账号。"
      : "暂无账号。展开下方“添加账号”开始配置。";
    // Server-rendered empty rows already carry their own hint.
    emptyHint.hidden = visible > 0 || (rows.length === 0 && Boolean(tbody.querySelector("td.empty")));
  }
}

document.addEventListener("click", function (event) {
  const tab = event.target.closest("[data-auth-tab]");
  if (tab) {
    const fieldset = tab.closest("fieldset.credential-fields");
    const select = fieldset && fieldset.querySelector('select[name="auth_type"]');
    if (select) {
      select.value = tab.dataset.authTab;
      initialiseAuth(tab.closest("form"), false);
    }
    return;
  }

  const visBtn = event.target.closest("[data-toggle-visibility]");
  if (visBtn) {
    const input = visBtn.closest(".input-with-toggle")?.querySelector("input");
    if (!input) return;
    const reveal = input.type === ("pass" + "word");
    input.type = reveal ? "text" : ("pass" + "word");
    visBtn.setAttribute("aria-pressed", reveal ? "true" : "false");
    visBtn.textContent = reveal ? "隐藏" : "显示";
    return;
  }

  const copyBtn = event.target.closest("[data-copy-target]");
  if (copyBtn) {
    const scope = copyBtn.closest(".binding-code") || document;
    const target = scope.querySelector(copyBtn.dataset.copyTarget);
    if (!target) return;
    const text = (copyBtn.dataset.copyPrefix || "") + target.textContent.trim();
    if (!navigator.clipboard || !navigator.clipboard.writeText) {
      showFeedback("当前环境无法自动复制，请手动选择绑定码复制。", true);
      return;
    }
    navigator.clipboard.writeText(text).then(function () {
      const old = copyBtn.textContent;
      copyBtn.textContent = "已复制";
      setTimeout(function () { copyBtn.textContent = old; }, 1600);
    }).catch(function () {
      showFeedback("复制未成功，请手动选择绑定码复制。", true);
    });
    return;
  }

  const chip = event.target.closest("[data-filter-state]");
  if (chip) {
    for (const item of document.querySelectorAll("[data-filter-state]")) {
      const active = item === chip;
      item.classList.toggle("is-active", active);
      item.setAttribute("aria-pressed", active ? "true" : "false");
    }
    applyAccountFilter();
  }
});

document.addEventListener("change", function (event) {
  if (event.target.matches('select[name="site_key"],select[name="auth_type"]')) {
    initialiseAuth(event.target.closest("form"), event.target.name === "site_key");
  }
  if (event.target.matches("[data-filter-site]")) {
    applyAccountFilter();
  }
});

document.addEventListener("input", function (event) {
  if (event.target.matches('textarea[name="cookie_input"]')) {
    analyseCookieInput(event.target);
  }
  if (event.target.matches("[data-filter-search]")) {
    applyAccountFilter();
  }
});

document.addEventListener("DOMContentLoaded", function () {
  for (const form of document.querySelectorAll("form")) initialiseAuth(form);
  applyAccountFilter();
});

document.addEventListener("htmx:load", function (event) {
  const el = event.detail.elt;
  if (!el) return;
  if (el.matches && el.matches("form")) initialiseAuth(el);
  if (el.querySelectorAll) {
    for (const form of el.querySelectorAll("form")) initialiseAuth(form);
  }
  applyAccountFilter();
});

document.addEventListener("htmx:afterSwap", function () {
  applyAccountFilter();
});

// Only user-requested fragments receive focus. Polling must never steal it.
document.addEventListener("htmx:afterSettle", function (event) {
  const detail = event.detail || {};
  const request = detail.requestConfig;
  const trigger = request && request.triggeringEvent;
  if (!request || request.verb !== "get" || detail.successful === false || !trigger) return;
  if (!["click", "submit", "change", "keydown", "keyup"].includes(trigger.type)) return;
  const target = resolveTarget(detail);
  if (!target || !target.querySelector) return;
  const heading = target.matches("[data-fragment-focus]")
    ? target : target.querySelector("[data-fragment-focus]");
  if (heading) {
    heading.focus({preventScroll: true});
    return;
  }
  // A user-triggered replacement with no heading still must not drop keyboard
  // focus to <body>: fall back to the swapped region itself when it is focusable.
  if (target.hasAttribute("tabindex") && target !== document.activeElement) {
    target.focus({preventScroll: true});
  }
});

for (const eventName of ["htmx:sendError", "htmx:timeout"]) {
  document.addEventListener(eventName, function (event) {
    const detail = (event && event.detail) || {};
    if (isBackgroundRequest(detail)) {
      // A background refresh failure is not a user action: mark the region so it
      // reads as stale, and never overwrite the message the user is looking at.
      markRefreshFailure(detail);
      return;
    }
    const target = document.getElementById("flash");
    if (target) {
      target.textContent = "网络连接失败或操作超时。请查看运行历史后决定是否重试。";
      target.className = "error";
    }
  });
}

function showFeedback(message, failed = false) {
  const target = document.getElementById("flash");
  if (!target) return;
  target.textContent = message;
  target.className = failed ? "error" : "notice";
}

// Keep hx-confirm for HTMX's native fallback in browsers without <dialog>.
// Approving invokes the original request once, preserving CSRF and request_id.
(function () {
  let pending = null;

  function finish(accepted) {
    const operation = pending;
    if (!operation) return;
    pending = null;
    operation.dialog.close();
    if (operation.returnTo && operation.returnTo.isConnected) {
      operation.returnTo.focus({preventScroll: true});
    }
    if (!accepted) return;
    const currentPath = operation.owner && operation.owner.getAttribute("hx-" + operation.verb);
    if (!operation.source.isConnected || currentPath !== operation.path) {
      showFeedback("页面内容已变化，请重新选择操作并确认。", true);
      return;
    }
    operation.issueRequest(true);
  }

  document.addEventListener("htmx:confirm", function (event) {
    const detail = event.detail;
    if (!detail || !detail.question) return;
    const dialog = document.getElementById("action-confirmation");
    if (!dialog || typeof dialog.showModal !== "function") return;
    event.preventDefault();
    // Do not replace a pending intention or queue a second destructive request.
    if (pending) return;
    const source = detail.elt;
    const owner = source.closest("[hx-post],[hx-delete],[hx-put],[hx-patch]");
    const context = source.closest("[data-confirm-subject],tr,.channel-card");
    const subject = context && (context.dataset.confirmSubject || context.querySelector("strong")?.textContent);
    const subjectOutput = dialog.querySelector("[data-confirm-subject-output]");
    subjectOutput.textContent = subject || "";
    subjectOutput.hidden = !subject;
    document.getElementById("confirmation-message").textContent = detail.question;
    const accept = dialog.querySelector("[data-confirm-accept]");
    accept.textContent = (owner && owner.dataset.confirmLabel) || "确认操作";
    accept.className = owner && owner.querySelector("button.danger") ? "confirm-action" : "primary";
    pending = {
      dialog: dialog,
      source: source,
      owner: owner,
      verb: detail.verb,
      path: detail.path,
      returnTo: document.activeElement,
      issueRequest: detail.issueRequest
    };
    try {
      dialog.showModal();
      dialog.querySelector("[data-confirm-cancel]").focus();
    } catch (_error) {
      pending = null;
      showFeedback("无法打开确认窗口，请刷新页面后重试。", true);
    }
  });

  document.addEventListener("DOMContentLoaded", function () {
    const dialog = document.getElementById("action-confirmation");
    if (!dialog) return;
    dialog.querySelector("[data-confirm-cancel]").addEventListener("click", function () { finish(false); });
    dialog.querySelector("[data-confirm-accept]").addEventListener("click", function () { finish(true); });
    dialog.addEventListener("cancel", function (event) {
      event.preventDefault();
      finish(false);
    });
    dialog.addEventListener("close", function () {
      if (!dialog.open && pending) finish(false);
    });
  });
})();
