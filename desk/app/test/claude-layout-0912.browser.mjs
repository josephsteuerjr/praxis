// Build desk/app first. Verifies the actual ClaudeXor shell on desktop and phone.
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
extendFixture(undefined, async path => {
  if (new URL(path, 'http://fixture').pathname === '/config.js') return { type: 'text/javascript', bytes: '' };
}, async path => {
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
    }] }, {
      call_id: 'it2', status: 'running', preview: {
        thinking: 'Сопоставляю структуру проекта и следующий безопасный шаг.',
        thinking_chars: 65,
      },
    }],
  };
  if (p === '/api/md-tree') return [{ group: 'soul', root: 'soul/', total: 4, files: [
    { path: 'soul/SOUL.md', name: 'SOUL.md', mtime: 1 },
    { path: 'soul/skills/write-your-skills.md', name: 'skills/write-your-skills.md', mtime: 2 },
    { path: 'soul/archive/SOUL_v1.md', name: 'archive/SOUL_v1.md', mtime: 3 },
    { path: 'soul/skills/nested/deep/note.md', name: 'skills/nested/deep/note.md', mtime: 4 },
  ] }];
  if (p === '/api/md') return { text: '# Note', mtime_ns: '1', readonly: true };
});
await fetch(`${url}/__fixture/set`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ run: detailRun }),
});
const browser = await chromium.launch({ headless: true,
  ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}) });
