"""Offline Window seals, replay and SQL Life with an isolated edition core."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class WindowLife(unittest.TestCase):
    def test_ingress_and_recovery(self):
        # The core reads its paths on import. Do not share the test worker's
        # registry, leases or partially imported modules with the profile.
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, PRAXIS_BASE=home, HELENE_TREE=home,
                       HELENE_CONFIG=str(Path(home) / 'helene.json'),
                       PYTHONUTF8='1', PYTHON_DOTENV_DISABLED='1', HELENE_INBOX_SEALED='0')
            child = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()),
                                    'isolated', json.dumps(sys.path)], cwd=home, env=env,
                                   capture_output=True, encoding='utf8', errors='replace', timeout=90)
            self.assertEqual(child.returncode, 0, child.stderr[-4000:])
            self.assertIn('verified SQL ingress', child.stdout)


def probe():
    desk = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(desk), str(desk/'localharness'),
                   os.environ.get('HELENE_TREE_SRC', str(desk.parent/'helene/core')),
                   str(desk.parent/'praxis'), *json.loads(sys.argv[2])]
    import forks_service
    import memory_life as life
    import runner
    import transport
    import turn_inbox

    tree = Path(os.environ['PRAXIS_BASE'])
    assert life.MEM_DIR.resolve() == (tree/'memory').resolve()
    inbox = tree/'memory/.control/desk_inbox'
    processed = inbox/'processed'
    processed.mkdir(parents=True)
    room = transport.Desk(tree, 'window', 'Owner', 'Window', life)
    runner._tree, runner._desk, runner._life = tree, room, life
    runner._turn_in_window = Mock(return_value='spoken')
    current = SimpleNamespace(run_id='run-local', delivery_chat_id='window')

    def arrived(name):
        (inbox/f'{name}.md').write_text('input ' + name, encoding='utf8')
        return processed/f'{name}.md.done'

    def once(store, name):
        key = 'window:note:' + name + ':in'
        assert store.duplicate('window', key)['text'] == 'input ' + name
        assert store.db.execute('SELECT COUNT(*) FROM ev WHERE dedupe=?', (key,)).fetchone()[0] == 1
        assert sum(r.get('source_id') == 'note:' + name for r in room.rows()) == 1

    # An unenrolled core still allows best-effort writes.
    legacy = arrived('legacy')
    with patch.object(life, 'record_message', side_effect=OSError('legacy')):
        assert runner._window_once(inbox, processed) and legacy.exists()
        assert not (processed/'legacy.md.tries').exists()
    runner._turn_in_window.reset_mock()
    forks_service.maintain('enable')
    with forks_service.service() as store:
        first = arrived('first')
        with patch.object(life, 'record_message', side_effect=OSError('unavailable')):
            assert runner._window_once(inbox, processed)
            os.utime(processed/'first.md', (1, 1))
            assert runner._adopt_stale_processed(processed) == 0
            for i in range(5):
                assert not runner._replay_unclaimed_notes(processed, now=1000 + i * 400)
            assert not first.exists() and not runner._turn_in_window.called
            assert not store.duplicate('window', 'window:note:first:in')
    with forks_service.service() as store:
        assert runner._replay_unclaimed_notes(processed, now=3000) == ['first.md']
        assert first.exists() and runner._turn_in_window.call_count == 1
        once(store, 'first')
        # Simulate both a failed outbound mirror and a lost outer inbox ACK.
        with patch.object(life, 'record_message', side_effect=OSError('mirror')):
            receipt = room.deliver_once('sent', key='reply:first')
        assert receipt and room.last_delivery_id == receipt
        first.unlink()
        assert not runner._replay_unclaimed_notes(processed)
        assert first.exists() and runner._turn_in_window.call_count == 1
        assert sum(r.get('outgoing') is True for r in room.rows()) == 1

        import agent
        second = arrived('second')
        manager = Mock()
        manager.manifest.return_value = {'status': 'running'}
        manager.transition.return_value = {'status': 'paused'}
        with (patch.object(runner, '_agent', agent), patch.object(agent, '_runs', return_value=manager),
              patch.object(life, 'record_message', side_effect=OSError('storage unavailable'))):
            with unittest.TestCase().assertRaises(agent.RunStopped):
                turn_inbox.collect(runner, current, [])
        assert manager.transition.call_args.args == (current.run_id, 'paused')
        assert manager.transition.call_args.kwargs['details']['phase'] == 'window_life_admission'
        binding = processed/'second.md.batch.json'
        assert binding.is_file() and not second.exists()
        binding.write_text(json.dumps(dict(run_id='run-local', message={'content': 'forged'})), 'utf8')
        assert not runner._replay_unclaimed_notes(processed)
        # Replay an interrupted append: the original is durable but SQL has
        # not committed. Reopening must recover it under exactly the same ID.
        with patch.object(store, '_finish_append', side_effect=OSError('interrupted')):
            with unittest.TestCase().assertRaises(OSError):
                turn_inbox.collect(runner, current, [])
        assert not second.exists()
    with forks_service.service() as store:
        additions, _ = turn_inbox.collect(runner, current, [])
        assert len(additions) == 1 and additions[0]['content'].endswith('input second')
        assert not second.exists()
        with patch.object(life, 'record_message', return_value=None):
            with unittest.TestCase().assertRaises(RuntimeError):
                turn_inbox.collect(runner, current, additions)
        assert not second.exists()
        more, ack = turn_inbox.collect(runner, current, additions)
        assert not more and not second.exists()
        ack()
        assert second.exists()
        once(store, 'second')

        # Binding already published but .md not renamed yet. A different
        # ready note can pass; never launch a new turn for the bound one.
        third = arrived('third')
        (processed/'third.md.batch.json').write_text(json.dumps(dict(run_id='run-local')), 'utf8')
        fourth = arrived('zzz')
        assert runner._window_once(inbox, processed) and fourth.exists()
        assert (inbox/'third.md').exists() and not third.exists()
        assert not runner._window_once(inbox, processed)
        additions, ack = turn_inbox.collect(runner, current, [])
        assert len(additions) == 1 and not third.exists()
        ack()
        assert third.exists() and runner._turn_in_window.call_count == 2
        once(store, 'third')
        once(store, 'zzz')

        import package_notice
        import owner_stop
        program = tree/'program'
        program.mkdir()
        package_notice.write(program/'helene-build.json', {'version': '1.5.1', 'complete': True})
        package_notice.observe(tree, program, {'installed': {'version': '1.5.0'}})
        with (patch.object(runner.updates, 'on_server', return_value=False),
              patch.object(owner_stop, 'paused', return_value=True),
              patch.object(life, 'rebuild_state', side_effect=AssertionError('legacy rebuild')),
              patch.object(life, 'hot_records', side_effect=AssertionError('legacy repair'))):
            with patch.object(runner.updates, 'mark_reported', side_effect=InterruptedError):
                with unittest.TestCase().assertRaises(InterruptedError):
                    runner._update_report_due()
            runner._update_report_due()
            assert package_notice.reported(tree)['noted']
        assert sum(r.get('kind') == 'update' for r in room.rows()) == 1
    print('verified SQL ingress')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'isolated':
        with (patch('socket.create_connection', side_effect=AssertionError('offline')),
              patch('socket.socket.connect', side_effect=AssertionError('offline'))):
            probe()
    else:
        unittest.main()
