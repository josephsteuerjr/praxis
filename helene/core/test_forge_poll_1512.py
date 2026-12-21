"""A refused worker continuation must leave an observable result in the parent."""
import contextlib
import hashlib
import json
from types import SimpleNamespace
from unittest import mock

import agent
import forge
import forge_runtime as runtime
import forge_usage
import run_context
from test_truth_agent import _RunHarness


class PollRecovery(_RunHarness):
    def setUp(self):
        super().setUp()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for obj, name, value in (
                (forge, 'BASE', self.base), (forge, 'STATE_DIR', self.base / 'memory/.forge'),
                (forge, 'TASKS_DIR', self.base / 'memory/.forge/tasks'),
                (agent, 'BASE', self.base), (agent, 'TOOL_CEILING_SEC', 0)):
            self.stack.enter_context(mock.patch.object(obj, name, value))
        self.args = dict(task_id='code-route', action='poll', agent_id='agent-route')
        forge._save_task(dict(id='code-route', root=str(self.base), scope='self', status='active'))
        self.d = forge._unit_dir('code-route', 'agents', 'agent-route')
        self.model = 'fixture-model'
        self.task = self.d.parent.parent
        self.result = dict(status='error', complete=False, stop_reason='provider_route_changed',
                           error='WorkerRouteChanged: model response identity differs from the admitted route')
        self.legacy = dict(framework='voice_primary', model=self.model)
        self.binding = dict(schema=2, slot='voice_primary', protocol='openai',
                            model=self.model, route_identity='a' * 64)
        with contextlib.closing(runtime.Journal(self.d)) as journal:
            runtime.atomic_json(self.d / 'request.json', dict(id=self.d.name, task_id=self.task.name))
            journal.state.update(unit_id=self.d.name, generation=1, iteration=1, messages=[],
                                 route_identity='a' * 64, provider_binding=self.legacy)
            journal.event('model_start', attempt=0, summary=False)
            journal.save('model_in_flight', 'model', model_attempt=0)
            usage = dict(directory=self.task, unit_id=self.d.name, generation=1,
                         call_id='1:model', attempt=0)
            forge_usage.record(**usage, kind='model_start')
            answer = dict(text='answer', model=self.model, framework='openai', usage={},
                          blocks=[], stop_reason='end_turn', assistant=dict(role='assistant', content=[]))
            ref = journal.payload(json.dumps(answer))
            receipt = forge_usage.record(**usage, kind='model_result', model=self.model,
                                         framework='openai', usage={}, response_ref=ref)
            journal.event('model_result', summary=False, output_ref=ref, model=self.model,
                          attempt=0, usage_event_id=receipt['event_id'])
            journal.event('worker_error', error=self.result['error'])
            journal.progress('error')
        runtime.atomic_json(self.d / 'result.json', self.result)

    def poll(self):
        text = agent.tool_coding_agent(**self.args)
        return json.loads(text.partition('\n--- worker log ---\n')[0])

    def test_legacy_alias_preserves_error_and_refuses_resume_without_rewriting(self):
        def evidence():
            return {p: p.read_bytes() for p in self.task.rglob('*') if p.is_file()
                    and p.suffix in {'.json', '.jsonl'}}
        before = evidence()
        with self.assertRaisesRegex(runtime.ContinuationRefused, 'admitted route'):
            runtime.continuation_info(self.d)
        for _ in range(2):
            row = self.poll()
            for key, value in self.result.items():
                self.assertEqual(row[key], value)
            self.assertEqual(row['result_sha256'], hashlib.sha256(before[self.d / 'result.json']).hexdigest())
            self.assertFalse(row['continuation']['safe'])
            self.assertFalse(row['continuation_available'])
            self.assertEqual(row['continuation']['code'], 'continuation_refused')
            self.assertIn('admitted route', row['continuation']['reason'])
            self.assertNotIn('journal', row['continuation'])
        self.assertEqual(before, evidence())

    def test_large_result_is_readable_by_exact_hash_after_refusal(self):
        value = dict(self.result, trace=['x' * 48000], continuation_available=True)
        runtime.atomic_json(self.d / 'result.json', value)
        (self.d / 'supervisor.log').write_text('y' * 30000, 'utf8')
        output = agent.tool_coding_agent(**self.args, tail=30000)
        self.assertLessEqual(len(output), 40000)
        row = json.loads(output.partition('\n--- worker log ---\n')[0])
        self.assertTrue(row['result_truncated'])
        self.assertFalse(row['continuation_available'])
        self.assertEqual(row['continuation']['code'], 'continuation_refused')
        raw = (self.d / 'result.json').read_bytes()
        self.assertEqual(row['result_sha256'], hashlib.sha256(raw).hexdigest())
        page = json.loads(agent.tool_coding_agent(self.task.name, 'payload', agent_id=self.d.name,
                                                   kind='result', result_sha256=row['result_sha256']))
        self.assertTrue(raw.decode().startswith(page['text']))

    def test_confirmed_alias_recovers_the_recorded_response(self):
        path = self.d / 'checkpoint.json'
        checkpoint = json.loads(path.read_bytes())
        checkpoint['provider_binding'] = self.binding
        runtime.atomic_json(path, checkpoint)
        row = self.poll()
        self.assertEqual(row['status'], 'error')
        self.assertTrue(row['continuation']['safe'])
        self.assertEqual(row['continuation']['next_boundary'], 'model_received')
        self.assertIn('journal', row['continuation'])

    def test_mismatched_route_or_model_cannot_resume(self):
        path = self.d / 'checkpoint.json'
        checkpoint = json.loads(path.read_bytes())
        for changed in [dict(route_identity='b' * 64), dict(protocol='anthropic'), dict(model='other')]:
            with self.subTest(changed=changed):
                checkpoint['provider_binding'] = {**self.binding, **changed}
                runtime.atomic_json(path, checkpoint)
                with self.assertRaises(runtime.ContinuationRefused):
                    runtime.continuation_info(self.d)
                self.assertFalse(self.poll()['continuation']['safe'])

    def dispatch(self, suffix, nested=False):
        channel = self._internal_channel()
        ctx = self._create(suffix, channel=channel)
        name = 'python' if nested else 'coding_agent'
        code = ("import json\nr = h.hand('coding_agent', **" + repr(self.args) + ")\n"
                "v = json.loads(r['content'].split('\\n--- worker log ---')[0])\n"
                "print(v['status'], v['continuation']['code'], v['continuation']['reason'])")
        args = dict(code=code, cwd=str(self.base), timeout=12) if nested else self.args
        block = dict(type='tool_use', id='poll-call', name=name, input=args)
        responses = [SimpleNamespace(stop_reason='tool_use', blocks=[block], text=''),
                     SimpleNamespace(stop_reason='end_turn', blocks=[], text='Continued.')]
        tools = [dict(name=n, input_schema={'type': 'object'}) for n in ('python', 'coding_agent')]
        with contextlib.ExitStack() as stack:
            for var, value in [(agent._TURN_CHANNEL, channel), (agent._TURN_OUTBOUND, []),
                               (agent._TURN_MEDIA_GUARD, {}), (agent._TURN_SILENCE, {}),
                               (agent._TOOL_CATALOG, {t['name']: t for t in tools})]:
                stack.callback(var.reset, var.set(value))
            stack.enter_context(run_context.bind_run(ctx))
            stack.enter_context(mock.patch.object(agent, '_model_call', side_effect=responses))
            stack.enter_context(mock.patch.object(agent, '_notices_block', return_value=''))
            stack.enter_context(mock.patch.object(agent, '_work_loop_continue', return_value=False))
            stack.enter_context(mock.patch.object(agent, '_pre_shell_dirt', return_value={}))
            stack.enter_context(mock.patch.object(agent, '_autocommit_self_edit'))
            stack.enter_context(mock.patch.object(agent.selfgit, 'safety_point'))
            answer = agent._terminal_tool_loop(system='test', messages=[dict(role='user', content='Poll')],
                                               tools=tools, max_iters=2)
        self.assertEqual(answer, 'Continued.')
        self.assertEqual(self.manager.manifest(ctx.run_id)['status'], 'running')
        self.assertEqual(self.manager.outstanding_tools(ctx.run_id), {})
        rows = list(self.manager.events(ctx.run_id))
        self.assertFalse(any(r['kind'] == 'tool_uncertain_error' for r in rows))
        started = [r for r in rows if r['kind'] == 'tool_started' and r.get('tool') == 'coding_agent']
        self.assertEqual(len(started), 1)
        self.assertTrue(started[0]['side_effect'])
        for cid in {started[0]['call_id'], 'poll-call'}:
            event, = (r for r in rows if r['kind'] == 'tool_result' and r['call_id'] == cid)
            text = agent.run_resume.read_full_result_bytes(self.manager, ctx.run_id, event['result']).decode()
            self.assertIn('continuation_refused', text)
            self.assertIn('admitted route', text)
        self.manager.transition(ctx.run_id, 'done', expected='running')

    def test_repeated_direct_poll_returns_to_the_model(self):
        for i in range(2):
            self.dispatch(f'direct-{i}')

    def test_repeated_python_poll_returns_to_the_model(self):
        for i in range(2):
            self.dispatch(f'nested-{i}', nested=True)

    def test_uncertain_operation_outside_checkpoint_inspection_still_stops_the_parent(self):
        with mock.patch.object(forge, '_unit_state', side_effect=runtime.ContinuationRefused('unresolved effect')):
            with self.assertRaises(agent.RunStopped) as stopped:
                self.dispatch('unresolved')
        self.assertEqual(stopped.exception.status, 'in_doubt')
