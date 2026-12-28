"""A scripted voice at the real group/tool boundary. No selections or automatic hints."""
import json
import os
import unittest
from unittest.mock import patch

import archive_repair
import forks_runtime as runtime
import telegram_routes
import test_group_compact_roundtrip as flow
import turns
from test_coverage_vs_current import ROOM
from test_forks_navigation import call, result

agent, runner, life = flow.agent, flow.runner, flow.ml
TOPIC = ROOM + '__topic__17'
RECAP = 'Я обсуждала с Николаем поездку.'
BELIEF = 'Орион: я рассчитываю выехать в пятницу.'
OBJECTION = 'Орион: на пятницу нет билетов.'
OUTCOME = 'Орион: я передумала, отложу выезд до воскресенья.'
EDIT = 'Орион: поправка, на пятницу много билетов.'
ELSEWHERE = 'Орион: в другой теме обсуждают телескопы.'


def ref(hit):
    return dict(address=hit['address'], version=hit['version'])


def navigate(action, **args):
    return 'memory_navigate', dict(corpus='history', action=action, **args)


def link(source, relation, target):
    return 'memory_link', dict(action='connect', relation=relation, **ref(source),
                               target=target['address'], target_version=target['version'])


@unittest.skipUnless(os.name == 'posix', 'Life projection requires flock')
class Journey(unittest.TestCase):
    def setUp(self):
        self.group = flow.OrdinaryGroupCompact()
        self.group.setUp()
        self.addCleanup(self.group.doCleanups)
        self.addCleanup(self.group.tearDown)
        state = life.MEM_DIR / '.state'
        self.enterContext(patch.multiple(turns, BASE=life.BASE, STATE_DIR=state,
                          PATH=state/'turns.jsonl', ARCHIVE_DIR=life.MEM_DIR/'self',
                          _RING=None, _FILE_LINES=0, _ARCHIVED_IDS=set()))
        self.enterContext(patch.multiple(flow.gc, BASE=life.BASE, MEM_DIR=life.MEM_DIR,
                          STATE_DIR=state/'group_context', GROUPS_DIR=life.MEM_DIR/'groups'))
        self.enterContext(patch.object(archive_repair, 'BASE', life.BASE))
        self.enterContext(patch.dict(os.environ, PRAXIS_AUTO_RECALL_K='0', PRAXIS_FORKS_MINILM_DIR=''))
        telegram_routes.observe(ROOM, kind='get_forum_topics_ok', message_id=1)
        self.old = [self._own(1, BELIEF), self.group._msg(2, OBJECTION), self._own(3, OUTCOME)]
        self.group._compact(self.old, summary=RECAP)
        self.sibling = self.group._msg(19, ELSEWHERE, chat=TOPIC)
        self.group._compact([self.sibling], chat=TOPIC, summary='Разговор в соседней теме.')
        for i, chat in [(20, ROOM), (22, TOPIC)]:
            self.group._msg(i, 'Привет!', chat=chat)
            self._own(i + 1, 'Здравствуй!', chat)

    @staticmethod
    def _own(mid, text, chat=ROOM):
        return life.record_message(chat, 'Praxis: ' + text, actor='Praxis', direction='out',
                                   source_id=str(mid), ts=float(mid), is_dm=False)

    def _ask(self, mid, question, script, *, chat=ROOM, pointers=False):
        """The script can pass data between calls only through model-visible responses."""
        calls, errors, first = [], [], []
        schemas = {}

        def provider(role, *, messages, tools, system, **kwargs):
            try:
                self.assertEqual(role, 'voice')
                if not calls:
                    first.append(str((system, messages)))
                    schemas.update({t['name']: t.get('input_schema') for t in tools if 'name' in t})
                    if pointers:
                        for tool in ('memory_navigate', 'memory_link'):
                            self.assertIn(tool, str(system))
                        self.assertIn('call', schemas)
                    else:
                        self.assertIn('memory_navigate', schemas)
                        self.assertIn('memory_link', schemas)
                    request = next(script)
                else:
                    cid, name, args = calls[-1]
                    reply = result(messages, cid)
                    if name == 'describe':
                        self.assertEqual(reply['name'], args['name'])
                        schemas[reply['name']] = reply['input_schema']
                    request = script.send(reply)
                tool, args = request
                schema = schemas[tool]
                self.assertLessEqual(set(schema.get('required', [])), set(args))
                for key, value in args.items():
                    prop = schema['properties'][key]
                    if 'enum' in prop:
                        self.assertIn(value, prop['enum'])
                cid = f'q{mid}-{len(calls)}'
                calls.append((cid, tool, args))
                if pointers and tool != 'describe':
                    return call(cid, 'call', name=tool, args_json=json.dumps(args))
                return call(cid, tool, **args)
            except StopIteration:
                pass
            except Exception as exc:  # voice_turn_envelope converts provider exceptions into failed turns
                errors.append(exc)
            return call(f'close-{mid}', 'end_turn', outcome='done')

        self.group._msg(mid, question, chat=chat)
        route = runner.telegram_topics.route_from_conversation_id(chat)
        with patch.object(runner, '_route_from_state', return_value=route), \
                patch.dict(os.environ, PRAXIS_TOOLS_POINTERS='on' if pointers else 'off'), \
                patch.object(agent.llm, 'chat', provider):
            wake = runner._group_trigger_snapshot(chat, mid=mid, message_ts=float(mid), kind='reply',
                addressed=True, query=question, name='Николай', sender_id=2,
                is_owner=False, known=True, family=False)
            tape = wake.epoch_snapshot
            history, current = runner._group_dialogue(wake.turns_snapshot, exact=True)
            ctx = agent.ChannelContext(chat_id=chat, room_id=ROOM, principal_id=2, is_dm=False,
                addressed=True, address_kind='reply', origin_text=question, origin_message_id=mid,
                address_message_id=mid)
            with flow.fe.bind(chat, tape['anchor'], tape=tape):
                turn = agent.voice_turn_envelope(chat, wake.context_snapshot, 'Николай', ctx=ctx,
                                                 history=history, current_text=current)
        self.addCleanup(flow.work_loop.release, turn.run_id)
        if errors:
            raise errors[0]
        self.assertFalse(turn.failed or turn.deferred, turn)
        self.assertFalse(turn.text)
        self.assertTrue(calls)
        self._receipts(turn.run_id, calls, pointers)
        prompt, = first
        for text in (BELIEF, OBJECTION, OUTCOME, ELSEWHERE):
            self.assertNotIn(text, prompt)
        return prompt

    def _receipts(self, run_id, calls, pointers):
        # Check disk, not just the in-process tool trace. Results are evidence, not new memories.
        record, = [r for r in map(json.loads, turns.PATH.read_text('utf-8').splitlines())
                   if r.get('run_id') == run_id]
        summary = '\n'.join(record['tools'])
        for marker in (BELIEF, OBJECTION, OUTCOME, EDIT, ELSEWHERE, 'life:evt-'):
            self.assertNotIn(marker, summary)
        events = agent._runs().events(run_id, strict=True)
        # A speechless end_turn settles delivery and releases the work_loop slot
        # before the envelope returns. Check the call receipt AND the terminal run.
        closed, = [r for r in events if r['kind'] == 'tool_result' and r['name'] == 'end_turn']
        self.assertEqual(closed['metadata']['outcome'], 'ok')
        terminal = agent._runs().manifest(run_id)['terminal']
        self.assertEqual(terminal['status'], 'done')
        self.assertIn('explicit end_turn', terminal['reason'])
        for cid, tool, args in calls:
            if tool == 'describe':
                continue
            self.assertIn(tool, summary)
            receipts = {r['kind']: r for r in events if r.get('call_id') == cid}
            intent = receipts['tool_started']
            self.assertEqual((intent['tool'], intent['args']), (tool, args))
            self.assertIs(intent['side_effect'], tool == 'memory_link')
            dispatch = receipts['tool_dispatch']
            self.assertEqual(dispatch['model_request']['tool'], 'call' if pointers else tool)
            self.assertEqual(dispatch['receipt']['status'], 'entered')
            outcome = receipts['tool_result']
            shown = result_from_text(receipts['tool_model_response']['text'])
            self.assertEqual(outcome['metadata']['outcome'], 'ok' if shown['ok'] else 'refused')
            if tool == 'memory_navigate':
                self.assertEqual(outcome['result']['projection'], 'memory_navigate')

    def _author(self):
        for tool in ('memory_navigate', 'memory_link'):
            yield 'describe', dict(name=tool)
        found = yield navigate('search', query='Орион', mode='fts')
        hits = sorted(found['results'], key=lambda r: r['ts'])
        self.assertEqual([r['text'] for r in hits], [r['text'] for r in self.old])
        self.assertTrue(all(r['covered'] and r['chat'] == ROOM for r in hits))
        belief, objection, outcome = hits
        for request in (link(objection, 'objection', belief), link(outcome, 'outcome', objection)):
            receipt = yield request
            self.assertTrue(receipt['ok'] and receipt['changed'], receipt)
        repeated = yield request
        self.assertTrue(repeated['ok'] and not repeated['changed'])
        page = yield navigate('follow', limit=1, **ref(objection))
        self.assertEqual(page['next_offset'], 1)
        cursor = dict(offset=page['next_offset'],link_version=page['link_version'])
        last = yield navigate('follow', limit=1, **cursor, **ref(objection))
        self.assertIsNone(last['next_offset'])
        self.assertNotEqual(last['results'][0]['address'],page['results'][0]['address'])
        withdrawn = yield request[0], dict(request[1],action='disconnect')
        self.assertTrue(withdrawn['ok'] and withdrawn['changed'])
        stale = yield navigate('follow', limit=1, **cursor, **ref(objection))
        self.assertEqual(stale['reason'],'links_changed_restart_follow')
        restored = yield request
        self.assertTrue(restored['ok'] and restored['changed'])

    def _retrace(self):
        # No retained hit, version, or selection is given to the next turn.
        found = yield navigate('search', query='воскресенья', mode='fts')
        outcome, = found['results']
        self.assertIn(OUTCOME, outcome['text'])
        trail = yield navigate('follow', **ref(outcome))
        objection, = trail['results']
        self.assertEqual((objection['direction'], objection['relation']), ('outgoing', 'outcome'))
        self.assertIn(OBJECTION, objection['text'])
        both = yield navigate('follow', **ref(objection))
        self.assertCountEqual([(h['direction'], h['relation'], h['text']) for h in both['results']],
              [('outgoing', 'objection', self.old[0]['text']), ('incoming', 'outcome', outcome['text'])])
        belief = next(h for h in both['results'] if h['direction'] == 'outgoing')
        opened = yield navigate('open', **ref(belief))
        self.assertEqual(opened['results'][0]['text'], self.old[0]['text'])
        self.outcome, self.objection = ref(outcome), ref(objection)

    def _after_edit(self):
        found = yield navigate('search', query='билетов', mode='fts')
        correction, = found['results']
        self.assertIn(EDIT, correction['text'])
        self.assertNotEqual(ref(correction), self.objection)
        stale = yield navigate('open', **self.objection)
        self.assertFalse(stale['ok'])
        self.assertNotIn(OBJECTION, str(stale))
        trail = yield navigate('follow', **self.outcome)
        self.assertTrue(trail['ok'], trail)
        self.assertEqual(trail['results'], [], 'an assertion must not silently move to the edit')

    def _neighbor(self):
        found = yield navigate('search', query='Орион', mode='fts')
        self.assertEqual([h['text'] for h in found['results']], [self.sibling['text']])
        wrong = yield navigate('open', **self.outcome)
        self.assertFalse(wrong['ok'])
        self.assertNotIn(OUTCOME, str(wrong))

    def test_find_author_recover_follow_and_correct(self):
        with runtime.Store() as store:
            store.import_room(ROOM)
            with runtime.activate(store):
                prompt = self._ask(30, 'Что мы решили по Ориону?', self._author(), pointers=True)
                self.assertIn(RECAP, prompt)
        projections = list(store.path.parent.glob('forks*.sqlite3*'))
        self.assertIn(store.path, projections)
        for db in projections:
            db.unlink()  # isolated disposable copies; keep all canonical JSONL and Markdown
        turns._reset()
        with runtime.Store() as recovered:
            recovered.import_room(ROOM)
            with runtime.activate(recovered):
                self.assertIn(RECAP, self._ask(31, 'Почему мы едем в воскресенье?', self._retrace()))
                self.group._edit(2, EDIT, ts=32.)
                prompt = self._ask(33, 'Ты видела поправку?', self._after_edit())
                self.assertIn(EDIT, prompt)
                self.assertNotIn(RECAP, prompt)
                neighbor = self._ask(34, 'О чём тут речь?', self._neighbor(), chat=TOPIC)
                self.assertNotIn(EDIT, neighbor)


def result_from_text(text):
    return json.JSONDecoder().raw_decode(text.lstrip())[0]
