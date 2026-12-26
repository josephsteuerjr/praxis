// Build desk/remote first. Verifies legacy narrow-window overlays survive a real fixture reconnect.
import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { ready, close } from '../fixtures/ui-session-server.mjs';

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const output = resolve(process.argv[2] || 'window-mobile-overlay-evidence');
await mkdir(output, { recursive: true });
const url = await ready;
const browser = await chromium.launch({ headless: true,
  ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}) });
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  await page.goto(url);
  await page.locator('#room-add').waitFor({ state: 'attached' });
  await page.evaluate(() => dispatchEvent(new CustomEvent('frame-go', { detail: 'talk' })));
  await page.locator('#main[data-view="talk"]').waitFor();
  await page.locator('#toggle-panel').waitFor();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('claude-layout')), false);
  await page.locator('#toggle-panel').click();
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-activity')), true);
  await fetch(`${url}/__fixture/set`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reconnect: true }),
  });
  await page.waitForTimeout(1800);
  assert.equal(await page.locator('#app').evaluate(node => node.classList.contains('narrow-activity')), true);
  assert.deepEqual(errors, []);
  await page.screenshot({ path: resolve(output, 'legacy-mobile-overlay-reconnect.png') });
  await writeFile(resolve(output, 'PASS.json'), JSON.stringify({ ok: true, checks: ['legacy_mobile_overlay_survives_reconnect'], errors }, null, 2));
  console.log(JSON.stringify({ ok: true }));
} finally {
  await browser.close();
  await close();
}
