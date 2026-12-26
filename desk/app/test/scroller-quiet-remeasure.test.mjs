// Физика 2111: ResizeObserver — всегда тихий перемер (ui-fix 20261121, финал).
// Пружина — только у намеренных событий: человек и новое сообщение (preserve).
import { strict as assert } from "node:assert";
import { fixture } from "./fixtures/scroller-clock.mjs";
let failures = 0, checks = 0;
function check(name, fn) {
  checks++;
  try { fn(); console.log(`ok: ${name}`); }
  catch (e) { failures++; console.error(`FAIL: ${name}: ${e.message}`); }
}

check("RO-шум без смены геометрии не трогает позицию и не будит пружину", () => {
  const h = fixture();
  h.s.scrollTo(1000, false);
  assert.equal(h.s.pos, 1000);
  h.s.ro.cb(); // строка статуса сменила вид, высоты не изменились
  assert.equal(h.s.pos, 1000);
  assert.equal(h.s.target, 1000);
  assert.equal(h.s.raf, 0, "пружина не должна запускаться");
  h.s.destroy();
});

// 03.12, слово владельца: «при печатании дрожит и уезжает наверх контент диалога».
// Поле ввода растёт снизу окна: видимый верх не сдвигается в документе, значит прокрутка
// стоит на месте. Прежняя дельта диапазона (1000→1024) уводила ленту вверх на строку.
check("рост композера (вьюпорт меньше) не двигает позицию: читаемое стоит", () => {
  const h = fixture();
  h.s.scrollTo(1000, false);
  h.view.clientHeight = 688 - 24; // поле ввода выросло на строку
  h.s.ro.cb();
  assert.equal(h.s.pos, 1000, "верхний видимый элемент должен остаться на экране");
  assert.equal(h.s.target, 1000);
  assert.equal(h.s.raf, 0, "никакой пружины при печати");
  h.s.destroy();
});

check("убыль вьюпорта назад тоже тихая, позиция не меняется", () => {
  const h = fixture();
  h.s.scrollTo(1024, false);
  h.view.clientHeight = 688 + 40;
  h.s.ro.cb();
  assert.equal(h.s.pos, 1024);
  assert.equal(h.s.raf, 0);
  h.s.destroy();
});

check("рост контента ниже видимого (без preserve) не тянет прокрутку вниз", () => {
  const h = fixture();
  h.s.scrollTo(1000, false);
  h.view.scrollHeight = 3140; // картинка догрузилась в конце раздела
  h.s.ro.cb();
  assert.equal(h.s.pos, 1000, "раньше уезжало на 140 вниз");
  assert.equal(h.s.raf, 0);
  h.s.destroy();
});

check("стоявший у верха остаётся наверху, когда выше появилось новое", () => {
  const h = fixture();
  h.s.scrollTo(5, false); // почти верх, дальше некуда
  h.view.scrollHeight = 3140;
  h.s.ro.cb();
  assert.equal(h.s.pos, 5);
  h.s.destroy();
});

check("прилепленный к низу остаётся внизу при росте композера, без пружины", () => {
  const h = fixture({ stick: true });
  h.s.scrollTo(h.s.max, false); // низ, pinned
  assert.equal(h.s.pinned, true);
  h.view.clientHeight = 688 - 24;
  h.s.ro.cb();
  assert.equal(h.s.pos, 3000 - 664, "должен остаться приклеенным к новому низу");
  assert.equal(h.s.pinned, true);
  assert.equal(h.s.raf, 0);
  h.s.destroy();
});

check("настоящее новое сообщение по-прежнему ведёт пружиной низ", () => {
  const h = fixture({ stick: true });
  h.s.scrollTo(h.s.max, false);
  h.s.preserve(() => { h.view.scrollHeight = 3600; });
  assert.ok(h.s.raf !== 0, "follow-пружина обязана запуститься");
  h.advance(1200);
  assert.ok(Math.abs(h.s.pos - (3600 - 688)) < 1, `низ не достигнут: ${h.s.pos}`);
  h.s.destroy();
});