const errors = [];
const checks = [];
const assertNoOverflow = async page => {
  const size = await page.evaluate(() => ({ viewport: innerWidth, page: document.documentElement.scrollWidth, body: document.body.scrollWidth }));
  assert.ok(size.page <= size.viewport && size.body <= size.viewport, `horizontal overflow: ${JSON.stringify(size)}`);
};
try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(String(error)));
  page.on('console', message => { if (message.type() === 'error') errors.push(`console: ${message.text()} @ ${message.location().url}`); });
  page.on('response', response => {
    if (response.status() >= 400 && !response.url().endsWith('/config.js')) errors.push(`http ${response.status()}: ${response.url()}`);
  });
  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.equal(await page.locator('#rail-bottom .rail-item').count(), 3);
  assert.equal(await page.locator('.claude-quick-dock,.mobile-nav,.mobile-back,.composer-action-feed').count(), 0);
  assert.equal(await page.locator('#head #toggle-rail').count(), 1);
  assert.equal(await page.locator('#head #toggle-panel').count(), 1);
  assert.equal(await page.locator('#app').evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(248, 247, 244)');
  const geometry = await page.evaluate(() => ({
    rail: document.querySelector('#rail').getBoundingClientRect().width,
    panel: document.querySelector('#panel').getBoundingClientRect().width,
    head: document.querySelector('#head').getBoundingClientRect().height,
    panelHead: document.querySelector('.turns-head').getBoundingClientRect().height,
    panelTitle: document.querySelector('.turns-title').textContent,
    resizers: document.querySelectorAll('.panel-resize').length,
  }));
  assert.equal(geometry.rail, 236);
  assert.equal(geometry.panel, 340);
  assert.equal(geometry.head, 52);
  assert.equal(geometry.panelHead, 52);
  assert.equal(geometry.panelTitle, 'Выполнение');
  assert.equal(geometry.resizers, 1);
  await page.locator('#panel .model-preview-thinking').waitFor();
  assert.equal(await page.locator('#panel .tool-row').count(), 1);
  assert.equal(await page.locator('.composer-activity').isVisible(), false);
  assert.equal(await page.locator('.composer-foot').count(), 1);
  assert.equal(await page.locator('.composer-tools #attach').count(), 1);
  assert.equal(await page.locator('.composer-box #attach-input').count(), 1);
  assert.equal(await page.getByText('Сбросить задачу', { exact: true }).count(), 0);
  const stop = page.locator('[data-stop-turn]');
  assert.equal(await stop.isVisible(), true);
  assert.equal(await stop.textContent(), 'Стоп');
  assert.equal(await stop.evaluate(node => getComputedStyle(node).fontSize), '0px');
  assert.ok(Math.abs((await stop.boundingBox()).width - 27) < 1);
  await page.locator('#say').fill('Черновик вместо остановки');
  assert.equal(await stop.isVisible(), false);
  await page.locator('#say').fill('');
  assert.equal(await stop.isVisible(), true);
  const thinking = page.locator('#panel .model-preview-thinking');
  await thinking.locator('summary').click();
  assert.equal(await thinking.locator('pre').isVisible(), true);
  assert.match(await thinking.locator('pre').textContent(), /структуру проекта/);
  await thinking.locator('summary').click();
  await assertNoOverflow(page);
  checks.push('desktop_exact_shell_composer_and_execution');
  await page.screenshot({ path: resolve(output, 'desktop-chat.png') });

  await page.locator('#panel .tool-row .st-toggle').first().waitFor();
  assert.notEqual(await page.locator('#panel .tool-row .st-label').first().textContent(), 'read_file');
  const rowY = await page.locator('#panel .tool-row').first().evaluate(node => ({
    target: node.querySelector('.st-what')?.getBoundingClientRect().y,
    duration: node.querySelector('.st-duration')?.getBoundingClientRect().y,
  }));
  assert.ok(Math.abs((rowY.target || 0) - (rowY.duration || 0)) < 2);
  await page.locator('#panel .tool-row .st-toggle').first().click();
  await page.locator('#panel .tool-row .st-detail').first().waitFor();
  assert.equal(await page.locator('#panel .tool-row .st-detail [role="tab"]').count(), 5);
  await page.screenshot({ path: resolve(output, 'desktop-run.png') });
  checks.push('reference_tool_row_and_full_trace');

  await page.locator('#rail-bottom [data-view="frame"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.locator('#rail-bottom [data-view="files"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  assert.equal(await page.locator('#rail-bottom [data-view="files"]').getAttribute('aria-current'), 'page');
  await page.locator('.file-tree-root').waitFor();
  await page.locator('.file-folder > summary').filter({ hasText: 'skills' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'nested' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'deep' }).click();
  await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').click();
  assert.equal(await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').getAttribute('aria-current'), 'true');
  await page.waitForFunction(() => document.querySelector('#md-main')?.textContent?.includes('soul/skills/nested/deep/note.md'));
  await page.screenshot({ path: resolve(output, 'desktop-files.png') });
  checks.push('rail_files_context_and_nested_tree');

  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  const systemViews = await page.locator('.settings-system-link').evaluateAll(nodes => nodes.map(node => node.dataset.view));
  assert.deepEqual(systemViews, ['anatomy', 'plans', 'wakes', 'journal', 'learn', 'now']);
  const settingsGeometry = await page.evaluate(() => {
    const settings = document.querySelector('.settings');
    const tabs = document.querySelector('.settings-tabs')?.getBoundingClientRect();
    const nav = document.querySelector('.settings-nav')?.getBoundingClientRect();
    const body = document.querySelector('.settings-body');
    return {
      columns: getComputedStyle(settings).gridTemplateColumns,
      tabsX: tabs?.x, navX: nav?.x, tabsBottom: tabs?.bottom, navTop: nav?.top,
      control: body.querySelector('.field-input')?.getBoundingClientRect().height,
      bodyDisplay: getComputedStyle(body).display,
    };
  });
  assert.ok(settingsGeometry.columns.startsWith('148px'), settingsGeometry.columns);
  assert.equal(settingsGeometry.tabsX, settingsGeometry.navX);
  assert.ok(settingsGeometry.tabsBottom <= settingsGeometry.navTop);
  assert.ok(settingsGeometry.control <= 33, `desktop control is not compact: ${settingsGeometry.control}`);
  assert.notEqual(settingsGeometry.bodyDisplay, 'none');
  await page.screenshot({ path: resolve(output, 'desktop-settings.png') });
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
  assert.equal(await page.locator('#app').evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(32, 30, 27)');
  await page.screenshot({ path: resolve(output, 'desktop-settings-dark.png') });
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
  checks.push('settings_reference_columns_density_and_dark');
  await page.locator('.settings-system-link[data-view="anatomy"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'anatomy');
  await page.screenshot({ path: resolve(output, 'desktop-settings-system.png') });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.equal(await page.locator('.mobile-nav,.claude-quick-dock,.composer-action-feed').count(), 0);
  assert.equal(await page.locator('#rail').evaluate(node => node.getBoundingClientRect().width), 62);
  assert.equal(await page.locator('#rail-bottom .rail-item > span').first().isVisible(), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  await page.locator('#panel .model-preview-thinking').waitFor({ state: 'attached' });
  assert.equal(await page.locator('[data-stop-turn]').isVisible(), true);
  assert.equal(await page.locator('#head').evaluate(node => node.getBoundingClientRect().height), 52);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-chat.png') });
  checks.push('mobile_icon_rail_and_reference_composer');

  await page.locator('#toggle-rail').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-navigation')), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('rail-collapsed')), true);
  assert.equal(await page.locator('#rail').evaluate(node => node.getBoundingClientRect().width), 62);
  await page.locator('#toggle-rail').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('rail-collapsed')), false);
  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'settings');
  assert.equal(await page.locator('.settings').evaluate(node => node.classList.contains('settings-detail')), false);
  assert.equal(await page.locator('.settings-tabs').evaluate(node => getComputedStyle(node).flexDirection), 'row');
  assert.equal(await page.locator('.settings-nav').evaluate(node => getComputedStyle(node).flexDirection), 'row');
  assert.equal(await page.locator('.settings-side').isVisible(), true);
  assert.equal(await page.locator('.settings-body').isVisible(), true);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-settings.png') });
  await page.locator('.settings-tab').nth(1).click();
  assert.equal(await page.locator('.settings').evaluate(node => node.classList.contains('settings-detail')), false);
  assert.equal(await page.locator('.settings-side').isVisible(), true);
  assert.equal(await page.locator('.settings-body').isVisible(), true);
  await page.screenshot({ path: resolve(output, 'mobile-settings-detail.png') });
  const draftInput = page.locator('.settings-body input:visible').first();
  if (await draftInput.count()) {
    const originalValue = await draftInput.inputValue();
    await draftInput.fill('Черновик не должен потеряться');
    await page.locator('#rail-bottom [data-view="files"]').click();
    await page.locator('#rail-bottom [data-view="settings"]').click();
    assert.equal(await draftInput.inputValue(), 'Черновик не должен потеряться');
    await draftInput.fill(originalValue);
  }
  checks.push('mobile_settings_horizontal_index_and_dirty_draft');

  await page.locator('#rail-bottom [data-view="files"]').click();
  await page.locator('.file-tree-root').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  // Return to chat through the visible room icon, exactly as in the reference rail.
  await page.locator('.room-select').first().click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  await page.locator('#toggle-panel').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-activity')), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), false);
  assert.equal(await page.locator('#panel').evaluate(node => getComputedStyle(node).position), 'fixed');
  assert.equal(await page.locator('#panel').evaluate(node => node.getBoundingClientRect().width), 340);
  assert.equal(await page.locator('.turns-close').isVisible(), true);
  await page.screenshot({ path: resolve(output, 'mobile-activity.png') });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  await page.locator('#toggle-panel').click();
  await page.locator('.turns-close').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  assert.ok(await page.locator('.msg.agent').count() > 0);
  checks.push('mobile_files_overlay_execution_escape_and_close');

  for (const width of [375, 768, 1024, 1440]) {
    await page.setViewportSize({ width, height: width < 761 ? 812 : 900 });
    await page.goto(url);
    await page.locator('#room-add.new-chat').waitFor();
    await assertNoOverflow(page);
    assert.equal(await page.locator('.mobile-nav').count(), 0);
    assert.ok(await page.locator('#head').evaluate(node => node.getBoundingClientRect().height === 52));
    if (width <= 1180) assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
    if (width === 375) await page.screenshot({ path: resolve(output, 'mobile-375.png') });
    if (width === 1440) await page.screenshot({ path: resolve(output, 'desktop-1440.png') });
  }
  checks.push('widths_375_768_1024_1440_no_overflow');
  assert.deepEqual(errors, []);
  await context.close();
  await writeFile(resolve(output, 'PASS.json'), JSON.stringify({ ok: true, checks, errors }, null, 2));
  console.log(JSON.stringify({ ok: true, checks }));
} finally {
  await browser.close();
  await close();
}
