"""Synthetic desktop admission, exact Bot API cuts and reversible storage."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import patch

import forks_history
import forks_navigation
import forks_service as svc
import frame_language
import group_context as gc
import memory_life as life
from test_coverage_vs_current import Base


class Edition(Base):
    def setUp(self):
        super().setUp()
        self.state = life.MEM_DIR / '.state'
        self.mirrors = {}
        self.revisions = {}
        self.enterContext(patch.multiple(gc, BASE=self.tmp, MEM_DIR=life.MEM_DIR,
                                         GROUPS_DIR=life.MEM_DIR / 'groups',
                                         STATE_DIR=self.state / 'group_context'))
        self.enterContext(patch.object(svc, '_BOUND_ACCOUNT', '99'))
        self.enterContext(patch.object(life, 'botapi_archive_guard', self.guard))
        self.enterContext(patch.object(life, '_FOLD_OFFERS', self.state / 'fold_offers.json'))

    @contextmanager
    def guard(self, account, chat):
        yield self.revisions.setdefault((account, chat), dict(blocked=set(), owner_id='11'))

    def say(self, mid, body, *, chat='-55', account='99', rev=0):
        dm = chat.isdecimal()
        path = gc.GROUPS_DIR / (chat + '.jsonl')
        path.parent.mkdir(parents=True, exist_ok=True)
        book = self.mirrors.setdefault(path, {})
        book[account, mid] = dict(source='botapi', sender_name='A', text=body,
            source_message_id=str(mid), outgoing=False, revision=rev, edited=rev>0,
            deleted=rev<0, telegram_account=account,
            source_audience=dict(chat=chat, is_dm=dm, owner=chat=='11', owner_id='11'))
        path.write_bytes(b''.join(json.dumps(row).encode()+b'\n' for row in book.values()))
        with self.guard(account, chat) as status:
            status[str(mid)] = (rev, 0)
        suffix = ':delete' if rev < 0 else f':edit:{rev}' if rev else ''
        return life.record_message(chat, body if dm or rev<0 else 'A: ' + body,
            actor='Telegram' if rev<0 else 'A', source='botapi',
            source_id=str(mid)+suffix, telegram_account=account, is_dm=dm, revision_order=rev,
            dedupe_key=f'botapi:{chat}:{mid}:in:{account}'+suffix, ts=100+mid+max(0, rev))

    def read(self, chat='-55', account='99', **args):
        dm = chat.isdecimal()
        ctx = SimpleNamespace(chat_id=chat, room_chat_id=chat, scope='owner' if dm else 'group',
                              is_dm=dm, telegram_group_source='' if dm else 'botapi:' + account)
        params = dict(action='search', query='topic', mode='fts', version='', address='',
                      corpus='history', limit=5, offset=0)
        params.update(args)
        return forks_navigation.navigate(ctx, None, ordinary_group=not dm, owner='11',
                                         edition_botapi_account=account if dm else '', **params)

    def test_scoped_group_legacy_import_fold_edit_and_reentry(self):
        first = self.say(1, 'topic first')
        other = self.say(1, 'topic foreign', account='98')
        self.say(2, 'topic next')
        svc.maintain('enable')
        with svc.service() as store:
            self.assertEqual({tuple(row) for row in store.db.execute(
                'SELECT peer,id FROM ev WHERE mid=1 AND current=1')},
                {('botapi:99:-55', first['id']), ('botapi:98:-55', other['id'])})
            self.assertEqual(forks_history.navigate(store, '-55', action='browse')['results'], [])
            self.assertEqual([r['text'] for r in self.read(account='98')['results']], ['A: topic foreign'])
            draft = life.group_compact_prepare('-55', 1, 2, botapi_account='99')
            self.assertEqual(draft['count'], 2)
            result = life.group_compact_write('-55', draft['snapshot'], 'Scoped recap', botapi_account='99')
            self.assertTrue(result['ok'], result)
            def snapshot(account):
                with self.guard(account, '-55') as status:
                    return life.epoch_snapshot('-55', botapi_account=account, revisions=status)
            self.assertIn('Scoped recap', snapshot('99')['summary'])
            self.assertNotIn('Scoped recap', snapshot('98')['summary'])
            self.assertTrue(all(hit['covered'] for hit in self.read()['results']))
            before = snapshot('99')['botapi_store_cut']
            self.revisions['99', '-55']['1'] = (1, 1)
            self.assertNotEqual(snapshot('99')['botapi_store_cut'], before)
            self.assertFalse(snapshot('99')['summary'])
            self.assertNotIn('topic first', repr(self.read()))
            self.say(1, 'topic edited', rev=1)
            self.assertFalse(snapshot('99')['summary'])
            self.assertIn('topic edited', repr(self.read()))
            draft = life.prepare_authored_fold('-55', compact_id=result['compact_id'])
            self.assertEqual(draft['kind'], 'refresh', draft)
            self.assertEqual({r['text'] for r in draft['sources']}, {'A: topic edited', 'A: topic next'})
            self.revisions['99', '-55']['1'] = (2, 1)
            self.assertFalse(life.apply_authored_fold('-55', draft['selection'], 'not current')['ok'])
            self.revisions['99', '-55']['1'] = (1, 0)
            updated = life.apply_authored_fold('-55', draft['selection'], 'Verified correction')
            self.assertTrue(updated['ok'], updated)
            self.assertFalse(store.stale_candidate('-55'))
            self.assertIn('Verified correction', snapshot('99')['summary'])
            self.assertNotIn('Verified correction', snapshot('98')['summary'])
            self.say(1, '[deleted]', rev=-1)
            self.assertNotIn('topic edited', repr(self.read()))
            deletion = life.prepare_authored_fold('-55', compact_id=updated['compact_id'])
            self.assertEqual({r['text'] for r in deletion['sources']}, {'[deleted]', 'A: topic next'})
            final = life.apply_authored_fold('-55', deletion['selection'], 'Only the second remains')
            self.assertTrue(final['ok'], final)
            self.assertFalse(store.stale_candidate('-55'))
            self.assertIn('Only the second remains', snapshot('99')['summary'])
        svc.maintain('verify')
        with svc.service():
            self.assertEqual([r['text'] for r in self.read()['results']], ['A: topic next'])
            self.assertEqual([r['text'] for r in self.read(account='98')['results']], ['A: topic foreign'])
        self.assertEqual(svc.maintain('rollback')['mode'], 'legacy')
        self.assertIn('Only the second remains', snapshot('99')['summary'])
        self.assertNotIn('Only the second remains', snapshot('98')['summary'])
        self.assertEqual(svc.maintain('enable')['mode'], 'active')

    def test_actual_dm_summary_note_and_account_after_rollback(self):
        import agent
        def prompt():
            with patch.object(agent, '_RUN_MANAGER', agent.run_manager.RunManager(self.tmp)):
                return repr(agent._build_prompt_parts(chat_id='11', speaker='A', is_dm=True, owner=True))
        self.say(1, 'topic first', chat='11')
        self.say(3, 'topic tail', chat='11')
        path = gc.GROUPS_DIR / '11.jsonl'
        note = dict(source='window', sender_name='A', source_message_id='desk-1', text='window note',
                    outgoing=False, telegram_account='99',
                    source_audience=dict(chat='11', is_dm=True, owner=True, owner_id='11'))
        self.mirrors[path]['99', 'desk-1'] = note
        with path.open('ab') as stream:
            stream.write(json.dumps(note).encode()+b'\n')
        life.record_message('11', 'window note', actor='A', source='window', source_id='desk-1',
                            dedupe_key='window:11:desk-1:in:99', is_dm=True, telegram_account='99', ts=102)
        svc.maintain('enable')
        marker = 'witness-for-account-99'
        with svc.service():
            draft = life.prepare_authored_fold('11', source_kind='hot')
            self.assertEqual([r['line'] for r in draft['sources']], ['topic first', 'window note'])
            result = life.apply_authored_fold('11', draft['selection'], marker)
            self.assertTrue(result['ok'], result)
            self.assertIn(marker, agent.read_summary('11'))
            self.assertIn(marker, prompt())
            with self.guard('99', '11') as revisions:
                stamp = life.botapi_store_cut('11', '99', revisions)
                revisions['1'] = (1, 1)
                self.assertNotEqual(stamp, life.botapi_store_cut('11', '99', revisions))
                self.assertNotIn(marker, agent.read_summary('11'))
                revisions['1'] = (0, 0)
        svc.maintain('rollback')
        with svc.service():
            self.assertIn(marker, prompt())
            self.say(4, 'new tail', chat='11')
            saved = life.prepare_authored_fold('11', source_kind='hot')
            self.assertEqual(saved['previous_compact']['recap'], marker)
            svc.bind_account('98')
            self.say(1, 'topic replacement', account='98', chat='11')
            self.say(2, 'second replacement', account='98', chat='11')
            self.assertNotIn(marker, agent.read_summary('11'))
            self.assertNotIn(marker, prompt())
            for draft in (life.prepare_authored_fold('11', source_kind='hot'), life.prepare_repair_fold('11')):
                self.assertEqual(draft['reason'], 'botapi_scope_unavailable')
                self.assertFalse(draft['sources'])
                self.assertNotIn(marker, repr(draft))
            self.assertFalse(life.apply_authored_fold('11', saved['selection'], 'mixed')['ok'])
            self.assertIn('topic replacement', repr(life.hot_records('11')))

    def test_private_places_hidden_and_pending_sources(self):
        self.say(1, 'topic first')
        self.say(1, 'topic foreign', account='98')
        self.say(2, 'topic second')
        svc.maintain('enable')
        with svc.service():
            args = dict(corpus='places', edition_private=True, limit=1)
            first = self.read('11', **args)
            self.assertEqual(first['results'][0]['text'], 'A: topic second')
            cursor = dict(offset=first['next_offset'], link_version=first['link_version'])
            second = self.read('11', **args, **cursor)
            self.assertEqual(second['results'][0]['text'], 'A: topic first')
            self.assertIsNone(second['next_offset'])
            hit = second['results'][0]
            key = dict(action='open', address=hit['address'], version=hit['version'])
            self.assertTrue(self.read('11', **args, **key)['ok'])
            self.revisions['99', '-55']['1'] = (1, 1)
            self.assertFalse(self.read('11', **args, **key)['ok'])
            self.assertFalse(self.read('11', **args, **cursor)['ok'])

    def test_dm_account_pending_and_rotation(self):
        self.say(1, 'topic message', chat='11')
        svc.maintain('enable')
        with svc.service():
            self.assertEqual(self.read('11')['results'][0]['text'], 'topic message')
            self.assertFalse(self.read('11', account='98')['results'])
            self.assertFalse(self.read('11', account='')['results'])
            self.revisions['99', '11']['1'] = (-1, 1)
            self.assertFalse(self.read('11')['results'])
            with self.assertRaises(RuntimeError):
                svc.bind_account('98')
            with self.assertRaises(RuntimeError):
                self.say(1, 'topic wrong', chat='11', account='98')
        svc.bind_account('98')
        with self.assertRaises(RuntimeError), svc.service():
            self.fail('previous account cannot resume this DM')
        svc.bind_account('')
        self.assertTrue(svc.maintain('verify')['verified'])

    def legacy_dm(self, **kw):
        args = dict(actor='A', source='botapi', source_id='1', is_dm=True,
                    dedupe_key='botapi:11:1:in', ts=70)
        return life.record_message('11', 'topic unassigned', **dict(args, **kw))

    def test_pre_account_dm_retained_but_not_adopted(self):
        old = self.legacy_dm()
        modern = self.say(1, 'topic modern', chat='11')
        self.say(2, 'topic next', chat='11')
        self.say(3, 'topic tail', chat='11')
        for _ in range(2):
            svc.maintain('enable')
            svc.maintain('verify')
            with svc.service() as store:
                self.assertEqual({tuple(r) for r in store.db.execute(
                    'SELECT peer,id FROM ev WHERE mid=1 AND current=1')},
                    {('botapi:legacy:11', old['id']), ('botapi:99:11', modern['id'])})
                self.assertEqual(life.get_event(old['id']), old)
                for corpus in ('history', 'places'):
                    hits = self.read('11', corpus=corpus, edition_private=True)['results']
                    self.assertEqual({r['text'] for r in hits}, {'topic modern','topic next','topic tail'})
                draft = life.prepare_authored_fold('11', source_kind='hot')
                self.assertEqual([r['line'] for r in draft['sources']], ['topic modern', 'topic next'])
            self.assertEqual(svc.maintain('rollback')['mode'], 'legacy')
        svc.maintain('enable')
        with svc.service():
            self.say(1, '[deleted]', chat='11', rev=-1)
            self.assertEqual({r['text'] for r in self.read('11')['results']}, {'topic next','topic tail'})
            self.assertEqual(life.get_event(old['id']), old)
            with self.assertRaises(RuntimeError):
                self.legacy_dm(source_id='9', dedupe_key='botapi:11:9:in')

    def test_journal_only_legacy_dm_does_not_restore_flat_recap(self):
        import agent
        self.legacy_dm()
        life._state_path('11').unlink(missing_ok=True)
        path = self.tmp / 'old.md'
        path.write_text('unscoped recap', encoding='utf8')
        svc.maintain('enable')
        with svc.service(), patch.object(agent, '_summary_path', return_value=path):
            self.assertEqual(agent.read_summary('11'), '')

    def test_unqualified_dm_rejects_mixed_transport(self):
        self.legacy_dm()
        life.record_message('11', 'other', actor='A', source='telegram', source_id='1', is_dm=True)
        with self.assertRaisesRegex(RuntimeError, 'mixed Telegram DM'):
            svc.maintain('enable')

    def test_legacy_is_not_a_valid_account_stamp(self):
        self.legacy_dm(telegram_account='legacy')
        with self.assertRaisesRegex(RuntimeError, 'unidentified Bot API DM'):
            svc.maintain('enable')

    def test_unqualified_dm_requires_old_key(self):
        self.legacy_dm(dedupe_key='botapi:11:1:in:99')
        with self.assertRaisesRegex(RuntimeError, 'unidentified Bot API DM'):
            svc.maintain('enable')

    def test_mixed_account_dm_preflight_is_not_a_cutover(self):
        self.say(1, 'a', chat='11')
        self.say(1, 'b', chat='11', account='98')
        with self.assertRaisesRegex(RuntimeError, 'mixed Telegram DM'):
            svc.maintain('enable')
        self.assertEqual(svc._mode(life.MEM_DIR), 'off')
        self.assertEqual(len(life.hot_records('11')), 2)

    def test_window_receipt_relocate_and_rollback(self):
        life.record_message('window', '', source='window', actor='Agent', direction='out',
                            source_id='deliver-17', dedupe_key='receipt')
        life.record_message('window', 'x'*20001, actor='A', source='window', source_id='88')
        svc.maintain('enable')
        with svc.service() as store:
            with self.assertRaises(RuntimeError):
                svc.maintain('rollback')
            self.assertTrue(store.duplicate('window', 'receipt'))
            self.assertEqual([r['line'] for r in life.hot_records('window')], ['x'*20001])
            life.record_message('window', 'line one\nline two', source='window', actor='A')
            self.assertEqual(life.hot_records('window', limit=1)[0]['line'], 'line one\nline two')
            # 3.9.0 wrote the old location unconditionally. Only the matching
            # epoch and the original files should matter in the new location.
            store.db.execute('UPDATE control SET root=?,intent=NULL', (str(life.MEM_DIR),))
            original_epoch = store.incarnation
        moved = self.tmp.with_name(self.tmp.name + '-moved')
        self.tmp.rename(moved)
        self.addCleanup(shutil.rmtree, moved, ignore_errors=True)
        with patch.multiple(life, **{k: moved / getattr(life,k).relative_to(self.tmp) for k in self._orig}), \
             patch.multiple(gc, BASE=moved, MEM_DIR=moved/'memory', GROUPS_DIR=moved/'memory/groups',
                            STATE_DIR=moved/'memory/.state/group_context'):
            with svc.service() as store:
                self.assertEqual(store.incarnation, original_epoch)
                self.assertTrue(store.duplicate('window', 'receipt'))
                self.assertEqual([r['line'] for r in life.hot_records('window')], ['x'*20001, 'line one\nline two'])
            svc.maintain('rebuild')
            with svc.service():
                self.assertEqual(len(life.hot_records('window')), 2)
            self.assertEqual(svc.maintain('rollback')['mode'], 'legacy')
            self.assertEqual(len(life.hot_records('window')), 2)

    def test_language_change_does_not_invalidate_history_cursor(self):
        import forks_legacy
        self._msg(1, 'one', chat='11')
        self._msg(2, 'two', chat='11')
        svc.maintain('enable')
        with svc.service() as store, frame_language.use('en'):
            first = forks_history.navigate(store, '11', action='browse', limit=1)
            with frame_language.use('fr'):
                second = forks_history.navigate(store, '11', action='browse', limit=1,
                    offset=first['next_offset'], link_version=first['link_version'])
            self.assertNotEqual(first['coverage']['includes'], second['coverage']['includes'])
            self.assertTrue(second['results'][0]['text'].endswith('one'))
            captions = set()
            for lang in frame_language.LANGUAGES:
                with frame_language.use(lang):
                    captions.add(forks_legacy.coverage())
            self.assertEqual(len(captions), 4)
