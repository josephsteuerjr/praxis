"""Automatic dossier evidence across real prompt/epoch and resume boundaries."""
import os
import sys
import unittest
from unittest.mock import patch

import formation
import forks_proof
import frame_layout
import frame_serve
import frame_shadow
import memory_index
import memory_provenance
import people
import test_forks_freshness as live
from test_coverage_vs_current import ROOM, OTHER

agent, ml = live.agent, live.ml
OLD = 'DossierClaimBefore927'
KEPT = 'DossierClaimKept827'
AUTHOR = 'IndependentProse321'


@unittest.skipUnless(sys.platform == 'linux', 'POSIX Store lease')
class Dossier(unittest.TestCase):
    def setUp(self):
        self.fresh = live.Fresh()
        self.addCleanup(self.fresh.doCleanups)
        self.fresh.setUp()
        self.case = self.fresh.case
        self.flow = self.case.flow
        self.enterContext(patch.multiple(people, BASE=ml.BASE, PEOPLE_DIR=ml.MEM_DIR / 'people'))
        self.enterContext(patch.multiple(memory_index, BASE=ml.BASE, MEM_DIR=ml.MEM_DIR))
        self.enterContext(patch.object(memory_provenance, 'claim_evidence_index',
                                     side_effect=AssertionError('full history scan')))
        people.write('aster', 'Aster', {people.TELEGRAM_ID_KEY: '2', people.WHO: AUTHOR})
        self.path = people.path_for('aster')

    def claim(self, event, text=OLD, visibility='public'):
        refs = [event['id']]
        candidate = formation._clean_claim(dict(subject='Aster', text=text, confidence='observed',
            kind='person', visibility=visibility, evidence_ids=refs), set(refs))
        cid, _ = formation._write_claim(candidate, dict(status='supported', evidence_ids=refs), ml._id('rr'))
        formation._apply_supported(candidate, cid)
        return cid

    def test_principal_projection_requires_exact_fact_and_current_claim(self):
        cid = self.claim(self.case.source)
        original = self.path.read_text()
        ctx = agent.ChannelContext(chat_id='2', principal_id=2, is_dm=True)
        def render():
            return agent._participant_memory_block('Aster', ctx)
        self.assertIn('SUPPORTED INFERENCE', render())
        self.assertIn(cid, render())
        for wrong in (original.replace(OLD, 'FORGED'), original.replace('public', 'private'),
                      original.replace('s2', 's3'), original.replace('|observed', '|inferred')):
            self.path.write_text(wrong)
            self.assertNotIn('FORGED', render())
            self.assertNotIn(cid, render())
            self.assertIn(AUTHOR, render())
        self.path.write_text(original.replace('|observed', ''))
        self.assertIn(OLD, render())  # marker from before the confidence suffix
        before = self.path.read_bytes()
        self.flow._delete(3)
        self.assertNotIn(OLD, render())
        self.assertIn(AUTHOR, render())
        self.assertEqual(self.path.read_bytes(), before)

    def _cached(self):
        cid = self.claim(self.case.source)
        self.claim(self.flow._msg(4, 'stable reference'), KEPT)
        before = self.path.read_bytes()
        with patch.object(agent, '_room_window', return_value=[dict(sender_id=2)]):
            first = self.case._dispatch(self.case._wake(4, 'stable reference'), 'done')
        self.assertIn(OLD, first)
        self.assertIn(cid, first)
        self.assertIn(KEPT, first)
        self.assertIn(AUTHOR, first)
        self.flow._edit(3, 'correction')
        self.flow._msg(5, 'next', ts=10001.)
        # No new cards. Even without the original roster, the accumulator still
        # holds the old bytes. No valid neighbour should be lost along with OLD.
        with patch.object(people, 'telegram_id', return_value=''):
            second = self.case._dispatch(self.case._wake(5, 'next'), 'done')
        self.assertNotIn(OLD, second)
        self.assertNotIn(cid, second)
        self.assertIn(KEPT, second)
        self.assertIn(AUTHOR, second)
        self.assertEqual(self.path.read_bytes(), before)

    def test_cached_roster_gutter(self):
        self._cached()

    def test_cached_roster_legacy_json(self):
        with patch.dict(os.environ, PRAXIS_FRAME_FORM='old'):
            self._cached()

    def test_hidden_private_and_capped_rows_do_not_require_proof(self):
        self.claim(self.case.source, visibility='private')
        self.path.write_text(self.path.read_text() + '    PRIVATE-CONTINUATION\n')
        self.flow._edit(3, 'correction')
        ctx = agent.ChannelContext(chat_id='2', principal_id=2, is_dm=True)
        with patch.object(forks_proof, 'person_claim', side_effect=AssertionError('private')):
            view = agent._participant_memory_block('Aster', ctx)
            self.assertNotIn('PRIVATE-CONTINUATION', view)
            self.assertNotIn(OLD, view)
        source = self.flow._msg(4, 'reference')
        for n in range(12):
            self.claim(source, f'long assertion {n} ' + 'x'*100)
        cid = self.claim(source, KEPT)
        with patch.object(forks_proof, 'person_claim', wraps=forks_proof.person_claim) as get, \
                patch.dict(os.environ, PRAXIS_DOSSIER_FRAME_CHARS='205'):
            view = agent._participant_memory_block('Aster', ctx)
            self.assertIn(cid, view)
            self.assertNotIn('long assertion', view)
            self.assertEqual(get.call_count, 1)

    def test_detached_pre_upgrade_envelope_is_not_claim_evidence(self):
        self.claim(self.case.source)
        self.flow._edit(3, 'correction')
        self.flow._msg(4, 'next', ts=10001.)
        wake = self.case._wake(4, 'next')
        tape = wake.epoch_snapshot
        title = 'Мои досье на людей — legacy'
        block = frame_layout.section(title, self.path.read_text())[0]
        tape['envelope'] = dict(n=tape['n'], anchor=tape['anchor'], frozen_at='2026-12-25',
                                chars=len(block), reason='first', blocks=[[title, 'json', block]])
        view = self.case._dispatch(wake, 'done')
        self.assertNotIn(OLD, view)
        self.assertIn(AUTHOR, view)
        self.assertIn(OLD, tape['envelope']['blocks'][0][2])

    def test_different_peer_retirement_invalidates_checkpoint_without_repeating_effect(self):
        self.claim(self.flow._msg(30, 'external source', chat=OTHER))
        self.claim(self.case.source, KEPT)
        self.fresh.pause()
        self.assertIn(OLD, str(self.fresh.requests[0]))
        self.flow._edit(30, 'external correction', chat=OTHER)
        self.fresh.resume('continue_checkpoint')
        self.assertNotIn(OLD, str(self.fresh.requests[1]))
        self.assertIn(KEPT, str(self.fresh.requests[1]))
        self.assertIn(AUTHOR, str(self.fresh.requests[1]))
        self.assertEqual(len(self.fresh.effects), 1)

    def test_owner_dm_lift_rechecks_each_served_system(self):
        self.claim(self.case.source, visibility='private')
        ctx = agent.ChannelContext(chat_id='2', principal_id=2, is_dm=True, owner=True)
        self.enterContext(patch.dict(os.environ, PRAXIS_OWNER_ID='2', PRAXIS_FRAME_V6='serve',
                                    PRAXIS_FRAME_V6_STREAMS='dm-2'))
        self.enterContext(patch.object(frame_shadow, 'BASE', ml.BASE))
        (ml.BASE / 'soul').mkdir(exist_ok=True)
        for name in ('SOUL.md', 'VOICE.md'):
            (ml.BASE / 'soul' / name).write_text('synthetic')
        for name in ('_block_self', '_block_hands', '_block_memory_index', '_block_address_book'):
            self.enterContext(patch.object(frame_shadow, name, return_value=''))
        self.enterContext(patch.object(frame_shadow, '_block_mail', return_value=None))
        self.enterContext(patch.object(frame_shadow, '_block_desires', return_value=('', {})))
        base = 'fallback'
        def render():
            text, receipt = frame_serve.select(system=base, messages=[], tools=[])
            self.assertEqual(receipt['status'], 'served')
            self.assertIn(AUTHOR, text)
            self.assertNotIn('байты как в файле', text)
            body = frame_serve.economy_coverage(text)['dossier']['memory/people/aster.md']
            self.assertNotEqual(body, self.path.read_text())
            self.assertIn(body, text)
            return text
        with frame_serve.bind(system=base, ctx=ctx, dynamic='transport'):
            self.assertIn(OLD, render())
            self.flow._edit(3, 'correction')
            self.assertNotIn(OLD, render())
