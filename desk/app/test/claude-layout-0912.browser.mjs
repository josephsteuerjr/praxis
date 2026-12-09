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
const detailRun = 'run-detail';
extendFixture(undefined, undefined, async path => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/api/forge/tasks') return { active: [], recent: [], next_cursor: null };
  if (p === '/api/phone/activity') return { reviewers: [], recent_reviewers: [] };
  if (p === '/api/chat-turns/window') return [{ id: detailRun, kind: 'chat_turn', status: 'running', chat_id: 'window', created_at: new Date().toISOString(), goal_head: 'Read files' }];
  if (p.startsWith('/api/run/') && !p.endsWith('/cancel')) return {
    id: detailRun,
    manifest: { status: 'running', chat_id: 'window', created_at: new Date().toISOString() },
    origin: { text: 'Read files' },
    iterations: [{ call_id: 'it1', status: 'completed', ms: 1200, tools: [{
      call_id: 'tool1', tool: 'read_file', args: { path: 'soul/SOUL.md' }, result: { head: '{}' },
      at: '2026-12-09T12:00:00Z', finished_at: '2026-12-09T12:00:01Z',
    }] }],
  };
  if (p === '/api/md-tree') return [{ group: 'soul', root: 'soul/', total: 4, files: [
    { path: 'soul/SOUL.md', name: 'SOUL.md', mtime: 1 },
    { path: 'soul/skills/write-your-skills.md', name: 'skills/write-your-skills.md', mtime: 2 },
    { path: 'soul/archive/SOUL_v1.md', name: 'archive/SOUL_v1.md', mtime: 3 },
    { path: 'soul/skills/nested/deep/note.md', name: 'skills/nested/deep/note.md', mtime: 4 },
  ] }];
  if (p === '/api/md') return { text: '# Note', mtime_ns: '1', readonly: true };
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

  await page.locator('.tool-row .st-toggle').first().waitFor();
  assert.notEqual(await page.locator('.tool-row .st-label').first().textContent(), 'read_file');
  const rowY = await page.locator('.tool-row').first().evaluate(node => ({
    state: node.querySelector('.st-state')?.getBoundingClientRect().y,
    duration: node.querySelector('.st-duration')?.getBoundingClientRect().y,
  }));
  assert.ok(Math.abs((rowY.state || 0) - (rowY.duration || 0)) < 2);
  await page.locator('.tool-row .st-toggle').first().click();
  await page.locator('.tool-row .st-detail').first().waitFor();
  assert.equal(await page.locator('.tool-row .st-detail [role="tab"]').count(), 5);
  await page.screenshot({ path: resolve(output, 'desktop-run.png') });
  checks.push('compact_tool_row_and_full_trace');

  await page.locator('.quick-action').nth(1).click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.locator('.quick-action').nth(0).click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  await page.locator('.file-tree-root').waitFor();
  await page.locator('.file-folder > summary').filter({ hasText: 'skills' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'nested' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'deep' }).click();
  await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').click();
  assert.equal(await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').getAttribute('aria-current'), 'true');
  assert.match(await page.locator('#md-main').textContent(), /soul\/skills\/nested\/deep\/note\.md/);
  await page.screenshot({ path: resolve(output, 'desktop-files.png') });
  checks.push('quick_files_context_and_nested_tree');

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
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'settings');
  assert.equal(await page.locator('.settings-nav').evaluate(node => getComputedStyle(node).flexDirection), 'row');
  const cardBox = await page.locator('.settings-body .card').first().boundingBox();
  assert.ok(cardBox && cardBox.width <= 390);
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
