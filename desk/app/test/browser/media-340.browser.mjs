import assert from 'node:assert/strict';
import { mkdir, writeFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { ready, close, extendFixture } from '../fixtures/ui-session-server.mjs';
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
  ? pathToFileURL(resolve(process.env.PLAYWRIGHT_MODULE)).href : 'playwright');
const out=resolve(process.argv[2]);
await mkdir(out,{recursive:true});
const errors=[],requests=[],saves=[];
const voice={enabled:true,model:'turbo',speak:true,voice:'fish',fish_voice:'reference-1',
  fish_model:'drama-3',fish_delivery:'quiet',tts_speed:1.04,tts_language:'fr',tts_speaker:'Ana Florence'};
const config={agent:{name:'Hélène',frame_language:'fr'},owner:{name:'Owner'},model:{name:'fixture',base_url:'',api_key:''},
  telegram:{enabled:false},voice,mode:'local',agent_mode:'sandbox'};
extendFixture((cmd,a)=>{
 if(cmd==='config_load')return {config:structuredClone(config),path:'fixture/helene.json',tree:'fixture/data',exe_dir:'fixture',mtime_ns:1};
 if(cmd==='config_save'){saves.push(a);return {ok:true,mtime_ns:2}}
},undefined,async(path,_method,body)=>{
 if(path==='/api/voice')return {enabled:true,model:'turbo',ready:true,why:'',dir:'fixture/models',library:{present:true},
  installed:{model:'turbo',path:'fixture',bytes:5e8},catalog:[{id:'turbo',title:'Turbo',note:'Whisper',size_mb:480,installed:true}],
  speech:{enabled:true,voice:'fish',ready:true,why:'',dir:'fixture/voices',model:'drama-3',library:{present:true},
  catalog:[{id:'xtts',title:'XTTS',note:'local',size_mb:30,installed:true},{id:'fish',title:'Fish',note:'cloud',size_mb:0,installed:true}],
  worker_ready:true,fish:{configured:true,models:['drama-3']},speakers:['Ana Florence','Grace']}}
 if(path==='/api/voice/preview'){
   requests.push(body);
   if(!body.recover)return {status:'lost'};
   const wav=Buffer.alloc(3244);wav.write('RIFF');wav.writeUInt32LE(3236,4);wav.write('WAVEfmt ',8);
   wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(16000,24);wav.writeUInt32LE(32000,28);wav.writeUInt16LE(2,32);wav.writeUInt16LE(16,34);wav.write('data',36);wav.writeUInt32LE(3200,40);
   return {mime:'audio/wav',base64:wav.toString('base64')};
 }
 if(path.startsWith('/api/voice/intent'))return {status:'completed'};
});
const browser=await chromium.launch({headless:true,...(process.env.CHROMIUM_EXECUTABLE?{executablePath:process.env.CHROMIUM_EXECUTABLE}:{})});
const page=await browser.newPage({viewport:{width:1360,height:875}});
page.setDefaultTimeout(7500);
page.on('pageerror',err=>errors.push(String(err)));
page.on('dialog',d=>d.accept());
const shot=name=>page.screenshot({path:resolve(out,name+'.png')});
try{
 await page.goto(await ready);
 await page.locator('#rail-bottom [data-view="settings"]').click();
 await page.locator('.settings-tab[data-group=brain]').click();
 const box=page.locator('.voice-settings');
 const mode=box.locator('[data-recognition]');
 assert.equal(await mode.inputValue(),'whisper');
 const pick=async (locator,name)=>{
   await locator.locator('..').locator('.paper-select-trigger').click();
   await page.getByRole('option',{name}).click();
 };
 await pick(mode,/Авто ·/);
 assert.match(await box.innerText(),/30 секунд/);
 await mode.locator('..').scrollIntoViewIfNeeded();await shot('recognition');
 await pick(box.locator('[data-frames]'),/^9$/);
 const candidate=box.locator('input[maxlength="128"]');
 assert.equal(await candidate.inputValue(),'reference-1');
 await candidate.fill('preview-only');
 await box.getByText('Сохранить голос в избранное',{exact:false}).first().click();
 await box.getByText('Вернуть сохранённый профиль').click();
 assert.equal(await candidate.inputValue(),'reference-1');
 await pick(box.locator('[data-favorites]'),/preview-only/);
 assert.equal(await candidate.inputValue(),'preview-only');
 await box.getByText('Прослушать голос',{exact:true}).first().click();
 await box.getByText('Получить последнюю пробу Fish без новой оплаты').click();
 await box.locator('audio[src^="data:audio"]').waitFor();
 assert.equal(requests.length,2);assert.equal(requests[0].request_id,requests[1].request_id);
 assert.equal(requests[1].recover,true);assert.equal(requests[1].text,requests[0].text);
 await shot('preview');
 await box.locator('details.media-options summary').click();
 assert.equal(await box.locator('details.media-options option').count(),26);
 const demo=box.locator('details.media-options audio');
 await demo.evaluate(el=>{el.muted=true});
 await box.locator('details.media-options').getByText('Прослушать голос').click();
 await page.waitForFunction(()=>document.querySelector('details.media-options audio').readyState>=2,null,{timeout:16000});
 await demo.scrollIntoViewIfNeeded();await shot('demo');
 assert.equal(saves.length,0);assert.deepEqual(errors,[]);
 console.log('PASS',JSON.stringify({networkDemo:true,requests:requests.length,saves:saves.length,errors}));
} catch(e) {await shot('error');console.log(errors,requests.length,await page.locator('.voice-settings').innerText({timeout:500}).catch(()=>''));throw e}
finally{await browser.close();await close()}
