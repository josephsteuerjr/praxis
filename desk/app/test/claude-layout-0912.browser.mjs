// Build desk/app first. Verifies the ClaudeXor-shaped IDE navigation on desktop and phone.
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { ready, close, extendFixture } from './fixtures/ui-session-server.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const output = resolve(process.argv[2] || 'claude-layout-evidence');
await mkdir(output, { recursive: true });
const url = await ready;
extendFixture(undefined, undefined, async path => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/api/forge/tasks') return { active: [], recent: [], next_cursor: null };
  if (p === '/api/phone/activity') return { reviewers: [], recent_reviewers: [] };
});
const browser = await chromium.launch({ headless: true,
  ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}) });
const errors = [];
const checks = [];
try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(String(error)));
  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.equal(await page.locator('#rail-bottom .rail-item').count(), 1);
  assert.equal(await page.locator('.quick-action').count(), 2);
  checks.push('desktop_chat_first');
  await page.screenshot({ path: resolve(output, 'desktop-chat.png') });

  await page.locator('.quick-action').nth(1).click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.locator('.quick-action').nth(0).click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  checks.push('quick_files_context');

  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  const systemViews = await page.locator('.settings-system-link').evaluateAll(nodes => nodes.map(node => node.dataset.view));
  assert.deepEqual(systemViews, ['anatomy', 'plans', 'wakes', 'journal', 'learn', 'now']);
  const positions = await page.evaluate(() => {
    const tabs = document.querySelector('.settings-tabs')?.getBoundingClientRect();
    const nav = document.querySelector('.settings-nav')?.getBoundingClientRect();
    return { tabsX: tabs?.x, navX: nav?.x, tabsBottom: tabs?.bottom, navTop: nav?.top };
  });
  assert.equal(positions.tabsX, positions.navX);
  assert.ok(positions.tabsBottom <= positions.navTop);
  checks.push('settings_single_left_list_and_system');
  await page.screenshot({ path: resolve(output, 'desktop-settings.png') });

  await page.locator('.settings-system-link[data-view="anatomy"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'anatomy');
  await page.screenshot({ path: resolve(output, 'desktop-settings-system.png') });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  await page.screenshot({ path: resolve(output, 'mobile-chat.png') });
  await page.locator('#toggle-rail').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-navigation')), true);
  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-navigation')), false);
  const navBox = await page.locator('.settings-side').boundingBox();
  assert.ok(navBox && navBox.width <= 120);
  await page.screenshot({ path: resolve(output, 'mobile-settings.png') });

  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  await page.locator('#toggle-panel').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-activity')), true);
  await page.screenshot({ path: resolve(output, 'mobile-activity.png') });
  assert.ok(await page.locator('.msg.agent').count() > 0);
  checks.push('mobile_drawers_and_classic_messages');
  assert.deepEqual(errors, []);
  await context.close();
  await writeFile(resolve(output, 'PASS.json'), JSON.stringify({ ok: true, checks, errors }, null, 2));
  console.log(JSON.stringify({ ok: true, checks }));
} finally {
  await browser.close();
  await close();
}
