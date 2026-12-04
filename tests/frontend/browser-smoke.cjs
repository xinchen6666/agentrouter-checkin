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
    async function setup(options = {}) {
      const context = await browser.newContext({viewport: {width: 1440, height: 1000}, ...options});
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
          } else {
            throw new Error(`Unexpected smoke POST ${url.pathname}`);
          }
          return;
        }
        const group = request.headers()["hx-request"] === "true" ? fixtures.fragments : fixtures.pages;
        const entry = group[url.pathname];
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
      assert.equal(await bodyColour(page), "rgb(17, 24, 32)");
      await page.selectOption("[data-theme-picker]", "light");
      assert.equal(await bodyColour(page), "rgb(244, 246, 248)");
      await ready(page);
      assert.equal(await page.getAttribute("html", "data-theme"), "light");
      assert.equal(await page.inputValue("[data-theme-picker]"), "light");
      await page.selectOption("[data-theme-picker]", "system");
      assert.equal(await page.getAttribute("html", "data-theme"), null);
      assert.equal(await bodyColour(page), "rgb(17, 24, 32)");
      await page.selectOption("[data-theme-picker]", "dark");
      await page.emulateMedia({colorScheme: "light"});
      assert.equal(await bodyColour(page), "rgb(17, 24, 32)");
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
      await page.locator("details > summary").filter({hasText: "添加账号"}).click();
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
      await page.locator("#account-row-1 a").filter({hasText: "编辑 / 更新凭据"}).click();
      await page.waitForFunction(() => document.activeElement.id === "account-editor-heading");
      assert.equal(await page.locator("#account-editor .auth-tabs").isVisible(), true);
      await page.locator("#account-row-1").getByRole("link", {name: "历史", exact: true}).click();
      await page.waitForFunction(() => document.activeElement.id === "run-history-heading");
      await page.locator("#run-history button[type=submit]").click();
      await page.waitForFunction(() => document.activeElement.id === "run-history-heading");
      assert.equal(desktop.requests.length, initialWrites);
    });
    await check("in-app cancel and Escape preserve the original destructive request", async () => {
      const initialWrites = desktop.requests.length;
      const remove = page.locator('#account-row-1 form[hx-confirm] button.danger');
      await remove.click();
      await page.locator("#action-confirmation").waitFor({state: "visible"});
      assert.equal(await page.locator("[data-confirm-subject-output]").textContent(), "前端测试账号");
      assert.equal(await page.evaluate(() => document.activeElement.hasAttribute("data-confirm-cancel")), true);
      await page.keyboard.press("Escape");
      assert.equal(desktop.requests.length, initialWrites);
      assert.equal(await remove.evaluate(element => document.activeElement === element), true);
      await remove.click();
      await page.locator("[data-confirm-cancel]").click();
      assert.equal(desktop.requests.length, initialWrites);
      await noErrors(desktop);
    });
    await check("a changed destructive target aborts instead of sending stale intent", async () => {
      const initialWrites = desktop.requests.length;
      const form = page.locator('#account-row-1 form[hx-confirm]').last();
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
      await polled.route("**/binding/requests", async route => {
        const cards = Array.from({length: candidates}, (_, index) => {
          const id = index + 1;
          return `<article class="channel-card"><p><strong>telegram</strong> · 用户 <code>user-${id}</code> · 会话 <code>chat-${id}</code></p>` +
            `<div class="actions actions-wide"><form method="post" action="/binding/requests/${id}/approve" hx-post="/binding/requests/${id}/approve"` +
            ` hx-target="#binding-requests" hx-swap="outerHTML" hx-confirm="确认批准？"><input type="hidden" name="csrf_token" value="smoke">` +
            `<label class="checkbox"><input name="is_admin" type="checkbox" value="true"><span>授予管理员</span></label>` +
            `<button class="primary" type="submit">确认绑定</button></form></div></article>`;
        }).join("");
        await route.fulfill({status: 200, contentType: "text/html",
          body: `<section class="panel" id="binding-requests" hx-get="/binding/requests" hx-trigger="every 1s" hx-swap="outerHTML">` +
            `<div class="section-heading"><h2>待确认身份（未授权）</h2>` +
            `<button id="binding-requests-refresh" hx-get="/binding/requests" hx-target="#binding-requests" hx-swap="outerHTML">刷新候选</button></div>${cards}</section>`});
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
      assert.equal(await page.locator(".topbar nav a").first().evaluate(element => getComputedStyle(element).transitionDuration), "0s");
      await page.screenshot({path: path.join(outputDir, "desktop-dark.png"), fullPage: true});
      await noErrors(desktop);
    });
    for (const width of [320, 390, 768, 1024]) {
      const mobile = await setup({viewport: {width, height: 844}, colorScheme: "dark", isMobile: width < 600, hasTouch: width < 600});
      await check(`responsive dark layout at ${width}px`, async () => {
        await ready(mobile.page);
        await noHorizontalOverflow(mobile.page);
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
      await siteState.page.locator('form[data-confirm-subject="前端测试站点"] button.danger').click();
      await siteState.page.locator("[data-confirm-cancel]").click();
      assert.equal(siteState.requests.length, 0);
      await noErrors(siteState);
    });
    await check("all management pages retain dark surfaces without CSP errors", async () => {
      for (const pathname of ["/", "/sites", "/notifications", "/binding"]) {
        await ready(siteState.page, pathname);
        assert.equal(await bodyColour(siteState.page), "rgb(17, 24, 32)");
        await noHorizontalOverflow(siteState.page);
      }
      await noErrors(siteState);
    });
    const blockedStorage = await setup();
    await check("blocked browser storage still permits a manual theme", async () => {
      await blockedStorage.page.addInitScript(() => Object.defineProperty(window, "localStorage", {get() { throw new DOMException("Blocked", "SecurityError"); }}));
      await ready(blockedStorage.page);
      await blockedStorage.page.selectOption("[data-theme-picker]", "dark");
      assert.equal(await bodyColour(blockedStorage.page), "rgb(17, 24, 32)");
      await noErrors(blockedStorage);
    });
    const unsupportedDialog = await setup();
    await check("unsupported native dialog preserves cancel-safe HTMX confirmation", async () => {
      await unsupportedDialog.page.addInitScript(() => { HTMLDialogElement.prototype.showModal = undefined; });
      await ready(unsupportedDialog.page);
      await unsupportedDialog.page.locator('#account-row-1 form[hx-confirm] button.danger').click();
      assert.equal(unsupportedDialog.nativeDialogs.length, 1);
      assert.equal(unsupportedDialog.requests.length, 0);
      assert.deepEqual(unsupportedDialog.failures, []);
    });
    const noJs = await setup({javaScriptEnabled: false, colorScheme: "dark"});
    await check("no-JS credential select remains usable and CSS follows system", async () => {
      await noJs.page.goto(origin + "/accounts");
      await noJs.page.locator("details > summary").filter({hasText: "添加账号"}).click();
      assert.equal(await noJs.page.locator('form[data-reset-on-success] .auth-select-fallback').isVisible(), true);
      assert.equal(await noJs.page.locator('form[data-reset-on-success] .auth-tabs').isVisible(), false);
      assert.equal(await noJs.page.locator('[data-theme-control]').isVisible(), false);
      assert.equal(await bodyColour(noJs.page), "rgb(17, 24, 32)");
      assert.equal(noJs.requests.length, 0);
    });
    console.log(JSON.stringify({checks: results.length, passed: results, screenshots: outputDir}));
  } finally {
    for (const context of contexts) await context.close();
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
