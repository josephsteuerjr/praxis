// Голосовая карточка спрашивает канал, пока есть что спрашивать (3.1.1).
//
// Живой случай 06.12.2026, Джарвис: в открытом чате стояла голосовая карточка с
// пропавшим вложением. Окно спрашивало `/api/voice/attachment` каждые 2,5 с: опрос
// останавливался только на `ready`, а «недоступно» и отказ спрашивал дальше. Днём раньше
// в чате было 21 такая карточка — восемь запросов в секунду и 25 МБ лога канала в час.
//
// Исполняется настоящий `mountPaperAudio` (linkedom, свои часы и таймеры, подставной
// канал). Запуск: node app/test/voice-poll-0612.test.mjs (из корня desk/ или из app/).

import './fixtures/ru-localization.mjs';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import {parseHTML} from 'linkedom';
import {pathToFileURL} from 'node:url';

// PAPER_AUDIO_SOURCE — путь к другому файлу того же модуля (так показывают красное на прежнем коде).
const where = process.env.PAPER_AUDIO_SOURCE ? pathToFileURL(process.env.PAPER_AUDIO_SOURCE) : new URL('../../ui-kit/paper-audio.ts', import.meta.url);
const source = readFileSync(where, 'utf8');
const code = stripTypeScriptTypes(source.replace(/^import .*;\r?\n/gm, '')).replace(/export /g, '');

const {document} = parseHTML('<html><body><section id="paper"></section></body></html>');
let now = 1_000_000, seq = 0, running = true;
const intervals = new Map();
const setInterval = (fn, ms) => { const id = ++seq; intervals.set(id, {fn, ms, at: now + ms}); return id; };
const clearInterval = id => { intervals.delete(id); };
const exported = ['mountPaperAudio', 'voiceProbeDue', 'voiceProbeSettled', 'voiceProbeAnswered', 'voiceProbeUnanswered', 'voiceRefusal', 'VOICE_POLL_MS', 'VOICE_BACKOFF_MAX_MS'];
// Прежний модуль без новых функций тоже запускается: поведение (блоки 1–4) проверяется и на нём.
const factory = new Function('document', 'MutationObserver', 'Date', 'setInterval', 'clearInterval', 'esc', 'innerWidth', 'addEventListener', 'removeEventListener',
  code + ';return {' + exported.map(name => `${name}: typeof ${name} === 'undefined' ? undefined : ${name}`).join(',') + '};');
class MutationObserver { observe() {} disconnect() {} }
const window = new EventTarget();
const audio = factory(document, MutationObserver, {now: () => now}, setInterval, clearInterval, value => String(value), 1280,
  window.addEventListener.bind(window), window.removeEventListener.bind(window));

const settle = async () => { for (let turn = 0; turn < 40; turn++) await new Promise(resolve => setImmediate(resolve)); };
/** Часы идут шагами по 100 мс; интервальный таймер срабатывает, когда подошёл. */
const advance = async ms => {
  const end = now + ms;
  while (running && now < end) {
    now = Math.min(now + 100, end);
    for (const timer of intervals.values()) if (now >= timer.at) { timer.at = now + timer.ms; timer.fn(); }
    await settle();
  }
};
const root = document.getElementById('paper');
const card = path => `<div class="paper-audio" data-paper-path="${path}" data-paper-name="voice.ogg" data-paper-kind="audio">
<button data-audio-toggle>▶</button><span data-audio-time></span><span data-audio-status></span>
<input class="paper-audio-seek" value="0"><div class="paper-wave"></div>
<span data-voice-state></span><button data-voice-retry></button></div>`;
const refused = () => Object.assign(new Error('вложение не найдено в разрешённой папке (404)'), {status: 404});
const lost = () => new Error('связь оборвалась');
const count = (calls, path, retry = false) => calls.filter(call => call.path === path && call.retry === retry).length;

