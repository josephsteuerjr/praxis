"""Initial Window ingress across a real interpreter restart; no live provider."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class WindowRecovery(unittest.TestCase):
    def test_initial_note_recovery(self):
        for mode in ('files', 'sql'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='initial-note-') as home:
                for phase in ('ingress', 'restart'):
                    p = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()),
                                        '--offline', mode, phase, json.dumps(sys.path)], cwd=home,
                                       capture_output=True, encoding='utf8', errors='replace', timeout=90)
                    self.assertEqual(p.returncode, 0, (p.stdout + p.stderr)[-4500:])


def exercise(base, mode, phase):
    sys.path[:0] = [str(Path(__file__).parent), *json.loads(sys.argv[4])]
    from t_two_errands_2612 import start, call, STAMP
    seen = []

    def provider(*args, messages, **kwargs):
        current = agent.run_context.current_run(required=True)
        origin = runner._continuity.verify_local_owner(current.run_id, current)
        seen.append((origin['ingress_id'], current.run_id))
        return agent.llm.LLMResponse(stop_reason='tool_use', blocks=[call('end_turn', 'end', outcome='done')])

    runner = start(base, provider)
    import agent, forks_service, owner_stop, run_manager
    inbox = base / 'memory/.control/desk_inbox'
    processed = inbox / 'processed'
    processed.mkdir(parents=True, exist_ok=True)
    notes = [processed / (STAMP.format(i) + '.md') for i in range(4)]

    def once(index):
        p = notes[index]
        (inbox / p.name).write_text('# Alex\nmessage ' + str(index), encoding='utf8')
        assert runner._window_once(inbox, processed) and p.exists()
        assert not p.with_suffix('.md.done').exists(), p

    if mode == 'sql' and phase == 'ingress':
        forks_service.maintain('enable')
    with forks_service.service():
        assert (runner._dialogue_store() is not None) == (mode == 'sql')
        if phase == 'ingress':
            # The input is in Life, but the canonical read failed before run creation.
            with patch.object(runner, '_dialogue', side_effect=OSError('read interrupted')):
                once(0)
            # Crash even earlier in create(): the handoff is on disk, no run directory.
            with patch.object(run_manager, '_make_run_dir', side_effect=OSError('create interrupted')):
                once(1)
            assert not seen
            # Owner chat remains available while autonomous work is paused.
            with patch.object(owner_stop, 'paused', return_value=True), patch.object(runner, '_mark_done'):
                once(2)
            assert len(seen) == 1 and seen[0][0] == 'note:' + notes[2].stem, seen
            assert agent._runs().manifest(seen[0][1])['status'] == 'done'
            # A partial directory is not absence: no second dispatch on uncertain custody.
            def partial(path, **kwargs):
                path.mkdir()
                raise OSError('incomplete run')
            with patch.object(run_manager, '_make_run_dir', side_effect=partial):
                once(3)
            import os
            for note in notes:
                os.utime(note, (1, 1))
            return
        assert runner._adopt_stale_processed(processed) == 0
        assert runner._replay_unclaimed_notes(processed) == [p.name for p in notes[:2]], seen
        assert [x[0] for x in seen] == ['note:' + p.stem for p in notes[:2]], seen
        assert all(p.with_suffix('.md.done').exists() for p in notes[:3])
        assert not runner._replay_unclaimed_notes(processed) and len(seen) == 2
        # A prior turn's word cannot be delivered on an unconfigured turn.
        # A second admission attempt should not repeat the product notice.
        with patch.object(agent.llm, 'configured', return_value=False), \
                patch.object(runner, '_turn_record', side_effect=AssertionError('stale turn')):
            source = 'note:offline'
            runner._desk.archive('offline', outgoing=False, source_id=source)
            for attempt in range(2):
                with runner.transport._INCOMING_SEEN_GUARD:
                    runner.transport._INCOMING_SEEN.clear()
                assert runner._turn_in_window(source, speaker='Alex', inbox_turn=True) == 'failed'
                notice, = [r for r in runner._desk.rows() if r.get('incomplete_note_id') == source]
                assert notice['system'] and notice['display_notice']['kind'] == 'turn_incomplete'
        for note in notes:
            assert sum(r.get('source_id') == 'note:' + note.stem and not r.get('outgoing')
                       for r in runner._desk.rows()) == 1


if __name__ == '__main__':
    if sys.argv[1:2] == ['--offline']:
        assert Path.cwd().name.startswith('initial-note-')
        with patch('socket.socket.connect', side_effect=AssertionError('offline')) as connect:
            exercise(Path.cwd().resolve(), sys.argv[2], sys.argv[3])
            connect.assert_not_called()
    else:
        unittest.main()
