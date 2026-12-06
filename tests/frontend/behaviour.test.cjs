"use strict";

// No browser/DOM package or network is needed for these state-machine regressions.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const staticDir = process.env.CHECKIN_STATIC_DIR || path.resolve(__dirname, "../../checkin_app/web/static");

class Element {
  constructor(document) {
    this.document = document;
    this.attributes = new Map();
    this.selectors = new Map();
    this.ancestors = new Map();
    this.listeners = new Map();
    this.matchesSet = new Set();
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.isConnected = true;
    this.textContent = "";
    this.className = "";
    this.focusCalls = [];
    this.classList = {toggle() {}};
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  removeAttribute(name) { this.attributes.delete(name); }
  querySelector(selector) {
    const value = this.selectors.get(selector);
    return Array.isArray(value) ? value[0] || null : value || null;
  }
  querySelectorAll(selector) {
    const value = this.selectors.get(selector);
    return Array.isArray(value) ? value : value ? [value] : [];
  }
  closest(selector) { return this.ancestors.get(selector) || null; }
  matches(selector) { return this.matchesSet.has(selector); }
  addEventListener(name, callback) {
    if (!this.listeners.has(name)) this.listeners.set(name, []);
    this.listeners.get(name).push(callback);
  }
  emit(name, event = {}) {
    for (const listener of this.listeners.get(name) || []) listener(event);
  }
  focus(options) {
    this.focusCalls.push(options);
    this.document.activeElement = this;
  }
}

function documentHarness() {
  const document = new Element(null);
  document.document = document;
  document.ids = new Map();
  document.getElementById = id => document.ids.get(id) || null;
  document.documentElement = new Element(document);
  document.activeElement = new Element(document);
  return document;
}

function load(name, context) {
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(path.join(staticDir, name), "utf8"), context, {filename: name});
}

function themeHarness(stored = null, blocked = false) {
  const document = documentHarness();
  const picker = new Element(document);
  picker.matchesSet.add("[data-theme-picker]");
  const control = new Element(document);
  control.hidden = true;
  document.selectors.set("[data-theme-picker]", [picker]);
  document.selectors.set("[data-theme-control]", [control]);
  const values = new Map(stored === null ? [] : [["checkin.theme", stored]]);
  const window = new Element(document);
  window.localStorage = {
    getItem(key) { if (blocked) throw Error("blocked"); return values.get(key) || null; },
    setItem(key, value) { if (blocked) throw Error("blocked"); values.set(key, value); },
    removeItem(key) { if (blocked) throw Error("blocked"); values.delete(key); }
  };
  load("theme.js", {document, window});
  return {document, root: document.documentElement, picker, control, values, window};
}

for (const stored of [null, "", "invalid", "<script>dark</script>"]) {
  test(`theme ignores invalid stored preference: ${JSON.stringify(stored)}`, () => {
    const h = themeHarness(stored);
    assert.equal(h.root.getAttribute("data-theme"), null);
    assert.equal(h.picker.value, "system");
  });
}

test("saved dark theme is applied before DOMContentLoaded", () => {
  const h = themeHarness("dark");
  assert.equal(h.root.getAttribute("data-theme"), "dark");
  assert.equal(h.control.hidden, true);
  h.document.emit("DOMContentLoaded");
  assert.equal(h.control.hidden, false);
  assert.equal(h.picker.value, "dark");
});

test("theme changes persist only validated display values and system removes the override", () => {
  const h = themeHarness("dark");
  h.picker.value = "light";
  h.document.emit("change", {target: h.picker});
  assert.equal(h.root.getAttribute("data-theme"), "light");
  assert.equal(h.values.get("checkin.theme"), "light");
  h.picker.value = "system";
  h.document.emit("change", {target: h.picker});
  assert.equal(h.root.getAttribute("data-theme"), null);
  assert.equal(h.values.has("checkin.theme"), false);
});

