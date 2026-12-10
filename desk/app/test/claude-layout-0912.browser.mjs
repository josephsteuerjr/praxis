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
let previewText = 'Сопоставляю структуру проекта и следующий безопасный шаг.';
let failTree = true;
let manyRooms = false;
let emptyRuns = false;
let idleHistory = false;
let sentText = '';
let cancelId = '';
extendFixture(undefined, async path => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/config.js') return { type: 'text/javascript', bytes: '' };
}, async (path, method, body) => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/api/md-tree' && failTree) {
    failTree = false;
    throw Object.assign(Error('Synthetic first-read failure'), { status: 503 });
  }
  if (p === '/__fixture/preview') { previewText = body.text; return { ok: true }; }
  if (p === '/__fixture/rooms') { manyRooms = true; return { ok: true }; }
  if (p === '/__fixture/empty') { emptyRuns = true; return { ok: true }; }
  if (p === '/__fixture/idle') { idleHistory = true; return { ok: true }; }
  if (p === '/api/say') sentText = String(body.text || '');
  if (p === '/api/chats' && manyRooms) return [
    { peer_id: 'window', title: 'Hélène', kind: 'window', messages: 1, mtime_ns: 1 },
    { peer_id: 'alpha', title: 'Alpha', kind: 'telegram', messages: 1, mtime_ns: 2 },
    { peer_id: 'beta', title: 'Beta', kind: 'telegram', messages: 1, mtime_ns: 3 },
  ];
  if (p === '/api/self-review') return { running: 1, queued: 0 };
  if (p === '/api/mode') return {
    name: 'sandbox', title: 'Песочница', text: 'Synthetic sandbox', sandbox: true, source: 'fixture', notes: [],
    service_here: true, service_installed: false, session0: false, firewall_set: true, choices: [],
  };
  if (p === '/api/anatomy') return {
    agent_name: 'Hélène', written_at: new Date().toISOString(), model: { model: 'fixture', framework: 'fixture' },
    transports: ['window'], sandbox: { enabled: true, container: false, reason: 'fixture', hands: [] },
    computer: { enabled: false, scopes: [] }, tools: [], skills_index: '', knobs: {},
  };
  if (p === '/api/supervisor') return {
    kind: '', alive: false, beat_age: null, started_utc: '', in_container: false,
    children: [], targets: [], receipt: null, pending: null,
    control: { available: false, why: 'Synthetic supervision is unavailable' },
  };
  if (['/api/frame-stats', '/api/spend', '/api/retention', '/api/memory-fold/window'].includes(p)) {
    throw Object.assign(Error('Optional synthetic view is unavailable'), { status: 503 });
  }
  if (p.startsWith('/api/run/') && p.endsWith('/cancel')) cancelId = decodeURIComponent(p.split('/')[3]);
  if (p === '/api/forge/tasks') return { active: [], recent: [], next_cursor: null };
  if (p === '/api/phone/activity') return { reviewers: [], recent_reviewers: [] };
  if (p === '/api/chat-turns/window' && emptyRuns) return [];
  if (p === '/api/chat-turns/window') {
    const rows = [
      { run_id: 'run-older', kind: 'chat_turn', ts: Date.now() / 1000 - 7200, in: 'Older request', out: 'Older answer' },
      { run_id: 'run-old', kind: 'chat_turn', ts: Date.now() / 1000 - 3600, in: 'Previous request', out: 'Previous answer' },
    ];
    if (!idleHistory) rows.push({ run_id: detailRun, kind: 'chat_turn', ts: Date.now() / 1000, in: 'Read files', out: '' });
    return rows;
  }
  if (p.startsWith('/api/run/') && !p.endsWith('/cancel')) return {
    id: detailRun,
    manifest: { status: 'running', chat_id: 'window', created_at: new Date().toISOString() },
    origin: { text: 'Read files' },
    iterations: [{ call_id: 'it1', status: 'completed', ms: 1200, tools: [{
      call_id: 'tool1', tool: 'read_file', args: { path: 'soul/SOUL.md' }, result: { head: '{}' },
      at: '2026-12-09T12:00:00Z', finished_at: '2026-12-09T12:00:01Z',
    }] }, {
      call_id: 'it2', status: 'running', preview: {
        thinking: previewText,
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
  if (p === '/api/md') return { text: '# Note', mtime_ns: '1', readonly: false };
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
const assertAtBottom = async page => {
  await page.locator('#view .msg').first().waitFor();
  await page.waitForFunction(() => {
    const view = document.querySelector('#view');
    return Math.abs(view.scrollHeight - view.scrollTop - view.clientHeight) < 3;
  });
};
const tokenContrast = async (page, foreground, background) => page.evaluate(([fg, bg]) => {
  const style = getComputedStyle(document.querySelector('#app'));
  const rgb = value => (value.trim().match(/^#([0-9a-f]{6})$/i)?.[1] || '').match(/.{2}/g).map(part => parseInt(part, 16) / 255);
  const luminance = value => rgb(value).map(channel => channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4)
    .reduce((sum, channel, i) => sum + channel * [0.2126, 0.7152, 0.0722][i], 0);
  const a = luminance(style.getPropertyValue(fg)), b = luminance(style.getPropertyValue(bg));
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}, [foreground, background]);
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
  await assertAtBottom(page);
  assert.equal(await page.locator('#view').evaluate(node => getComputedStyle(node).scrollBehavior), 'auto');
  assert.equal(await page.locator('#rail-bottom .rail-item').count(), 1);
  assert.equal(await page.locator('.top-tools .rail-item').count(), 3);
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
  assert.equal(await page.locator('#panel .turn[data-run="run-detail"]').count(), 1);
  assert.equal(await page.locator('#panel .turn[data-run="run-old"]').count(), 0);
  assert.equal(await page.locator('#panel .turn[data-run="run-older"]').count(), 0);
  assert.equal(await page.locator('#panel .turns-n').textContent(), '1');
  assert.equal(await page.locator('#panel .turn-head').isVisible(), false);
  assert.equal(await page.locator('#panel .st-origin').count(), 0);
  assert.equal(await page.locator('#panel .turns-context').isVisible(), false);
  assert.equal(await page.locator('#panel .turn-full').count(), 0);
  assert.equal(await page.locator('#panel .tool-row').count(), 1);
  assert.equal(await page.locator('.composer-activity').isVisible(), true);
  assert.equal(await page.locator('.composer-activity').textContent(), 'Думает...');
  assert.equal(await page.locator('.composer-foot').count(), 1);
  assert.equal(await page.locator('.composer-tools #attach').count(), 1);
  assert.equal(await page.locator('.composer-box #attach-input').count(), 1);
  assert.equal(await page.getByText('Сбросить задачу', { exact: true }).count(), 0);
  const stop = page.locator('[data-stop-turn]');
  assert.equal(await stop.isVisible(), true);
  assert.equal(await stop.textContent(), 'Стоп');
  assert.equal(await stop.evaluate(node => getComputedStyle(node).fontSize), '0px');
  assert.equal(await stop.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(217, 119, 87)');
  assert.equal(await stop.evaluate(node => getComputedStyle(node, '::before').width), '9px');
  const stopGeometry = await stop.boundingBox();
  assert.equal(stopGeometry.width, 30);
  assert.equal(stopGeometry.height, 30);
  assert.equal(await page.locator('#send').isVisible(), false);
  await page.locator('#say').fill('Черновик вместо остановки');
  assert.equal(await stop.isVisible(), false);
  assert.equal(await page.locator('#send').isVisible(), true);
  const sendGeometry = await page.locator('#send').boundingBox();
  assert.ok(Math.abs(stopGeometry.x + stopGeometry.width - sendGeometry.x - sendGeometry.width) < 1,
    `Stop must replace Send at the same right edge: ${JSON.stringify({ stopGeometry, sendGeometry })}`);
  assert.ok(Math.abs(stopGeometry.y + stopGeometry.height / 2 - sendGeometry.y - sendGeometry.height / 2) < 1,
    `Stop must replace Send at the same vertical center: ${JSON.stringify({ stopGeometry, sendGeometry })}`);
  await page.locator('#send').click();
  await page.waitForFunction(() => document.activeElement?.id === 'say');
  assert.equal(sentText, 'Черновик вместо остановки');
  assert.equal(await page.locator('#say').inputValue(), '');
  assert.equal(await stop.isVisible(), true);
  assert.equal(await page.locator('#send').isVisible(), false);
  checks.push('send_returns_focus_when_stop_replaces_it');
  const thinking = page.locator('#panel .model-preview-thinking');
  await thinking.locator('summary').click();
  assert.equal(await thinking.locator('pre').isVisible(), true);
  assert.match(await thinking.locator('pre').textContent(), /структуру проекта/);
  await fetch(`${url}/__fixture/preview`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: 'Новая порция живого мышления сохраняет раскрытие.' }),
  });
  await page.waitForFunction(() => document.querySelector('#panel .model-preview-thinking pre')?.textContent?.includes('Новая порция'));
  assert.equal(await thinking.evaluate(node => node.open), true);
  assert.equal(await thinking.locator('pre').isVisible(), true);
  await thinking.locator('summary').click();
  assert.equal(await page.locator('.top-tools [data-view="files"]').getAttribute('aria-label'), 'Файлы');
  await page.waitForTimeout(100);
  assert.equal(await page.locator('#review-activity').isVisible(), false);
  await assertNoOverflow(page);
  checks.push('desktop_exact_shell_composer_and_execution');
  await page.screenshot({ path: resolve(output, 'desktop-chat.png') });

  await page.locator('#panel .tool-row .st-toggle').first().waitFor();
  assert.equal(await page.locator('#panel .tool-row .st-label').first().textContent(), 'Чтение файла');
  const rowY = await page.locator('#panel .tool-row').first().evaluate(node => ({
    target: node.querySelector('.st-what')?.getBoundingClientRect().y,
    duration: node.querySelector('.st-duration')?.getBoundingClientRect().y,
  }));
  assert.ok(Math.abs((rowY.target || 0) - (rowY.duration || 0)) < 2);
  await page.locator('#panel .tool-row .st-toggle').first().click();
  await page.locator('#panel .tool-row .st-detail').first().waitFor();
  const traceTabs = page.locator('#panel .tool-row .st-detail [role="tab"]');
  assert.equal(await traceTabs.count(), 5);
  for (let i = 0; i < 5; i++) {
    await traceTabs.nth(i).click();
    assert.equal(await traceTabs.nth(i).getAttribute('aria-selected'), 'true');
    assert.ok((await page.locator('#panel .tool-row .st-detail [role="tabpanel"]:visible').textContent()).length > 0);
  }
  await page.waitForTimeout(450);
  await page.screenshot({ path: resolve(output, 'desktop-run.png') });
  checks.push('reference_tool_row_and_full_trace');

  await stop.click();
  await page.waitForFunction(() => document.querySelector('.turn-receipt')?.textContent?.includes('Ход остановлен'));
  assert.equal(cancelId, detailRun);
  await fetch(`${url}/__fixture/set`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ busy: true }),
  });
  checks.push('stop_posts_exact_run_and_shows_receipt');

  await page.evaluate(() => {
    const view = document.querySelector('#view');
    view.scrollTop = 0;
    view.dispatchEvent(new Event('scroll', { passive: true }));
  });
  await page.waitForTimeout(150);
  await page.locator('.top-tools [data-view="frame"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.locator('.room-select').first().click();
  await page.waitForFunction(() => document.querySelector('#main')?.dataset.view === 'talk');
  assert.ok((await page.locator('#view').evaluate(node => node.scrollTop)) < 3, 'chat must restore the owner\'s reading position');
  checks.push('chat_restores_owner_scroll_position');
  await page.evaluate(() => {
    const view = document.querySelector('#view');
    view.scrollTop = view.scrollHeight;
    view.dispatchEvent(new Event('scroll', { passive: true }));
  });
  await assertAtBottom(page);
  await page.locator('.top-tools [data-view="frame"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.locator('.top-tools [data-view="files"]').click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  assert.equal(await page.locator('.top-tools [data-view="files"]').getAttribute('aria-current'), 'page');
  await page.locator('#view .empty button').click();
  await page.locator('.file-tree-root').waitFor();
  checks.push('files_retry_preserves_tree');
  await page.locator('.file-folder > summary').filter({ hasText: 'skills' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'nested' }).click();
  await page.locator('.file-folder > summary').filter({ hasText: 'deep' }).click();
  await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').click();
  assert.equal(await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').getAttribute('aria-current'), 'true');
  await page.waitForFunction(() => document.querySelector('#md-main')?.textContent?.includes('soul/skills/nested/deep/note.md'));
  assert.equal(await page.locator('#md-edit').count(), 0);
  const filesGeometry = await page.locator('#view .split').evaluate(node => ({
    width: node.getBoundingClientRect().width,
    list: node.querySelector('.list').getBoundingClientRect().width,
    main: node.querySelector('#md-main').getBoundingClientRect().width,
    margin: getComputedStyle(node).marginInline,
  }));
  assert.ok(filesGeometry.width > 600, JSON.stringify(filesGeometry));
  assert.ok(filesGeometry.list >= 220 && filesGeometry.main > 300, JSON.stringify(filesGeometry));
  assert.equal(filesGeometry.margin, '0px');
  await page.screenshot({ path: resolve(output, 'desktop-files.png') });
  await page.locator('.room-select').first().click();
  await assertAtBottom(page);
  await page.locator('.top-tools [data-view="files"]').click();
  await page.locator('.file-tree-root').waitFor();
  assert.equal(await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').isVisible(), true);
  assert.equal(await page.locator('.file-leaf[data-path="soul/skills/nested/deep/note.md"]').evaluate(node => {
    const folders = [];
    for (let parent = node.parentElement; parent; parent = parent.parentElement) if (parent.matches('.file-folder')) folders.push(parent.open);
    return folders.length === 3 && folders.every(Boolean);
  }), true);
  checks.push('rail_files_context_and_nested_tree');

  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  const systemViews = await page.locator('.settings-system-link').evaluateAll(nodes => nodes.map(node => node.dataset.view));
  assert.deepEqual(systemViews, ['anatomy', 'plans', 'wakes', 'journal', 'learn', 'now']);
  const firstSettingsTab = page.locator('.settings-tab').first();
  await firstSettingsTab.focus();
  await page.keyboard.press('ArrowRight');
  const selectedSettingsTab = page.locator('.settings-tab[aria-selected="true"]');
  assert.equal(await selectedSettingsTab.count(), 1);
  assert.equal(await selectedSettingsTab.getAttribute('tabindex'), '0');
  assert.equal(await firstSettingsTab.getAttribute('tabindex'), '-1');
  const panelId = await selectedSettingsTab.getAttribute('aria-controls');
  assert.ok(panelId);
  assert.equal(await page.locator(`#${panelId}`).getAttribute('role'), 'tabpanel');
  assert.equal(await page.locator('.settings-system-links').count(), 1);
  assert.deepEqual(await page.locator('.settings-system-link').evaluateAll(nodes => nodes.map(node => node.dataset.view)), systemViews);
  checks.push('settings_keyboard_tabs_and_persistent_system_links');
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
  assert.ok(settingsGeometry.columns.startsWith('190px'), settingsGeometry.columns);
  assert.equal(settingsGeometry.tabsX, settingsGeometry.navX);
  assert.ok(settingsGeometry.tabsBottom <= settingsGeometry.navTop);
  assert.ok(settingsGeometry.control <= 33, `desktop control is not compact: ${settingsGeometry.control}`);
  assert.notEqual(settingsGeometry.bodyDisplay, 'none');
  await page.screenshot({ path: resolve(output, 'desktop-settings.png') });
  assert.ok(await tokenContrast(page, '--muted', '--paper') >= 4.5);
  assert.ok(await tokenContrast(page, '--muted', '--surface') >= 4.5);
  assert.ok(await tokenContrast(page, '--ink-3', '--surface-2') >= 4.5);
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
  assert.equal(await page.locator('#app').evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(32, 30, 27)');
  assert.ok(await tokenContrast(page, '--muted', '--surface') >= 4.5);
  await page.screenshot({ path: resolve(output, 'desktop-settings-dark.png') });
  await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
  checks.push('settings_reference_columns_density_and_dark');
  const systemTitles = { anatomy: 'Система', plans: 'Задачи', wakes: 'Пробуждения', journal: 'Журнал', learn: 'Онбординг', now: 'Сейчас' };
  for (const [view, title] of Object.entries(systemTitles)) {
    const selector = view === 'anatomy' ? `.top-tools [data-view="${view}"]` : `.settings-system-link[data-view="${view}"]`;
    await page.locator(selector).click();
    assert.equal(await page.locator('#main').getAttribute('data-view'), view);
    assert.equal(await page.locator('#head-title').textContent(), title);
    if (view === 'anatomy') {
      await page.waitForTimeout(600);
      const failure = page.locator('#view .page .fail').filter({ hasText: 'Не получилось' });
      if (await failure.count()) {
        await failure.locator('summary').click();
        assert.fail(await failure.textContent());
      }
      await page.locator('#supervisor-box').waitFor({ timeout: 5000 });
      await page.screenshot({ path: resolve(output, 'desktop-settings-system.png') });
    }
    await page.locator('#rail-bottom [data-view="settings"]').click();
    await page.locator('.settings-system-links').waitFor();
  }
  await page.keyboard.press('Control+2');
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  await page.keyboard.press('Control+3');
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'frame');
  await page.keyboard.press('Control+4');
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'anatomy');
  checks.push('system_view_titles_and_advertised_shortcuts');

  await fetch(`${url}/__fixture/set`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ busy: true }),
  });
  await fetch(`${url}/__fixture/rooms`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(url);
  await page.locator('#room-add.new-chat').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.equal(await page.locator('.mobile-nav,.claude-quick-dock,.composer-action-feed').count(), 0);
  assert.equal(await page.locator('#rail').evaluate(node => node.getBoundingClientRect().width), 62);
  assert.equal(await page.locator('#rail-bottom .rail-item > span').first().isVisible(), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  assert.equal(await page.locator('#panel').evaluate(node => node.inert), true);
  assert.equal(await page.locator('.top-tools [data-view="anatomy"]').getAttribute('aria-label'), 'Система');
  assert.equal(await page.locator('.top-tools [data-view="files"]').getAttribute('aria-label'), 'Файлы');
  assert.equal(await page.locator('.top-tools [data-view="frame"]').getAttribute('aria-label'), 'Контекст');
  assert.equal(await page.locator('#rail-bottom [data-view="settings"]').getAttribute('aria-label'), 'Настройки');
  const roomNames = await page.locator('.room-select').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label')));
  assert.ok(roomNames.includes('Alpha') && roomNames.includes('Beta'), JSON.stringify(roomNames));
  const roomInitials = await page.locator('.room-select .room-initial:visible').allTextContents();
  assert.ok(roomInitials.includes('AL') && roomInitials.includes('BE'), JSON.stringify(roomInitials));
  await page.locator('#panel .model-preview-thinking').waitFor({ state: 'attached', timeout: 5000 })
    .catch(async error => { throw new Error(`${await page.locator('#panel').textContent()}\n${error}`); });
  assert.equal(await page.locator('[data-stop-turn]').isVisible(), true);
  assert.equal(await page.locator('#head').evaluate(node => node.getBoundingClientRect().height), 52);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-chat.png') });
  checks.push('mobile_icon_rail_and_reference_composer');

  await page.locator('#toggle-rail').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-navigation')), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('rail-collapsed')), true);
  assert.equal(await page.locator('#rail').evaluate(node => node.inert), true);
  assert.equal(await page.locator('#rail').evaluate(node => node.getBoundingClientRect().width), 62);
  await page.locator('#toggle-rail').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('rail-collapsed')), false);
  assert.equal(await page.locator('#rail').evaluate(node => node.inert), false);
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
  assert.equal(await draftInput.count(), 1);
  const originalValue = await draftInput.inputValue();
  await draftInput.fill('Черновик не должен потеряться');
  await page.locator('.top-tools [data-view="files"]').click();
  await page.locator('#rail-bottom [data-view="settings"]').click();
  assert.equal(await draftInput.inputValue(), 'Черновик не должен потеряться');
  await draftInput.fill(originalValue);
  assert.equal(await page.locator('.settings-system-links').count(), 1);
  checks.push('mobile_settings_horizontal_index_and_dirty_draft');

  await page.locator('.top-tools [data-view="files"]').click();
  await page.locator('.file-tree-root').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  // Return to chat through the visible room icon, exactly as in the reference rail.
  await page.locator('.room-select').first().click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  await page.locator('#toggle-panel').focus();
  await page.keyboard.press('Enter');
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-activity')), false);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), false);
  assert.equal(await page.locator('#panel').evaluate(node => node.inert), false);
  assert.equal(await page.locator('#panel').evaluate(node => getComputedStyle(node).position), 'fixed');
  assert.equal(await page.locator('#panel').evaluate(node => node.getBoundingClientRect().width), 340);
  assert.equal(await page.locator('.turns-close').isVisible(), true);
  assert.equal(await page.evaluate(() => document.querySelector('#panel').contains(document.activeElement)), true);
  assert.equal(await page.locator('#view').evaluate(node => node.inert), true);
  assert.equal(await page.locator('#composer').evaluate(node => node.inert), true);
  await page.screenshot({ path: resolve(output, 'mobile-activity.png') });
  await page.keyboard.press('Escape');
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  assert.equal(await page.locator('#panel').evaluate(node => node.inert), true);
  assert.equal(await page.locator('#view').evaluate(node => node.inert), false);
  assert.equal(await page.locator('#composer').evaluate(node => node.inert), false);
  await page.locator('#toggle-panel').click();
  await page.locator('.turns-close').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  assert.equal(await page.locator('#panel').evaluate(node => node.inert), true);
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
    await page.locator('.top-tools [data-view="files"]').click();
    await page.locator('.file-tree-root').waitFor();
    await assertNoOverflow(page);
    await page.locator('#rail-bottom [data-view="settings"]').click();
    await page.locator('.settings-system-links').waitFor();
    await assertNoOverflow(page);
  }
  checks.push('widths_375_768_1024_1440_no_overflow');
  const localized = { en: [['System', 'Files', 'Context'], ['Settings']], fr: [['Système', 'Fichiers', 'Contexte'], ['Réglages']], zh: [['系统', '文件', '上下文'], ['设置']] };
  for (const [lang, labels] of Object.entries(localized)) {
    await page.evaluate(value => localStorage.setItem('helene.ui-language', value), lang);
    await page.reload();
    await page.locator('#room-add.new-chat').waitFor();
    assert.deepEqual(await page.locator('.top-tools .rail-item').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label'))), labels[0]);
    assert.deepEqual(await page.locator('#rail-bottom .rail-item').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label'))), labels[1]);
    await page.locator('.top-tools [data-view="files"]').click();
    await page.locator('.file-tree-root').waitFor();
    await assertNoOverflow(page);
    await page.locator('#rail-bottom [data-view="settings"]').click();
    await page.locator('.settings-system-links').waitFor();
    await assertNoOverflow(page);
  }
  await page.evaluate(() => localStorage.setItem('helene.ui-language', 'ru'));
  checks.push('en_fr_zh_accessible_labels_and_layout');
  await fetch(`${url}/__fixture/set`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ busy: false }),
  });
  await fetch(`${url}/__fixture/idle`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  await page.reload();
  await assertAtBottom(page);
  if (await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed'))) await page.locator('#toggle-panel').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), false);
  await page.waitForTimeout(400);
  await page.locator('.turns-empty').waitFor();
  assert.equal(await page.locator('#panel .turn').count(), 0);
  assert.equal(await page.locator('#panel .turn[data-run="run-detail"]').count(), 0);
  assert.equal(await page.locator('#panel .turn[data-run="run-old"]').count(), 0);
  assert.equal(await page.locator('#panel .turn[data-run="run-older"]').count(), 0);
  assert.equal(await page.locator('#panel .turns-n').textContent(), '');
  assert.match(await page.locator('.turns-empty').textContent(), /Нет активного хода/);
  await page.screenshot({ path: resolve(output, 'desktop-idle-execution.png') });
  checks.push('idle_execution_does_not_resurrect_history');
  await fetch(`${url}/__fixture/empty`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  await page.reload();
  await assertAtBottom(page);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), false);
  await page.locator('.turns-empty').waitFor();
  assert.match(await page.locator('.turns-empty').textContent(), /Нет активного хода/);
  assert.match(await page.locator('.turns-empty').textContent(), /Вызовы инструментов появятся здесь/);
  await page.screenshot({ path: resolve(output, 'desktop-empty-execution.png') });
  checks.push('empty_execution_names_the_next_tool_call');
  assert.deepEqual(errors, []);
  await context.close();
  await writeFile(resolve(output, 'PASS.json'), JSON.stringify({ ok: true, checks, errors }, null, 2));
  console.log(JSON.stringify({ ok: true, checks }));
} finally {
  await browser.close();
  await close();
}
