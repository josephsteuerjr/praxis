// Build desk/app first. Verifies the actual ClaudeXor shell on desktop and phone.
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { ready, close, extendFixture } from '../fixtures/ui-session-server.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const output = resolve(process.argv[2] || 'claude-layout-evidence');
await mkdir(output, { recursive: true });
const url = await ready;
const detailRun = 'run-20261210T120000Z-0a1b2c3d';
const historicalRun = 'run-20261210T110000Z-0a1b2c3e';
const fullResult = JSON.stringify({ text: 'z'.repeat(5000), tail: '<script>exact</script>' });
let editing = '';
let replyLinked = false;
let failTree = true;
let manyRooms = false;
let sentText = '';
let cancelId = '';
extendFixture(undefined, async path => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/config.js') return { type: 'text/javascript', bytes: '' };
}, async (path, method, body) => {
  const p = new URL(path, 'http://fixture').pathname;
  if (p === '/api/md-tree' && new URL(path, 'http://fixture').searchParams.get('scope') === 'skills') return [{
    group: 'Skills', root: 'soul/skills', total: 2, files: [
      { path: 'soul/skills/INDEX.md', name: 'INDEX.md', mtime: 1 },
      { path: 'soul/skills/nested/guide.md', name: 'nested/guide.md', mtime: 2 },
    ],
  }];
  if (p === '/api/md-tree' && failTree) {
    failTree = false;
    throw Object.assign(Error('Synthetic first-read failure'), { status: 503 });
  }
  if (p === '/__fixture/rooms') { manyRooms = true; return { ok: true }; }
  if (p === '/__fixture/edit') { editing = body.phase; return { ok: true }; }
  if (p === '/__fixture/link') { replyLinked = true; return { ok: true }; }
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
  if (p === '/api/forge/live') return { workers: [] };
  if (p === '/api/forge/tasks') return { active: [], recent: [], next_cursor: null };
  if (p === '/api/phone/activity') return { reviewers: [], recent_reviewers: [] };
  if (p === '/api/shadow') return ['window', 'alpha', 'beta'].map(peer => ({ stream: 'dm-' + peer, captures: 1 }));
  if (/^\/api\/shadow\/dm-[a-z]+\/captures$/.test(p)) return ['20261210T120000Z-a.md'];
  if (/^\/api\/shadow\/dm-[a-z]+\/capture$/.test(p)) return { text: '# Capture ' + p.split('/')[3] };
  if (p === '/api/chat/alpha' || p === '/api/chat/beta') return [{ outgoing: false, text: p.split('/').at(-1), timestamp: new Date().toISOString() }];
  if (p === '/api/chat/window' && replyLinked) return [{
    outgoing: true, text: 'Сохранённый ответ', timestamp: new Date().toISOString(),
    delivery_key: `telegram-outbox:${historicalRun}:tool:reply`,
  }];
  if (p.endsWith('/result/result-fixture')) return { text: fullResult, complete: true };
  if (p === `/api/run/${historicalRun}`) return { id: historicalRun, manifest: { status: 'done' }, iterations: [
    { call_id: 'past-empty', status: 'completed', model: 'No visible output' },
    { call_id: 'past', model: 'Historical model', text: 'Saved reply' },
    { call_id: 'past-interrupted', status: 'running', preview: { thinking: 'Stale preview' } },
  ] };
  if (p === `/api/run/${detailRun}`) return {
    id: detailRun,
    manifest: { status: 'running', chat_id: 'window', created_at: new Date().toISOString() },
    iterations: [{ call_id: 'it1', status: 'completed', ms: 1200, tools: [{
      call_id: 'tool1', tool: 'edit', args: { path: 'soul/абвгд.md', edits: ['<img onerror=alert(1)>'] },
      result: editing === 'tool' ? null : { head: 'short preview', truncated: true, result_id: 'result-fixture' },
      outcome: editing === 'model' ? 'confirmed' : undefined,
      model_observation: 'Exact observation.',
      status: editing === 'tool' ? 'running' : 'received',
    }] }, {
      call_id: 'it2', status: 'running', preview: { thinking: 'Сопоставляю структуру проекта' },
    }],
  };
  if (p === '/api/md-tree') return [{ group: 'soul', root: 'soul/', total: 4, files: [
    { path: 'soul/SOUL.md', name: 'SOUL.md', mtime: 1 },
    { path: 'soul/skills/write-your-skills.md', name: 'skills/write-your-skills.md', mtime: 2 },
    { path: 'soul/archive/SOUL_v1.md', name: 'archive/SOUL_v1.md', mtime: 3 },
    { path: 'soul/skills/nested/deep/note.md', name: 'skills/nested/deep/note.md', mtime: 4 },
  ] }];
  if (p === '/api/md') {
    const pathName = new URL(path, 'http://fixture').searchParams.get('path');
    const title = pathName?.endsWith('/INDEX.md') ? 'Skill index' : pathName?.endsWith('/guide.md') ? 'Skill guide' : 'Note';
    return { text: '# ' + title, mtime_ns: '1', readonly: false };
  }
});
await fetch(`${url}/__fixture/set`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ run: detailRun }),
});
const fixture = async (path, body) => fetch(`${url}/__fixture/${path}`, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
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
  assert.equal(await page.locator('.top-tools .rail-item').count(), 4);
  assert.equal(await page.locator('.claude-quick-dock,.mobile-nav,.mobile-back,.composer-action-feed').count(), 0);
  assert.equal(await page.locator('#head #toggle-rail').count(), 1);
  assert.equal(await page.locator('#head #toggle-panel').count(), 1);
  assert.equal(await page.locator('#app').evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(248, 247, 244)');
  const geometry = await page.evaluate(() => ({
    rail: document.querySelector('#rail').getBoundingClientRect().width,
    panel: document.querySelector('#panel').getBoundingClientRect().width,
    head: document.querySelector('#head').getBoundingClientRect().height,
    panelHead: document.querySelector('.inspector-head').getBoundingClientRect().height,
    panelTitle: document.querySelector('.inspector-head h2').textContent,
    resizers: document.querySelectorAll('.panel-resize').length,
  }));
  assert.equal(geometry.rail, 236);
  assert.equal(geometry.panel, 340);
  assert.equal(geometry.head, 52);
  assert.equal(geometry.panelHead, 52);
  assert.equal(geometry.panelTitle, 'Выполнение');
  assert.equal(geometry.resizers, 1);
  const activity = page.locator('.turn-activity > summary');
  const steps = page.locator('#panel .activity-steps-raw > details');
  await steps.first().waitFor();
  assert.equal(await steps.count(), 1);
  assert.equal(await page.locator('#panel .turn,.turns-n,.st-duration,.tool-trace').count(), 0);
  assert.equal(await page.locator('#composer .composer-activity,.composer-foot').count(), 0);
  assert.deepEqual(await page.locator('.composer-box > :is(#attach,#say,#mic,#send)').evaluateAll(nodes => nodes.map(n => n.id)), ['attach', 'say', 'mic', 'send']);
  assert.equal(await page.locator('.composer-box').evaluate(node => getComputedStyle(node).borderRadius), '22px');
  assert.equal(await activity.textContent(), 'Думает');
  assert.equal(await activity.evaluate(node => node.parentElement.previousElementSibling.matches('.msg')), true);
  assert.ok(await activity.evaluate(node => {
    const bounds = node.getBoundingClientRect();
    const feed = node.closest('.feed').getBoundingClientRect();
    return Math.abs(bounds.left - feed.left) < 1;
  }));
  await activity.click();
  const inlineLabels = await page.locator('.turn-activity[open] .activity-steps > div').allTextContents();
  assert.deepEqual(inlineLabels, await steps.locator('summary').allTextContents());
  await fixture('edit', { phase: 'tool' });
  await fixture('set', { phase: 'tool', activityTool: 'edit' });
  await page.waitForFunction(() => document.querySelector('.turn-activity > summary')?.textContent === 'Редактирование soul/абвгд.md');
  await fixture('edit', { phase: 'model' });
  await fixture('set', { phase: 'model' });
  await page.waitForFunction(() => document.querySelector('.turn-activity > summary')?.textContent === 'Отредактирован soul/абвгд.md, думает');
  await page.screenshot({ path: resolve(output, 'desktop-chat.png') });
  const stop = page.locator('[data-stop-turn]');
  assert.equal(await stop.isVisible(), true);
  assert.equal(await stop.textContent(), 'Стоп');
  assert.equal(await stop.evaluate(node => getComputedStyle(node).fontSize), '0px');
  assert.equal(await stop.evaluate(node => getComputedStyle(node).backgroundColor), 'rgb(217, 119, 87)');
  assert.equal(await stop.evaluate(node => getComputedStyle(node, '::before').width), '10px');
  await stop.screenshot({ path: resolve(output, 'desktop-stop.png') });
  const stopGeometry = await stop.boundingBox();
  assert.equal(stopGeometry.width, 32);
  assert.equal(stopGeometry.height, 32);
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
  const tool = steps.first();
  const summary = tool.locator('summary');
  assert.deepEqual(await summary.evaluate(node => {
    const style = getComputedStyle(node);
    return [style.display, style.listStyleType];
  }), ['block', 'none']);
  await summary.press('Enter');
  await page.waitForFunction(() => document.querySelector('.activity-steps-raw details[open] pre')?.textContent?.includes('<script>exact</script>'));
  const payload = JSON.parse(await tool.locator('pre').textContent());
  assert.equal(payload.result.full, fullResult);
  assert.equal(payload.model_observation, 'Exact observation.');
  assert.deepEqual(payload.args.edits, ['<img onerror=alert(1)>']);
  assert.equal(await tool.locator('pre').evaluate(node => getComputedStyle(node).backgroundColor), 'rgba(0, 0, 0, 0)');
  assert.equal(await tool.locator('img,script').count(), 0);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'desktop-run.png') });
  await tool.locator('summary').click();
  checks.push('inline_status_and_shared_steps_with_unstyled_full_json');

  await stop.click();
  await page.waitForFunction(() => document.querySelector('.turn-receipt')?.textContent?.includes('Ход остановлен'));
  assert.equal(cancelId, detailRun);
  await fixture('set', { busy: false });
  await page.waitForFunction(() => document.querySelector('.turn-activity > summary')?.textContent === 'Выполнение');
  assert.doesNotMatch(await page.locator('.turn-activity').textContent(), /думает/i);
  assert.doesNotMatch(await page.locator('#panel .activity-steps-raw').textContent(), /думает/i);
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
  const frameButton = page.locator('.top-tools [data-view="frame"]');
  const skillsButton = page.locator('.top-tools [data-view="skills"]');
  const back = page.locator('.tool-back');
  const chatMenu = page.locator('#toggle-rail');
  const filesButton = page.locator('.top-tools [data-view="files"]');
  await frameButton.click();
  await page.locator('#view #frame-out').getByText('Capture dm-window').waitFor();
  assert.equal(await page.locator('#head-title').textContent(), 'Кадр');
  assert.equal(await page.locator('#panel').isVisible(), false);
  await back.click();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.ok((await page.locator('#view').evaluate(node => node.scrollTop)) < 3);
  await filesButton.click();
  assert.equal(await filesButton.getAttribute('aria-pressed'), 'true');
  await page.locator('#panel .fail [data-fail-retry]').click();
  const tree = page.locator('#panel .file-tree-root');
  await tree.waitFor();
  for (const name of ['skills', 'nested', 'deep']) await tree.locator('.file-folder > summary').filter({ hasText: name }).click();
  const leaf = tree.locator('[data-path="soul/skills/nested/deep/note.md"]');
  await leaf.click();
  await page.locator('#panel #md-main').getByRole('heading', { name: 'Note' }).waitFor();
  assert.equal(await page.locator('#panel .md-editor:visible').count(), 0);
  await page.screenshot({ path: resolve(output, 'desktop-file-preview.png') });
  await page.locator('#panel .side-file-back').click();
  assert.equal(await leaf.isVisible(), true);
  await page.screenshot({ path: resolve(output, 'desktop-files.png') });
  await page.locator('#panel .turns-close').click();
  await fixture('rooms', {});
  await fixture('set', { room: 'window' });
  await page.locator('.room-select[aria-label="Alpha"]').click();
  await frameButton.click();
  await page.locator('#view #frame-out').getByText('Capture dm-alpha').waitFor();
  await page.locator('#view [data-stream="dm-beta"]').click();
  await page.locator('#view #frame-out').getByText('Capture dm-beta').waitFor();
  await page.screenshot({ path: resolve(output, 'desktop-frame.png') });
  await skillsButton.click();
  await page.locator('#view #md-main').getByRole('heading', { name: 'Skill index' }).waitFor();
  assert.equal(await page.locator('#head-title').textContent(), 'Навыки');
  assert.equal(await page.locator('#view [data-path="soul/SOUL.md"]').count(), 0);
  await page.locator('#view .file-folder > summary').filter({ hasText: 'nested' }).click();
  await page.locator('#view [data-path="soul/skills/nested/guide.md"]').click();
  await page.locator('#view #md-main').getByRole('heading', { name: 'Skill guide' }).waitFor();
  await page.screenshot({ path: resolve(output, 'desktop-skills.png') });
  await back.click();
  assert.equal(await page.locator('#head-title').textContent(), 'Alpha');
  assert.equal(await page.locator('.turn-activity').count(), 0);
  await page.locator('.room-select[aria-label="Hélène"]').click();
  checks.push('separate_frame_and_skills_views_keep_the_chat_and_right_file_preview');

  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  const systemViews = await page.locator('.settings-system-link').evaluateAll(nodes => nodes.map(node => node.dataset.view));
  assert.deepEqual(systemViews, ['anatomy', 'wakes', 'journal', 'learn', 'now']);
  assert.equal(await page.locator('#rail-nav [data-view="plans"]').getAttribute('aria-label'), 'Дела');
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
  assert.ok(settingsGeometry.columns.startsWith('185px'), settingsGeometry.columns);
  assert.deepEqual(await page.locator('.settings-tab').allTextContents(), ['Агент', 'Модели', 'Подключения', 'Права и доступ', 'Интерфейс', 'Приложение']);
  await page.locator('.settings-tab[data-group=connections]').click();
  assert.match(await page.locator('.settings-group:not([hidden])').textContent(), /Сеть и прокси/);
  assert.equal(await page.locator('.settings-group:not([hidden])').getByRole('heading', { name: 'Модель', exact: true }).count(), 0);
  await page.locator('.settings-tab[data-group=brain]').click();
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
  const systemTitles = { anatomy: 'Система', plans: 'Дела', wakes: 'Пробуждения', journal: 'Журнал', learn: 'Онбординг', now: 'Сейчас' };
  for (const [view, title] of Object.entries(systemTitles)) {
    if (view !== 'anatomy' && !await page.locator('.settings-system-links').evaluate(node => node.open)) await page.locator('.settings-nav-heading').click();
    const selector = view === 'plans' ? '#rail-nav [data-view=plans]' : view === 'anatomy' ? `.top-tools [data-view="${view}"]` : `.settings-system-link[data-view="${view}"]`;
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
  await page.locator('#room-add.new-chat').waitFor({ state: 'attached' });
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'talk');
  assert.equal(await page.locator('.mobile-nav,.claude-quick-dock,.composer-action-feed').count(), 0);
  assert.equal(await page.locator('#rail').isVisible(), false);
  assert.equal(await page.locator('#rail').evaluate(node => node.inert), true);
  assert.equal(await page.locator('#main').evaluate(node => node.getBoundingClientRect().x), 0);
  assert.equal(await page.locator('#main').evaluate(node => node.getBoundingClientRect().width), 390);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
  assert.equal(await page.locator('#panel').evaluate(node => node.inert), true);
  assert.equal(await frameButton.getAttribute('aria-label'), 'Кадр');
  assert.equal(await skillsButton.getAttribute('aria-label'), 'Навыки');
  assert.equal(await chatMenu.getAttribute('aria-expanded'), 'false');
  await page.locator('#panel .activity-steps-raw > details').first().waitFor({ state: 'attached' });
  assert.equal(await page.locator('[data-stop-turn]').isVisible(), true);
  assert.equal(await page.locator('#head').evaluate(node => node.getBoundingClientRect().height), 52);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-chat.png') });
  await page.locator('[data-stop-turn]').screenshot({ path: resolve(output, 'mobile-stop.png') });
  await chatMenu.click();
  assert.equal(await chatMenu.getAttribute('aria-expanded'), 'true');
  assert.equal(await page.locator('#rail').evaluate(node => node.getBoundingClientRect().width), 390);
  assert.equal(await page.locator('#view').evaluate(node => node.inert), true);
  await page.keyboard.press('Escape');
  assert.equal(await chatMenu.getAttribute('aria-expanded'), 'false');
  assert.equal(await page.locator('#rail').isVisible(), false);
  await chatMenu.click();
  await page.locator('.room-select[aria-label="Alpha"]').click();
  assert.equal(await page.locator('#head-title').textContent(), 'Alpha');
  assert.equal(await page.locator('#rail').isVisible(), false);
  assert.equal(await page.locator('#view').evaluate(node => node.inert), false);
  await frameButton.click();
  await page.locator('#view #frame-out').getByText('Capture dm-alpha').waitFor();
  assert.equal(await page.locator('#head-title').textContent(), 'Кадр');
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-frame.png') });
  await skillsButton.click();
  await page.locator('#view #md-main').getByRole('heading', { name: 'Skill index' }).waitFor();
  assert.equal(await page.locator('#head-title').textContent(), 'Навыки');
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-skills.png') });
  await back.click();
  assert.equal(await page.locator('#head-title').textContent(), 'Alpha');
  assert.equal(await page.locator('#rail').isVisible(), false);
  checks.push('mobile_full_width_chat_and_separate_frame_and_skills');

  await chatMenu.click();
  await page.locator('#rail-bottom [data-view="settings"]').click();
  await page.locator('.settings-system-links').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'settings');
  assert.equal(await page.locator('.settings').evaluate(node => node.classList.contains('settings-detail')), false);
  assert.equal(await page.locator('.settings-tabs').evaluate(node => getComputedStyle(node).flexDirection), 'row');
  assert.equal(await page.locator('.settings-nav').evaluate(node => getComputedStyle(node).flexDirection), 'row');
  assert.equal(await page.locator('.settings-tabs').isVisible(), true);
  assert.equal(await page.locator('.settings-body').isVisible(), true);
  await assertNoOverflow(page);
  await page.screenshot({ path: resolve(output, 'mobile-settings.png') });
  await page.locator('.settings-tab[data-group=brain]').click();
  assert.equal(await page.locator('.settings').evaluate(node => node.classList.contains('settings-detail')), false);
  assert.equal(await page.locator('.settings-tabs').isVisible(), true);
  assert.equal(await page.locator('.settings-body').isVisible(), true);
  await page.screenshot({ path: resolve(output, 'mobile-settings-detail.png') });
  const draftInput = page.locator('.settings-body input:visible').first();
  assert.equal(await draftInput.count(), 1);
  const originalValue = await draftInput.inputValue();
  await draftInput.fill('Черновик не должен потеряться');
  await skillsButton.click();
  await back.click();
  assert.equal(await draftInput.inputValue(), 'Черновик не должен потеряться');
  await filesButton.click();
  await chatMenu.click();
  await page.locator('#rail-bottom [data-view="settings"]').click();
  assert.equal(await draftInput.inputValue(), 'Черновик не должен потеряться');
  await draftInput.fill(originalValue);
  assert.equal(await page.locator('.settings-system-links').count(), 1);
  checks.push('mobile_settings_horizontal_index_and_dirty_draft');

  await page.locator('.top-tools [data-view="files"]').click();
  await page.locator('.file-tree-root').waitFor();
  assert.equal(await page.locator('#main').getAttribute('data-view'), 'files');
  await chatMenu.click();
  await page.locator('.room-select[aria-label="Hélène"]').click();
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
    await page.locator('#room-add.new-chat').waitFor({ state: 'attached' });
    await assertNoOverflow(page);
    assert.equal(await page.locator('.mobile-nav').count(), 0);
    assert.ok(await page.locator('#head').evaluate(node => node.getBoundingClientRect().height === 52));
    if (width <= 1180) assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed')), true);
    if (width === 375) {
      assert.equal(await page.locator('#rail').isVisible(), false);
      assert.equal(await page.locator('#main').evaluate(node => node.getBoundingClientRect().width), 375);
      await page.screenshot({ path: resolve(output, 'mobile-375.png') });
    }
    if (width === 1440) await page.screenshot({ path: resolve(output, 'desktop-1440.png') });
    await page.locator('.top-tools [data-view="files"]').click();
    await page.locator('#panel .file-tree-root').waitFor();
    await assertNoOverflow(page);
    await page.locator('#panel .turns-close').click();
    if (width <= 760) await chatMenu.click();
    await page.locator('#rail-bottom [data-view="settings"]').click();
    await page.locator('.settings-system-links').waitFor();
    await assertNoOverflow(page);
  }
  checks.push('widths_375_768_1024_1440_no_overflow');
  const localized = { en: [['System', 'Files', 'Context frame', 'Skills'], ['Settings']], fr: [['Système', 'Fichiers', 'Cadre de contexte', 'Compétences'], ['Réglages']], zh: [['系统', '文件', '上下文帧', '技能'], ['设置']] };
  for (const [lang, labels] of Object.entries(localized)) {
    await page.evaluate(value => localStorage.setItem('helene.ui-language', value), lang);
    await page.reload();
    await page.locator('#room-add.new-chat').waitFor();
    assert.deepEqual(await page.locator('.top-tools .rail-item').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label'))), labels[0]);
    assert.deepEqual(await page.locator('#rail-bottom .rail-item').evaluateAll(nodes => nodes.map(node => node.getAttribute('aria-label'))), labels[1]);
    await page.locator('.top-tools [data-view="files"]').click();
    await page.locator('#panel .file-tree-root').waitFor();
    await assertNoOverflow(page);
    await page.locator('#panel .turns-close').click();
    await page.locator('#rail-bottom [data-view="settings"]').click();
    await page.locator('.settings-system-links').waitFor();
    await assertNoOverflow(page);
  }
  await page.evaluate(() => localStorage.setItem('helene.ui-language', 'ru'));
  checks.push('en_fr_zh_accessible_labels_and_layout');
  await fixture('set', { busy: false });
  await fixture('link', {});
  await page.reload();
  await assertAtBottom(page);
  if (await page.locator('#app').evaluate(node => node.classList.contains('panel-collapsed'))) await page.locator('#toggle-panel').click();
  await page.locator('.activity-empty').waitFor();
  assert.equal(await page.locator('.activity-empty').textContent(), 'Нет активных шагов');
  await page.locator('.turn-activity > summary').click();
  await page.locator('.activity-steps-raw summary').filter({ hasText: 'Historical model' }).waitFor();
  assert.equal(await page.locator('.activity-steps-raw summary').count(), 1);
  await page.locator('.activity-steps-raw summary').click();
  await page.waitForFunction(() => document.querySelector('.activity-steps-raw pre')?.textContent?.includes('Saved reply'));
  assert.equal(JSON.parse(await page.locator('.activity-steps-raw pre').textContent()).text, 'Saved reply');
  checks.push('idle_panel_loads_linked_archived_reply_lazily_after_reload');
  assert.deepEqual(errors, []);
  await context.close();
  await writeFile(resolve(output, 'PASS.json'), JSON.stringify({ ok: true, checks, errors }, null, 2));
  console.log(JSON.stringify({ ok: true, checks }));
} finally {
  await browser.close();
  await close();
}
