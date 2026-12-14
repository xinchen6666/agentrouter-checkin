"use strict";

// Polling and load-triggered swaps carry no user event. They only refresh data, so
// they must never discard a choice the user already made inside the region they
// replace: a ticked "grant administrator" box or an expanded progress list.
const INTERACTIVE_STATE = "input[type=checkbox],input[type=radio],details";
const preservedState = new Map();
const filterSignature = {value: null};
let toastTimer = null;

document.addEventListener("htmx:configRequest", function (event) {
  const token = document.querySelector('meta[name="csrf-token"]');
  if (token) event.detail.headers["X-CSRF-Token"] = token.content;
  // Keep the returned table scoped, separate from any POSTed account fields.
  if (event.detail.verb === "post" && ["/accounts", "/accounts/selected/pause", "/accounts/selected/resume", "/accounts/selected/organize"].includes(event.detail.path)) {
    const scope = document.getElementById("account-scope");
    if (scope) event.detail.path += "?" + new URLSearchParams(new FormData(scope));
  }
});

document.addEventListener("csrfRotate", function (event) {
  const next = event && event.detail && (event.detail.token || event.detail.value);
  if (typeof next !== "string" || !next) return;
  const meta = document.querySelector('meta[name="csrf-token"]');
  if (meta) meta.setAttribute("content", next);
  for (const input of document.querySelectorAll('input[name="csrf_token"]')) {
    input.value = next;
    input.defaultValue = next;
  }
});