function stand(answers) {
  const calls = [];
  const voice = async (media, retry) => {
    calls.push({path: media.path, retry: !!retry, at: now});
    const answer = answers[media.path];
    if (answer instanceof Error) throw answer;
    return typeof answer === 'function' ? answer(calls.filter(call => call.path === media.path && call.retry === !!retry).length) : answer;
  };
  const dispose = audio.mountPaperAudio(root, {key: media => media.path, bytes: async () => new Blob(), voice});
  return {calls, dispose, start: now};
}

// 1. Отказ насовсем: пропавшего файла не спрашивают заново каждый тик.
root.innerHTML = card('memory/telegram-media/missing-1.ogg') + card('memory/telegram-media/missing-2.ogg') + card('memory/telegram-media/missing-3.ogg');
{
  const answers = {'memory/telegram-media/missing-1.ogg': refused(), 'memory/telegram-media/missing-2.ogg': refused(), 'memory/telegram-media/missing-3.ogg': refused()};
  const {calls, dispose} = stand(answers);
  await settle(); await advance(60_000);
  for (const name of ['missing-1', 'missing-2', 'missing-3'])
    assert.equal(count(calls, `memory/telegram-media/${name}.ogg`), 1, `${name}: пропавшее вложение спрашивают один раз, а не 25 раз в минуту`);
  assert.match(root.querySelector('[data-voice-state]').textContent, /недоступно/i, 'карточка честно показывает, что расшифровки нет');
  // Новая карточка в том же чате спрашивается сама — один раз.
  answers['memory/telegram-media/missing-4.ogg'] = refused();
  root.insertAdjacentHTML('beforeend', card('memory/telegram-media/missing-4.ogg'));
  await settle(); await advance(10_000);
  assert.equal(count(calls, 'memory/telegram-media/missing-4.ogg'), 1, 'новая карточка спрашивается сама и один раз');
  assert.equal(calls.length, 4);
  dispose();
}

// 2. Идёт расшифровка: спрашивают каждый тик до готовности и ни разу после.
root.innerHTML = card('memory/.control/desk_inbox/attachments/stamp__voice.webm');
{
  const path = 'memory/.control/desk_inbox/attachments/stamp__voice.webm';
  const {calls, dispose} = stand({[path]: n => (n <= 2 ? {status: 'transcribing'} : {status: 'ready', transcript: 'привет'})});
  await settle(); await advance(5_400);
  assert.equal(count(calls, path), 3, 'спрошено при открытии и на двух первых тиках');
  const state = root.querySelector('[data-voice-state]').textContent;
  await advance(30_000);
  assert.equal(count(calls, path), 3, 'после `ready` канал не спрашивают');
  assert.match(state, /привет/);
  assert.equal(root.querySelector('[data-voice-state]').textContent, state);
  dispose();
}

// 3. Связь оборвалась: пауза растёт, а не тикает каждые 2,5 с.
root.innerHTML = card('memory/telegram-media/flaky.ogg');
{
  const {calls, dispose, start} = stand({'memory/telegram-media/flaky.ogg': lost()});
  await settle(); await advance(30_000);
  const at = calls.map(call => call.at - start);
  assert.deepEqual(at, [0, 2500, 7500, 17_500], 'открытие, +2,5 с, +5 с, +10 с; следующий спрос через +20 с');
  await advance(7_600);
  assert.equal(calls.length, 5, 'после +20 с спрашивают снова: канал мог вернуться');
  dispose();
}

// 4. Ошибка без повтора — конец; повтор владельца спрашивает снова.
root.innerHTML = card('memory/telegram-media/failed.ogg');
{
  let retryAsked = false;
  const {calls, dispose} = stand({'memory/telegram-media/failed.ogg': n => (retryAsked && n >= 2 ? {status: 'ready', transcript: 'второй раз'} : {status: 'error', error: 'ASR offline', retry_requested: retryAsked})});
  await settle(); await advance(10_000);
  assert.equal(count(calls, 'memory/telegram-media/failed.ogg'), 1, 'ошибка без запроса повтора — окончательный ответ');
  retryAsked = true;
  root.querySelector('[data-voice-retry]').click();
  await settle(); await advance(5_500);
  assert.equal(count(calls, 'memory/telegram-media/failed.ogg', true), 1, 'повтор — один запрос');
  assert.equal(count(calls, 'memory/telegram-media/failed.ogg'), 2, 'пока повтор не разобран, карточку спрашивают; после `ready` — нет');
  assert.match(root.querySelector('[data-voice-state]').textContent, /второй раз/);
  dispose();
}