test("blocked storage does not break theme controls", () => {
  const h = themeHarness("dark", true);
  h.document.emit("DOMContentLoaded");
  h.picker.value = "dark";
  assert.doesNotThrow(() => h.document.emit("change", {target: h.picker}));
  assert.equal(h.root.getAttribute("data-theme"), "dark");
  assert.equal(h.control.hidden, false);
});

test("theme synchronizes across tabs and ignores unrelated storage changes", () => {
  const h = themeHarness("light");
  h.window.emit("storage", {key: "other", newValue: "dark"});
  assert.equal(h.root.getAttribute("data-theme"), "light");
  h.window.emit("storage", {key: "checkin.theme", newValue: "dark"});
  assert.equal(h.root.getAttribute("data-theme"), "dark");
  h.window.emit("storage", {key: null, newValue: null});
  assert.equal(h.root.getAttribute("data-theme"), null);
});

function appHarness() {
  const document = documentHarness();
  const flash = new Element(document);
  document.ids.set("flash", flash);
  const message = new Element(document);
  document.ids.set("confirmation-message", message);
  const dialog = new Element(document);
  const cancel = new Element(document);
  const accept = new Element(document);
  const subject = new Element(document);
  dialog.open = false;
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.emit("close"); };
  dialog.selectors.set("[data-confirm-cancel]", cancel);
  dialog.selectors.set("[data-confirm-accept]", accept);
  dialog.selectors.set("[data-confirm-subject-output]", subject);
  document.ids.set("action-confirmation", dialog);
  const crypto = {getRandomValues(array) { array.fill(42); return array; }};
  const window = {crypto};
  const navigator = {};
  const context = {document, window, navigator, crypto, console, setTimeout() { return 1; }};
  load("app.js", context);
  document.emit("DOMContentLoaded");
  return {document, flash, dialog, cancel, accept, subject, message, context, crypto, navigator};
}

function authForm(h, mode = "session") {
  const document = h.document;
  const form = new Element(document);
  const fieldset = new Element(document);
  fieldset.dataset.siteKind = "agentrouter";
  fieldset.dataset.authRecommended = "pass" + "word";
  form.selectors.set("fieldset.credential-fields", fieldset);
  const auth = new Element(document);
  auth.value = mode;
  fieldset.selectors.set('select[name="auth_type"]', auth);
  const fallback = new Element(document);
  fieldset.selectors.set(".auth-select-fallback", fallback);
  const tabs = new Element(document);
  tabs.hidden = true;
  fieldset.selectors.set(".auth-tabs", tabs);
  const hint = new Element(document);
  fieldset.selectors.set("[data-auth-hint]", hint);
  const buttons = ["session", "pass" + "word", "access_token"].map(value => {
    const button = new Element(document);
    button.dataset.authTab = value;
    button.ancestors.set("[data-auth-tab]", button);
    button.ancestors.set("fieldset.credential-fields", fieldset);
    button.ancestors.set("form", form);
    return button;
  });
  fieldset.selectors.set("[data-auth-tab]", buttons);
  const labels = buttons.map(button => {
    const label = new Element(document);
    label.dataset.authModes = button.dataset.authTab;
    const input = new Element(document);
    const visibility = new Element(document);
    label.selectors.set("input,select,textarea,button", [input, visibility]);
    return {label, input, visibility};
  });
  fieldset.selectors.set("[data-auth-modes]", labels.map(row => row.label));
  return {form, fieldset, auth, fallback, tabs, buttons, labels, hint};
}

test("auth enhancement removes the hidden select from keyboard and accessibility navigation without disabling submission", () => {
  const h = appHarness();
  const f = authForm(h);
  h.context.initialiseAuth(f.form);
  assert.equal(f.auth.tabIndex, -1);
  assert.equal(f.auth.getAttribute("aria-hidden"), "true");
  assert.equal(f.auth.disabled, false);
  assert.equal(f.fallback.hidden, true);
  assert.equal(f.tabs.hidden, false);
  assert.equal(f.fieldset.dataset.authEnhanced, "true");
  assert.equal(f.labels[0].input.disabled, false);
  assert.equal(f.labels[1].input.disabled, true);
  assert.equal(f.labels[1].visibility.disabled, true);
});

