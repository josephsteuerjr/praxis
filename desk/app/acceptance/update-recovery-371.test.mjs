// Production Settings bundle, synthetic desktop bridge. No updater or external feed.
import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdir} from 'node:fs/promises';
import {resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {ready,close} from '../test/fixtures/desktop-coverage-data.mjs';
const {chromium}=await import(process.env.PLAYWRIGHT_MODULE?pathToFileURL(process.env.PLAYWRIGHT_MODULE).href:'playwright');
const browser=await chromium.launch({headless:true,...(process.env.PLAYWRIGHT_CHANNEL?{channel:process.env.PLAYWRIGHT_CHANNEL}:{})});
const url=await ready;
test.after(async()=>{await browser.close();await close();});
const out=process.env.UPDATE_RECOVERY_SCREENSHOTS;
if(out)await mkdir(out,{recursive:true});
for (const [width,theme] of [[1280,'light'],[390,'dark']]) {
  test(`interrupted download, cancellation, 403 and new consent · ${width} ${theme}`,async()=>{
    const context=await browser.newContext({viewport:{width,height:900},locale:'ru-RU'});
    try {
      const page=await context.newPage(),calls=[],errors=[];
      page.on('pageerror',error=>errors.push(error.message));
      page.setDefaultTimeout(10000);
      const id='exact-job', old={id,bytes:314572800,total_bytes:524288000};
      let progress={...old,stage:'attention',job_state:'attention',can_resume:true,can_reset:true,can_cancel:true,error_code:'download_interrupted',error:'InterruptedError: fixture'};
      let denied=true;
      const release={newer:true,current:'3.7.0',latest:'3.7.1',url:'https://fixture.invalid/Helene.zip',sha256:'a'.repeat(64)};
      await page.route('**/__fixture/native',async route=>{
        const body=route.request().postDataJSON(); calls.push(body);
        const value=v=>route.fulfill({contentType:'application/json',body:JSON.stringify(v)});
        switch(body.cmd){
          case 'update_agent_request':return value({source_modes:['preserve','clean'],source_mode:'clean',proposal_current:!!progress,state:progress?.job_state||'none',id:progress?.id});
          case 'update_progress':return value(progress);
          case 'update_resume':progress={...old,stage:'downloading',job_state:'running',can_cancel:true};return value({id,state:'confirmed'});
          case 'update_cancel':progress={...progress,cancel_requested:true,can_cancel:false};return value({id,ok:true,cancel_requested:true});
          case 'update_reset':progress=null;return value({id,ok:true});
          case 'update_check':return denied?route.fulfill({status:400,body:'HTTP Error 403: Forbidden'}):value(release);
          case 'update_start':progress={id:'new',job_state:'running',stage:'downloading',can_cancel:true};return value({state:'admitted',observer_may_close:true,job:{id:'new'}});
          default:return route.continue();
        }
      });
      await page.goto(`${url}/?page=settings&previewTheme=${theme}`);
      await page.locator('.settings-tab[data-group=app]').click();
      const box=page.locator('[data-updates]');
      const button=name=>box.getByRole('button',{name,exact:true});
      const visible=text=>box.getByText(text).first().waitFor({state:'visible'});
      const shot=async state=>{
        if(out)await page.screenshot({path:resolve(out,`update-${width}-${theme}-${state}.png`)});
        assert.ok(await box.evaluate(el=>el.scrollWidth<=el.clientWidth+1),'update controls fit their panel');
      };
      await visible(/Загрузка прервалась.*60 %/);
      await button('Продолжить загрузку').scrollIntoViewIfNeeded();
      await shot('interrupted');
      await button('Продолжить загрузку').click();
      await button('Отменить обновление').click();
      await visible(/Отмена запрошена/);
      assert.equal(await button('Проверить обновления').isDisabled(),true);
      assert.equal(await button('Убрать попытку').isVisible(),false);
      progress={...old,stage:'cancelled',job_state:'cancelled',can_reset:true,cancel_requested:true};
      await visible(/Попытка обновления отменена/);
      assert.equal(await button('Продолжить загрузку').isVisible(),false);
      await button('Проверить обновления').click();
      await visible(/Доступ к обновлению отклонён.*HTTP 403/);
      assert.doesNotMatch(await box.innerText(),/ключ доступа не подошёл/);
      await visible(/Попытка обновления отменена/);
      await box.locator('details.receipt summary').click();
      await visible(/HTTP Error 403: Forbidden/);
      await shot('cancelled');
      await button('Убрать попытку').click();
      await box.getByText(/Попытка обновления отменена/).waitFor({state:'hidden'});
      denied=false;
      await button('Проверить обновления').click();
      await button('Обновить Hélène').click();
      assert.equal(calls.filter(c=>c.cmd==='update_start').length,0,'previous clean policy is not a fresh choice');
      await box.locator('input[value=preserve]').check();
      await button('Обновить Hélène').click();
      await button('Отменить обновление').waitFor({state:'visible'});
      assert.deepEqual(calls.filter(c=>['update_cancel','update_resume','update_reset','update_start','restore_upstream'].includes(c.cmd)),[
        {cmd:'update_resume',args:{id}},{cmd:'update_cancel',args:{id}},{cmd:'update_reset',args:{id}},
        {cmd:'update_start',args:{url:release.url,sha256:release.sha256,sourceMode:'preserve'}}]);
      assert.deepEqual(errors,[]);
    } finally {await context.close();}
  });
}