// 5. Само правило — чистые функции.
{
  const ready = {status: 'ready'}, unavailable = {status: 'unavailable'}, failed = {status: 'error'}, asked = {status: 'error', retryRequested: true}, busy = {status: 'transcribing', askAt: 5};
  for (const probe of [ready, unavailable, failed]) assert.equal(audio.voiceProbeSettled(probe), true);
  for (const probe of [undefined, asked, busy, {status: 'pending', askAt: 5}]) assert.equal(audio.voiceProbeSettled(probe), false);
  assert.equal(audio.voiceProbeDue(undefined, 0), true, 'не спрошенное спрашивают сразу');
  assert.equal(audio.voiceProbeDue(busy, 4), false); assert.equal(audio.voiceProbeDue(busy, 5), true);
  assert.equal(audio.voiceProbeDue(asked, 1e9), true, 'запрошенный повтор ждёт ответа без паузы');
  for (const probe of [ready, unavailable, failed]) assert.equal(audio.voiceProbeDue(probe, 1e12), false);
  assert.deepEqual(audio.voiceProbeAnswered({status: 'transcribing'}, 100), {status: 'transcribing', retryRequested: false, failures: 0, askAt: 2600});
  assert.deepEqual(audio.voiceProbeAnswered({status: 'error', retry_requested: true}, 100), {status: 'error', retryRequested: true, failures: 0, askAt: 2600});
  assert.deepEqual(audio.voiceProbeUnanswered(undefined, 100, true), {status: 'unavailable', failures: 0, askAt: 0});
  assert.deepEqual(audio.voiceProbeUnanswered(audio.voiceProbeAnswered({status: 'pending'}, 0), 2_500, false), {status: 'pending', retryRequested: false, failures: 1, askAt: 5_000});
  assert.equal(audio.voiceProbeUnanswered(audio.voiceProbeUnanswered(undefined, 0, false), 0, false).askAt, 5_000, 'вторая подряд потеря связи — пауза 5 с');
  // Пауза удваивается и не перерастает пяти минут.
  let probe = audio.voiceProbeUnanswered(undefined, 0, false), time = 0;
  const gaps = [];
  for (let n = 0; n < 9; n++) { gaps.push(probe.askAt - time); time = probe.askAt; probe = audio.voiceProbeUnanswered(probe, time, false); }
  assert.deepEqual(gaps, [2500, 5000, 10_000, 20_000, 40_000, 80_000, 160_000, audio.VOICE_BACKOFF_MAX_MS, audio.VOICE_BACKOFF_MAX_MS]);
  assert.equal(audio.voiceProbeUnanswered(asked, 0, false).retryRequested, true, 'оборванный спрос не теряет запрошенный повтор');
  assert.equal(audio.voiceProbeUnanswered(ready, 0, false).status, undefined, 'после окончательного ответа спрашивать нечего');
  const error = (message, status) => Object.assign(new Error(message), status ? {status} : {});
  assert.equal(audio.voiceRefusal(error('нет вложения (404)', 404)), true);
  assert.equal(audio.voiceRefusal(error('не аудио (415)', 415)), true);
  assert.equal(audio.voiceRefusal(error('/api/voice/attachment?path=a: 404')), true, 'запасной HTTP-путь несёт код в конце текста');
  assert.equal(audio.voiceRefusal(error('канал упал (500)', 500)), false);
  assert.equal(audio.voiceRefusal(error('позже (429)', 429)), false);
  assert.equal(audio.voiceRefusal(error('таймаут (408)', 408)), false);
  assert.equal(audio.voiceRefusal(error('связь оборвалась')), false);
  assert.equal(audio.voiceRefusal(undefined), false);
}

running = false;
for (const timer of intervals.values()) clearInterval(timer);
console.log('ok  голосовые карточки спрашивают, пока есть что спрашивать');
