// Exercise the built desktop and narrow window against the local session fixture.
import assert from 'node:assert/strict';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {mkdir} from 'node:fs/promises';
import {ready, close, extendFixture} from '../fixtures/ui-session-server.mjs';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const out=resolve(process.argv[2]);await mkdir(out,{recursive:true});
const url=await ready;
const commands=[];
extendFixture(undefined,undefined,async (path,method,body)=>{
  const {pathname:p}=new URL(path,url);
  if(p==='/api/forge/tasks')return {active:[{
    id:'task-1',goal:'Проверить смету на материалы',status:'active',
    team:{pending:['report'],awaiting:['spec'],max_parallel:2,stops:[]},
    agents:[{id:'agent-1',node_id:'review',role:'reviewer',model:'offline',status:'waiting',
      subtask:'Сверить цены со спецификацией',mesh:{id:'review',parent:'lead',deps:['spec'],wait:{mode:'all',targets:['price','logistics']}}},
      {id:'agent-2',role:'scout',model:'offline',status:'queued',subtask:'Проверить стоимость доставки',queued_for_memory:true}]
  }],recent:[],next_cursor:null};
  if(p==='/api/forge/events')return {generation:'',events:[],has_more:false,next_offset:0};
  if(p==='/api/forge/control'){
    if(method!=='POST')return {commands};
    const receipt={...body,state:'queued'};commands.push(receipt);return receipt;
  }
});
const browser=await chromium.launch({headless:true,...(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{})});
try {
  for(const width of [1280,390]){
    const page=await browser.newPage({viewport:{width,height:860},locale:'ru',colorScheme:width===390?'dark':'light'});
    const errors=[];page.on('pageerror',err=>errors.push(String(err)));page.setDefaultTimeout(9000);
    await page.goto(url);
    await page.locator('#main[data-view=talk]').waitFor();
    await page.evaluate(()=>dispatchEvent(new CustomEvent('frame-go',{detail:{view:'now',openAgents:true}})));
    const drawer=page.locator('.now-agents');
    for(const selector of ['.forge-active','.forge-task','.forge-unit','.forge-observation']) {
      const details=drawer.locator(selector).first();
      if(!await details.evaluate(n=>n.open))await details.locator(':scope > summary').click();
    }
    const progress=drawer.locator('.forge-team-progress');
    assert.match(await progress.innerText(),/report/);
    assert.match(await drawer.innerText(),/price, logistics/);
    const unit=drawer.locator('.forge-unit').first();
    await unit.scrollIntoViewIfNeeded();
    assert.ok(await drawer.evaluate(d=>d.scrollWidth<=d.clientWidth+1));
    await page.screenshot({path:resolve(out,`mesh-${width}.png`)});
    await unit.getByRole('button',{name:'Остановить ветку'}).click();
    await page.waitForFunction(()=>[...document.querySelectorAll('.now-agents .forge-unit [role=status]')].some(n=>n.textContent.includes('ещё не подтверждено')));
    assert.equal(commands.at(-1).agent_id,'agent-1');assert.equal(commands.at(-1).action,'stop');
    assert.deepEqual(errors,[]);await page.close();
  }
}finally{await browser.close();await close()}
