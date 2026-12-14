"use strict";

// The README and the viewport checks share the same intercepted SSR pages.
// No login, form submissions, external fonts or live server are needed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const pages = new Map([
  ['/', 'dashboard'], ['/accounts', 'accounts'], ['/issues', 'issues'], ['/reports', 'reports'],
  ['/batches', 'batches'], ['/sites', 'sites'], ['/notifications', 'notifications'], ['/binding', 'binding'],
  ['/login', 'login-dark'],
]);

module.exports = async function preview({setup, check, origin, noErrors, outputDir}) {
  const dest = path.join(outputDir, 'preview');
  fs.mkdirSync(dest, {recursive: true});

  async function open(page, url) {
    await page.goto(origin + url);
    await page.locator('[data-theme-control]:not([hidden])').waitFor({state: 'attached'});
    await page.evaluate(() => document.fonts.ready);
    if (url === '/login') {
      assert.equal(await page.locator('.node-label').count(), 6);
      assert.equal(await page.locator('[data-theme-choice]').count(), 3);
    } else {
      assert.deepEqual(await page.locator('.sidebar-nav a').evaluateAll(links => links.map(a => a.pathname)),
        [...pages.keys()].slice(0, 8));
      assert.equal(await page.locator('.sidebar-nav [aria-current=page]').count(), 1);
    }
    await fits(page);
  }

  async function fits(page) {
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), 0,
      `Page overflow: ${new URL(page.url()).pathname} at ${page.viewportSize().width}px`);
  }

  async function snap(page, name, fullPage = false) {
    await page.mouse.move(0, 0);
    await fits(page);
    const safe = await page.evaluate(() => {
      // Only the fixed offline batch ID is allowed to look like a long token.
      const text = document.body.innerText.replaceAll('5a7e240c' + '0'.repeat(24), '');
      const suspicious = /offline-only|frontend-test|not-a-real-hash|[\w.+-]+@[\w.-]+|(?:\d{1,3}\.){3}\d{1,3}|[\w-]{32,}/i;
      return !suspicious.test(text) && !document.querySelector('input[type=password][value]:not([value=""])') &&
        [...text.matchAll(/https?:\/\/[^\s]+/g)].every(([url]) => new URL(url).hostname.endsWith('.example'));
    });
    assert.ok(safe, `Review synthetic data before capturing ${name}`);
    await page.screenshot({path: path.join(dest, `${name}.png`), fullPage, animations: 'disabled'});
  }

  async function sidebar(page, mobile) {
    if (mobile) {
      await page.locator('[data-nav-open]').click();
      assert.ok(await page.locator('.app-body').evaluate(el => el.inert));
    }
    const nav = page.locator('.sidebar-nav');
    const controls = page.locator('.sidebar-foot button');
    assert.equal(await controls.count(), 5);
    assert.ok(await nav.evaluate((n, compact) => {
      const area = n.getBoundingClientRect();
      const active = n.querySelector('[aria-current]').getBoundingClientRect();
      const foot = document.querySelector('.sidebar-foot').getBoundingClientRect();
      return n.clientHeight >= 44 && n.scrollWidth <= n.clientWidth && area.bottom <= foot.top &&
        active.top >= area.top - 1 && active.bottom <= area.bottom + 1 &&
        (compact ? n.scrollHeight > n.clientHeight : n.scrollHeight === n.clientHeight);
    }, mobile));
    for (const link of [nav.locator('a').first(), nav.locator('a').last()]) {
      await link.scrollIntoViewIfNeeded();
      await link.click({trial: true});
      assert.ok(await link.evaluate(a => {
        const box = a.getBoundingClientRect(), area = a.parentNode.getBoundingClientRect();
        return box.top >= area.top - 1 && box.bottom <= area.bottom + 1;
      }));
    }
    assert.ok(await controls.evaluateAll((buttons, touch) => buttons.every(b => {
      const r = b.getBoundingClientRect();
      return r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth &&
        r.width >= (touch ? 40 : 32) && r.height >= (touch ? 40 : 32) &&
        b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }), mobile), 'Sidebar footer buttons must stay on screen and unobstructed');
    for (const mode of ['light', 'dark', 'system']) {
      const theme = page.locator(`[data-theme-choice=${mode}]`);
      await theme.click();
      assert.equal(await theme.getAttribute('aria-pressed'), 'true');
    }
    await page.locator('.admin-logout button').click({trial: true});
    await page.locator('[data-open-password-drawer]').click();
    await page.locator('#admin-password-heading').waitFor();
    await fits(page);
    await page.keyboard.press('Escape');
    await page.locator('#admin-password-drawer').waitFor({state: 'hidden'});
    assert.ok(await page.locator(mobile ? '[data-nav-open]' : '[data-open-password-drawer]').evaluate(b => b === document.activeElement));
  }

  for (const [width, height] of [[320, 390], [390, 480], [1280, 720], [1366, 768]]) {
    const mobile = width < 600;
    await check(`eight destinations and admin controls at ${width}x${height} in both themes`, async () => {
      const state = await setup({preview: true, viewport: {width, height}, hasTouch: mobile, isMobile: mobile,
        reducedMotion: 'reduce'});
      const page = state.page;
      page.setDefaultTimeout(5000);
      for (const colorScheme of ['dark', 'light']) {
        await page.emulateMedia({colorScheme});
        for (const url of pages.keys()) await open(page, url);
        // The login page runs theme.js but never loads the authenticated bundle.
        assert.equal(await page.evaluate(() => typeof window.htmx), 'undefined');
        const alternate = colorScheme === 'dark' ? 'light' : 'dark';
        await page.locator(`[data-theme-choice=${alternate}]`).click();
        assert.equal(await page.getAttribute('html', 'data-theme'), alternate);
        await page.locator('[data-theme-choice=system]').click();
        await open(page, '/binding');
        assert.equal(await page.evaluate(() => getComputedStyle(document.body).backgroundColor),
          colorScheme === 'dark' ? 'rgb(11, 15, 20)' : 'rgb(244, 246, 249)');
        await sidebar(page, mobile);
      }
      if (mobile) {
        await page.locator('[data-nav-open]').click();
        await page.setViewportSize({width, height: 240});
        await page.locator('.sidebar-nav a').first().click({trial: true});
        await page.locator('.sidebar-nav a').last().click({trial: true});
        await page.locator('.admin-logout button').click({trial: true});
        assert.ok(await page.locator('.sidebar').evaluate(el => el.scrollTop > 0));
        await page.setViewportSize({width: 1280, height: 720});
        await page.locator('.nav-scrim').waitFor({state: 'hidden'});
        assert.ok(await page.locator('.app-body').evaluate(el => !el.inert));
        await fits(page);
      }
      await noErrors(state);
      await state.context.close();
    });
  }

  await check('coherent README previews from isolated, read-only data', async () => {
    const options = {preview: true, reducedMotion: 'reduce', colorScheme: 'dark', locale: 'zh-CN'};
    const desktop = await setup({...options, viewport: {width: 1440, height: 960}});
    const view = desktop.page;
    for (const [url, name] of pages) {
      await open(view, url === '/sites' ? '/sites?empty' : url);
      await snap(view, name);
    }
    await open(view, '/sites');
    await snap(view, 'site-health');
    await open(view, '/accounts');
    await view.locator('[data-account-pick]').first().check();
    await view.locator('[data-account-pick]').nth(2).check();
    await snap(view, 'selected-accounts');
    await view.locator('[data-toggle-organize]').click();
    await view.locator('#organize-accounts select').selectOption('move');
    await view.locator('#organize-accounts input[name=value]').fill('项目 A');
    await snap(view, 'account-labels');
    await view.locator('[data-theme-choice=light]').click();
    await open(view, '/');
    await snap(view, 'dashboard-light');
    await open(view, '/login');
    await snap(view, 'login-light');
    await noErrors(desktop);
    await desktop.context.close();

    const mobile = await setup({...options, viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
    const phone = mobile.page;
    for (const [url, name] of [['/', 'dashboard-mobile'], ['/accounts', 'mobile-accounts'],
      ['/issues?kind=expiring&site_key=', 'issues-mobile'], ['/reports?dimension=group&order=reliability', 'reports-mobile'],
      ['/batches', 'batch-detail-mobile'], ['/login', 'login-mobile']]) {
      await open(phone, url);
      if (url === '/batches') {
        await phone.locator('#batch-history [data-batch-id] a').first().click();
        await phone.locator('#batch-detail').waitFor();
      }
      if (url === '/accounts') {
        await phone.locator('[data-label-filter=tag]').selectOption({label: '主力'});
        assert.equal(await phone.locator('tr[data-account-row]:visible').count(), 1);
      }
      await snap(phone, name, url !== '/');
      if (url === '/') {
        await phone.locator('[data-nav-open]').click();
        await snap(phone, 'navigation-mobile');
      }
    }
    await noErrors(mobile);
    await mobile.context.close();
  });
};