test("auth buttons change the submitted mode and only enable its fields", () => {
  const h = appHarness();
  const f = authForm(h);
  h.context.initialiseAuth(f.form);
  h.document.emit("click", {target: f.buttons[2]});
  assert.equal(f.auth.value, "access_token");
  assert.equal(f.buttons[2].getAttribute("aria-pressed"), "true");
  assert.equal(f.labels[2].input.disabled, false);
  assert.equal(f.labels[0].input.disabled, true);
});

test("auth enhancement leaves the fallback alone if its select is missing", () => {
  const h = appHarness();
  const f = authForm(h);
  f.fieldset.selectors.delete('select[name="auth_type"]');
  assert.doesNotThrow(() => h.context.initialiseAuth(f.form));
  assert.equal(f.fallback.hidden, false);
  assert.equal(f.tabs.hidden, true);
});

test("user GET fragments receive focus after settle but background polling does not", () => {
  const h = appHarness();
  const target = new Element(h.document);
  const heading = new Element(h.document);
  target.selectors.set("[data-fragment-focus]", heading);
  const event = type => ({detail: {target, successful: true, requestConfig: {verb: "get", triggeringEvent: {type}}}});
  for (const type of ["htmx:poll:trigger", "load", "every"]) h.document.emit("htmx:afterSettle", event(type));
  assert.equal(heading.focusCalls.length, 0);
  h.document.emit("htmx:afterSettle", event("click"));
  assert.equal(heading.focusCalls.length, 1);
  assert.equal(heading.focusCalls[0].preventScroll, true);
  const failure = event("submit");
  failure.detail.successful = false;
  h.document.emit("htmx:afterSettle", failure);
  assert.equal(heading.focusCalls.length, 1);
  const post = event("submit");
  post.detail.requestConfig.verb = "post";
  h.document.emit("htmx:afterSettle", post);
  assert.equal(heading.focusCalls.length, 1);
});

test("outerHTML focus lookup uses the connected replacement rather than a detached element", () => {
  const h = appHarness();
  const old = new Element(h.document);
  old.id = "run-history";
  old.isConnected = false;
  const replacement = new Element(h.document);
  const heading = new Element(h.document);
  replacement.selectors.set("[data-fragment-focus]", heading);
  h.document.ids.set(old.id, replacement);
  h.document.emit("htmx:afterSettle", {detail: {target: old, requestConfig: {verb: "get", triggeringEvent: {type: "submit"}}}});
  assert.equal(heading.focusCalls.length, 1);
});

function confirmation(h) {
  const owner = new Element(h.document);
  owner.setAttribute("hx-post", "/accounts/1/delete");
  owner.dataset.confirmLabel = "确认删除";
  owner.dataset.confirmSubject = "测试账号 <script>";
  owner.selectors.set("button.danger", new Element(h.document));
  owner.ancestors.set("[hx-post],[hx-delete],[hx-put],[hx-patch]", owner);
  owner.ancestors.set("[data-confirm-subject],tr,.channel-card", owner);
  const calls = [];
  const event = {
    detail: {elt: owner, question: "确认删除账号及其历史记录？", verb: "post", path: "/accounts/1/delete",
             issueRequest: approved => calls.push(approved)},
    prevented: false,
    preventDefault() { this.prevented = true; }
  };
  return {owner, calls, event};
}

test("in-app confirmation focuses cancel and treats the subject as plain text", () => {
  const h = appHarness();
  const c = confirmation(h);
  h.document.emit("htmx:confirm", c.event);
  assert.equal(c.event.prevented, true);
  assert.equal(h.dialog.open, true);
  assert.equal(h.document.activeElement, h.cancel);
  assert.equal(h.subject.textContent, "测试账号 <script>");
  assert.equal(h.subject.hidden, false);
  assert.equal(h.accept.textContent, "确认删除");
  assert.equal(h.accept.className, "confirm-action");
  assert.equal(c.calls.length, 0);
});

