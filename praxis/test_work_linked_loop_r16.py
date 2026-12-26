"""Full R16 only. The model double sees actual model-facing results, not a harness copy."""
import hashlib
import json
from unittest import TestCase
from unittest.mock import patch

import praxis_test
import test_work_lifecycle_1612 as fx


class LinkedResearchLoop(TestCase):
    def test_native_observation_and_close(self):
        case = fx.Work('test_actual_worker_event_and_repair_return_once')
        self.addCleanup(case.doCleanups)
        case.setUp()
        agent = fx.agent
        self.enterContext(patch.dict('os.environ', PRAXIS_CHAT_REPLY_HAND='on', PRAXIS_WORK_LOOP='off',
                                     PRAXIS_TOOLS_POINTERS='off'))
        path = case.source/'x.py'
        path.write_bytes(b'answer = 42\n')
        ref = dict(path='x.py', sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        case.start_args['work']['requirements'] = [dict(kind='research',sources=[ref])]
        case.start()
        event = case.worker()
        unit = case.tasks/fx.ROOT/'agents'/fx.WORKER
        def update(name, **changes):
            target = unit/name
            return fx.save(target,dict(json.loads(target.read_bytes()),**changes))
        sha = update('result.json',status='stalled',complete=False)
        update('checkpoint.json',result_sha256=sha)
        event['payload'].update(status='failed',forge_status='stalled',result_sha256=sha)
        case.wait(); case.emit(event)
        runs = []
        def model(*args, **kw):
            runs.append(fx.run_context.current_run(required=True).run_id)
            n = len(runs)
            row = case.row()
            key, = row['results']
            name = 'coding_session'
            if n == 1:
                payload = dict(action='status',task_id=fx.ROOT)
            elif n == 2:
                payload = dict(action='work',task_id=fx.ROOT,work=dict(action='observe',revision=row['revision'],
                               observation=dict(criterion=1,path='x.py',offset=0,limit=500)))
            elif n == 3:
                values = [b['content'] for msg in kw['messages'] if msg['role']=='user' and isinstance(msg['content'],list)
                          for b in msg['content'] if b.get('type')=='tool_result' and b.get('tool_use_id')=='step-2']
                value, = values
                body, sep, marker = value.partition("\n")
                self.assertTrue(sep and marker.startswith("[ResultRef run="))
                page = json.loads(body)
                self.assertEqual(page['text'],'answer = 42\n')
                payload = dict(action='work',task_id=fx.ROOT,work=dict(action='finish',revision=row['revision'],
                               reason='verified',results=[key],checks=[dict(key=page['key'],detail='answer is 42')]))
            elif n == 4:
                name='end_turn';payload=dict(outcome='done',note='checked')
            else:
                raise AssertionError('unexpected model repeat')
            block = dict(type='tool_use',name=name,id=f'step-{n}',input=payload)
            return agent.llm.LLMResponse(stop_reason='tool_use',blocks=[block])
        # case.setUp replaces _voice, so restore the module-level method captured before setUp.
        with patch.object(agent,'_voice',REAL_VOICE), patch.object(agent.llm,'chat',model):
            case.pump(); case.pump()
        self.assertEqual(len(runs),4); self.assertEqual(len(set(runs)),1)
        self.assertEqual(case.manager.manifest(runs[0])['status'],'done')
        row=case.row();self.assertEqual((row['phase'],row['delivery_state']),('done','settled'))
        self.assertEqual(next(iter(row['results'].values()))['fact']['forge_status'],'stalled')
        self.assertEqual(sum(r['action']=='finish' for r in row['history']),1)
        self.assertEqual([e['tool'] for e in case.manager.iter_events(runs[0],strict=True) if e['kind']=='tool_started'],
                         ['coding_session']*3+['end_turn'])


REAL_VOICE = fx.agent._voice
