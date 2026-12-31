"""Suspend catalogue access without withdrawing independently reviewed originals."""
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

import forks_activity as catalog
import forks_activity_facts as facts
import test_forks_activity as reviewed
from test_forks_navigation import lookup


@unittest.skipUnless(os.name == 'posix', 'Linux activity index')
class ActivityRevoke(unittest.TestCase):
    def setUp(self):
        x = self.x = reviewed.Activity()  # Real owner DM fixture; no activity grant.
        self.addCleanup(x.doCleanups)
        x.setUp()
        self.root = x.turn.tmp / 'memory'
        self.first, self.recap = x.publish('orchard', 71, 'apricot', 'pear')
        for source in (self.first, self.recap):
            x.cli.approve(source)

    def cli(self, *args, codes=(0,)):
        with redirect_stdout(io.StringIO()) as out:
            status = catalog.main(['--base', str(self.x.turn.tmp), '--owner-id', '42', *args])
        self.assertIn(status, codes, out.getvalue())
        return json.loads(out.getvalue())

    def denied(self, page):
        self.assertFalse(page['ok'], page)
        self.assertFalse(page.get('results'))
        self.assertNotIn('orchard', str(page))
        self.assertNotIn('link_version', page)
        self.assertNotIn('next_offset', page)

    def original(self):
        self.assertEqual(reviewed.runs(self.first, 'open')['results'][0]['text'], 'apricot')

    def test_retained_index_sealed_then_manual_then_wide(self):
        self.cli('--access', 'on')
        self.x.publish('unselected', 72, 'unreviewed')
        self.cli('--all')
        hits = lookup(corpus='activity', action='browse')['results']
        self.assertCountEqual([row['run_id'] for row in hits], ['orchard', 'unselected'])
        hit, = [row for row in hits if row['run_id'] == 'orchard']
        question = self.x.questions[71]
        wide = [dict(corpus='activity', action=a) for a in ('browse', 'status')]
        wide += [dict(corpus='activity', action='filter', query='tool:inspect'),
                 dict(corpus='activity', action='follow', address=question['address'], version=question['version']),
                 dict(corpus='activity', action='trace', address=hit['address'], version=hit['version'])]
        narrow = [dict(corpus='runs', action='filter', query='tool:inspect')]
        for action, seed in [('follow', question), ('follow', self.first), ('trace', self.first)]:
            narrow.append(dict(corpus='runs', action=action, address=seed['address'], version=seed['version']))
        for request in wide + narrow:
            page = lookup(**request)
            self.assertTrue(page['ok'], page)
            self.assertIn('orchard', str(page))  # includes the status boundary
        for mode in ('sealed', 'sealed', 'off'):
            # Repeating seal or applying the legacy revoke cannot reopen reviewed joins.
            self.cli('--access', mode, codes=(0, 1) if mode == 'off' else (0,))
            with patch.object(facts, 'load', wraps=facts.load) as reads:
                for request in wide + narrow:
                    stopped = lookup(**request)
                    self.denied(stopped)
                    self.assertEqual(stopped['reason'], 'activity_catalogue_stopped')
                reads.assert_not_called()
            self.original()
        self.cli('--access', 'manual')
        for request in wide:
            self.denied(lookup(**request))
        for request in narrow:
            self.assertEqual({row['run_id'] for row in lookup(**request)['results']}, {'orchard'})
        self.cli('--access', 'on')  # No rebuild; the old activity address still needs a fresh version.
        self.denied(lookup(**wide[-1]))
        rows = lookup(corpus='activity', action='browse')['results']
        self.assertCountEqual([row['run_id'] for row in rows], ['orchard', 'unselected'])
        current, = [row for row in rows if row['run_id'] == 'orchard']
        self.assertTrue(lookup(**dict(wide[-1], version=current['version']))['results'])

    def test_manual_build_before_first_grant_seal_and_resume_with_pending_hint(self):
        self.assertEqual(self.cli('--run', 'orchard')['updated'], 1)
        self.x.check_sources(71, self.first, self.recap)
        self.denied(lookup(corpus='activity', action='browse'))
        self.x.cli.invoke('watch', 'on')
        self.x.publish('pendingfruit', 72, 'plum')
        self.cli('--access', 'sealed')
        with patch.object(facts, 'load', wraps=facts.load) as reads:
            for args in [('--all',), ('--run', 'pendingfruit'), ('--pending',)]:
                self.assertEqual(self.cli(*args, codes=(1,))['error'], 'activity_catalogue_stopped')
            reads.assert_not_called()
        self.original()
        self.cli('--access', 'manual')
        self.assertEqual(catalog.indexed_ids(self.root, '42'), {'orchard'})
        self.assertEqual(self.cli('--pending')['updated'], 1)
        self.assertEqual(catalog.indexed_ids(self.root, '42'), {'orchard', 'pendingfruit'})
        self.x.check_sources(72)  # No body approval implied by manual refresh.
        self.denied(lookup(corpus='activity', action='browse'))

    def test_seal_while_reading_discards_both_kinds_of_page(self):
        self.cli('--all')
        load = facts.load

        def seal(*args, **kwargs):
            result = load(*args, **kwargs)
            self.cli('--access', 'sealed')
            return result

        for mode, corpus in [('manual', 'runs'), ('on', 'activity')]:
            with self.subTest(corpus=corpus):
                self.cli('--access', mode)
                request = dict(corpus=corpus, action='filter', query='tool:inspect')
                self.assertEqual(lookup(**request)['results'][0]['run_id'], 'orchard')
                with patch.object(facts, 'load', side_effect=seal) as reads:
                    page = lookup(**request)
                    self.assertTrue(reads.called)
                self.denied(page)
                self.original()
        self.cli('--access', 'on')  # Also restore both readers directly from sealed.
        self.x.check_sources(71, self.first, self.recap)
        self.assertEqual(lookup(corpus='activity', action='browse')['results'][0]['run_id'], 'orchard')

    def test_manual_commit_and_cursor_do_not_survive_seal(self):
        self.cli('--all')
        req = dict(corpus='runs', action='filter', query='status:done', limit=1)
        first = lookup(**req)
        self.assertEqual(first['next_offset'], 1)
        self.x.publish('late', 72, 'plum')
        put = catalog._replace
        def stop(db, row):
            put(db, row)
            self.cli('--access', 'sealed')
        with patch.object(catalog, '_replace', stop):
            self.assertEqual(self.cli('--run', 'late', codes=(1,))['error'], 'activity_catalogue_stopped')
        with patch.object(catalog.sqlite3, 'connect', side_effect=AssertionError):
            status = self.cli('--status')
            self.assertEqual(status['mode'], 'sealed')
            self.assertFalse(status['manual_refresh'] or status['reviewed_joins'] or status['wide_lookup'])
            self.denied(lookup(**req))
        self.cli('--access', 'manual')
        self.assertEqual(catalog.indexed_ids(self.root, '42'), {'orchard'})
        self.denied(lookup(**req, offset=1, link_version=first['link_version']))
        self.assertTrue(lookup(**req)['ok'])

    def test_broken_marker_is_not_an_absent_marker(self):
        self.cli('--all')
        (self.root / '.state' / catalog._marker('42')).write_bytes(b'invalid')
        with patch.object(catalog.sqlite3, 'connect', side_effect=AssertionError):
            self.cli('--all', codes=(1,))
            self.denied(lookup(corpus='runs', action='filter', query='status:done'))
            self.cli('--access', 'sealed')
            self.assertEqual(self.cli('--status')['mode'], 'sealed')
        self.original()

    def test_off_during_wide_query_does_not_read_another_batch(self):
        self.cli('--access', 'on')
        self.cli('--all')
        # Count SQL pages, not just reads of the actual journals. Always
        # supply a second candidate; old code skips it and requests more.
        import forks_activity_query as query
        load = facts.load
        def revoke(*args, **kw):
            pair = load(*args, **kw)
            self.cli('--access', 'off')
            return pair
        self.x.publish('late', 72, 'plum')
        self.cli('--all')
        with patch.object(facts, 'load', side_effect=revoke) as reads, \
                patch.object(query, '_query', wraps=query._query) as queries:
            self.denied(lookup(corpus='activity', action='browse'))
        self.assertEqual(reads.call_count, 1)
        self.assertEqual(queries.call_count, 1)

    def test_worker_does_not_adopt_manual_mode_while_waiting_for_db(self):
        self.cli('--access', 'on')
        epoch = catalog.permission(self.root, '42')
        connect = catalog.sqlite3.connect
        def open_then_revoke(*args, **kwargs):
            db = connect(*args, **kwargs)
            self.cli('--access', 'off')
            return db
        with patch.object(catalog.sqlite3, 'connect', open_then_revoke), \
                patch.object(facts, 'load', wraps=facts.load) as reads:
            with self.assertRaises(ValueError):
                catalog.refresh(self.x.turn.tmp, '42', ['orchard'], generation=epoch)
            reads.assert_not_called()
