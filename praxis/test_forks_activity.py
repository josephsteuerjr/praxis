"""Synthetic Telegram DM → Life hit → reviewed run sources → exact tool evidence."""
import os
import unittest
from dataclasses import replace

import forks_activity
import memory_life as life
import run_context
import test_forks_navigation as nav
import test_forks_run_review as review


def runs(hit, action='follow', **args):
    return nav.lookup(corpus='runs', action=action, address=hit['address'], version=hit['version'], **args)


@unittest.skipUnless(os.name == 'posix', 'requires POSIX evidence reads')
class Activity(unittest.TestCase):
    def setUp(self):
        turn = self.turn = nav.Navigation()
        self.addCleanup(turn.doCleanups)
        turn.setUp()
        self.addCleanup(turn.tearDown)
        # Use the real turn's store and manager, not Review's mock store.
        self.cli = review.Review()
        self.cli.base, self.cli.manager = turn.tmp, turn.manager
        for chat, mid, text in [('42', 71, 'Отправили отчёт?'), ('42', 72, 'Отправили отчёт уже?'),
                                ('43', 71, 'Соседний диалог')]:
            life.record_message(chat, text, actor='author', is_dm=True, source_id=str(mid), ts=float(mid),
                                dedupe_key=f'telegram:{chat}:{mid}:in')
        turn.start()
        page = nav.lookup(corpus='history', action='search', mode='fts', query='отчёт')
        self.assertTrue(page['ok'], page)
        self.questions = {int(row['source_id']): row for row in page['results']}
        self.assertEqual(set(self.questions), {71, 72})

    def publish(self, rid, mid, text, recap=None):
        self.cli.start(rid, origin_message_ids=(mid,))
        self.cli.tool(rid, 'inspect', text)  # same call_id and result-0001 in each run
        self.turn.manager.transition(rid, 'done')
        if recap:
            self.turn.manager.write_recap(rid, recap, promote=False)
        return self.cli.inventory('--run', rid)

    def check_sources(self, mid, *expected):
        page = runs(self.questions[mid])
        self.assertTrue(page['ok'], page)
        self.assertCountEqual([(r['run_id'], r['address'], r['version'], r['relation']) for r in page['results']],
                              [(c['address'].split(':')[1], c['address'], c['version'], 'origin_reference')
                               for c in expected])
        bodies = {c['address']: (self.turn.tmp / c['path']).read_text('utf-8') for c in expected}
        for row in page['results']:
            opened, = runs(row, 'open')['results']
            self.assertEqual(opened['text'], bodies[row['address']])
        return page

    def test_exact_origins_multiple_pins_and_revocation_without_rebuild(self):
        first, recap = self.publish('one', 71, 'Только черновик', 'Проверили черновик')
        second, hidden = self.publish('two', 72, 'Доставлено', 'Unreviewed summary')
        more, = self.publish('again', 71, 'Ждём согласования')
        self.publish('orphan721', 71, 'Unreviewed result')
        forks_activity.refresh(self.turn.tmp, '42')
        for source in (first, recap, second, more):
            self.cli.approve(source)
        page = self.check_sources(71, first, recap, more)
        self.assertNotIn('orphan721', str(page))
        self.assertNotIn('Unreviewed result', str(page))
        self.assertNotIn(hidden['address'], str(self.check_sources(72, second)))
        sibling, = runs(first)['results']
        self.assertEqual((sibling['address'], sibling['version']), (recap['address'], recap['version']))
        self.assertEqual(runs(sibling, 'open')['results'][0]['text'], 'Проверили черновик\n')
        self.assertEqual(runs(second)['results'], [])  # no self-edge or unreviewed recap
        cursor = runs(self.questions[71], limit=1)
        self.assertEqual(cursor['next_offset'], 1)
        self.cli.invoke('revoke', first['address'])
        self.assertFalse(runs(first)['ok'])
        self.assertFalse(runs(first, 'open')['ok'])
        self.assertFalse(runs(self.questions[71], offset=1, link_version=cursor['link_version'])['ok'])
        self.check_sources(71, recap, more)

    def test_reviewed_source_requires_run_manager_uniqueness_without_index(self):
        import run_manager
        source, = self.publish('one', 71, 'markeramber')
        self.cli.approve(source)
        folder = self.turn.manager.path('one')
        root = folder.parent.parent
        other = root / '1900-01'
        other.mkdir()
        for alias, target in [(root / '9999-alias', folder.parent), (other / 'one', folder)]:
            alias.symlink_to(target, target_is_directory=True)
            self.assertEqual(len(run_manager.manifest_paths(root, 'one')), 2)
            self.assertFalse(runs(source, 'open')['ok'])
            self.assertFalse(nav.lookup(corpus='runs', action='search', mode='fts', query='markeramber').get('results'))
            alias.unlink()
            self.assertEqual(runs(source, 'open')['results'][0]['text'], 'markeramber')
        self.assertFalse(list((root.parent / '.state').glob('forks-activity*')))

    def test_owner_scope_alone_and_same_number_in_another_dm_do_not_join(self):
        source, = self.publish('private', 71, 'Private marker')
        self.cli.approve(source)
        forks_activity.refresh(self.turn.tmp, '42', ids=['private'])
        self.check_sources(71, source)
        other, = nav.lookup(corpus='places', action='search', query='Соседний', mode='fts')['results']
        self.assertEqual((other['chat'], str(other['source_id'])), ('43', '71'))
        self.assertFalse(runs(other)['ok'])
        seed = self.questions[71]
        self.assertFalse(runs(dict(seed, version=self.questions[72]['version']))['ok'])
        with run_context.bind_run(replace(self.turn.current, delivery_chat_id='43')):
            self.assertFalse(runs(seed)['ok'])
        self.turn.bind(replace(self.turn.ctx, owner=False, _scope_override='owner'))
        self.assertFalse(runs(seed)['ok'])
        self.turn.bind(self.turn.ctx)
        self.turn._delete(71, chat='42')
        self.assertFalse(runs(seed)['ok'])

    def test_same_size_replacement_and_missing_file_invalidate_hot_links(self):
        changed, = self.publish('changed', 71, 'amber')
        missing, = self.publish('missing', 72, 'silver')
        self.cli.approve(changed)
        self.cli.approve(missing)
        forks_activity.refresh(self.turn.tmp, '42')
        self.check_sources(71, changed)
        self.check_sources(72, missing)
        (self.turn.tmp / changed['path']).write_bytes(b'glass')
        (self.turn.tmp / missing['path']).unlink()
        for mid, source in [(71, changed), (72, missing)]:
            page = runs(self.questions[mid])
            self.assertFalse(page.get('results'))
            self.assertNotIn(source['address'], str(page))
            self.assertFalse(runs(source, 'open')['ok'])

    def test_late_recap_needs_new_review_even_if_result_bytes_are_unchanged(self):
        old, = self.publish('late', 71, 'amber')
        self.cli.approve(old)
        forks_activity.refresh(self.turn.tmp, '42')
        self.check_sources(71, old)
        self.turn.manager.write_recap('late', 'Later observation', promote=False)
        self.assertFalse(runs(self.questions[71]).get('results'))
        forks_activity.refresh(self.turn.tmp, '42', ids=['late'])
        self.assertFalse(runs(self.questions[71]).get('results'))
        current, _ = self.cli.inventory('--run', 'late')
        self.assertEqual(current['sha256'], old['sha256'])
        self.assertNotEqual(current['version'], old['version'])
        self.cli.approve(current)
        self.assertFalse(runs(old, 'open')['ok'])
        self.check_sources(71, current)

    def test_from_decision_to_check_and_back_to_recorded_sequence(self):
        import hashlib
        import json
        from unittest.mock import patch
        import forks_activity_facts as facts
        from telegram_outbox import stable_random_id
        m = self.turn.manager
        for rid, mid, answer, count in [('blue', 91, 'Я передумала: переносим на май', 0),
                                        ('green', 92, 'Я передумала: переносим на июнь', 3)]:
            self.cli.start(rid, origin_message_ids=[71])
            m.append_event(rid, 'model_started', call_id='m1', message_count=46)
            m.append_event(rid, 'model_failed', call_id='m1', linked_not_dispatched=True)
            m.append_event(rid, 'model_started', call_id='m2')
            m.append_event(rid, 'model_completed', call_id='m2', model='voice-1', duration_ms=90,
                           usage={'schema': 2, 'input_tokens': 500})
            m.start_tool(rid, 'c1', 'inspect', {'unused': 'not public'}, side_effect=False)
            m.store_result(rid, f'Свободно мест: {count}', name='inspect', call_id='c1', metadata={'outcome': 'ok'})
            key = f'telegram-outbox:{rid}:tool:c2'
            m.start_tool(rid, 'c2', 'reply', {'text': answer}, side_effect=True, idempotency_key=key)
            ctx = m.context(rid).to_dict()
            origin = {k: ctx[k] for k in ('principal_id', 'scope', 'origin_chat_id', 'origin_message_ids', 'delivery_chat_id')}
            entry = dict(run_id=rid, call_id='c2', key=key, kind='text', tool='reply', purpose='tool:reply',
                         peer_id=42, topic_id=None, random_id=stable_random_id(key),
                         payload=dict(text=answer, sha256=hashlib.sha256(answer.encode()).hexdigest()))
            intent = dict(schema='praxis.direct-outbox-intent.v1', entry=entry, origin=origin, projection={})
            accepted = dict(schema='praxis.direct-outbox-projection.v1', key=key, message_id=mid, projection='ok')
            m.store_result(rid, json.dumps(intent), name='telegram-outbox-intent', call_id='c2',
                           event_kind='direct_outbox_intent')
            proof = m.store_result(rid, json.dumps(accepted), name='telegram-outbox-projection', call_id='c2',
                                   event_kind='direct_outbox_projection')
            m.store_result(rid, 'not reviewed', name='reply', call_id='c2')
            m.append_event(rid, 'delivery_skipped')
            self.cli.close(rid, answer)
            life.record_message('42', 'Praxis: ' + answer, actor='Praxis', direction='out', is_dm=True,
                                source_id=str(mid), ts=float(mid), dedupe_key=f'telegram:42:{mid}:out')
            check, _, recap = self.cli.inventory('--run', rid)
            self.cli.approve(check)
            self.cli.approve(recap)
        forks_activity.refresh(self.turn.tmp, '42')
        hit, = nav.lookup(corpus='history', action='search', mode='fts', query='июнь')['results']
        with patch.object(facts, 'load', wraps=facts.load) as loads:
            evidence, after = runs(hit)['results']
            self.assertEqual([c.args[2] for c in loads.call_args_list], ['green'])
        self.assertEqual(evidence['relation'], 'reply_receipt')
        self.assertLess(evidence['seq'], evidence['reply_receipt_seq'])
        self.assertLess(evidence['reply_receipt_seq'], after['seq'])
        self.assertEqual(runs(evidence, 'open')['results'][0]['text'], 'Свободно мест: 3')
        self.assertEqual(runs(after, 'open')['results'][0]['text'], answer + '\n')
        page = runs(evidence, 'trace', limit=3)
        more = runs(evidence, 'trace', limit=3, offset=page['next_offset'], link_version=page['link_version'])
        steps = page['results'] + more['results']
        self.assertEqual([s['kind'] for s in steps], ['model_started', 'model_failed', 'model_started',
                                                      'model_completed', 'tool_result', 'recap_written'])
        self.assertTrue(steps[1]['not_dispatched'])
        self.assertEqual(steps[3]['usage'], {'schema': 2, 'input_tokens': 500})
        self.assertNotIn('message_count', str(steps))
        self.assertNotIn('not reviewed', str(steps))
        self.assertNotIn('not public', str(steps))
        match = nav.lookup(corpus='runs', action='filter', query='tool:inspect model:voice-1 status:done outcome:ok')
        self.assertCountEqual([r['run_id'] for r in match['results']], ['blue', 'green'])
        for term in ('tool:reply', 'tool:inspect outcome:failed', 'model:absent'):
            self.assertEqual(nav.lookup(corpus='runs', action='filter', query=term)['results'], [])
        (m.path(rid) / proof['path']).unlink()
        lost = runs(hit)
        self.assertFalse(lost['results'])
        self.assertTrue(lost['coverage']['partial'])
        self.assertTrue(runs(evidence, 'open')['ok'])

    def test_torn_wal_transaction_restore_and_stale_sql(self):
        import sqlite3
        from unittest.mock import patch
        first, = self.publish('one', 71, 'first')
        second, = self.publish('two', 72, 'second')
        for c in [first, second]:
            self.cli.approve(c)
        root = self.turn.tmp / 'memory'
        forks_activity.refresh(self.turn.tmp, '42')
        with forks_activity._index(root, '42', write=True) as db:
            db.execute('UPDATE message SET mid=71 WHERE run_id="two"')
        self.check_sources(71, first)
        with patch.object(forks_activity, '_replace', side_effect=sqlite3.OperationalError), self.assertRaises(sqlite3.Error):
            forks_activity.refresh(self.turn.tmp, '42')
        self.check_sources(71, first)
        wal = self.turn.manager.path('one') / 'events.jsonl'
        before = wal.read_bytes()
        wal.write_bytes(before + b'{')
        self.assertEqual(forks_activity.refresh(self.turn.tmp, '42', ['one'])['excluded_or_unavailable'], 1)
        self.check_sources(71)
        wal.write_bytes(before)
        forks_activity.refresh(self.turn.tmp, '42')
        self.check_sources(71, first)
        self.check_sources(72, second)
        db_path, = (root / '.state').glob('forks-activity-*.d/*.sqlite3')
        db_path.unlink()
        self.assertFalse(runs(self.questions[71])['ok'])
        self.assertTrue(runs(first, 'open')['ok'])
        forks_activity.refresh(self.turn.tmp, '42')
        self.check_sources(71, first)

    def test_wal_change_on_second_source_invalidates_the_first(self):
        from unittest.mock import patch
        import forks_runs
        first, recap = self.publish('one', 71, 'first', 'second')
        self.cli.approve(first)
        self.cli.approve(recap)
        forks_activity.refresh(self.turn.tmp, '42')
        read = forks_runs.read_evidence_bytes

        def append(path, **kw):
            if path.name == 'RECAP.md':
                self.turn.manager.append_event('one', 'observation', projection='desk')
            return read(path, **kw)

        with patch.object(forks_runs, 'read_evidence_bytes', side_effect=append):
            page = runs(self.questions[71])
            self.assertFalse(page.get('results'))
            self.assertNotIn(first['address'], str(page))

    def test_operator_cli_hints_do_not_consume_or_approve(self):
        import io
        import json
        from contextlib import redirect_stdout
        from unittest.mock import patch
        import forks_runs

        def build(*args):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(forks_activity.main(['--base', str(self.turn.tmp), '--owner-id', '42', *args]), 0)
            return json.loads(buf.getvalue())

        self.cli.invoke('watch', 'on')
        first, = self.publish('one', 71, 'first')
        self.assertEqual(build('--pending')['updated'], 1)
        self.check_sources(71)
        self.assertEqual(self.cli.inventory('--consume'), [first])
        self.assertEqual(build('--pending')['updated'], 0)
        self.cli.approve(first)
        self.check_sources(71, first)
        self.assertEqual(build('--run', 'one')['updated'], 1)
        self.assertGreaterEqual(build('--all')['updated'], 1)
        self.turn.select(forks_runs.RunSelection('one', first['sha256'], 'result-0001'))
        self.check_sources(71)
        self.assertTrue(runs(first, 'open')['ok'])
        self.cli.approve(first)
        original = forks_runs._checked

        def revoke(snapshot, choice):
            item = original(snapshot, choice)
            self.cli.invoke('revoke', first['address'])
            return item

        with patch.object(forks_runs, '_checked', side_effect=revoke):
            self.assertFalse(runs(self.questions[71])['ok'])