check("RO-шум после preserve не сбивает летящую follow-пужину", () => {
  const h = fixture({ stick: true });
  h.s.scrollTo(h.s.max, false);
  h.s.preserve(() => { h.view.scrollHeight = 3600; });
  assert.ok(h.s.raf !== 0);
  h.s.ro.cb(); // RO доставил то же событие позже — дельты уже нет
  assert.ok(h.s.raf !== 0, "шум не должен отменять пружину");
  h.advance(1200);
  assert.ok(Math.abs(h.s.pos - (3600 - 688)) < 1);
  h.s.destroy();
});

check("асинхронный рост контента (картинка) держит якорь и низ без пружины", () => {
  const h = fixture({ stick: true });
  h.s.scrollTo(h.s.max, false);
  h.view.scrollHeight = 3600; // никто не звал preserve — RO увидит первым
  h.s.ro.cb();
  assert.equal(h.s.pos, 3600 - 688, "низ держится");
  assert.equal(h.s.raf, 0, "тихо, без анимации");
  h.s.destroy();
});

// Настоящая геометрия: блоки по 100 px, видимый верх — блок 10 (частично), прокрутка 1050.
check("рост ВЫШЕ читаемого сдвигает ровно на рост: читаемое остаётся на экране", () => {
  const h = fixture();
  const blocks = Array.from({ length: 30 }, (_, i) => ({ i, h: 100, isConnected: true,
    getBoundingClientRect() { const top = blocks.slice(0, this.i).reduce((a, b) => a+b.h, 0); return { top: top-h.view.scrollTop, bottom: top+this.h-h.view.scrollTop, height: this.h }; } }));
  h.inner.children = blocks;
  h.view.getBoundingClientRect = () => ({ left: 0, top: 0 });
  h.s.scrollTo(1050, false);
  blocks[3].h = 240; // выше видимого что-то выросло на 140
  h.view.scrollHeight = 3140;
  h.s.ro.cb();
  assert.equal(h.s.pos, 1190, "якорь (блок 10) должен остаться на экране: 1050+140");
  assert.equal(h.s.raf, 0, "тихо, без пружины");
  h.s.destroy();
});

check("рост НИЖЕ читаемого не двигает прокрутку", () => {
  const h = fixture();
  const blocks = Array.from({ length: 30 }, (_, i) => ({ i, h: 100, isConnected: true,
    getBoundingClientRect() { const top = blocks.slice(0, this.i).reduce((a, b) => a+b.h, 0); return { top: top-h.view.scrollTop, bottom: top+this.h-h.view.scrollTop, height: this.h }; } }));
  h.inner.children = blocks;
  h.view.getBoundingClientRect = () => ({ left: 0, top: 0 });
  h.s.scrollTo(1050, false);
  blocks[25].h = 240;
  h.view.scrollHeight = 3140;
  h.s.ro.cb();
  assert.equal(h.s.pos, 1050, "читаемое и так на месте");
  h.s.destroy();
});

check("стоявший наверху с настоящей геометрией не уезжает вниз от нового сверху", () => {
  const h = fixture();
  const blocks = Array.from({ length: 30 }, (_, i) => ({ i, h: 100, isConnected: true,
    getBoundingClientRect() { const top = blocks.slice(0, this.i).reduce((a, b) => a+b.h, 0); return { top: top-h.view.scrollTop, bottom: top+this.h-h.view.scrollTop, height: this.h }; } }));
  h.inner.children = blocks;
  h.view.getBoundingClientRect = () => ({ left: 0, top: 0 });
  h.s.scrollTo(0, false);
  h.s.preserve(() => { blocks.unshift({ ...blocks[0], i: 0 }); blocks.forEach((b, i) => { b.i = i; }); h.view.scrollHeight = 3100; });
  assert.equal(h.s.pos, 0, "новый ход сверху виден, а не утащил прокрутку");
  h.s.ro.cb();
  assert.equal(h.s.pos, 0);
  h.s.destroy();
});

console.log(failures ? `FAILURES: ${failures}/${checks}` : `ALL ${checks} OK`);
process.exit(failures ? 1 : 0);
