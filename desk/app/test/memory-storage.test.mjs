// Real Settings controls and locale resolver. The synthetic desktop owns the
// operation; the channel cannot attest any stage while its process is offline.
import './fixtures/ru-localization.mjs';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { parseHTML } from 'linkedom';

const { document, window } = parseHTML('<html><body></body></html>');
Object.assign(globalThis, { document, window, Event: window.Event });
const create = document.createElement.bind(document);
document.createElement = tag => {
  const node = create(tag);
  if (tag === 'dialog') {
    node.showModal = () => { node.open = true; };
    node.close = () => { node.open = false; node.dispatchEvent(new Event('close')); };
  }
  return node;
};
registerHooks({
  resolve(spec, ctx, next) {
    if (spec.endsWith('.css')) return { shortCircuit: true, url: 'data:text/javascript,' };
    return next(spec.startsWith('.') && !spec.endsWith('.ts') ? spec + '.ts' : spec, ctx);
  },
});

const id = 'second', name = 'Жюль <em>二</em>', path = 'D:/备份/<em>mémoire</em>.zip';
let state, admission;
const calls = [];
window.DESK_CONFIG_OVERRIDE = { agent_id: id, agent: name, base: 'test', key: 'local' };
window.__HELENE__ = { shell: 'python', async invoke(cmd, args) {
  calls.push([cmd, args]);
  const value = cmd === 'memory_storage_status' ? state : admission;
  if (value instanceof Error) throw value;
  return value;
} };
const { t, setLocale } = await import('../../lang/lang.ts');
const { cfg, electron } = await import('../../ui-kit/window/api.ts');
const { memoryStorageCard } = await import('../../ui-kit/window/views/memory-storage.ts');
const host = create('div'); host.dataset.settingsDirty = '1'; document.body.append(host);
const drain = () => new Promise(resolve => setImmediate(resolve));
const status = ['memory_storage_status', { agent_id: id }];
const tick = () => window.dispatchEvent(new window.CustomEvent('frame-section', { detail: 'settings' }));
const switchCall = (from, target) => ['memory_storage_switch', { agent_id: id, profile: 'tree1', from, target, confirmed: true }];
const dialog = () => document.querySelector('dialog');

for (const [object, key, value] of [[cfg, 'local_agent', false], [cfg, 'control_only', true],
  [electron, 'shell', 'electron'], [electron, 'presentation', 'miniapp'], [cfg, 'agent_id', '']]) {
  const saved = object[key]; object[key] = value;
  assert.equal(await memoryStorageCard(() => name), null);
  object[key] = saved;
}
assert.deepEqual(calls, []);
state = { error: 'unsupported', available: false };
assert.equal(await memoryStorageCard(() => name), null);

const idle = { ok: true, profile: 'tree1', state: 'idle', mode: 'sqlite', available: true };
for (const lang of ['ru', 'en', 'fr', 'zh']) {
  setLocale(lang);
  calls.length = 0;
  state = idle;
  const section = await memoryStorageCard(() => name);
  host.replaceChildren(section);
  const [change, refresh] = section.querySelectorAll('button');
  const receipt = section.querySelector('[role=status]');
  assert.equal(change.textContent, t('memory.storage.to_files'));
  change.click();
  assert.ok(dialog().textContent.includes(name));
  assert.equal(dialog().querySelector('em'), null);
  assert.ok(dialog().textContent.includes(t('memory.storage.explain')));
  dialog().querySelector('footer button').click();
  assert.deepEqual(calls, [status]);
  change.click();
  admission = { ...idle, state: 'running', stage: 'stopping', available: false };
  const approve = dialog().querySelector('.paper-primary');
  approve.click(); approve.click(); await drain();
  assert.deepEqual(calls, [status, switchCall('sqlite', 'files')]);
  assert.equal(receipt.textContent, t('memory.storage.stopping'));
  assert.ok(change.hidden);
  state = { ...admission, stage: 'switching', mode: 'unknown' };
  host.remove(); tick(); await drain();
  assert.equal(calls.length, 2);
  document.body.append(host); tick(); await drain();
  assert.equal(receipt.textContent, t('memory.storage.switching'));
  state = { ...idle, mode: 'files', state: 'done', backup: path };
  tick(); await drain();
  assert.deepEqual(calls.slice(2), [status, status]);
  assert.equal(change.textContent, t('memory.storage.to_sqlite'));
  assert.ok(section.textContent.includes(path));
  assert.equal(section.querySelector('em'), null);
  change.click();
  admission = new Error('receipt lost');
  dialog().querySelector('.paper-primary').click(); await drain();
  assert.deepEqual(calls.at(-1), switchCall('files', 'sqlite'));
  assert.equal(receipt.textContent, t('memory.storage.unconfirmed'));
  assert.ok(change.hidden && !refresh.hidden);
  refresh.click(); await drain(); // older successful move *to files*
  assert.equal(receipt.textContent, t('memory.storage.unconfirmed'));
  assert.ok(!section.textContent.includes(path));
  state = { ...idle, mode: 'unknown' };
  refresh.click(); await drain();
  assert.ok(change.hidden);
  state = { ...idle, state: 'failed', ok: false, error: 'verify', available: false };
  refresh.click(); await drain();
  assert.equal(receipt.textContent, t('memory.storage.verify'));
  assert.ok(change.hidden);
  state = idle; refresh.click(); await drain();
  change.click(); cfg.agent_id = 'main';
  dialog().querySelector('.paper-primary').click(); await drain();
  assert.equal(dialog().querySelector('[role=alert]').textContent, t('memory.storage.profile'));
  dialog().close();
  cfg.agent_id = id;
  assert.deepEqual(calls.slice(5), [status, status, status, status]);
}
console.log('Memory storage: local desktop, four languages, consent, remount, lost receipt and stale agent PASS');
