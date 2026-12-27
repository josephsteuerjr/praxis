import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {stripTypeScriptTypes} from 'node:module';
import './fixtures/ru-localization.mjs';
const {setLocale,t}=await import('../../lang/lang.ts');
const source=readFileSync(new URL('../../ui-kit/window/update-operation-controls.ts',import.meta.url),'utf8');
const {updateProgressMessage:message,updateOperationControls:controls,updateFailure:failure}=
  await import('data:text/javascript;base64,'+Buffer.from(stripTypeScriptTypes(source)).toString('base64'));
const active={id:'download',stage:'downloading',job_state:'running',can_cancel:true,bytes:314572800,total_bytes:524288000};
const stopped={...active,stage:'attention',job_state:'attention',can_resume:true,can_reset:true,error_code:'download_interrupted',error:'InterruptedError: worker exited'};
const cancelled={...stopped,stage:'cancelled',job_state:'cancelled',can_resume:false,cancel_requested:true};
for (const lang of ['ru','en','fr','zh']) {
  setLocale(lang);
  assert.match(message(active).text,/60/);
  assert.equal(controls('downloading',active).cancelLabel,t('update.download.cancel'));
  assert.ok(controls('downloading',active).cancellable);
  assert.ok(!controls('downloading',{...active,can_cancel:false}).cancellable);
  const stopping={...active,cancel_requested:true};
  assert.ok(!controls('downloading',stopping).cancellable);
  assert.ok(message(stopping).text.includes(t('update.action.cancelling')));
  assert.ok(message(stopped).text.includes(t('update.download.interrupted')));
  assert.equal(message(stopped).detail,stopped.error);
  assert.ok(!message(stopped).text.includes(stopped.error));
  assert.ok(!controls('cancelled',cancelled).active);
  assert.ok(message(cancelled).text.includes(t('update.download.cancelled')));
  assert.doesNotMatch(message({...active,total_bytes:null}).text,/%|NaN|Infinity/);
  for (const status of [401,403]) {
    const raw=`RuntimeError: HTTP Error ${status}: Forbidden`;
    const expected=t('update.http.denied',{status});
    assert.deepEqual(failure(Error(raw),true),{text:expected,detail:raw});
    assert.ok(message({...stopped,http_status:status}).text.includes(expected));
    assert.ok(message({...stopped,error:raw}).text.includes(expected));
  }
  assert.ok(failure(Error('No local file 403.zip'),true).text.includes('403.zip'));
}
setLocale('ru');
assert.equal(controls('waiting_agent').cancellable,true);
assert.equal(controls('switching').cancellable,false);
assert.equal(controls('failed',{job_state:'running'}).active,true,'owner still owns the job while its last receipt is failed');
console.log('Update recovery 371: permission flags, interrupted vs cancelled, counters, update HTTP 401/403 and localized guidance PASS');
