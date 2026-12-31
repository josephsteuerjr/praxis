"""Synthetic Linux smoke/scale probe. Never open a real profile or start a model."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time

import activity_service


# Same tool and matching arguments are candidates for a retry, not proof
# of why the second call happened. Keep both start and result coordinates.
RECOVERY = '''
WITH ordered AS (
  SELECT a.*, lag(a.result_seq) OVER w AS prior_result,
         lag(outcome) OVER w AS prior_outcome, lag(a.record_id) OVER w AS prior_start
  FROM attempt a JOIN run r USING(bucket,run_id)
  WHERE r.status IN ('done','failed','cancelled') AND EXISTS (
    SELECT 1 FROM step s WHERE s.bucket=a.bucket AND s.run_id=a.run_id
      AND s.kind='model_completed' AND s.seq<a.start_seq)
  WINDOW w AS (PARTITION BY a.bucket,a.run_id,a.tool ORDER BY a.start_seq)
)
SELECT run_id,tool,prior_result,start_seq,result_seq FROM ordered
WHERE prior_result<start_seq AND prior_outcome='failed' AND outcome='ok'
  AND json_extract(original(record_id),'$.args')=json_extract(original(prior_start),'$.args')
ORDER BY run_id,start_seq
'''


def _build(root, i):
    rid = 'fixture-%06d' % i
    path = root / 'memory/runs/2026-01' / rid
    path.mkdir(parents=True)
    rows = [dict(kind='model_completed',model='test')]
    for j in range(10):
        rows.append(dict(kind='tool_started', call_id=str(j), tool='work', args={'goal': i}))
        rows.append(dict(kind='tool_result', call_id=str(j), name='work',
                         metadata=dict(outcome='failed' if j==0 and i==0 else 'ok')))
    with (path / 'events.jsonl').open('w', encoding='utf8') as stream:
        for seq, row in enumerate(rows,1):
            stream.write(json.dumps(dict(row, run_id=rid, seq=seq, at='2026-01-01T00:00:00Z'))+'\n')
    manifest = dict(status='done', event_seq=len(rows), context=dict(run_id=rid,
                    kind='task_window' if i==0 else 'chat_turn', scope='group', origin_chat_id='-42'))
    (path / 'manifest.json').write_text(json.dumps(manifest), 'utf8')
    return path


def _wait(client, target):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        reply = client.ask(action='status')
        if not reply['ok']:
            raise RuntimeError(reply)
        status = reply['coverage']
        if status['passes'] >= target:
            assert not status['partial'], status
            return status
        time.sleep(0.02)
    raise TimeoutError('no completed pass')


def probe(count=1000):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for i in range(count):
            _build(root, i)
        start = time.monotonic()
        with activity_service.running(root) as client:
            cold = _wait(client,1)
            ready = time.monotonic()
            answer = client.ask(action='sql',query=RECOVERY)
            found = time.monotonic()
            assert answer['ok'] and answer['rows'] == [['fixture-000000','work',3,4,5]], answer
            assert client.ask(action='sql',query='SELECT count(*) FROM run')['rows']==[[count]]
            _build(root, count)
            changed = time.monotonic()
            delta = _wait(client,client.ask(action='refresh')['requested_pass'])
            finish = time.monotonic()
            assert delta['loaded']==2 and delta['scanned']==2*(count+1), delta
            assert client.ask(action='sql',query='SELECT count(*) FROM run')['rows']==[[count+1]]
            assert not client.ask(action='sql',query='SELECT 1',version=answer['version'])['ok']
        assert client.process.returncode == 0
        return dict(runs=count,steps=count*21,db_bytes=cold['db_bytes'],cold_s=ready-start,
                    query_s=found-ready,update_s=finish-changed,files_loaded=delta['loaded'],hit=answer['rows'])


if __name__ == '__main__':
    print(json.dumps(probe()))