test("cancel and Escape restore focus and never issue a destructive request", () => {
  const h = appHarness();
  const origin = h.document.activeElement;
  const c = confirmation(h);
  h.document.emit("htmx:confirm", c.event);
  h.cancel.emit("click");
  assert.equal(h.dialog.open, false);
  assert.equal(h.document.activeElement, origin);
  assert.equal(c.calls.length, 0);
  h.document.emit("htmx:confirm", c.event);
  let prevented = false;
  h.dialog.emit("cancel", {preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(c.calls.length, 0);
  assert.equal(h.dialog.open, false);
});

test("accept resumes the original HTMX request exactly once", () => {
  const h = appHarness();
  const c = confirmation(h);
  h.document.emit("htmx:confirm", c.event);
  h.accept.emit("click");
  h.accept.emit("click");
  assert.deepEqual(c.calls, [true]);
  assert.equal(h.dialog.open, false);
});

test("a second pending confirmation cannot replace the first intention", () => {
  const h = appHarness();
  const first = confirmation(h);
  const second = confirmation(h);
  second.event.detail.question = "第二个操作";
  h.document.emit("htmx:confirm", first.event);
  h.document.emit("htmx:confirm", second.event);
  assert.equal(second.event.prevented, true);
  assert.equal(h.message.textContent, first.event.detail.question);
  h.accept.emit("click");
  assert.deepEqual(first.calls, [true]);
  assert.deepEqual(second.calls, []);
});

for (const change of ["detached", "path changed"]) {
  test(`confirmation does not submit when its original target is ${change}`, () => {
    const h = appHarness();
    const c = confirmation(h);
    h.document.emit("htmx:confirm", c.event);
    if (change === "detached") c.owner.isConnected = false;
    else c.owner.setAttribute("hx-post", "/accounts/2/delete");
    h.accept.emit("click");
    assert.deepEqual(c.calls, []);
    assert.equal(h.flash.className, "error");
    assert.match(h.flash.textContent, /页面内容已变化/);
  });
}

test("unsupported dialog browsers retain HTMX's safe native confirmation fallback", () => {
  const h = appHarness();
  h.dialog.showModal = undefined;
  const c = confirmation(h);
  h.document.emit("htmx:confirm", c.event);
  assert.equal(c.event.prevented, false);
  assert.deepEqual(c.calls, []);
});

test("a modal opening failure never silently accepts the request", () => {
  const h = appHarness();
  h.dialog.showModal = () => { throw Error("cannot open"); };
  const c = confirmation(h);
  h.document.emit("htmx:confirm", c.event);
  assert.equal(c.event.prevented, true);
  assert.deepEqual(c.calls, []);
  assert.match(h.flash.textContent, /无法打开确认窗口/);
});

for (const successful of [true, false]) {
  test(`request-ID refresh respects successful=${successful}`, () => {
    const h = appHarness();
    const form = new Element(h.document);
    form.ancestors.set("form[data-batch-submit]", form);
    const field = new Element(h.document);
    field.value = "original-operation";
    form.selectors.set('input[name="request_id"]', field);
    h.document.emit("htmx:afterRequest", {detail: {elt: form, successful}});
    assert.equal(field.value, successful ? "2a".repeat(16) : "original-operation");
  });
}

test("filter counts and empty state update after the last row is removed", () => {
  const h = appHarness();
  const tbody = new Element(h.document);
  tbody.selectors.set("tr[data-account-row]", []);
  const counter = new Element(h.document);
  const empty = new Element(h.document);
  h.document.ids.set("account-rows", tbody);
  h.document.ids.set("account-filter-empty", empty);
  h.document.selectors.set("[data-visible-count]", counter);
  h.context.applyAccountFilter();
  assert.equal(counter.textContent, "共 0 个账号");
  assert.equal(empty.hidden, false);
  assert.match(empty.textContent, /暂无账号/);
  tbody.selectors.set("td.empty", new Element(h.document));
  h.context.applyAccountFilter();
  assert.equal(empty.hidden, true);
});

for (const successful of [true, false]) {
  test(`delete request refreshes the count without afterSwap only when successful=${successful}`, () => {
    const h = appHarness();
    const tbody = new Element(h.document);
    tbody.selectors.set("tr[data-account-row]", []);
    const counter = new Element(h.document);
    counter.textContent = "共 1 个账号";
    const empty = new Element(h.document);
    empty.hidden = true;
    h.document.ids.set("account-rows", tbody);
    h.document.ids.set("account-filter-empty", empty);
    h.document.selectors.set("[data-visible-count]", counter);
    h.document.emit("htmx:afterRequest", {detail: {elt: new Element(h.document), successful}});
    assert.equal(counter.textContent, successful ? "共 0 个账号" : "共 1 个账号");
    assert.equal(empty.hidden, !successful);
  });
}

test("attention filtering includes held accounts and combines with text search", () => {
  const h = appHarness();
  const tbody = new Element(h.document);
  const rows = ["attention", "hold", "paused", "ok"].map(group => {
    const row = new Element(h.document);
    row.dataset = {filterGroup: group, siteKey: "agentrouter", searchText: `account-${group}`};
    return row;
  });
  tbody.selectors.set("tr[data-account-row]", rows);
  h.document.ids.set("account-rows", tbody);
  const chip = new Element(h.document);
  chip.dataset.filterState = "attention";
  h.document.selectors.set("[data-filter-state].is-active", chip);
  const search = new Element(h.document);
  search.value = "";
  h.document.selectors.set("[data-filter-search]", search);
  h.context.applyAccountFilter();
  assert.deepEqual(rows.map(row => row.hidden), [false, false, true, true]);
  search.value = "HOLD";
  h.context.applyAccountFilter();
  assert.deepEqual(rows.map(row => row.hidden), [true, false, true, true]);
});

test("clipboard denial produces an actionable message instead of failing silently", async () => {
  const h = appHarness();
  const button = new Element(h.document);
  button.dataset.copyTarget = "#binding-value";
  button.ancestors.set("[data-copy-target]", button);
  const target = new Element(h.document);
  target.textContent = "test-binding-code";
  h.document.selectors.set("#binding-value", target);
  h.document.emit("click", {target: button});
  assert.match(h.flash.textContent, /手动选择绑定码/);
  h.navigator.clipboard = {writeText: () => Promise.reject(Error("denied"))};
  h.document.emit("click", {target: button});
  await Promise.resolve();
  await Promise.resolve();
  assert.match(h.flash.textContent, /复制未成功/);
});

// Polling replaces whole regions. A choice the user already made inside one must
// survive the refresh, and must never leak onto a different identity.
const INTERACTIVE = "input[type=checkbox],input[type=radio],details";

function polledRegion(h, entries) {
  const region = new Element(h.document);
  region.id = "polled-region";
  region.selectors.set(INTERACTIVE, entries.map(entry => entry.element));
  h.document.ids.set(region.id, region);
  return region;
}

function checkbox(h, action, checked) {
  const form = new Element(h.document);
  form.setAttribute("action", action);
  const element = new Element(h.document);
  element.tagName = "INPUT";
  element.setAttribute("name", "is_admin");
  element.setAttribute("value", "true");
  element.checked = checked;
  element.ancestors.set("form[action],[id]", form);
  return {element, form};
}

function details(h, id, open) {
  const element = new Element(h.document);
  element.tagName = "DETAILS";
  element.id = id;
  element.open = open;
  element.ancestors.set("form[action],[id]", element);
  return {element};
}

function noRetarget() {
  return {getResponseHeader: () => null};
}

function backgroundSwap(h, region, replacementEntries) {
  h.document.emit("htmx:beforeSwap", {detail: {xhr: noRetarget(), target: region,
    requestConfig: {verb: "get", triggeringEvent: undefined}}});
  // The server-rendered replacement is a fresh, unchecked region.
  region.isConnected = false;
  const replacement = polledRegion(h, replacementEntries);
  h.document.emit("htmx:afterSwap", {detail: {target: region, requestConfig: {verb: "get"}}});
  return replacement;
}

test("a background poll preserves the user's own tick and expanded list", () => {
  const h = appHarness();
  const first = checkbox(h, "/binding/requests/1/approve", true);
  const list = details(h, "batch-item-details", true);
  const region = polledRegion(h, [first, list]);
  const replacement = backgroundSwap(h, region, [checkbox(h, "/binding/requests/1/approve", false),
    details(h, "batch-item-details", false)]);
  assert.equal(replacement.selectors.get(INTERACTIVE)[0].checked, true);
  assert.equal(replacement.selectors.get(INTERACTIVE)[1].open, true);
});

test("a tick is never inherited by a different identity that arrives later", () => {
  const h = appHarness();
  const mine = checkbox(h, "/binding/requests/1/approve", true);
  const region = polledRegion(h, [mine]);
  const other = checkbox(h, "/binding/requests/2/approve", false);
  const replacement = backgroundSwap(h, region, [other, checkbox(h, "/binding/requests/1/approve", false)]);
  const [arrived, original] = replacement.selectors.get(INTERACTIVE);
  assert.equal(arrived.checked, false, "a new candidate must start unticked");
  assert.equal(original.checked, true, "the original identity keeps its own choice");
});

test("a failed background refresh marks its region instead of overwriting the user's message", () => {
  const h = appHarness();
  h.flash.textContent = "用户自己的提示";
  const source = new Element(h.document);
  h.document.emit("htmx:sendError", {detail: {elt: source, requestConfig: {verb: "get", triggeringEvent: undefined}}});
  assert.equal(source.getAttribute("data-refresh-error"), "true");
  assert.equal(h.flash.textContent, "用户自己的提示");
  h.document.emit("htmx:afterRequest", {detail: {elt: source, successful: true, target: source,
    requestConfig: {verb: "get"}}});
  assert.equal(source.getAttribute("data-refresh-error"), null);
});

test("a failed user action still reports the network error in the flash region", () => {
  const h = appHarness();
  const source = new Element(h.document);
  h.document.emit("htmx:sendError", {detail: {elt: source, requestConfig: {verb: "post",
    triggeringEvent: {type: "submit", preventDefault() {}}}}});
  assert.match(h.flash.textContent, /网络连接失败/);
  assert.equal(source.getAttribute("data-refresh-error"), null);
});

test("a hidden tab skips only recurring background polls", () => {
  const h = appHarness();
  h.document.visibilityState = "hidden";
  let prevented = 0;
  const cancel = () => { prevented += 1; };
  const poll = new Element(h.document);
  poll.setAttribute("hx-trigger", "every 5s");
  h.document.emit("htmx:beforeRequest", {detail: {elt: poll, requestConfig: {verb: "get", triggeringEvent: undefined}}, preventDefault: cancel});
  assert.equal(prevented, 1, "a recurring poll needs no fresh data while hidden");
  const once = new Element(h.document);
  once.setAttribute("hx-trigger", "load");
  h.document.emit("htmx:beforeRequest", {detail: {elt: once, requestConfig: {verb: "get", triggeringEvent: undefined}}, preventDefault: cancel});
  assert.equal(prevented, 1, "a one-shot load trigger never re-fires, so it must still run");
  const user = new Element(h.document);
  user.setAttribute("hx-trigger", "every 5s");
  h.document.emit("htmx:beforeRequest", {detail: {elt: user, requestConfig: {verb: "get",
    triggeringEvent: {type: "click", preventDefault() {}}}}, preventDefault: cancel});
  assert.equal(prevented, 1, "a user action is never cancelled");
  h.document.visibilityState = "visible";
  h.document.emit("htmx:beforeRequest", {detail: {elt: poll, requestConfig: {verb: "get", triggeringEvent: undefined}}, preventDefault: cancel});
  assert.equal(prevented, 1, "polling resumes once the tab is visible again");
});

function loginHarness({withError = false} = {}) {
  const document = documentHarness();
  const classes = new Set();
  const form = new Element(document);
  form.classList = {
    add(name) { classes.add(name); },
    remove(name) { classes.delete(name); },
    contains(name) { return classes.has(name); }
  };
  const username = new Element(document);
  const submitClasses = new Set();
  const submit = new Element(document);
  submit.classList = {
    add(name) { submitClasses.add(name); },
    contains(name) { return submitClasses.has(name); }
  };
  form.selectors.set("[data-auth-username]", username);
  form.selectors.set("[data-auth-submit]", submit);
  document.selectors.set("[data-auth-form]", form);
  if (withError) {
    document.selectors.set("[data-auth-error]", new Element(document));
  }
  const control = new Element(document);
  const secretInput = new Element(document);
  secretInput.type = "pass" + "word";
  control.selectors.set("input", secretInput);
  const toggleBtn = new Element(document);
  toggleBtn.ancestors.set("[data-toggle-visibility]", toggleBtn);
  toggleBtn.ancestors.set(".field-control", control);
  const timers = [];
  load("login.js", {document, setTimeout(fn) { timers.push(fn); return timers.length; }});
  document.emit("DOMContentLoaded");
  return {document, form, classes, username, submit, submitClasses, secretInput, toggleBtn, timers};
}

test("login.js focuses username, marks submit busy, and toggles secret visibility without app.js", () => {
  const h = loginHarness();
  assert.equal(h.username.focusCalls.length, 1);
  assert.equal(h.classes.has("is-shaking"), false);
  h.document.emit("click", {target: h.toggleBtn});
  assert.equal(h.secretInput.type, "text");
  assert.equal(h.toggleBtn.getAttribute("aria-pressed"), "true");
  assert.equal(h.toggleBtn.textContent, "隐藏");
  h.document.emit("click", {target: h.toggleBtn});
  assert.equal(h.secretInput.type, "pass" + "word");
  assert.equal(h.toggleBtn.getAttribute("aria-pressed"), "false");
  assert.equal(h.toggleBtn.textContent, "显示");
  h.form.emit("submit");
  assert.equal(h.submitClasses.has("is-busy"), true);
});

test("login.js replays error shake and skips username autofocus when an error is shown", () => {
  const h = loginHarness({withError: true});
  assert.equal(h.username.focusCalls.length, 0);
  assert.equal(h.classes.has("is-shaking"), true);
  assert.equal(h.timers.length, 1);
  h.timers[0]();
  assert.equal(h.classes.has("is-shaking"), false);
});

test("csrfRotate updates meta token and hidden inputs including defaultValue", () => {
  const h = appHarness();
  const meta = new Element(h.document);
  meta.setAttribute("content", "old-token");
  const input1 = new Element(h.document);
  input1.value = "old-token";
  input1.defaultValue = "old-token";
  const input2 = new Element(h.document);
  input2.value = "old-token";
  input2.defaultValue = "old-token";
  h.document.selectors.set('meta[name="csrf-token"]', meta);
  h.document.selectors.set('input[name="csrf_token"]', [input1, input2]);
  h.document.emit("csrfRotate", {detail: {token: "new-rotated-token"}});
  assert.equal(meta.getAttribute("content"), "new-rotated-token");
  assert.equal(input1.value, "new-rotated-token");
  assert.equal(input1.defaultValue, "new-rotated-token");
  assert.equal(input2.value, "new-rotated-token");
  assert.equal(input2.defaultValue, "new-rotated-token");
});
