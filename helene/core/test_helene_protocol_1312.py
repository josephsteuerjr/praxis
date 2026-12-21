"""Local stream and search boundary tests. No provider or owner files."""
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace as N
import unittest

import forge_search_step
import llm


def packet(text='', calls=(), end=None):
    return N(choices=[N(delta=N(content=text, tool_calls=calls), finish_reason=end)])


def call(i=0, ident='a', name='read', args='{}'):
    return N(index=i, id=ident, function=N(name=name, arguments=args))


class Stream(unittest.TestCase):
    def answer(self, *chunks):
        return llm._guard_answer(llm._openai_from_stream(iter(chunks), 'local'))

    def test_completed_multi_call_without_usage(self):
        out = self.answer(packet(calls=[call(), call(1, 'b')]), packet(end='tool_calls'))
        self.assertEqual([b['id'] for b in out.blocks], ['a', 'b'])
        self.assertTrue(out.final_seen)
        self.assertFalse(out.usage_seen)

    def test_empty_metadata_survives_provider_process_transport(self):
        import model_step
        with self.assertRaises(llm.EmptyResponseError) as original:
            self.answer(packet(end='stop'))
        with self.assertRaises(llm.EmptyResponseError) as received:
            model_step._raise(model_step._error(original.exception))
        self.assertEqual(llm.failure_facts(received.exception), llm.failure_facts(original.exception))

    def test_torn_or_contradictory_stream(self):
        for stream in (
            [packet('secret')],
            [packet('secret', end='stop'), packet(end='stop')],
            [packet('secret', end='stop'), packet('again')],
            [packet(calls=[call()]), packet(calls=[call(ident='b')], end='tool_calls')],
            [packet(calls=[call()]), packet(calls=[call(name='write')], end='tool_calls')],
        ):
            with self.subTest(stream=stream), self.assertRaises(llm.TornStreamError) as caught:
                self.answer(*stream)
            facts = llm.failure_facts(caught.exception)
            self.assertNotIn('secret', json.dumps(facts))
            self.assertEqual(facts['stop'], 'error')

    def test_empty_frame_and_http_error_privacy(self):
        with self.assertRaises(llm.EmptyResponseError) as caught:
            self.answer(packet(end='stop'))
        facts = llm.failure_facts(caught.exception)
        self.assertEqual((facts['visible'], facts['final_seen'], facts['tools']), (False, True, 0))
        exc = ValueError('secret')
        exc._attempt_model = 'model-a'
        exc._attempt_framework = 'https://secret'
        exc.response = N(status_code=404, content='secret')
        self.assertEqual(llm.failure_facts(exc), {'http_status':404, 'model':'model-a'})


class Fallback(unittest.TestCase):
    def test_http_failure_identifies_the_effective_fallback(self):
        from unittest.mock import patch
        import test_llm
        fixture = test_llm.TestFallback()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture._arm()
        llm.use_test_client(test_llm.FakeAnthropic(error=test_llm.RateLimitError("429")))
        fake = test_llm.FakeOpenAI()
        llm.use_test_client(fake, "openai")
        class NotFoundError(Exception):
            status_code = 404
        with patch.object(fake, 'create', side_effect=NotFoundError("missing")):
            with self.assertRaises(NotFoundError) as raised:
                llm.chat("voice", messages=[{"role":"user", "content":"fixture"}])
        self.assertEqual(llm.failure_facts(raised.exception),
                         dict(http_status=404, framework="openai", model="gpt-fb", fallback=True))


class ConcurrentLedger(unittest.TestCase):
    def test_native_birth_stamp_never_releases_the_active_task_lock(self):
        import forge
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as home, patch.object(forge, 'TASKS_DIR', Path(home)):
            stamp = forge._proc_started_at(os.getpid()) if os.name == 'nt' else 'native:123456.75'
            self.assertTrue(stamp.startswith('native:'))
            with patch.object(forge, '_proc_started_at', return_value=stamp):
                task = 'code-11aa22bb'
                with forge._mutation_lock(task):
                    locked = Path(home) / task / '.mutation.lock'
                    initial = locked.read_bytes()
                    with self.assertRaises(TimeoutError), forge._mutation_lock(task, timeout=.1):
                        self.fail('a second writer acquired a lock still owned by this process')
                    self.assertEqual(locked.read_bytes(), initial)
                self.assertFalse(locked.exists())

    def test_existing_lock_file_is_not_read_against_the_current_writer(self):
        import forge_usage
        import threading
        from concurrent.futures import ThreadPoolExecutor
        with tempfile.TemporaryDirectory() as home:
            directory = Path(home)
            (directory / '.usage.lock').write_bytes(b"0")
            ready = threading.Barrier(4, timeout=5)
            def record(n):
                ready.wait()
                for suffix in range(3):
                    forge_usage.record(directory, unit_id=str(n), generation='g',
                                       call_id=str(suffix), kind='model_start', usage=None)
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(record, range(4)))
            events = forge_usage.rows(directory)
            self.assertEqual(len(events), 12)
            self.assertEqual(len({event['event_id'] for event in events}), 12)


class Search(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.target = self.root / 'one.txt'
        self.target.write_text('target abc')
        (self.root / 'two.txt').write_text('neighbor abc')

    def search(self, rg=None, **opts):
        return forge_search_step.execute(dict({'root': str(self.root), 'path': str(self.target),
            'query': 'abc', 'rg': rg, 'skip_dirs': [], 'glob': ''}, **opts))

    def test_scope_and_caps(self):
        value = self.search()
        self.assertIn('target', value['content'])
        self.assertNotIn('neighbor', value['content'])
        self.assertEqual(self.search(glob='../*')['outcome'], 'refused')
        self.target.write_text('a' * 70000)
        self.assertEqual(self.search()['outcome'], 'partial')
        self.target.write_text('abc\n' * 210)
        self.assertEqual(self.search()['outcome'], 'partial')

    @unittest.skipUnless(shutil.which('rg'), 'ripgrep unavailable')
    def test_rg_single_and_overflow(self):
        rg = shutil.which('rg')
        value = self.search(rg)
        self.assertIn('target', value['content'])
        self.assertNotIn('neighbor', value['content'])
        self.target.write_text('abc\n' * 24000)
        self.assertEqual(self.search(rg)['outcome'], 'partial')
