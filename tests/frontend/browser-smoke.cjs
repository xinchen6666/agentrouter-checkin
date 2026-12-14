"use strict";

// Opt-in real-browser integration checks. Playwright lives outside the project.
// Run through test_web_frontend.py with CHECKIN_PLAYWRIGHT_MODULE set.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require(process.env.CHECKIN_PLAYWRIGHT_MODULE);
const fixtures = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const staticDir = process.env.CHECKIN_STATIC_DIR;
const outputDir = process.argv[3];
const results = [];
const origin = "http://checkin.test";

async function main() {
  const browser = await chromium.launch({headless: true, args: ["--no-sandbox"],
    ...(process.env.CHECKIN_CHROMIUM_EXECUTABLE ? {executablePath: process.env.CHECKIN_CHROMIUM_EXECUTABLE} : {})});
  const contexts = [];
  try {
    async function setup({preview = false, ...options} = {}) {
      const context = await browser.newContext({viewport: {width: 1440, height: 1000}, serviceWorkers: 'block', ...options});
      contexts.push(context);
      const page = await context.newPage();
      const failures = [];
      const requests = [];
      const nativeDialogs = [];
      page.on("pageerror", error => failures.push(error.message));
      page.on("console", message => {
        if (message.type() === "error") failures.push(message.text());
      });
      page.on("dialog", async dialog => {
        nativeDialogs.push(dialog.message());
        await dialog.dismiss();
      });
      await page.route("**/*", async route => {
        const request = route.request();
        const url = new URL(request.url());
        assert.equal(url.origin, origin, "Browser smoke must never contact external sites");
        if (url.pathname.startsWith("/static/")) {
          const name = url.pathname.slice("/static/".length);
          assert.match(name, /^[a-zA-Z0-9_.-]+$/);
          const contentType = name.endsWith(".css") ? "text/css" : name.endsWith(".svg") ? "image/svg+xml" : "text/javascript";
          await route.fulfill({status: 200, contentType, body: fs.readFileSync(path.join(staticDir, name))});
          return;
        }
        if (preview && !request.headers()['hx-request']) {
          assert.equal(request.method(), 'GET', 'Preview must be read-only');
          const entry = fixtures.preview[url.pathname + url.search];
          assert.ok(entry, `Missing isolated preview for ${url.pathname}`);
          await route.fulfill(entry);
          return;
        }
        if (preview) assert.equal(request.method(), 'GET', 'Preview must not send actions');
        if (request.method() === "POST") {
          requests.push({path: url.pathname, body: request.postData(), headers: await request.allHeaders()});
          if (url.pathname.endsWith("/delete")) {
            await route.fulfill({status: 200, body: "", headers: {"HX-Trigger": JSON.stringify({flash: {message: "测试账号已删除"}})}});
          } else if (url.pathname === "/accounts" && !request.headers()["hx-request"]) {
            // No-JS submission is deliberately not exercised by this harness.
            await route.abort();
          } else if (url.pathname.endsWith("/trigger") || url.pathname.endsWith("/trigger-all")) {
            await route.fulfill({status: 202, contentType: "text/html", body: '<section id="batch-progress" class="panel"><p>模拟受理，未执行真实签到。</p></section>'});
          } else if (url.pathname === "/accounts") {
            await route.fulfill({status: 200, contentType: "text/html", body: fixtures.fragments["/accounts"].body});
          } else if (["/accounts/selected/pause", "/accounts/selected/resume"].includes(url.pathname)) {
            assert.equal(url.searchParams.get("site_key"), "agentrouter");
            await route.fulfill({status: 200, contentType: "text/html", body: fixtures.fragments["/accounts?site_key=agentrouter"].body});
          } else if (url.pathname === "/accounts/selected/organize") {
            assert.equal(url.searchParams.get("site_key"), "agentrouter");
            await route.fulfill({status: 200, contentType: "text/html", body: fixtures.organized});
          } else if (url.pathname === "/sites/agentrouter/health") {
            await route.fulfill({status: 200, contentType: "text/html", body: fixtures.checked});
          } else if (url.pathname === "/accounts/1") {
            const row = fixtures.fragments["/accounts"].body.match(/<tr id="account-row-1"[\s\S]*?<\/tr>/)[0];
            await route.fulfill({status: 200, contentType: "text/html", body: row});
          } else if (url.pathname === "/sites/frontend" || url.pathname.endsWith("/runtime")) {
            const clear = url.pathname === "/sites/frontend"
              ? '<div id="site-editor" hx-swap-oob="innerHTML"></div>' : "";
            await route.fulfill({status: 200, contentType: "text/html", body: fixtures.fragments["/sites"].body + clear});
          } else {
            throw new Error(`Unexpected smoke POST ${url.pathname}`);
          }
          return;
        }
        const group = request.headers()["hx-request"] === "true" ? fixtures.fragments : fixtures.pages;
        // Any page still polling binding candidates after its own check finished
        // gets a safe empty region instead of crashing the harness.
        if (url.pathname === "/binding/requests") {
          await route.fulfill({status: 200, contentType: "text/html",
            body: '<section class="panel" id="binding-requests" hx-get="/binding/requests" hx-trigger="every 5s" hx-swap="outerHTML">' +
              '<div class="section-heading"><h2>待确认身份（未授权）</h2>' +
              '<button id="binding-requests-refresh" hx-get="/binding/requests" hx-target="#binding-requests" hx-swap="outerHTML">刷新候选</button></div>' +
              '<div class="bindings-list"><p class="empty">暂无有效候选。</p></div></section>'});
          return;
        }
        const entry = group[url.pathname + url.search] || group[url.pathname];
        assert.ok(entry, `Missing safe fixture for ${request.method()} ${url.pathname}`);
        const headers = {...entry.headers};
        delete headers["content-length"];
        delete headers["content-encoding"];
        delete headers["set-cookie"];
        await route.fulfill({status: entry.status, headers, body: entry.body});
      });
      return {context, page, failures, requests, nativeDialogs};
    }

    async function check(name, fn) {
      await fn();
      results.push(name);
      console.log(`PASS ${name}`);
    }
    async function ready(page, pathname = "/accounts") {
      await page.goto(origin + pathname);
      await page.waitForFunction(() => window.htmx && document.querySelector("[data-theme-control]")?.hidden === false);
    }
    async function bodyColour(page) {
      return page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    }
    async function noErrors(state) {
      assert.deepEqual(state.failures, []);
      assert.deepEqual(state.nativeDialogs, []);
    }
    async function noHorizontalOverflow(page) {
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), "Only table scroll containers may overflow horizontally");
    }

    const desktop = await setup();
    const page = desktop.page;
    await check("real HTMX 2.0.11 runs under strict CSP", async () => {
      await ready(page);
      assert.equal(await page.evaluate(() => htmx.version), "2.0.11");
      await noErrors(desktop);
    });
    await check("system dark, manual light, persistence and system reversion", async () => {
      await page.emulateMedia({colorScheme: "dark"});
      assert.equal(await bodyColour(page), "rgb(11, 15, 20)");
      await page.selectOption("[data-theme-picker]", "light");
      assert.equal(await bodyColour(page), "rgb(244, 246, 249)");
      await ready(page);
      assert.equal(await page.getAttribute("html", "data-theme"), "light");
      assert.equal(await page.inputValue("[data-theme-picker]"), "light");
      await page.selectOption("[data-theme-picker]", "system");
      assert.equal(await page.getAttribute("html", "data-theme"), null);
      assert.equal(await bodyColour(page), "rgb(11, 15, 20)");
      await page.selectOption("[data-theme-picker]", "dark");
      await page.emulateMedia({colorScheme: "light"});
      assert.equal(await bodyColour(page), "rgb(11, 15, 20)");
      await noErrors(desktop);
    });
    await check("cross-tab preference changes are synchronized", async () => {
      const second = await desktop.context.newPage();
      // Routes are page-specific; perform the storage update on this same-origin page.
      await second.route("**/*", route => route.fulfill({status: 200, contentType: "text/html", body: "<!doctype html><title>Storage peer</title>"}));
      await second.goto(origin + "/storage-peer");
      await second.evaluate(() => localStorage.setItem("checkin.theme", "light"));
      await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
      await second.close();
      await page.selectOption("[data-theme-picker]", "dark");
    });
    await check("skip navigation is the first keyboard target", async () => {
      await ready(page);
      await page.keyboard.press("Tab");
      assert.equal(await page.evaluate(() => document.activeElement.getAttribute("href")), "#main");
      await page.keyboard.press("Enter");
      assert.equal(await page.evaluate(() => document.activeElement.id), "main");
    });
    await check("auth enhancement keeps native submission and switches only active fields", async () => {
      const form = page.locator("form[data-reset-on-success]");
      await page.locator("[data-open-add-account]").click();
      const auth = form.locator("select[name=auth_type]");
      assert.equal(await auth.getAttribute("tabindex"), "-1");
      assert.equal(await auth.getAttribute("aria-hidden"), "true");
      assert.equal(await auth.isDisabled(), false);
      assert.equal(await form.locator(".auth-select-fallback").isVisible(), false);
      await form.locator('[data-auth-tab="access_token"]').click();
      await form.locator('input[name="access_token"]').fill("smoke-token-not-a-secret");
      assert.equal(await form.locator('input[name="access_token"]').isDisabled(), false);
      assert.equal(await form.locator('textarea[name="cookie_input"]').isDisabled(), true);
      const data = await form.evaluate(element => [...new FormData(element).entries()]);
      assert.ok(data.some(([key, value]) => key === "auth_type" && value === "access_token"));
      assert.ok(data.some(([key]) => key === "access_token"));
      assert.ok(!data.some(([key]) => key === "cookie_input" || key === "username"));
      await form.locator('[data-auth-tab="session"]').click();
      assert.equal(await form.locator('input[name="access_token"]').isDisabled(), true);
      assert.equal(await form.locator('input[name="access_token"]').isVisible(), false);
      assert.equal(await form.locator('textarea[name="cookie_input"]').isDisabled(), false);
    });
    await check("successful account form resets secrets and visibility after real HTMX swap", async () => {
      const form = page.locator("form[data-reset-on-success]");
      await form.locator('input[name="name"]').fill("模拟新增");
      await form.locator('[data-auth-tab="access_token"]').click();
      await form.locator('input[name="access_token"]').fill("smoke-token-not-a-secret");
      await form.locator('[data-auth-modes="access_token"] [data-toggle-visibility]').click();
      await form.getByRole("button", {name: "加密保存账号"}).click();
      await page.waitForFunction(() => document.querySelector('form[data-reset-on-success] input[name="name"]').value === "");
      assert.equal(await form.locator('input[name="access_token"]').inputValue(), "");
      assert.equal(await form.locator('input[name="access_token"]').getAttribute("type"), "pass" + "word");
      assert.equal(await form.locator('[data-auth-modes="access_token"] [data-toggle-visibility]').getAttribute("aria-pressed"), "false");
      assert.equal(await form.locator("select[name=auth_type]").isDisabled(), false);
      assert.equal(await form.locator('input[name="access_token"]').isDisabled(), true);
      await noErrors(desktop);
    });
    await check("actual user GET swaps focus into editors and history", async () => {
      const initialWrites = desktop.requests.length;
      await page.locator('#account-row-1 a[aria-label^="编辑"]').click();
      await page.waitForFunction(() => document.activeElement.id === "account-editor-heading");
      assert.equal(await page.locator("#account-editor .auth-tabs").isVisible(), true);
      // The editor is a right-hand drawer: it must be dismissed before the table is usable again.
      assert.equal(await page.locator("#account-editor").evaluate(element => element.classList.contains("is-open")), true);
      await page.locator("#account-editor [data-close-drawer]").first().click();
      await page.waitForFunction(() => !document.getElementById("account-editor").classList.contains("is-open"));
      await page.locator('#account-row-1 a[aria-label^="查看"]').click();
      await page.waitForFunction(() => document.activeElement.id === "run-history-heading");
      await page.locator("#run-history button[type=submit]").click();
      await page.waitForFunction(() => document.activeElement.id === "run-history-heading");
      // Dismiss the history drawer so the table rows are interactive again.
      await page.locator("#account-history [data-close-drawer]").first().click();
      await page.waitForFunction(() => !document.getElementById("account-history").classList.contains("is-open"));
      assert.equal(desktop.requests.length, initialWrites);
    });
    await check("in-app cancel and Escape preserve the original destructive request", async () => {
      const initialWrites = desktop.requests.length;
      const remove = page.locator('#account-row-1 form[hx-confirm] button.danger');
      await page.locator("#account-row-1 [data-menu-trigger]").click();
      await remove.click();
      await page.locator("#action-confirmation").waitFor({state: "visible"});
      assert.equal(await page.locator("[data-confirm-subject-output]").textContent(), "前端测试账号");
      assert.equal(await page.evaluate(() => document.activeElement.hasAttribute("data-confirm-cancel")), true);
      await page.keyboard.press("Escape");
      assert.equal(desktop.requests.length, initialWrites);
      // The menu item is hidden once its menu closes, so focus returns to the
      // menu trigger the user can actually see.
      assert.equal(await page.evaluate(() => document.activeElement.hasAttribute("data-menu-trigger")), true);
      await page.locator("#account-row-1 [data-menu-trigger]").click();
      await remove.click();
      await page.locator("[data-confirm-cancel]").click();
      assert.equal(desktop.requests.length, initialWrites);
      await noErrors(desktop);
    });
    await check("a changed destructive target aborts instead of sending stale intent", async () => {
      const initialWrites = desktop.requests.length;
      const form = page.locator('#account-row-1 form[hx-confirm]').last();
      await page.locator("#account-row-1 [data-menu-trigger]").click();
      await form.locator("button.danger").click();
      await form.evaluate(element => element.setAttribute("hx-post", "/accounts/2/delete"));
      await page.locator("[data-confirm-accept]").click();
      assert.equal(desktop.requests.length, initialWrites);
      assert.match(await page.locator("#flash").textContent(), /页面内容已变化/);
      await form.evaluate(element => element.setAttribute("hx-post", "/accounts/1/delete"));
    });
    await check("confirmed deletion is sent once with original CSRF and updates empty-state count", async () => {
      const form = page.locator('#account-row-1 form[hx-confirm]').last();
      const token = await form.locator('[name="csrf_token"]').inputValue();
      await page.locator("#account-row-1 [data-menu-trigger]").click();
      await form.locator("button.danger").click();
      await page.locator("[data-confirm-accept]").click();
      await page.locator("#account-row-1").waitFor({state: "detached"});
      const mutations = desktop.requests.filter(request => request.path === "/accounts/1/delete");
      assert.equal(mutations.length, 1);
      assert.equal(new URLSearchParams(mutations[0].body).get("csrf_token"), token);
      assert.equal(mutations[0].headers["x-csrf-token"], token);
      assert.equal(await page.locator("[data-visible-count]").textContent(), "共 0 个账号");
      assert.equal(await page.locator("#account-filter-empty").isVisible(), true);
      await noErrors(desktop);
    });
    await check("accepted trigger preserves operation ID and then rotates it", async () => {
      await ready(page);
      const form = page.locator('#account-row-1 form[data-batch-submit]');
      const token = await form.locator('[name="request_id"]').inputValue();
      await form.locator("button[type=submit]").click();
      await page.waitForFunction(previous => document.querySelector('#account-row-1 input[name="request_id"]').value !== previous, token);
      const mutation = desktop.requests.find(request => request.path === "/accounts/1/trigger");
      assert.equal(new URLSearchParams(mutation.body).get("request_id"), token);
      assert.match(await form.locator('[name="request_id"]').inputValue(), /^[a-f0-9]{32}$/);
      await noErrors(desktop);
    });
    await check("selected actions only submit confirmed visible rows, never the global scope", async () => {
      const state = await setup({colorScheme: "dark", reducedMotion: "reduce"});
      const view = state.page;
      await ready(view, "/accounts?site_key=agentrouter");
      const picks = view.locator("[data-account-pick]");
      const all = view.locator("[data-select-visible]");
      const trigger = view.locator('[data-selection-action="trigger"]');
      const submit = trigger.locator("button");
      const accept = view.locator("[data-confirm-accept]");
      const count = view.locator("[data-selected-count]");
      assert.equal(await picks.count(), 3);
      assert.ok(await submit.isDisabled());
      await all.check();
      assert.equal(await count.textContent(), "已选 3 个");
      await view.locator('[data-filter-state="ok"]').click();
      assert.equal(await count.textContent(), "已选 2 个");
      await view.locator('[data-filter-state="all"]').click();
      assert.ok(await all.evaluate(input => input.indeterminate));
      assert.ok(!await picks.nth(1).isChecked());
      await view.screenshot({path: path.join(outputDir, "selected-accounts.png"), fullPage: true});
      await view.locator("[data-filter-search]").fill("工作");
      await view.locator("[data-filter-search]").clear();
      assert.equal(await count.textContent(), "已选 1 个");
      await view.locator("[data-clear-selection]").click();
      assert.ok(await submit.isDisabled());
      await picks.first().check();
      await submit.click();
      await view.locator("[data-confirm-cancel]").click();
      await submit.click();
      await picks.nth(2).evaluate(input => { input.checked = true; });
      await accept.click();
      assert.match(await view.locator("#flash").textContent(), /页面内容已变化/);
      await view.locator('form[action="/accounts/trigger-all"] button').click();
      assert.match(await view.locator("#confirmation-message").textContent(), /不受勾选或筛选影响/);
      await view.keyboard.press("Escape");
      assert.equal(state.requests.length, 0);
      await picks.nth(2).dispatchEvent("change");
      const operation = await trigger.locator('[name="request_id"]').inputValue();
      const choices = [await picks.first().inputValue(), await picks.nth(2).inputValue()];
      await submit.click();
      const scope = await view.locator("[data-confirm-subject-output]").textContent();
      assert.match(scope, /2 个账号/);
      assert.match(scope, /#1 前端测试账号/);
      assert.match(scope, /#3 工作账号/);
      assert.ok(!scope.includes("备用账号"));
      await accept.click();
      await view.locator("#batch-progress p").waitFor();
      assert.equal(state.requests.length, 1);
      assert.equal(state.requests[0].path, "/accounts/selected/trigger");
      const payload = new URLSearchParams(state.requests[0].body);
      assert.deepEqual(payload.getAll("selected"), choices);
      assert.equal(payload.get("csrf_token"), state.requests[0].headers["x-csrf-token"]);
      assert.equal(payload.get("request_id"), operation);
      assert.notEqual(await trigger.locator('[name="request_id"]').inputValue(), operation);
      assert.equal(await count.textContent(), "已选 0 个");
      for (const action of ["pause", "resume"]) {
        await picks.nth(1).check();
        await view.locator(`[data-selection-action="${action}"] button`).click();
        await accept.click();
        await view.waitForFunction(() => document.querySelector("[data-selected-count]").textContent === "已选 0 个");
        assert.equal(state.requests.at(-1).path, "/accounts/selected/" + action);
        assert.deepEqual(new URLSearchParams(state.requests.at(-1).body).getAll("selected"), [await picks.nth(1).inputValue()]);
      }
      await view.setViewportSize({width: 320, height: 640});
      await all.check();
      await submit.click();
      await noHorizontalOverflow(view);
      await view.locator("[data-confirm-cancel]").click();
      await noErrors(state);
      await state.context.close();
    });
    await check("label filters restrict bulk edits and refresh their choices without widening filters", async () => {
      const state = await setup({colorScheme: "dark", reducedMotion: "reduce"});
      const view = state.page;
      await ready(view, "/accounts?site_key=agentrouter");
      const group = view.locator('[data-label-filter="group"]');
      const tag = view.locator('[data-label-filter="tag"]');
      const visible = view.locator('tr[data-account-row]:visible');
      const form = view.locator('#organize-accounts');
      const select = form.locator('select');
      const value = form.locator('input[name="value"]');
      await group.selectOption({label: '未分组'});
      assert.equal(await visible.count(), 1);
      assert.equal(await visible.first().getAttribute('id'), 'account-row-2');
      await group.selectOption({label: '日常'});
      await tag.selectOption({label: 'VIP'});
      assert.equal(await visible.count(), 2);
      await view.locator('[data-select-visible]').check();
      await tag.selectOption({label: '月付'});
      assert.equal(await visible.count(), 1);
      assert.equal(await view.locator('[data-selected-count]').textContent(), '已选 1 个');
      const expected = await visible.locator('[data-account-pick]').inputValue();
      await view.locator('[data-toggle-organize]').click();
      await select.selectOption('clear_tags');
      assert.ok(await value.isDisabled() && !await value.isVisible());
      await select.selectOption('move');
      await value.fill('项目 A');
      await view.screenshot({path: path.join(outputDir, 'account-labels.png'), fullPage: true});
      await view.setViewportSize({width: 320, height: 660});
      await noHorizontalOverflow(view);
      await form.locator('button').click();
      const summary = await view.locator('[data-confirm-subject-output]').textContent();
      assert.match(summary, /移入分组：项目 A/);
      assert.match(summary, /#3 工作账号/);
      assert.ok(!summary.includes('备用账号'));
      await value.evaluate(field => { field.value = '未核对'; });
      await view.locator('[data-confirm-accept]').click();
      assert.match(await view.locator('#flash').textContent(), /页面内容已变化/);
      assert.equal(state.requests.length, 0);
      // One filter pass per tbody swap, not another pass for each new row.
      await view.evaluate(() => {
        const tbody = document.getElementById('account-rows');
        const query = tbody.querySelectorAll.bind(tbody);
        window.tableScans = 0;
        tbody.querySelectorAll = selector => {
          if (selector === 'tr[data-account-row]') window.tableScans++;
          return query(selector);
        };
      });
      await value.fill('项目 A');
      await form.locator('button').click();
      await view.locator('[data-confirm-accept]').click();
      await view.locator('#account-filter-empty').waitFor();
      assert.equal(await visible.count(), 0);
      assert.equal(state.requests.length, 1);
      const body = new URLSearchParams(state.requests[0].body);
      assert.equal(state.requests[0].path, '/accounts/selected/organize');
      assert.equal(body.get('action'), 'move');
      assert.equal(body.get('value'), '项目 A');
      assert.deepEqual(body.getAll('selected'), [expected]);
      assert.equal(body.get('csrf_token'), state.requests[0].headers['x-csrf-token']);
      assert.ok(!await form.isVisible());
      await view.waitForFunction(() => !document.querySelector('#account-rows.htmx-settling'));
      assert.equal(await view.evaluate(() => window.tableScans), 1);
      await group.selectOption({label: '项目 A'});
      assert.equal(await visible.count(), 1);
      assert.equal(await visible.first().getAttribute('id'), 'account-row-3');
      assert.equal(await view.locator('[data-selected-count]').textContent(), '已选 0 个');
      await noErrors(state);
      await state.context.close();
    });
    await check("public health check refreshes only the chosen status block", async () => {
      const state = await setup({colorScheme: 'dark', reducedMotion: 'reduce'});
      const view = state.page;
      await ready(view, '/sites');
      const block = view.locator('#site-health-agentrouter');
      assert.match(await block.textContent(), /143 ms/);
      assert.match(await view.locator('#site-health-anyrouter').textContent(), /连续异常 2 次/);
      await view.locator('#site-health-frontend').evaluate(element => { element.dataset.keep = 'yes'; });
      await block.locator('button').click();
      await block.getByText('82 ms').waitFor();
      assert.equal(await view.locator('#site-health-frontend').getAttribute('data-keep'), 'yes');
      assert.equal(state.requests.length, 1);
      const request = state.requests[0];
      assert.equal(request.path, '/sites/agentrouter/health');
      assert.deepEqual([...new URLSearchParams(request.body).keys()], ['csrf_token']);
      assert.equal(new URLSearchParams(request.body).get('csrf_token'), request.headers['x-csrf-token']);
      await view.screenshot({path: path.join(outputDir, 'site-health.png'), fullPage: true});
      await view.setViewportSize({width: 320, height: 660});
      await noHorizontalOverflow(view);
      await noErrors(state);
      await state.context.close();
    });
    await check("background load/poll swaps do not steal focus", async () => {
      await page.locator("[data-filter-search]").fill("前端");
      await page.evaluate(() => {
        const probe = document.createElement("section");
        probe.id = "smoke-poll";
        probe.setAttribute("hx-get", "/accounts/1/history");
        probe.setAttribute("hx-trigger", "load");
        probe.setAttribute("hx-swap", "innerHTML");
        document.querySelector("main").appendChild(probe);
        htmx.process(probe);
      });
      await page.locator("#smoke-poll #run-history-heading").waitFor({state: "attached"});
      assert.equal(await page.evaluate(() => document.activeElement.hasAttribute("data-filter-search")), true);
      await page.locator("#smoke-poll").evaluate(element => element.remove());
    });
    // Polling replaces whole regions. A choice the user already made inside one
    // must survive the refresh and must never leak onto a different identity.
    await check("polling preserves the user's own tick and never leaks it to another identity", async () => {
      const pollState = await setup();
      const polled = pollState.page;
      let candidates = 1;
      // Registered before navigation: the page polls itself, so the override must
      // already be in place or the very first poll hits the default fixture.
      await polled.route("**/binding/requests", async route => {
        const cards = Array.from({length: candidates}, (_, index) => {
          const id = index + 1;
          return `<article class="binding-row"><div class="binding-identity">` +
            `<span class="meta-chip">telegram</span><span>用户 <code>user-${id}</code></span>` +
            `<span>会话 <code>chat-${id}</code></span></div>` +
            `<div class="actions"><form method="post" action="/binding/requests/${id}/approve" hx-post="/binding/requests/${id}/approve"` +
            ` hx-target="#binding-requests" hx-swap="outerHTML" hx-confirm="确认批准？"><input type="hidden" name="csrf_token" value="smoke">` +
            `<label class="checkbox"><input name="is_admin" type="checkbox" value="true"><span>授予管理员</span></label>` +
            `<button class="btn btn-primary btn-sm" type="submit">确认绑定</button></form></div></article>`;
        }).join("");
        await route.fulfill({status: 200, contentType: "text/html",
          body: `<section class="panel" id="binding-requests" hx-get="/binding/requests" hx-trigger="every 1s" hx-swap="outerHTML">` +
            `<div class="section-heading"><h2>待确认身份（未授权）</h2>` +
            `<button id="binding-requests-refresh" hx-get="/binding/requests" hx-target="#binding-requests" hx-swap="outerHTML">刷新候选</button></div>` +
            `<div class="bindings-list">${cards}</div></section>`});
      });
      await ready(polled, "/binding");
      await polled.locator("#binding-requests-refresh").waitFor({state: "attached"});
      await polled.locator('#binding-requests input[name="is_admin"]').first().check();
      await polled.waitForTimeout(2400);
      const first = polled.locator('#binding-requests input[name="is_admin"]').first();
      assert.equal(await first.isChecked(), true, "a tick must survive the background poll");
      // A second candidate arrives: it must start unticked, the original stays ticked.
      candidates = 2;
      await polled.waitForTimeout(2400);
      const ticks = await polled.evaluate(() => [...document.querySelectorAll('#binding-requests input[name="is_admin"]')].map(input => input.checked));
      assert.deepEqual(ticks, [true, false], "only the identity the user chose may stay ticked");
      // A manual refresh keeps keyboard focus on its own button.
      await polled.locator("#binding-requests-refresh").focus();
      await polled.locator("#binding-requests-refresh").click();
      await polled.waitForTimeout(600);
      assert.equal(await polled.evaluate(() => document.activeElement.id), "binding-requests-refresh");
      await noErrors(pollState);
      await pollState.context.close();
    });
    await check("a failed background poll marks its region without overwriting the user's message", async () => {
      const failState = await setup();
      const failing = failState.page;
      let recover = false;
      await failing.route("**/smoke-poll", async route => {
        if (!recover) { await route.abort("failed"); return; }
        await route.fulfill({status: 200, contentType: "text/html",
          body: '<section id="smoke-poll-region" hx-get="/smoke-poll" hx-trigger="every 1s" hx-swap="outerHTML"><p>已恢复</p></section>'});
      });
      await ready(failing);
      await failing.evaluate(() => {
        const flash = document.getElementById("flash");
        flash.textContent = "用户自己的提示";
        flash.className = "notice";
        const region = document.createElement("section");
        region.id = "smoke-poll-region";
        region.setAttribute("hx-get", "/smoke-poll");
        region.setAttribute("hx-trigger", "every 1s");
        region.setAttribute("hx-swap", "outerHTML");
        region.textContent = "统计";
        document.querySelector("main").prepend(region);
        htmx.process(region);
      });
      await failing.waitForFunction(() => document.getElementById("smoke-poll-region")?.hasAttribute("data-refresh-error"));
      assert.equal(await failing.locator("#flash").textContent(), "用户自己的提示");
      recover = true;
      await failing.waitForFunction(() => !document.getElementById("smoke-poll-region")?.hasAttribute("data-refresh-error"));
      assert.equal(await failing.locator("#flash").textContent(), "用户自己的提示");
      await failState.context.close();
    });
    await check("a hidden tab pauses recurring polls and resumes when visible", async () => {
      const idleState = await setup();
      const idle = idleState.page;
      let polls = 0;
      await idle.route("**/smoke-idle", async route => {
        polls += 1;
        await route.fulfill({status: 200, contentType: "text/html",
          body: '<section id="smoke-idle-region" hx-get="/smoke-idle" hx-trigger="every 1s" hx-swap="outerHTML"><p>轮询</p></section>'});
      });
      await ready(idle);
      await idle.evaluate(() => {
        const region = document.createElement("section");
        region.id = "smoke-idle-region";
        region.setAttribute("hx-get", "/smoke-idle");
        region.setAttribute("hx-trigger", "every 1s");
        region.setAttribute("hx-swap", "outerHTML");
        region.textContent = "轮询";
        document.querySelector("main").prepend(region);
        htmx.process(region);
      });
      await idle.waitForFunction(() => document.getElementById("smoke-idle-region"));
      await idle.waitForTimeout(1300);
      assert.ok(polls >= 1, "polling runs while the tab is visible");
      await idle.evaluate(() => Object.defineProperty(document, "visibilityState", {get: () => "hidden", configurable: true}));
      const hiddenBaseline = polls;
      await idle.waitForTimeout(3200);
      assert.equal(polls, hiddenBaseline, "a hidden tab needs no fresh data");
      await idle.evaluate(() => { delete document.visibilityState; });
      await idle.waitForTimeout(2300);
      assert.ok(polls > hiddenBaseline, "polling resumes once the tab is visible again");
      await noErrors(idleState);
      await idleState.context.close();
    });
    await check("dark desktop layout and reduced-motion CSS", async () => {
      await page.emulateMedia({reducedMotion: "reduce"});
      await noHorizontalOverflow(page);
      assert.equal(await page.locator(".sidebar-nav a").first().evaluate(element => getComputedStyle(element).transitionDuration), "0s");
      await page.screenshot({path: path.join(outputDir, "desktop-dark.png"), fullPage: true});
      await noErrors(desktop);
    });
    for (const width of [320, 390, 768, 1024]) {
      const mobile = await setup({viewport: {width, height: 844}, colorScheme: "dark", isMobile: width < 600, hasTouch: width < 600});
      await check(`responsive dark layout at ${width}px`, async () => {
        await ready(mobile.page);
        await noHorizontalOverflow(mobile.page);
        await mobile.page.locator("#account-row-1 [data-menu-trigger]").click();
        await mobile.page.locator('#account-row-1 form[hx-confirm] button.danger').click();
        await mobile.page.locator("#action-confirmation").waitFor({state: "visible"});
        const box = await mobile.page.locator("#action-confirmation").boundingBox();
        assert.ok(box.x >= 0 && box.x + box.width <= width + 1);
        await mobile.page.locator("[data-confirm-cancel]").click();
        if (width === 390) await mobile.page.screenshot({path: path.join(outputDir, "mobile-dark.png"), fullPage: true});
        await noErrors(mobile);
      });
    }
    const siteState = await setup({colorScheme: "dark"});
    await check("custom-site GET swaps focus and cancellation remains read-only", async () => {
      await ready(siteState.page, "/sites");
      await siteState.page.getByRole("link", {name: "编辑自定义站点"}).click();
      await siteState.page.waitForFunction(() => document.activeElement.id === "site-editor-heading");
      await siteState.page.locator("#site-editor [data-close-drawer]").first().click();
      await siteState.page.waitForFunction(() => !document.getElementById("site-editor").classList.contains("is-open"));
      await siteState.page.locator('form[data-confirm-subject="前端测试站点"] button.danger').click();
      await siteState.page.locator("[data-confirm-cancel]").click();
      assert.equal(siteState.requests.length, 0);
      await noErrors(siteState);
    });
    await check("icon theme switcher drives the hidden select and persists", async () => {
      await page.emulateMedia({colorScheme: "light"});
      await ready(page);
      await page.locator('[data-theme-choice="dark"]').click();
      assert.equal(await page.getAttribute("html", "data-theme"), "dark");
      assert.equal(await page.inputValue("[data-theme-picker]"), "dark");
      assert.equal(await page.locator('[data-theme-choice="dark"]').getAttribute("aria-pressed"), "true");
      assert.equal(await bodyColour(page), "rgb(11, 15, 20)");
      await page.locator('[data-theme-choice="system"]').click();
      assert.equal(await page.getAttribute("html", "data-theme"), null);
      assert.equal(await page.locator('[data-theme-choice="system"]').getAttribute("aria-pressed"), "true");
      assert.equal(await bodyColour(page), "rgb(244, 246, 249)");
      await page.locator('[data-theme-choice="dark"]').click();
      await noErrors(desktop);
    });
    await check("account editor is a dismissible right-hand drawer", async () => {
      await ready(page);
      await page.locator('#account-row-1 a[aria-label^="编辑"]').click();
      await page.waitForFunction(() => document.getElementById("account-editor").classList.contains("is-open"));
      const box = await page.locator("#account-editor .drawer-card").boundingBox();
      assert.ok(box && box.x > 0, "the drawer must slide out over the page, not push the table");
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.getElementById("account-editor").classList.contains("is-open"));
      await noErrors(desktop);
    });
    await check("drawer traps keyboard focus and returns to a replaced trigger after saving", async () => {
      await ready(page);
      const trigger = page.locator('#account-row-1 [data-opens-drawer="#account-editor"]').last();
      await trigger.click();
      await page.waitForFunction(() => document.activeElement.id === "account-editor-heading");
      assert.equal(await page.locator("#account-editor").getAttribute("role"), "dialog");
      assert.equal(await page.locator("#account-editor").getAttribute("aria-modal"), "true");
      assert.equal(await page.locator(".sidebar").evaluate(element => element.inert), true);
      await page.locator("#account-editor button[type=submit]").last().focus();
      await page.keyboard.press("Tab");
      assert.equal(await page.evaluate(() => document.activeElement.hasAttribute("data-close-drawer")), true);
      await page.keyboard.press("Shift+Tab");
      assert.equal(await page.evaluate(() => document.activeElement.textContent.trim()), "加密更新凭据");
      await page.locator('#account-editor input[name="name"]').fill("保存后的账号");
      await page.locator("#account-editor").getByRole("button", {name: "保存设置", exact: true}).click();
      await page.waitForFunction(() => !document.getElementById("account-editor").classList.contains("is-open"));
      assert.equal(await page.evaluate(() => document.querySelector('[inert]') === null), true);
      assert.equal(await trigger.evaluate(element => document.activeElement === element), true);
      assert.ok(desktop.requests.some(request => request.path === "/accounts/1"));
      await noErrors(desktop);
    });
    await check("saving a filtered-out account restores focus to the main region", async () => {
      const state = await setup({reducedMotion: "reduce"});
      const editor = state.page;
      await editor.route("**/accounts/1", route => {
        const row = fixtures.fragments["/accounts"].body.match(/<tr id="account-row-1"[\s\S]*?<\/tr>/)[0]
          .replace(/data-search-text="[^"]*"/, 'data-search-text="renamed-value"');
        return route.fulfill({status: 200, contentType: "text/html", body: row});
      });
      await ready(editor);
      await editor.locator("[data-filter-search]").fill("前端测试账号");
      await editor.locator('#account-row-1 [data-opens-drawer="#account-editor"]').last().click();
      await editor.locator('#account-editor input[name="name"]').fill("renamed-value");
      await editor.locator("#account-editor").getByRole("button", {name: "保存设置", exact: true}).click();
      await editor.waitForFunction(() => !document.getElementById("account-editor").classList.contains("is-open"));
      assert.equal(await editor.locator("#account-row-1").isHidden(), true);
      assert.equal(await editor.evaluate(() => document.activeElement.id), "main");
      assert.equal(await editor.evaluate(() => document.querySelector('[inert]') === null), true);
      await noErrors(state);
      await state.context.close();
    });
    await check("validation errors keep the drawer and unsaved inputs available", async () => {
      const state = await setup();
      const editor = state.page;
      await editor.route("**/accounts/1", route => route.fulfill({status: 422, contentType: "text/html",
        headers: {"HX-Retarget": "#flash", "HX-Reswap": "innerHTML"}, body: '<p class="error">测试校验错误，请检查计划</p>'}));
      await ready(editor);
      await editor.locator('#account-row-1 [data-opens-drawer="#account-editor"]').last().click();
      await editor.locator('#account-editor input[name="name"]').fill("尚未提交的名称");
      await editor.locator("#account-editor").getByRole("button", {name: "保存设置", exact: true}).click();
      await editor.waitForFunction(() => document.getElementById("flash").textContent.includes("测试校验错误"));
      assert.equal(await editor.locator('#account-editor input[name="name"]').inputValue(), "尚未提交的名称");
      assert.equal(await editor.locator("#account-editor").getAttribute("aria-modal"), "true");
      assert.equal(await editor.locator("#flash").isVisible(), true);
      await editor.keyboard.press("Escape");
      await editor.waitForFunction(() => !document.getElementById("account-editor").classList.contains("is-open"));
      assert.deepEqual(state.nativeDialogs, []);
      assert.ok(state.failures.every(message => message.includes("422")), state.failures.join("\n"));
      await state.context.close();
    });
    await check("direct editor URLs initialize the overlay and Escape restores the page", async () => {
      for (const [pathname, host] of [["/accounts/1/edit", "account-editor"], ["/sites/frontend/edit", "site-editor"]]) {
        const state = await setup();
        await ready(state.page, pathname);
        assert.equal(await state.page.locator("#" + host).getAttribute("aria-modal"), "true");
        assert.equal(await state.page.evaluate(id => document.getElementById(id).contains(document.activeElement), host), true);
        await state.page.keyboard.press("Escape");
        await state.page.waitForFunction(id => !document.getElementById(id).classList.contains("is-open"), host);
        assert.equal(await state.page.evaluate(() => document.activeElement.id), "main");
        assert.equal(await state.page.evaluate(() => document.querySelector('[inert]') === null), true);
        await noErrors(state);
        await state.context.close();
      }
    });
    await check("site save clears an out-of-band drawer and restores replaced controls", async () => {
      const state = await setup();
      await ready(state.page, "/sites");
      const trigger = state.page.getByRole("link", {name: "编辑自定义站点"});
      await trigger.click();
      await state.page.locator("#site-editor").getByRole("button", {name: "保存自定义站点"}).click();
      await state.page.waitForFunction(() => !document.getElementById("site-editor").classList.contains("is-open"));
      assert.equal(await state.page.locator("#site-editor").textContent(), "");
      assert.equal(await state.page.evaluate(() => document.querySelector('[inert]') === null), true);
      assert.equal(await trigger.evaluate(element => document.activeElement === element), true);
      assert.equal(await state.page.evaluate(() => document.body.classList.contains("has-open-drawer")), false);
      await noErrors(state);
      await state.context.close();
    });
    await check("site runtime settings open as a modal and never stretch the card", async () => {
      const modalState = await setup({colorScheme: "dark"});
      const modal = modalState.page;
      await ready(modal, "/sites");
      // Sites are cards now; the modal must not reflow the gallery behind it.
      const cardHeightBefore = await modal.locator("#site-list .site-card").first().evaluate(element => element.getBoundingClientRect().height);
      await modal.locator("[data-runtime-panel] > summary").first().click();
      await modal.locator("[data-runtime-panel][open]").first().waitFor({state: "visible"});
      await modal.waitForFunction(() => document.querySelector('.runtime-inline-body[aria-modal="true"]'));
      const cardHeightOpen = await modal.locator("#site-list .site-card").first().evaluate(element => element.getBoundingClientRect().height);
      assert.ok(Math.abs(cardHeightOpen - cardHeightBefore) < 24,
        `the modal must float above the card, not expand it (${cardHeightBefore} -> ${cardHeightOpen})`);
      assert.equal(await modal.locator(".sidebar").evaluate(element => element.inert), true);
      await modal.locator("[data-close-runtime-panel]").first().click();
      await modal.waitForFunction(() => !document.querySelector("[data-runtime-panel][open]"));
      const cardHeightAfter = await modal.locator("#site-list .site-card").first().evaluate(element => element.getBoundingClientRect().height);
      // Chromium layout units are 1/64 CSS px. A transformed bounding rect can
      // differ by a float ULP after focus restoration without a layout change.
      assert.equal(Math.round(cardHeightAfter * 64), Math.round(cardHeightBefore * 64),
        "closing the modal must restore the card height to the same layout unit");
      assert.equal(await modal.evaluate(() => document.activeElement.matches("[data-runtime-panel] > summary")), true);
      await modal.locator("[data-runtime-panel] > summary").first().click();
      await modal.locator('[data-runtime-panel][open] button[type="submit"]').click();
      await modal.waitForFunction(() => !document.querySelector('[data-runtime-panel][open]'));
      assert.equal(await modal.evaluate(() => document.querySelector('[inert]') === null), true);
      assert.equal(await modal.evaluate(() => document.activeElement.matches("[data-runtime-panel] > summary")), true);
      await noErrors(modalState);
      await modalState.context.close();
    });
    await check("notification platform cards switch the visible add-channel form", async () => {
      const platformState = await setup({colorScheme: "dark"});
      const platform = platformState.page;
      await ready(platform, "/notifications");
      await platform.locator("[data-open-add-channel]").click();
      await platform.locator('[data-platform-tab="telegram"]').click();
      assert.equal(await platform.locator('[data-platform-tab="telegram"]').getAttribute("aria-selected"), "true");
      assert.equal(await platform.locator('[data-platform-panel="telegram"]').isVisible(), true);
      assert.equal(await platform.locator('[data-platform-panel="feishu_hook"]').isVisible(), false);
      await platform.keyboard.press("ArrowLeft");
      assert.equal(await platform.evaluate(() => document.activeElement.dataset.platformTab), "feishu_app");
      assert.equal(await platform.locator('[data-platform-tab="feishu_app"]').getAttribute("aria-selected"), "true");
      await platform.keyboard.press("Home");
      assert.equal(await platform.evaluate(() => document.activeElement.dataset.platformTab), "feishu_hook");
      await platform.keyboard.press("End");
      assert.equal(await platform.evaluate(() => document.activeElement.dataset.platformTab), "telegram");
      assert.equal(await platform.locator('[data-platform-tab][tabindex="0"]').count(), 1);
      assert.equal(await platform.locator('[data-platform-panel="telegram"]').getAttribute("aria-labelledby"), "platform-tab-telegram");
      const options = platform.locator('[data-platform-panel="telegram"] .digest-options');
      assert.equal(await options.locator('[name="daily_mode"]').inputValue(), 'off');
      await options.locator('[name="daily_mode"]').selectOption('only');
      await options.locator('[name="daily_time"]').fill('22:35');
      assert.equal(await options.locator('[name="daily_time"]').inputValue(), '22:35');
      await platform.setViewportSize({width: 320, height: 700});
      await options.scrollIntoViewIfNeeded();
      await noHorizontalOverflow(platform);
      assert.equal(platformState.requests.length, 0);
      await noErrors(platformState);
      await platformState.context.close();
    });
    await check('issue center deduplicates, filters, opens expiry details, and never posts', async () => {
      const state = await setup({reducedMotion: 'reduce', colorScheme: 'dark'});
      const view = state.page;
      view.setDefaultTimeout(9000);
      await ready(view, '/');
      await view.locator('.sidebar-nav a[href="/issues"]').click();
      await view.locator('.issue-list').waitFor();
      assert.equal(await view.locator('[data-issue-account]').count(), 4);
      const first = await view.locator('[data-issue-account]').first().innerText();
      assert.match(first, /人工暂停/);
      assert.match(first, /连续失败 3 次/);
      assert.match(first, /Session 已到期/);
      await view.mouse.move(0, 0);
      await noHorizontalOverflow(view);
      await view.screenshot({path: path.join(outputDir, 'issues.png'), fullPage: true});
      await view.locator('.issue-filters a[href*="kind=expiring"]').click();
      assert.equal(await view.locator('[data-issue-account]').count(), 2);
      await view.locator('#issue-site select').selectOption('anyrouter');
      await view.locator('#issue-site button').click();
      await view.waitForURL(/issues\?kind=expiring&site_key=anyrouter/);
      assert.equal(await view.locator('[data-issue-account]').count(), 1);
      assert.equal(await view.locator('#issue-site select').inputValue(), 'anyrouter');
      await view.setViewportSize({width: 320, height: 740});
      await noHorizontalOverflow(view);
      await view.screenshot({path: path.join(outputDir, 'issues-mobile.png'), fullPage: true});
      await view.locator('.issue-actions a[href="/accounts/6/edit"]').click();
      await view.locator('#account-editor .session-deadline').waitFor();
      assert.match(await view.locator('#account-editor .session-deadline').innerText(), /Cookie 到期时间/);
      await noHorizontalOverflow(view);
      assert.equal(state.requests.length, 0);
      await noErrors(state);
      await state.context.close();
    });
    await check('monthly report supports keyboard dates, filters and an actual CSV download', async () => {
      const state = await setup({colorScheme: 'dark', reducedMotion: 'reduce', locale: 'zh-CN'});
      const view = state.page;
      view.setDefaultTimeout(9000);
      await ready(view, '/');
      await view.locator('.heading-actions a[href="/reports"]').click();
      await view.locator('#report-filters').waitFor();
      assert.equal(await view.locator('.ranking-list li').count(), 6);
      assert.equal(await view.locator('.report-calendar label').count(), 31);
      assert.equal(await view.locator('input[name="calendar-day"]:checked').inputValue(), '2026-12-12');
      await view.mouse.move(0, 0);
      await noHorizontalOverflow(view);
      await view.screenshot({path: path.join(outputDir, 'reports.png'), fullPage: true});
      await view.locator('label[for="day-2026-12-10"]').click();
      assert.match(await view.locator('.day-detail:visible').innerText(), /失败 1/);
      await view.keyboard.press('ArrowRight');
      assert.match(await view.locator('.day-detail:visible').innerText(), /2026-12-11/);
      await view.getByRole('link', {name: '上月', exact: true}).click();
      await view.waitForURL(/month=2026-11/);
      assert.equal(await view.locator('.report-calendar label').count(), 30);
      await view.locator('#report-filters input[type="month"]').fill('2026-12');
      await view.locator('#report-filters select').selectOption('agentrouter');
      await view.locator('#report-filters button').click();
      await view.waitForURL(/month=2026-12&site_key=agentrouter/);
      assert.equal(await view.locator('.ranking-list li').count(), 3);
      assert.equal(await view.locator('#report-export select').inputValue(), 'agentrouter');
      await view.locator('#ranking-filters [name="dimension"]').selectOption('group');
      await view.locator('#ranking-filters [name="order"]').selectOption('reliability');
      await view.locator('#ranking-filters button').click();
      await view.waitForURL(/dimension=group&order=reliability/);
      assert.match(await view.locator('#rank-title').innerText(), /分组排行/);
      for (const width of [1180, 1024, 768, 540, 390, 320]) {
        await view.setViewportSize({width, height: 740});
        await noHorizontalOverflow(view);
      }
      await view.evaluate(() => window.scrollTo(0, 0));
      await view.screenshot({path: path.join(outputDir, 'reports-mobile.png'), fullPage: true});
      await view.locator('#report-export [name="end"]').fill('2026-12-12');
      const [download] = await Promise.all([view.waitForEvent('download'), view.locator('#report-export button').click()]);
      assert.equal(download.suggestedFilename(), 'checkin-2026-12-01_2026-12-12.csv');
      const csv = fs.readFileSync(await download.path(), 'utf8');
      assert.match(csv, /业务日期/);
      assert.match(csv, /agentrouter/);
      assert.doesNotMatch(csv, /anyrouter|offline-only|2026-11/);
      assert.equal(state.requests.length, 0);
      await noErrors(state);
      await state.context.close();
    });
    await check('batch center filters, read-only live details, and mobile table', async () => {
      const state = await setup({colorScheme: 'dark', reducedMotion: 'reduce'});
      const view = state.page;
      view.setDefaultTimeout(9000);
      await ready(view, '/');
      await view.locator('.sidebar-nav a[href="/batches"]').click();
      await view.locator('#batch-history').waitFor();
      assert.equal(await view.locator('#batch-history [data-batch-id]').count(), 4);
      await view.mouse.move(0, 0);
      await view.screenshot({path: path.join(outputDir, 'batches.png'), fullPage: true});
      await view.locator('#batch-filters [name=status]').selectOption('completed');
      await view.locator('#batch-filters [name=trigger]').selectOption('bot');
      await view.locator('#batch-filters button[type="submit"]').click();
      await view.waitForURL(/batches\?status=completed&trigger=bot/);
      assert.equal(await view.locator('#batch-history [data-batch-id]').count(), 1);
      assert.equal(await view.locator('#batch-history').getAttribute('hx-trigger'), null);
      await view.locator('#batch-filters a').click();
      await view.locator('[data-batch-id^="5a7e240c"] a').click();
      await view.locator('#batch-detail').waitFor();
      assert.equal(await view.locator('[data-batch-item]').count(), 5);
      await view.locator('#batch-detail').evaluate(el => el.dataset.old = '1');
      await view.setViewportSize({width: 320, height: 740});
      await view.locator('#batch-detail[data-old]').waitFor({state: 'detached'});
      await view.locator('#batch-detail').waitFor();
      await noHorizontalOverflow(view);
      await view.screenshot({path: path.join(outputDir, 'batch-detail-mobile.png'), fullPage: true});
      assert.equal(state.requests.length, 0);
      await noErrors(state);
      await state.context.close();
    });
    await check("errors surface as a floating toast instead of pushing the page", async () => {
      const toastState = await setup({colorScheme: "dark"});
      const toast = toastState.page;
      await ready(toast);
      const before = await toast.evaluate(() => document.querySelector("main").getBoundingClientRect().top);
      await toast.evaluate(() => {
        const flash = document.getElementById("flash");
        flash.textContent = "操作提示";
        flash.className = "notice";
        document.dispatchEvent(new CustomEvent("flash", {detail: {message: "操作提示"}}));
      });
      const position = await toast.locator("#toast-region").evaluate(element => getComputedStyle(element).position);
      const box = await toast.locator("#toast-region").boundingBox();
      const after = await toast.evaluate(() => document.querySelector("main").getBoundingClientRect().top);
      assert.equal(position, "fixed");
      assert.ok(box && box.height > 0, "the toast must be rendered and measurable");
      assert.ok(box.x > 0 && box.y > 0, "the toast floats above the page, outside the document flow");
      assert.equal(after, before, "a toast must never shift the document flow");
      await noErrors(toastState);
      await toastState.context.close();
    });
    await check("local reward windows survive dashboard refresh; account scope survives reloads", async () => {
      const state = await setup({reducedMotion: "reduce", colorScheme: "dark", viewport: {width: 1440, height: 1270}});
      const view = state.page;
      view.setDefaultTimeout(6000);
      await ready(view, "/");
      assert.equal(await view.locator(".trend-period:visible .trend-day").count(), 7);
      await view.locator('label[for="trend-30"]').click();
      assert.equal(await view.locator(".trend-period:visible .trend-day").count(), 30);
      await view.locator(".period-30 .trend-day").last().focus();
      assert.equal(await view.locator(".period-30 .trend-tip").last().evaluate(el => getComputedStyle(el).opacity), "1");
      await view.locator("#dashboard-stats").evaluate(el => el.dataset.old = "1");
      await view.getByRole("button", {name: "刷新统计"}).click();
      await view.locator("#dashboard-stats[data-old]").waitFor({state: "detached"});
      assert.equal(await view.locator("#trend-30").isChecked(), true);
      await view.mouse.move(0, 0);
      await view.screenshot({path: path.join(outputDir, "reward-trend.png"), fullPage: true});
      await view.locator(".matrix-cell.is-ok").click();
      await view.waitForURL(origin + "/accounts?today=success");
      const scope = view.locator("#account-scope");
      assert.equal(await scope.locator('[name="today"]').inputValue(), "success");
      await scope.locator('[name="site_key"]').selectOption("agentrouter");
      await view.waitForURL(/today=success&site_key=agentrouter/);
      await scope.locator('[name="today"]').selectOption("not_run");
      await view.locator("#account-rows td.empty").waitFor();
      assert.equal(await view.locator("#account-rows [data-account-row]").count(), 0);
      const refresh = view.waitForRequest(r => r.url().includes("/accounts?today=not_run&site_key=agentrouter"));
      await view.getByRole("button", {name: "刷新列表"}).click();
      await refresh;
      assert.equal(state.requests.length, 0);
      await noErrors(state);
      await state.context.close();
    });
    await check("dashboard hints and long rewards fit mobile and narrow desktop cards", async () => {
      const state = await setup({reducedMotion: "reduce"});
      for (const colorScheme of ["light", "dark"]) {
        await state.page.emulateMedia({colorScheme});
        for (const width of [320, 390, 681, 1101, 1440]) {
          await state.page.setViewportSize({width, height: 900});
          await ready(state.page, "/");
          await state.page.locator('label[for="trend-30"]').click();
          await noHorizontalOverflow(state.page);
          if (width <= 680) {
            const table = await state.page.locator('.two-col-wide > .panel').boundingBox();
            const health = await state.page.locator('.health-panel').boundingBox();
            assert.ok(health.y >= table.y + table.height, `dashboard panels stack at ${width}px`);
          }
          if (width === 320 && colorScheme === "dark") {
            await state.page.evaluate(() => window.scrollTo(0, 0));
            await state.page.screenshot({path: path.join(outputDir, "reward-narrow.png"), fullPage: true});
          }
          await state.page.locator(".hint-trigger").click();
          const hint = await state.page.locator(".hint-popover").boundingBox();
          assert.ok(hint.x >= 0 && hint.x + hint.width <= width, `hint fits ${colorScheme}/${width}`);
          const clipped = await state.page.evaluate(() => {
            // The reward hero is the bento focus card; long amounts must not spill.
            const card = document.querySelector(".bento-hero");
            const number = card.querySelector(".reward-value");
            number.textContent = "$12345678901234567890.00";
            const bounds = card.getBoundingClientRect();
            const range = document.createRange();
            range.selectNodeContents(number);
            return [...range.getClientRects()].some(rect => rect.left < bounds.left || rect.right > bounds.right || rect.bottom > bounds.bottom);
          });
          assert.equal(clipped, false, `reward fits ${colorScheme}/${width}`);
          await noHorizontalOverflow(state.page);
        }
      }
      await noErrors(state);
      await state.context.close();
    });
    await check("accordion keyboard focus stays visible and reduced motion avoids smooth scrolling", async () => {
      const state = await setup({viewport: {width: 390, height: 844}, reducedMotion: "reduce"});
      await ready(state.page);
      await state.page.locator("[data-open-add-account]").focus();
      const focus = await state.page.locator("[data-open-add-account]").evaluate(element => {
        const style = getComputedStyle(element);
        return {visible: element.matches(":focus-visible"), offset: parseFloat(style.outlineOffset), width: parseFloat(style.outlineWidth)};
      });
      assert.equal(focus.visible, true);
      assert.ok(focus.width > 0, "a keyboard-focused control must show a visible outline");
      await state.page.evaluate(() => {
        const original = Element.prototype.scrollIntoView;
        Element.prototype.scrollIntoView = function (options) {
          window.smokeScrollBehaviour = options.behavior;
          original.call(this, options);
        };
      });
      await state.page.locator("[data-open-add-account]").click();
      await state.page.locator("#add-account-drawer.is-open").waitFor({state: "visible"});
      // The drawer moves focus to its own heading; no smooth scrolling under reduced motion.
      assert.equal(await state.page.evaluate(() => document.activeElement.id), "add-account-heading");
      await noErrors(state);
      await state.context.close();
    });
    await check("all management pages retain dark surfaces without CSP errors", async () => {
      for (const pathname of ["/", "/sites", "/notifications", "/binding"]) {
        await ready(siteState.page, pathname);
        assert.equal(await bodyColour(siteState.page), "rgb(11, 15, 20)");
        await noHorizontalOverflow(siteState.page);
      }
      await noErrors(siteState);
    });
    const blockedStorage = await setup();
    await check("blocked browser storage still permits a manual theme", async () => {
      await blockedStorage.page.addInitScript(() => Object.defineProperty(window, "localStorage", {get() { throw new DOMException("Blocked", "SecurityError"); }}));
      await ready(blockedStorage.page);
      await blockedStorage.page.selectOption("[data-theme-picker]", "dark");
      assert.equal(await bodyColour(blockedStorage.page), "rgb(11, 15, 20)");
      await noErrors(blockedStorage);
    });
    const unsupportedDialog = await setup();
    await check("unsupported native dialog preserves cancel-safe HTMX confirmation", async () => {
      await unsupportedDialog.page.addInitScript(() => { HTMLDialogElement.prototype.showModal = undefined; });
      await ready(unsupportedDialog.page);
      await unsupportedDialog.page.locator("#account-row-1 [data-menu-trigger]").click();
      await unsupportedDialog.page.locator('#account-row-1 form[hx-confirm] button.danger').click();
      assert.equal(unsupportedDialog.nativeDialogs.length, 1);
      assert.equal(unsupportedDialog.requests.length, 0);
      assert.deepEqual(unsupportedDialog.failures, []);
    });
    const noJs = await setup({javaScriptEnabled: false, colorScheme: "dark"});
    await check("no-JS credential select remains usable and CSS follows system", async () => {
      await noJs.page.goto(origin + "/accounts");
      await noJs.page.locator("[data-open-add-account]").click();
      assert.equal(await noJs.page.locator('form[data-reset-on-success] .auth-select-fallback').isVisible(), true);
      assert.equal(await noJs.page.locator('form[data-reset-on-success] .auth-tabs').isVisible(), false);
      assert.equal(await noJs.page.locator('[data-theme-control]').isVisible(), false);
      assert.ok(!await noJs.page.locator("#account-selection").isVisible());
      assert.ok(!await noJs.page.locator("[data-account-pick]").isVisible());
      assert.equal(await bodyColour(noJs.page), "rgb(11, 15, 20)");
      assert.equal(noJs.requests.length, 0);
      await noJs.page.goto(origin + "/accounts/1/edit");
      assert.equal(await noJs.page.locator("#account-editor").isVisible(), true);
      // Without JS a drawer cannot be dismissed, so it renders inline and its
      // script-only close control is hidden rather than dead.
      assert.equal(await noJs.page.locator("#account-editor").evaluate(element => getComputedStyle(element).position), "static");
      assert.equal(await noJs.page.locator("#account-editor [data-close-drawer]").isVisible(), false);
      await noJs.page.goto(origin + "/sites");
      await noJs.page.locator("[data-runtime-panel] > summary").first().click();
      assert.equal(await noJs.page.locator("[data-runtime-panel][open] .runtime-inline-body").isVisible(), true);
      assert.equal(await noJs.page.locator("[data-runtime-panel][open] .runtime-inline-body").evaluate(element => getComputedStyle(element).position), "static");
    });
    await require('./preview.cjs')({setup, check, origin, noErrors, outputDir});
    console.log(JSON.stringify({checks: results.length, passed: results, screenshots: outputDir}));
  } finally {
    for (const context of contexts) await context.close();
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