document.addEventListener("htmx:beforeSwap", function (event) {
  const detail = event.detail;
  // An expired session answers partial requests with HX-Redirect: the server
  // refuses to render the login page into a fragment, so navigate the window.
  const redirect = detail.xhr && detail.xhr.getResponseHeader("HX-Redirect");
  if (redirect && redirect.startsWith("/") && !redirect.startsWith("//")) {
    detail.shouldSwap = false;
    window.location.assign(redirect);
    return;
  }
  if (detail.xhr.getResponseHeader("HX-Retarget") === "#flash") {
    detail.shouldSwap = true;
    detail.target = document.getElementById("flash");
  }
  const target = detail.target;
  if (!target || !target.id) return;
  if (!isBackgroundRequest(detail) && target.id !== "dashboard-stats") {
    // A manual dashboard refresh is also read-only: preserve its trend range.
    // Mutating actions elsewhere must never reapply an older snapshot.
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

function prefersReducedMotion() {
  try {
    return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch (_error) {
    return false;
  }
}

/* ---------- Floating toast ---------- */
function scheduleToastDismiss(target, duration) {
  if (!target || typeof setTimeout !== "function") return;
  if (toastTimer && typeof clearTimeout === "function") clearTimeout(toastTimer);
  if (target.classList && target.classList.remove) target.classList.remove("is-leaving");
  toastTimer = setTimeout(function () {
    toastTimer = null;
    if (!target.textContent || !target.textContent.trim()) return;
    if (target.classList && target.classList.add) target.classList.add("is-leaving");
    setTimeout(function () {
      if (target.classList && target.classList.contains && target.classList.contains("is-leaving")) {
        target.textContent = "";
        target.className = "flash-toast";
      }
    }, 240);
  }, duration || 4500);
}

function showFeedback(message, failed) {
  const target = document.getElementById("flash");
  if (!target) return;
  target.textContent = message;
  target.className = failed ? "error" : "notice";
  scheduleToastDismiss(target, failed ? 7000 : 4200);
}

// A server retarget renders its own <p class="notice|error"> inside #flash.
function normaliseToast(target) {
  if (!target || target.id !== "flash") return;
  const failed = Boolean(target.querySelector && target.querySelector(".error"));
  if (target.classList && target.classList.add) {
    target.classList.remove(failed ? "notice" : "error");
    target.classList.add(failed ? "error" : "notice");
  }
  scheduleToastDismiss(target, failed ? 7000 : 4500);
}

function syncToastFromSwapped(root) {
  if (!root || !root.querySelector) return;
  if (root.id === "flash") {
    normaliseToast(root);
    return;
  }
  const notice = root.matches && root.matches("[data-toast-sync]")
    ? root
    : root.querySelector("[data-toast-sync]");
  if (notice && notice.textContent && notice.textContent.trim()) {
    showFeedback(notice.textContent.trim(), false);
  }
}

/* ---------- Modal overlays and right-hand drawers ---------- */
let activeOverlay = null;
const overlayState = new WeakMap();
const drawerTriggers = new Map();
const drawerCloseTimers = new WeakMap();
const inertBackground = new Map();
const FOCUSABLE = 'a[href],button,input,select,textarea,summary,[tabindex]';

/* ---------- Sidebar drawer (compact viewports) ---------- */
function setSidebarOpen(open) {
  const sidebar = document.querySelector("[data-sidebar]");
  const scrim = document.querySelector(".nav-scrim");
  const trigger = document.querySelector("[data-nav-open]");
  if (!sidebar) return;
  sidebar.classList.toggle("is-open", open);
  if (scrim) scrim.hidden = !open;
  if (trigger) trigger.setAttribute("aria-expanded", open ? "true" : "false");
  document.body.classList.toggle("has-open-nav", open);
  const workspace = document.querySelector(".app-body");
  if (workspace) workspace.inert = open;
  if (open) {
    const first = sidebar.querySelector("a[href]");
    if (first) first.focus({preventScroll: true});
    sidebar.querySelector("[aria-current=page]")?.scrollIntoView({block: "nearest"});
  } else if (trigger && document.activeElement && sidebar.contains(document.activeElement)) {
    trigger.focus({preventScroll: true});
  }
}

// An open compact drawer must not leave the desktop workspace inert on rotation.
window.matchMedia?.("(max-width: 860px)")?.addEventListener?.("change", event => {
  if (!event.matches && document.querySelector("[data-sidebar].is-open")) setSidebarOpen(false);
});

/* ---------- Row overflow menus ---------- */
function closeAllMenus() {
  for (const host of document.querySelectorAll("[data-menu-host].is-open")) {
    host.classList.remove("is-open");
    const trigger = host.querySelector("[data-menu-trigger]");
    if (trigger) trigger.setAttribute("aria-expanded", "false");
  }
}

function openMenu(host) {
  host.classList.add("is-open");
  const trigger = host.querySelector("[data-menu-trigger]");
  if (trigger) trigger.setAttribute("aria-expanded", "true");
  const first = host.querySelector(".menu-popover [role=menuitem]");
  if (first) first.focus({preventScroll: true});
}

function restoreBackground() {
  for (const [element, wasInert] of inertBackground) element.inert = wasInert;
  inertBackground.clear();
}

function isolateOverlay(root) {
  restoreBackground();
  // Keep the global live region and the native confirmation dialog available.
  for (let branch = root; branch && branch !== document.body; branch = branch.parentElement) {
    if (!branch.parentElement) break;
    for (const sibling of branch.parentElement.children) {
      if (sibling === branch || sibling.id === "toast-region" || sibling.id === "action-confirmation") continue;
      inertBackground.set(sibling, sibling.inert);
      sibling.inert = true;
    }
  }
}

function focusOverlay(root) {
  const heading = root.querySelector("[data-fragment-focus]");
  (heading || root).focus({preventScroll: true});
}

function activateOverlay(root, returnTo) {
  if (activeOverlay && activeOverlay !== root) dismissOverlay(activeOverlay, false, true);
  if (!overlayState.has(root)) {
    const scope = returnTo && returnTo.closest("[id]");
    const href = returnTo && returnTo.getAttribute("href");
    const links = scope && href ? [...scope.querySelectorAll("a[href]")].filter(link => link.getAttribute("href") === href) : [];
    overlayState.set(root, {
      returnTo,
      scopeId: scope && scope.id,
      href,
      linkIndex: links.indexOf(returnTo),
      runtimeId: root.closest("[data-runtime-panel]")?.id
    });
  }
  activeOverlay = root;
  root.setAttribute("role", "dialog");
  root.setAttribute("aria-modal", "true");
  root.setAttribute("tabindex", "-1");
  const heading = root.querySelector("[data-fragment-focus]");
  if (heading && heading.id) root.setAttribute("aria-labelledby", heading.id);
  document.body.classList.add("has-open-drawer");
  isolateOverlay(root);
  focusOverlay(root);
}

function deactivateOverlay(root, restoreFocus) {
  const state = overlayState.get(root);
  overlayState.delete(root);
  if (activeOverlay !== root) return;
  activeOverlay = null;
  restoreBackground();
  document.body.classList.remove("has-open-drawer");
  root.removeAttribute("role");
  root.removeAttribute("aria-modal");
  if (restoreFocus === false) return;
  let returnTo = state && state.returnTo;
  if (!returnTo || !returnTo.isConnected) {
    const scope = state && document.getElementById(state.scopeId);
    const links = scope && state.href ? [...scope.querySelectorAll("a[href]")].filter(link => link.getAttribute("href") === state.href) : [];
    returnTo = links[state && state.linkIndex];
    if (!returnTo && state && state.runtimeId) {
      returnTo = document.getElementById(state.runtimeId)?.querySelector("summary");
    }
  }
  if (returnTo && !returnTo.closest("[hidden],[inert]") && returnTo.getClientRects().length) {
    returnTo.focus({preventScroll: true});
  }
  // A saved name/status can move its row outside the current filter.
  if (!returnTo || document.activeElement !== returnTo) {
    document.getElementById("main")?.focus({preventScroll: true});
  }
}

function openDrawerHost(host) {
  if (!host || !host.children.length) return;
  clearTimeout(drawerCloseTimers.get(host));
  drawerCloseTimers.delete(host);
  host.classList.remove("is-closing");
  host.classList.add("is-open");
  for (const form of host.querySelectorAll("form")) initialiseAuth(form);
  activateOverlay(host, drawerTriggers.get(host.id));
  drawerTriggers.delete(host.id);
}

function closeDrawerHost(host, restoreFocus = true, immediate = false) {
  if (!host || host.classList.contains("is-closing") && !immediate) return;
  clearTimeout(drawerCloseTimers.get(host));
  const finish = function () {
    drawerCloseTimers.delete(host);
    host.classList.remove("is-closing", "is-open");
    deactivateOverlay(host, restoreFocus);
    if (!host.hasAttribute("data-drawer-static")) host.replaceChildren();
  };
  if (!immediate && host.children.length && !prefersReducedMotion()) {
    host.classList.add("is-closing");
    drawerCloseTimers.set(host, setTimeout(finish, 200));
  } else {
    finish();
  }
}

function dismissOverlay(root, restoreFocus = true, immediate = false) {
  if (root.matches("[data-drawer-host]")) closeDrawerHost(root, restoreFocus, immediate);
  else {
    const panel = root.closest("[data-runtime-panel]");
    if (panel) panel.open = false;
    deactivateOverlay(root, restoreFocus);
  }
}

function reconcileOverlay() {
  if (!activeOverlay) return;
  if (!activeOverlay.isConnected) deactivateOverlay(activeOverlay, true);
  else if (activeOverlay.matches("[data-drawer-host]") && !activeOverlay.children.length) {
    closeDrawerHost(activeOverlay, true, true);
  } else {
    // HTMX may replace background rows while a modal is open.
    isolateOverlay(activeOverlay);
  }
}

// toggle does not bubble. Capture preserves the native details fallback.
document.addEventListener("toggle", function (event) {
  const panel = event.target;
  if (!panel.matches || !panel.matches("[data-runtime-panel]")) return;
  const body = panel.querySelector(".runtime-inline-body");
  if (panel.open) activateOverlay(body, panel.querySelector("summary"));
  else if (activeOverlay === body) deactivateOverlay(body, true);
}, true);

document.addEventListener("focusin", function (event) {
  if (!activeOverlay || !activeOverlay.isConnected || activeOverlay.contains(event.target)) return;
  if (document.getElementById("action-confirmation")?.open) return;
  focusOverlay(activeOverlay);
});

/* ---------- Notification platform tabs ---------- */
function selectPlatformTab(kind) {
  const selector = document.querySelector("[data-platform-selector]");
  const container = document.querySelector("[data-platform-forms]");
  if (!selector || !container || !selector.querySelectorAll) return;
  for (const tab of selector.querySelectorAll("[data-platform-tab]")) {
    const active = Boolean(tab.dataset && tab.dataset.platformTab === kind);
    if (tab.classList && tab.classList.toggle) tab.classList.toggle("is-active", active);
    if (tab.setAttribute) tab.setAttribute("aria-selected", active ? "true" : "false");
    tab.tabIndex = active ? 0 : -1;
  }
  for (const panel of container.querySelectorAll("[data-platform-panel]")) {
    const active = Boolean(panel.dataset && panel.dataset.platformPanel === kind);
    if (panel.classList && panel.classList.toggle) panel.classList.toggle("is-active", active);
    panel.setAttribute("role", "tabpanel");
    // Each panel keeps its own tab association when it is hidden.
    panel.setAttribute("aria-labelledby", "platform-tab-" + panel.dataset.platformPanel);
    // Panels may be <details> (no-JS friendly) or plain containers in a drawer.
    if ("open" in panel && panel.tagName === "DETAILS") panel.open = active;
    else panel.hidden = !active;
  }
}

function initialisePlatformTabs(root) {
  const scope = root && root.querySelector ? root : document;
  const selector = scope.querySelector("[data-platform-selector]");
  const container = scope.querySelector("[data-platform-forms]");
  if (!selector || !container || !selector.querySelectorAll) return;
  selector.hidden = false;
  if (container.dataset) container.dataset.platformEnhanced = "true";
  const activeTab = selector.querySelector("[data-platform-tab].is-active") || selector.querySelector("[data-platform-tab]");
  if (activeTab && activeTab.dataset) selectPlatformTab(activeTab.dataset.platformTab);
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
  const drawerForm = source && source.closest && source.closest("form[data-drawer-submit]");
  if (drawerForm && event.detail.successful) {
    const host = drawerForm.closest("[data-drawer-host]");
    if (host) closeDrawerHost(host, true);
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
  if (source && source.dataset && source.dataset.selectionAction && event.detail.successful) {
    for (const pick of visiblePicks()) pick.checked = false;
  }
  // A delete swap removes its event source before afterSwap can bubble.
  // Otherwise afterSwap already handled the rows; only resync the buttons
  // once HTMX releases its temporary disabled state on selected operations.
  if (event.detail.successful) {
    const id = regionId(event.detail);
    if (!id || (id.startsWith("account-row-") && !document.getElementById(id))) {
      refreshLabelFilters();
      applyAccountFilter();
    } else if (source?.dataset?.selectionAction) {
      syncSelection();
    }
  }
});

document.addEventListener("htmx:afterSwap", function (event) {
  // outerHTML leaves the old region detached; restore onto its live replacement.
  const detail = event.detail || {};
  const live = resolveTarget(detail);
  const id = regionId(detail);
  if (id && preservedState.has(id)) {
    const state = preservedState.get(id);
    preservedState.delete(id);
    restoreInteractiveState(live, state);
    clearRefreshFailure(live);
  }
  if (live) {
    if (live.matches && live.matches("[data-drawer-host]")) {
      const filled = live.children ? live.children.length > 0 : Boolean(live.textContent && live.textContent.trim());
      if (filled) openDrawerHost(live);
      else closeDrawerHost(live, true, true);
    }
    if (live.classList && live.classList.add && !isBackgroundRequest(detail)) {
      live.classList.remove("is-swapped");
      void live.offsetWidth; // restart the entrance animation on innerHTML swaps
      live.classList.add("is-swapped");
    }
    syncToastFromSwapped(live);
  }
  reconcileOverlay();
  if (id === "account-rows" || id?.startsWith("account-row-")) {
    refreshLabelFilters();
    applyAccountFilter();
  }
});

// OOB clears run before the main swap. Restore focus after the replacement
// controls exist, including responses whose primary swap inserts no content.
document.addEventListener("htmx:afterRequest", reconcileOverlay);

document.addEventListener("animationend", function (event) {
  if (event.animationName === "region-fade") event.target.classList.remove("is-swapped");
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
    scheduleToastDismiss(target, 4200);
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

// Only named, checked row inputs are submitted by HTMX. Do not keep an
// independent cross-page ID set: hidden or replaced rows must lose their vote.
function visiblePicks() {
  return [...document.querySelectorAll("#account-rows tr[data-account-row]:not([hidden]) [data-account-pick]")];
}

function selectionSignature(form) {
  const ids = visiblePicks().filter(input => input.checked).map(input => input.value);
  if (!ids.length) return "";
  if (form.dataset.selectionAction === "organize") {
    ids.push(form.elements.action.value, form.elements.value.value);
  }
  return JSON.stringify(ids);
}

function configureOrganizer(form) {
  const mode = form.elements.action.value;
  const input = form.elements.value;
  const group = mode === "move";
  input.value = "";
  input.hidden = input.disabled = mode === "ungroup" || mode === "clear_tags";
  input.required = !input.disabled;
  input.maxLength = group ? 32 : 256;
  input.placeholder = group ? "输入或选择分组" : "输入标签，用逗号分隔";
  if (group) input.setAttribute("list", "account-groups");
  else input.removeAttribute("list");
}

function showOrganizer(show) {
  const form = document.getElementById("organize-accounts");
  if (!form || form.hidden === !show) return;
  form.hidden = !show;
  document.querySelector("[data-toggle-organize]").setAttribute("aria-expanded", String(show));
  if (show) form.elements.action.focus();
  else {
    form.reset();
    configureOrganizer(form);
  }
}

function syncSelection() {
  const bar = document.getElementById("account-selection");
  if (!bar || !window.htmx) return;
  const limit = Number(bar.dataset.limit);
  const picks = visiblePicks();
  const selected = picks.filter(input => input.checked);
  const all = bar.querySelector("[data-select-visible]");
  bar.hidden = !document.querySelector("[data-account-pick]");
  all.disabled = !picks.length || picks.length > limit;
  all.checked = picks.length > 0 && selected.length === picks.length;
  all.indeterminate = selected.length > 0 && !all.checked;
  bar.querySelector("[data-selected-count]").textContent = `已选 ${selected.length} 个`;
  bar.querySelector("[data-selection-hint]").textContent = picks.length > limit
    ? `当前超过 ${limit} 个，请缩小筛选范围后全选，或逐个勾选。`
    : `每次最多选择 ${limit} 个，隐藏的账号会取消勾选。`;
  for (const pick of picks) {
    pick.hidden = false;
    pick.disabled = !pick.checked && selected.length >= limit;
  }
  if (!selected.length) showOrganizer(false);
  const busy = Boolean(bar.querySelector("form.htmx-request"));
  for (const button of bar.querySelectorAll("button")) {
    button.disabled = !selected.length || selected.length > limit || busy;
  }
}

// Discover labels from the actual returned rows, not from the previous site
// or a second request. Never widen an active filter after the last match moves.
const labelMetadata = new WeakMap();
function rowLabels(row) {
  if (!labelMetadata.has(row)) {
    labelMetadata.set(row, {
      group: row.querySelector("[data-label-group]")?.dataset.labelGroup || "",
      tags: [...row.querySelectorAll("[data-label-tag]")].map(el => el.dataset.labelTag)
    });
  }
  return labelMetadata.get(row);
}

function refreshLabelFilters() {
  const controls = document.querySelector("[data-label-filters]");
  if (!controls) return;
  controls.hidden = false;
  const choices = {group: new Map(), tag: new Map()};
  for (const row of document.querySelectorAll("#account-rows tr[data-account-row]")) {
    const {group, tags} = rowLabels(row);
    if (group) choices.group.set(group, group);
    for (const tag of tags) {
      const key = tag.toLowerCase();
      if (!choices.tag.has(key)) choices.tag.set(key, tag);
    }
  }
  for (const select of controls.querySelectorAll("[data-label-filter]")) {
    const kind = select.dataset.labelFilter;
    const previous = select.value;
    const options = [...choices[kind]].sort((a, b) => a[0].localeCompare(b[0], "zh-CN"));
    if (kind === "group") {
      document.getElementById("account-groups").replaceChildren(...options.map(([, name]) => new Option(name, name)));
    }
    // Prefix real values so a group literally named '-' is not 'ungrouped'.
    const available = options.map(([key, name]) => new Option(name, ":" + key));
    if (previous.startsWith(":") && !choices[kind].has(previous.slice(1))) {
      available.push(new Option(previous.slice(1) + "（无匹配）", previous));
    }
    select.replaceChildren(select.options[0], select.options[1], ...available);
    select.value = previous;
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
  const groupFilter = document.querySelector('[data-label-filter="group"]')?.value || "";
  const tagFilter = document.querySelector('[data-label-filter="tag"]')?.value || "";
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
    let show = matchState && matchSite && matchText;
    if (show && (groupFilter || tagFilter)) {
      const {group, tags} = rowLabels(row);
      const matchGroup = !groupFilter || (groupFilter === "-" ? !group : group === groupFilter.slice(1));
      const matchTag = !tagFilter || (tagFilter === "-" ? !tags.length : tags.some(tag => tag.toLowerCase() === tagFilter.slice(1)));
      show = matchGroup && matchTag;
    }
    row.hidden = !show;
    if (show) visible += 1;
    else if (row.querySelector) {
      const input = row.querySelector("[data-account-pick]");
      if (input) input.checked = false;
    }
  }
  syncSelection();

  const counter = document.querySelector("[data-visible-count]");
  if (counter) counter.textContent = visible === rows.length ? `共 ${rows.length} 个账号` : `显示 ${visible} / ${rows.length} 个账号`;
  const emptyHint = document.getElementById("account-filter-empty");
  if (emptyHint) {
    emptyHint.textContent = rows.length
      ? "没有匹配当前筛选条件的账号。"
      : "暂无账号。点击上方“添加账号”或展开表单开始配置。";
    // Server-rendered empty rows already carry their own hint.
    emptyHint.hidden = visible > 0 || (rows.length === 0 && Boolean(tbody.querySelector("td.empty")));
  }

  // Only a real filter change replays the row entrance animation.
  const signature = JSON.stringify([stateFilter, siteFilter, groupFilter, tagFilter, query]);
  const changed = filterSignature.value !== null && filterSignature.value !== signature;
  filterSignature.value = signature;
  if (changed && tbody.classList && tbody.classList.add && tbody.classList.remove) {
    tbody.classList.remove("is-filtering");
    void tbody.offsetWidth;
    tbody.classList.add("is-filtering");
  }
}

document.addEventListener("click", function (event) {
  const target = event.target;
  if (!target || !target.closest) return;

  const drawerTrigger = target.closest("[data-opens-drawer]");
  if (drawerTrigger) {
    const selector = drawerTrigger.getAttribute("data-opens-drawer");
    if (selector) drawerTriggers.set(selector.slice(1), drawerTrigger);
    return;
  }

  const closeDrawerBtn = target.closest("[data-close-drawer]");
  if (closeDrawerBtn) {
    const host = closeDrawerBtn.closest("[data-drawer-host]");
    if (host) {
      event.preventDefault();
      closeDrawerHost(host, true);
    }
    return;
  }

  if (target === activeOverlay) {
    dismissOverlay(target);
    return;
  }

  if (target.closest("[data-toggle-organize]")) {
    showOrganizer(document.getElementById("organize-accounts").hidden);
    return;
  }
  if (target.closest("[data-clear-selection]")) {
    for (const pick of visiblePicks()) pick.checked = false;
    syncSelection();
    return;
  }
  const openAddAccount = target.closest("[data-open-add-account]");
  if (openAddAccount) {
    const host = document.getElementById("add-account-drawer");
    if (host) {
      drawerTriggers.set(host.id, openAddAccount);
      openDrawerHost(host);
    }
    return;
  }

  const openAddSite = target.closest("[data-open-add-site]");
  if (openAddSite) {
    const host = document.getElementById("add-site-drawer");
    if (host) {
      drawerTriggers.set(host.id, openAddSite);
      openDrawerHost(host);
    }
    return;
  }

  const openAddChannel = target.closest("[data-open-add-channel]");
  if (openAddChannel) {
    const host = document.getElementById("add-channel-drawer");
    if (host) {
      drawerTriggers.set(host.id, openAddChannel);
      openDrawerHost(host);
    }
    return;
  }

  const openPasswordDrawer = target.closest("[data-open-password-drawer]");
  if (openPasswordDrawer) {
    const compact = openPasswordDrawer.closest(".sidebar.is-open");
    if (compact) setSidebarOpen(false);
    const host = document.getElementById("admin-password-drawer");
    if (host) {
      drawerTriggers.set(host.id, compact ? document.querySelector("[data-nav-open]") : openPasswordDrawer);
      openDrawerHost(host);
    }
    return;
  }

  // Sidebar drawer on compact viewports.
  const navOpen = target.closest("[data-nav-open]");
  if (navOpen) {
    setSidebarOpen(true);
    return;
  }
  const navClose = target.closest("[data-nav-close]");
  if (navClose) {
    setSidebarOpen(false);
    return;
  }

  // Row overflow menu: one open at a time, closed by outside click or Escape.
  const menuTrigger = target.closest("[data-menu-trigger]");
  if (menuTrigger) {
    const host = menuTrigger.closest("[data-menu-host]");
    const wasOpen = host && host.classList.contains("is-open");
    closeAllMenus();
    if (host && !wasOpen) openMenu(host);
    return;
  }
  if (!target.closest("[data-menu-host]")) closeAllMenus();

  const closeRuntime = target.closest("[data-close-runtime-panel]");
  if (closeRuntime) {
    const panel = closeRuntime.closest("[data-runtime-panel]");
    if (panel) dismissOverlay(panel.querySelector(".runtime-inline-body"));
    return;
  }

  const platformTab = target.closest("[data-platform-tab]");
  if (platformTab && platformTab.dataset) {
    selectPlatformTab(platformTab.dataset.platformTab);
    return;
  }

  const tab = target.closest("[data-auth-tab]");
  if (tab) {
    const fieldset = tab.closest("fieldset.credential-fields");
    const select = fieldset && fieldset.querySelector('select[name="auth_type"]');
    if (select) {
      select.value = tab.dataset.authTab;
      initialiseAuth(tab.closest("form"), false);
    }
    return;
  }

  const visBtn = target.closest("[data-toggle-visibility]");
  if (visBtn) {
    // The reveal control may sit in a credential row or in the login field group.
    const input = (visBtn.closest(".input-with-toggle") || visBtn.closest(".field-control"))?.querySelector("input");
    if (!input) return;
    const reveal = input.type === ("pass" + "word");
    input.type = reveal ? "text" : ("pass" + "word");
    visBtn.setAttribute("aria-pressed", reveal ? "true" : "false");
    visBtn.textContent = reveal ? "隐藏" : "显示";
    return;
  }

  const copyBtn = target.closest("[data-copy-target]");
  if (copyBtn) {
    const scope = copyBtn.closest(".binding-code") || document;
    const copyTarget = scope.querySelector(copyBtn.dataset.copyTarget);
    if (!copyTarget) return;
    const text = (copyBtn.dataset.copyPrefix || "") + copyTarget.textContent.trim();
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

  const chip = target.closest("[data-filter-state]");
  if (chip) {
    for (const item of document.querySelectorAll("[data-filter-state]")) {
      const active = item === chip;
      item.classList.toggle("is-active", active);
      item.setAttribute("aria-pressed", active ? "true" : "false");
    }
    applyAccountFilter();
  }
});

document.addEventListener("keydown", function (event) {
  const tab = event.target.closest && event.target.closest("[data-platform-tab]");
  if (tab && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
    const tabs = [...tab.closest("[data-platform-selector]").querySelectorAll("[data-platform-tab]")];
    const index = tabs.indexOf(tab);
    const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1
      : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    event.preventDefault();
    selectPlatformTab(tabs[next].dataset.platformTab);
    tabs[next].focus();
    return;
  }
  if (event.key === "Escape") {
    // A modal dialog owns Escape while it is open; do not steal it for a menu.
    if (document.getElementById("action-confirmation")?.open) return;
    const openMenuHost = document.querySelector("[data-menu-host].is-open");
    if (openMenuHost) {
      event.preventDefault();
      const trigger = openMenuHost.querySelector("[data-menu-trigger]");
      closeAllMenus();
      if (trigger) trigger.focus({preventScroll: true});
      return;
    }
    const sidebar = document.querySelector("[data-sidebar].is-open");
    if (sidebar) {
      event.preventDefault();
      setSidebarOpen(false);
      return;
    }
  }
  if (!activeOverlay || document.getElementById("action-confirmation")?.open) return;
  if (event.key === "Escape") {
    event.preventDefault();
    dismissOverlay(activeOverlay);
  } else if (event.key === "Tab") {
    const items = [...activeOverlay.querySelectorAll(FOCUSABLE)].filter(element =>
      element.tabIndex >= 0 && !element.disabled && !element.closest("[inert]") && element.getClientRects().length);
    const index = items.indexOf(document.activeElement);
    if (!items.length) {
      event.preventDefault();
      focusOverlay(activeOverlay);
    } else if (event.shiftKey && index <= 0 || !event.shiftKey && (index < 0 || index === items.length - 1)) {
      event.preventDefault();
      items[event.shiftKey ? items.length - 1 : 0].focus();
    }
  }
});

document.addEventListener("change", function (event) {
  if (event.target.matches('select[name="site_key"],select[name="auth_type"]')) {
    initialiseAuth(event.target.closest("form"), event.target.name === "site_key");
  }
  if (event.target.matches("[data-select-visible]")) {
    for (const pick of visiblePicks()) pick.checked = event.target.checked;
    syncSelection();
  } else if (event.target.matches("[data-account-pick]")) {
    syncSelection();
  } else if (event.target.matches("#account-scope select")) {
    // Clear immediately, even if a remote filter change fails or is slow.
    for (const pick of visiblePicks()) pick.checked = false;
    syncSelection();
  }
  if (event.target.matches("#organize-accounts select")) configureOrganizer(event.target.form);
  if (event.target.matches("[data-filter-site]") || event.target.matches("[data-label-filter]")) {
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
  const root = document.documentElement;
  if (root && root.setAttribute) {
    root.setAttribute("data-toast-enhanced", "true");
    root.setAttribute("data-ui-enhanced", "true");
  }
  for (const form of document.querySelectorAll("form")) initialiseAuth(form);
  initialisePlatformTabs(document);
  refreshLabelFilters();
  for (const host of document.querySelectorAll("[data-drawer-host].is-open")) openDrawerHost(host);
  applyAccountFilter();
});

document.addEventListener("htmx:load", function (event) {
  const el = event.detail.elt;
  if (!el) return;
  if (el.matches && el.matches("form")) initialiseAuth(el);
  if (el.querySelectorAll) {
    for (const form of el.querySelectorAll("form")) initialiseAuth(form);
  }
  initialisePlatformTabs(el);
  // HTMX emits load per inserted row. Filtering here would rescan the
  // entire table N times; the swap handler runs once for the tbody.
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
    if (activeOverlay && activeOverlay.contains(heading)) activeOverlay.setAttribute("aria-labelledby", heading.id);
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
      scheduleToastDismiss(target, 7000);
    }
  });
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
    // Decide the focus target while the menu is still open: once it closes its
    // items are hidden, so a menu item must hand focus back to its trigger.
    const menuTrigger = operation.menuTrigger;
    closeAllMenus();
    const returnTo = operation.returnTo;
    const target = returnTo && returnTo.isConnected && !menuTrigger ? returnTo : (menuTrigger || returnTo);
    if (target && target.isConnected) target.focus({preventScroll: true});
    if (!accepted) return;
    const currentPath = operation.owner && operation.owner.getAttribute("hx-" + operation.verb);
    if (!operation.source.isConnected || currentPath !== operation.path ||
        (operation.selection && operation.selection !== selectionSignature(operation.source))) {
      showFeedback("页面内容已变化，请重新选择操作并确认。", true);
      return;
    }
    operation.issueRequest(true);
  }

  document.addEventListener("htmx:confirm", function (event) {
    const detail = event.detail;
    if (!detail || !detail.question) return;
    const isSelection = detail.elt.dataset && detail.elt.dataset.selectionAction;
    let selection, summary;
    if (isSelection) {
      selection = selectionSignature(detail.elt);
      const picks = visiblePicks().filter(input => input.checked);
      const limit = Number(document.getElementById("account-selection").dataset.limit);
      if (!selection || picks.length > limit) {
        event.preventDefault();
        showFeedback(`请先选择 1 至 ${limit} 个账号。`, true);
        return;
      }
      const names = picks.map(input => {
        const row = input.closest("tr");
        return `#${input.value.split(":")[0]} ${row.querySelector("strong").textContent} · ${row.dataset.siteKey}`;
      });
      summary = `本次选择 ${picks.length} 个账号：\n${names.join("\n")}`;
      if (isSelection === "organize") {
        const {action, value} = detail.elt.elements;
        const change = action.selectedOptions[0].textContent + (value.disabled ? "" : "：" + value.value);
        summary = `${change}\n${summary}`;
      }
    }
    const dialog = document.getElementById("action-confirmation");
    if (!dialog || typeof dialog.showModal !== "function") {
      if (isSelection) {
        event.preventDefault();
        if (window.confirm(`${summary}\n${detail.question}`)) detail.issueRequest(true);
      }
      return;
    }
    event.preventDefault();
    // Do not replace a pending intention or queue a second destructive request.
    if (pending) return;
    const source = detail.elt;
    const owner = source.closest("[hx-post],[hx-delete],[hx-put],[hx-patch]");
    const menuHost = source.closest("[data-menu-host]");
    const context = source.closest("[data-confirm-subject],tr,.channel-card");
    const subject = summary || (context && (context.dataset.confirmSubject || context.querySelector("strong")?.textContent));
    const subjectOutput = dialog.querySelector("[data-confirm-subject-output]");
    subjectOutput.textContent = subject || "";
    subjectOutput.hidden = !subject;
    document.getElementById("confirmation-message").textContent = detail.question;
    const accept = dialog.querySelector("[data-confirm-accept]");
    accept.textContent = (owner && owner.dataset.confirmLabel) || "确认操作";
    accept.className = owner && owner.querySelector("button.danger") ? "confirm-action" : "primary";
    pending = {
      dialog: dialog,
      selection: selection,
      source: source,
      owner: owner,
      verb: detail.verb,
      path: detail.path,
      returnTo: document.activeElement,
      menuTrigger: menuHost ? menuHost.querySelector("[data-menu-trigger]") : null,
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
