"""Synthetic end-to-end: missing promise ACK, restart, return, final proof."""
from contextlib import closing
import os
import pytest
import test_reply_commitment as promise
from test_reply_commitment import io, bench  # pytest fixtures
import activity_ram

PROOF = '''
SELECT t.task_id, p.message_id, w.run_id, t.status, r.state, r.message_id,
       json_extract(original(r.receipt_record_id),'$.data.message_id')
FROM task t JOIN delivery p ON p.run_id=t.source_run AND p.call_id=t.source_call
 AND p.chat_id=t.chat_id AND p.purpose='tool:reply'
 AND p.outbox_key='telegram-outbox:'||t.source_run||':tool:'||t.source_call
JOIN run w ON w.work_id=t.task_id AND w.run_id=t.decision_run AND w.run_id<>t.source_run
JOIN task_event e ON e.source=t.source AND e.task_id=t.task_id AND e.run_id=w.run_id
 AND e.kind='intent' AND e.action='finish' AND e.revision<=t.revision
JOIN attempt a ON a.run_id=w.run_id AND a.bucket=w.bucket AND a.tool='work' AND a.call_id=e.call_id
LEFT JOIN report_receipt r ON r.record_id=t.record_id AND r.interim=0
WHERE t.source='work' AND t.kind='continuity' AND p.state='accepted'
 AND EXISTS (SELECT 1 FROM task_event c JOIN record rc ON rc.id=c.record_id
             JOIN record re ON re.id=e.record_id AND re.path=rc.path AND rc.line=re.line+1
             WHERE c.kind='committed' AND c.revision=e.revision)
'''


@pytest.mark.skipif(os.name != 'posix', reason='POSIX runner')
def test_activity_after_two_restarts(io, monkeypatch, tmp_path):
    # One extra read in the very same window as the finish. Only the latter
    # has a committed decision; joining by run_id alone would count both.
    tick = promise.tick
    def tick_with_show():
        if len(io.frames) == 2:
            step = io.step
            def with_show(n):
                if n == 3:
                    return promise._tool('work', 'inspect', action='show',
                                         work_id=promise.run_context.current_run().work_id)
                return step(n-1)
            io.step = with_show
        tick()
    monkeypatch.setattr(promise, 'tick', tick_with_show)
    promise.test_missing_first_ack_then_resume_return_and_report(io, monkeypatch)
    wid, = promise.work_store.task_ids()
    run, = promise.work_store.card(wid)['run_ids']
    # The fixture has an explicit test-only outbox location. Restore production layout.
    root = tmp_path / 'memory/.state/telegram_outbox'
    root.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / 'outbox').rename(root)
    with closing(activity_ram.History(tmp_path)) as history:
        list(history.walk())
        assert history.ask('sql', "SELECT count(*) FROM attempt WHERE tool='work'")['rows'] == [[2]]
        page = history.ask('sql', PROOF)
        assert page['ok'], page
        assert page['rows'] == [[wid,93,run,'done','accepted',94,94]], (page, history.db.execute('select path,issue from record where issue is not null').fetchall())
        path, = history.db.execute('SELECT path FROM record WHERE id=(SELECT receipt_record_id FROM report_receipt WHERE interim=0)').fetchone()
        receipt = tmp_path / path
        data = receipt.read_bytes()
        accepted = "SELECT count(*) FROM report_receipt WHERE state='accepted'"
        assert history.ask('sql', accepted)['rows'] == [[1]]
        query = activity_ram.activity_query.query
        def late_loss(*args, **kwargs):
            reply = query(*args, **kwargs)
            assert reply['rows'] == [[1]]
            receipt.unlink()
            return reply
        with monkeypatch.context() as m:
            m.setattr(activity_ram.activity_query, 'query', late_loss)
            assert history.ask('sql', accepted)['reason'] == 'receipt_unavailable'
        receipt.write_bytes(data)
        guard = root / 'quarantine' / ('.' + receipt.name + '.repair')
        guard.parent.mkdir(exist_ok=True)
        guard.write_text('{}')
        assert not history.ask('sql', accepted)['ok']
        guard.unlink()
        receipt.write_bytes(data.replace(b'continuity-report:', b'continuity-REPORT:', 1))
        assert receipt.read_bytes() != data and receipt.read_bytes().splitlines()[-1] == data.splitlines()[-1]
        assert not history.ask('sql', accepted)['ok']
        receipt.unlink()
        assert not history.ask('sql', accepted)['ok']
        assert not history.ask('sql', PROOF)['ok']  # no silent stale proof via original()
        list(history.walk())
        assert history.ask('sql', PROOF)['rows'] == [[wid,93,run,'done','unknown',None,None]]
        receipt.write_bytes(data)
        list(history.walk())
        assert history.ask('sql', PROOF)['rows'] == page['rows']
