"""Offline cross-checks for independent work and the edition's transport boundaries."""
import contextvars
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import agent
import forge
import forge_liveness
import hour_focus
import llm
from deskd import freeze, telegram_revisions
from localharness import botapi, room_orientation


class SelectedHour(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        for args in (['init', '-q'], ['-c', 'user.name=Fixture', '-c', 'user.email=test@local.invalid',
                                      '-c', 'commit.gpgsign=false', 'commit', '-qm', 'seed', '--allow-empty']):
            subprocess.run(['git', *args], cwd=self.repo, check=True)
        for name, value in (('STATE_DIR', self.root), ('TASKS_DIR', self.root/'tasks')):
            ctx = patch.object(forge, name, value)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.tid = 'code-1234abcd'
        self.task = dict(id=self.tid, root=str(self.repo), status="active", goal="fixture",
                         max_active_workers=2, scope="local")
        forge._save_task(self.task)
        self.directory = forge._task_dir(self.tid)

    def choose(self, scope='owner', **kw):
        who = SimpleNamespace(principal_id=agent.PRAXIS_SELF_PRINCIPAL, scope=scope)
        plan = dict(next_hour=True, next_action='fix test', checks=['red'], accepted_result='facts', **kw)
        with patch('run_context.current_run', return_value=who):
            return agent.tool_coding_swarm(self.tid, action='checkpoint', plan=json.dumps(plan))

    def test_explicit_selection_once_at_durable_start(self):
        self.assertIn('requires', self.choose('group'))
        self.assertFalse(hour_focus._pointer().exists())
        self.assertTrue(json.loads(self.choose())['selected_for_hour'])
        text, receipt = hour_focus.context('hour-1')
        self.assertIn('fix test', text)
        self.assertIn('"same_clean_tree":true', text)
        self.assertIn('facts', text)
        self.assertTrue(hour_focus.context('hour-2')[0])
        hour_focus.delivered(receipt)
        self.assertEqual(hour_focus.context('hour-2'), ('', None))

    def test_wrong_revision_dirty_tree_pause_and_rewrite(self):
        self.choose()
        (self.repo/'dirty.txt').write_text('change')
        self.assertIn('"same_clean_tree":false', hour_focus.context('a')[0])
        ctrl = self.directory/'control.json'
        forge._atomic_json(ctrl, {'action':'pause'})
        self.assertFalse(hour_focus.context('a')[0])
        ctrl.unlink()
        self.task['goal'] = 'another task'
        forge._save_task(self.task)
        self.assertFalse(hour_focus.context('a')[0])
        self.choose()
        path = self.directory/'coordinator-checkpoint.json'
        row = json.loads(path.read_bytes())
        row['revision'] += 1
        forge._atomic_json(path, row)
        self.assertFalse(hour_focus.context('a')[0])

    def test_card_revision_age_and_cancellation(self):
        card = dict(id='w1', revision=1, status='running')
        with patch('work_store.card', return_value=card):
            self.choose(work_id='w1')
            self.assertTrue(hour_focus.context('h')[0])
            card['revision'] += 1
            self.assertFalse(hour_focus.context('h')[0])
            card['status'] = 'cancelled'
            self.assertFalse(json.loads(self.choose(work_id='w1'))['selected_for_hour'])
        self.choose()
        with patch('hour_focus.time.time',return_value=0):
            self.assertFalse(hour_focus.context('h')[0])
        self.task['status'] = 'cancelled'
        forge._save_task(self.task)
        self.assertFalse(hour_focus.context('h')[0])


class Edition(unittest.TestCase):
    def test_ping_only_empty_kimi(self):
        for model, error, calls in (('k3.1-pro', llm.EmptyResponseError('short'), [1,16]),
                                    ('k3.1-pro', PermissionError('401'), [1]),
                                    ('other', llm.EmptyResponseError('short'), [1])):
            settings = {'roles':{'main':dict(framework='fake',model=model)}}
            with patch.object(llm, '_config', return_value=settings), patch.object(llm, '_usage_add'), \
                    patch.object(llm, '_protocol', return_value='anthropic'), \
                    patch.object(llm, '_call', side_effect=[error, SimpleNamespace(usage={})]) as ask:
                self.assertEqual(llm.ping('main')[0], len(calls)==2)
                self.assertEqual([x.kwargs['max_tokens'] for x in ask.call_args_list], calls)

    def test_terminal_result_requires_an_outcome(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for raw, expected in (('{',False), ('[]',False), ('{"status":[]}',False),
                                  ('{"status":"running"}',False), ('{"status":"done"}',True)):
                (directory/'result.json').write_text(raw)
                self.assertEqual(forge_liveness.has_terminal_result(directory), expected)

    def test_real_transport_hooks_preserve_child_key(self):
        context = contextvars.ContextVar('execution', default=None)
        proxy = SimpleNamespace(_TELETHON={}, _TOOL_EXECUTION=context)
        bot = Mock()
        desks = SimpleNamespace(default=SimpleNamespace(speaker="window"), find=lambda ref:None)
        botapi.install(proxy,desks,bot)
        token = context.set({'idempotency_key':'child-1'})
        try:
            proxy._TELETHON['send_file'](__file__, to='777')
            proxy._TELETHON['send_message']('777','fixture')
        finally:
            context.reset(token)
        self.assertEqual(bot.deliver_file.call_args.kwargs['delivery_key'],'child-1')
        self.assertEqual(bot.deliver_text.call_args.kwargs['delivery_key'],'child-1')
        proxy._TELETHON['send_message']('777','another')
        self.assertNotIn('delivery_key',bot.deliver_text.call_args.kwargs)

    def test_media_replay_waits_for_text_and_keeps_receipt(self):
        with patch.object(agent, '_runs') as runs, patch.object(agent,'_delivery_evidence') as history:
            manager = runs.return_value
            manager.iter_events.return_value = []
            manager.manifest.return_value = {'status':'running'}
            history.return_value = {'pending_text_chunks':[{'index':1}]}
            self.assertEqual(agent.run_delivery_media_retry_policy('r','q'),'hold')
            history.return_value = {}
            self.assertEqual(agent.run_delivery_media_retry_policy('r','q'),'retry')
            history.side_effect = ValueError('no proof')
            self.assertEqual(agent.run_delivery_media_retry_policy('r','q'),'hold')

    def test_flat_forum_checks_account_edits_deletes_and_freeze(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            key = '-100123__topic__2'
            path = tree/'memory/groups'/f'{key}.jsonl'
            path.parent.mkdir(parents=True)
            row = dict(text='old',source_message_id='34',telegram_account='123')
            freeze.bind(tree, '123')
            def inspect():
                path.write_text(json.dumps(row)+'\n', encoding='utf8')
                topic = room_orientation.Topic(key,2,'other',1)
                room_orientation._last_message(tree,topic)
                return topic.text
            self.assertEqual(inspect(),'old')
            telegram_revisions.before(tree,'123',key,34,1)
            self.assertFalse(inspect())
            telegram_revisions.complete(tree,'123',key,34,1)
            self.assertFalse(inspect())
            row.update(revision=1,text='new')
            self.assertEqual(inspect(),'new')
            freeze.bind(tree,'124')
            self.assertFalse(inspect())
            freeze.bind(tree,'123')
            telegram_revisions.before(tree,'123',key,34,-1)
            telegram_revisions.complete(tree,'123',key,34,-1)
            self.assertFalse(inspect())

    def test_idle_push_coalesces_and_retains_queue(self):
        from collections import deque
        import threading
        from localharness import inbox_wake
        with tempfile.TemporaryDirectory() as tmp, inbox_wake.InboxWake(tmp,notes_only=True) as idle:
            idle.enable_push()
            bot = botapi.BotTransport.__new__(botapi.BotTransport)
            bot._queue_lock = threading.Lock()
            bot._pending_set, bot._pending = set(), deque()
            bot._wake_consumer = idle.notify
            bot._enqueue('a')
            bot._enqueue('a')
            bot._enqueue('b',urgent=True)
            self.assertTrue(idle.wait(.1))
            self.assertFalse(idle.wait(.01))
            self.assertEqual([bot.pop_pending() for _ in range(3)], ['b','a',None])
            timer = threading.Timer(.04, bot._enqueue, args=('c',))
            timer.start()
            try:
                self.assertTrue(idle.wait(.8))
                self.assertEqual(bot.pop_pending(),'c')
            finally:
                timer.join()
