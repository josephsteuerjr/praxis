// Offline: the real Wakes view, run list, step markup and bounded detail cache.
import assert from 'node:assert/strict';
import {setImmediate as settle} from 'node:timers/promises';
import {fileURLToPath} from 'node:url';
import {parseHTML} from 'linkedom';
import {rolldown} from 'rolldown';

const {window,document}=parseHTML('<html><body></body></html>');
Object.assign(globalThis,{window,document,localStorage:{getItem:()=>null}});
const build=await rolldown({input:fileURLToPath(new URL('../../ui-kit/window/views/wakes.ts',import.meta.url)),
  moduleTypes:{'.css':'empty'}});
const {output}=await build.generate({format:'esm'});
await build.close();
const {render}=await import('data:text/javascript;base64,'+Buffer.from(output[0].code).toString('base64'));

const rows=Array.from({length:60},(_,i)=>({id:`wake-${i}`,kind:'wake',status:'done'}));
const text='x'.repeat(35_250);
const payload=id=>({id,iterations:Array.from({length:4},()=>({text}))});
const pending=[];
globalThis.fetch=async path=>{
  if(path==='/api/runs?kind=wake&limit=60')return Response.json(rows);
  assert.match(path,/^\/api\/run\/wake-\d+$/);
  return pending.length ? pending.shift().promise : Response.json(payload(path.split('/').pop()));
};
await render(document.body);
const heads=[...document.querySelectorAll('.ev-head')];
assert.equal(heads.length,60);
for(const head of heads){
  const steps=document.getElementById(head.getAttribute('aria-controls'));
  head.click();await settle();
  assert.equal(steps.hidden,false);
  assert.equal(steps.querySelectorAll('.ev-step').length,4);
  assert.equal(steps.querySelector('pre').textContent.length,text.length);
  head.click();
  assert.equal(head.getAttribute('aria-expanded'),'false');
  assert.equal(steps.hidden,true);
}
assert.equal(document.querySelectorAll('.ev-steps:not(:empty)').length,0,'closed rows release the entire step tree');

// First rows are now outside the 16-entry LRU. Hold their next reads in flight.
for(const failure of [false,true]){
  const head=heads[Number(failure)],steps=document.getElementById(head.getAttribute('aria-controls'));
  const late=Promise.withResolvers();pending.push(late);
  head.click();await settle();head.click();
  assert.equal(pending.length,0);
  assert.equal(steps.childNodes.length,0,'clear loading state immediately');
  if(failure)late.reject(Error('offline'));else late.resolve(Response.json(payload('late')));
  await settle();assert.equal(steps.childNodes.length,0,'neither success nor error revives a closed row');
}
const old=Promise.withResolvers();pending.push(old);
const head=heads[2],steps=document.getElementById(head.getAttribute('aria-controls'));
head.click();await settle();head.click();head.click();await settle();
assert.equal(steps.querySelector('pre').textContent.length,text.length);
old.resolve(Response.json({iterations:[{text:'stale'}]}));await settle();
assert.equal(steps.querySelectorAll('.ev-step').length,4,'a late response cannot overwrite a reopened row');
head.click();head.click();await settle();
assert.equal(steps.querySelectorAll('.ev-step').length,4,'reopening from cache also gets the latest response');
console.log('Wakes: 60 collapsed rows retain no step DOM; deferred reads and reopening checked');
