"""Offline CPU MiniLM probe. Use python -B bench_semantic.py /path/to/pinned-model."""
import json
import os
import sys
import time
from unittest.mock import patch


def run(directory):
    import praxis_test  # noqa: F401 -- isolate BEFORE importing the actual tools
    import forks_semantic as sem
    from test_forks_navigation import Navigation, lookup, agent
    from test_forks_journey import BELIEF, OBJECTION, OUTCOME, EDIT, link, ref
    chat = '42'
    query = 'Почему мы едем в воскресенье?'
    case = Navigation()
    case.setUp()
    try:
        with patch.dict(os.environ, PRAXIS_FORKS_MINILM_DIR=directory):
            old = [case._msg(n, msg, chat=chat) for n, msg in enumerate((BELIEF, OBJECTION, OUTCOME),1)]
            case._compact(old, chat=chat, summary='Обсудили поездку.')
            for i,text in enumerate(('Почта ушла вчера.', 'Поезд отходит по расписанию.',
                    'Когда сажать тюльпаны?', 'В воскресенье матч.', 'Почему мы не спим?',
                    'Субботняя прогулка отменена.', 'В трамвае дважды оплатили проезд.',
                    'Зал теперь белый.', 'Нужны новые билеты.', 'Сходим завтра на каток?'),4):
                case._msg(i,text,chat=chat)
            case._msg(14,query,chat=chat)
            store = case.start()
            sem.start(store)
            def wait():
                start = time.monotonic()
                while True:
                    status = lookup(action='status', corpus='history')['coverage']['semantic']
                    if status['error'] or time.monotonic()-start > 90:
                        raise RuntimeError(status)
                    if not status['pending']:
                        return status
                    time.sleep(.03)
            status = wait()
            def search(q, mode):
                page = lookup(action='search', corpus='history', mode=mode, query=q, limit=10)
                assert page['ok'] and page['mode']==mode, page
                return page['results']
            hits = sorted(search('Орион','fts'), key=lambda h:h['ts'])
            assert all(h['covered'] for h in hits)
            belief, objection, outcome = hits
            for source, kind, dest in ((objection,'objection',belief),(outcome,'outcome',objection)):
                name, kwargs = link(source,kind,dest)
                assert json.loads(agent.TOOL_IMPL[name](**kwargs))['changed']
            ranks = {}
            for mode in ('fts','vector','hybrid'):
                rows = search(query,mode)
                ranks[mode] = next((n for n,h in enumerate(rows,1) if OUTCOME in h['text']),None)
            assert ranks['vector'] is not None, ranks
            assert ranks['hybrid'] is not None and ranks['hybrid'] <= 5, ranks
            def follow(hit):
                return lookup(action='follow', corpus='history', **ref(hit))['results']
            seed = next(h for h in search(query,'vector') if OUTCOME in h['text'])
            reason, = follow(seed)
            assert OBJECTION in reason['text'] and any(BELIEF in h['text'] for h in follow(reason))
            before = dict(store.db.execute('SELECT seq,vector FROM semantic_item'))
            case._edit(2, EDIT, chat=chat)
            assert not follow(seed) and not lookup(action='open', corpus='history', **ref(reason))['ok']
            end = wait()
            after = dict(store.db.execute('SELECT seq,vector FROM semantic_item'))
            kept = sum(after.get(i)==v for i,v in before.items())
            assert kept==len(before)-1 and end['ready']==status['ready']==len(after)==14
            assert EDIT in search('поправка','fts')[0]['text']
            assert not any(OBJECTION in h['text'] for h in search(OBJECTION,'vector'))
            print(json.dumps(dict(question=query, outcome_ranks=ranks, ready=end['ready'],
                reused_rows=kept, model=end['model'], corrected=True, links_followed=2),ensure_ascii=False))
    finally:
        case.doCleanups()
        case.tearDown()


if __name__=='__main__':
    run(sys.argv[1])
