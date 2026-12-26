"""Owner navigation, snapshots and paging. Run with Playwright after building desk/app."""
from pathlib import Path
import hashlib
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
from playwright.sync_api import sync_playwright

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from deskd.agenda import snapshot
from deskd import readers, rooms, work_status
from work_fixture_wave4 import linked_case

ROOM = 'window-6111facd'
TITLE = 'Поставка бетона'
FIRST = 'Сверить смету с договором'
SECOND = 'Уточнить время разгрузки'


def write_case(tree, config, goal, mode, **updates):
    note = 'note:20261201T120000000000Z__to__' + ROOM
    stamp = rooms.owner_stamp(config)
    identity = json.dumps([stamp, ROOM, note, goal], separators=(',', ':'))
    wid = 'case-' + hashlib.sha256(identity.encode()).hexdigest()[:32]
    source = dict(run_id='run-20261201T120000000000Z-0123abcd', scope='owner', kind='chat_turn',
                  principal_id='unknown', message_ids=[], ingress_id=note, owner_stamp=stamp, chat_id=ROOM)
    data = dict(source=source, slot=goal, cursor=note, event={}, claim={}, report={}, wait_for=mode,
                next_move='Проверить цену бетона.', report_required=True) | updates
    row = dict(schema='praxis.work.card.v1', kind='continuity', revision=2, id=wid, goal=goal, phase='deliver' if data['report'] else 'execute',
               status='verifying' if data['report'] else 'waiting', continuity=data, updated_at='2026-12-26T12:30:00Z')
    file = tree / 'memory/work/tasks' / wid / 'TASK.md'
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text('---\n' + ''.join(k + ': ' + json.dumps(v) + '\n' for k, v in row.items()) + '---\n', encoding='utf8')
    return file


def check(browser, width, theme, output, lang='ru'):
    small = width <= 760
    page = browser.new_page(viewport={'width': width, 'height': 550 if small else 794},
                            locale=lang, color_scheme=theme, has_touch=small, service_workers='block')
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    # No outbound connection, including the app's normal event socket.
    page.add_init_script('window.WebSocket = class {constructor(){window.testSocket=this}}')
    switch = width == 1280
    if switch:
        page.add_init_script('''
            window.DESK_CONFIG_OVERRIDE = {agent:'Hélène', base:location.origin, key:'', discover_server:true};
            window.__HELENE__ = {shell:'electron',platform:'win32',win(){},async invoke(cmd){
              if(cmd==='server_transfer')return {ok:true,base:location.origin+(window.switched?'/fresh':'')};
              return {};
            }};
        ''')
    page.set_default_timeout(8000)
    run = 'run-20261210T120000Z-0a1b2c3d'
    when = '2030-01-10T09:15:00+04:00'
    card = dict(id='case-1', status='blocked', goal='Сверить смету с новой ведомостью',
                blocker='В таблице две разные цены на бетон.', next_move='Уточнить цену у поставщика.',
                source_run=run, attention=True, updated_at='2026-12-26T10:00:00Z')
    def part(items):
        return dict(items=items, total=len(items), next_offset=None, offset=0, revision='r1', incomplete=False)
    status = dict(cards=part([card]), runs=part([dict(id=run, status='in_doubt')]),
                  files=part([dict(id='q1', status='channel_unavailable',target_chat_id='12345')]))
    tasks = [dict(id=str(i), kind='wake', status='pending', created=f'{i:03}', when=when,
                  goal=f'Задача №{i:03} <strong>текст</strong>') for i in range(150)]
    tasks[-2].update(goal='Сравнить цены с учётом разгрузки')
    tasks[-3].update(goal='Спросить инженера о сроках монтажа')
    tasks[-4].update(goal='Подготовить вопросы к встрече')
    tasks[-5].update(goal='Забрать протокол и обновить график')
    tasks[-1].update(after_run=run, goal='Отправить исправленный договор после проверки')
    with TemporaryDirectory() as tmp:
        path = Path(tmp)/'tasks.json'
        tree = Path(tmp)
        config = tree / 'helene.json'
        config.write_text(json.dumps({'owner': {'name':'A'}, 'agent': {'frame_language':'en' if lang=='ru' else 'ru'}}))
        write_case(tree, config, FIRST, 'document')
        write_case(tree, config, SECOND, 'time', when=1893456000, report_required=False,
                   next_move='Запросить график у поставщика.')
        cases = True
        failed = False
        words=json.loads((DESK/'lang'/(lang+'.json')).read_text('utf8'))
        def save():
            path.write_text(json.dumps(tasks),encoding='utf-8')
        save()
        offers='unavailable'
        requested=[]
        def route(rt):
            u=urlsplit(rt.request.url)
            assert rt.request.method=='GET' or u.path!='/api/work-status'
            n=u.path.strip('/') or 'index.html'
            base=DESK/'app/dist'
            f=(base/n).resolve()
            if u.netloc=='work.invalid' and f.is_relative_to(base) and f.is_file():return rt.fulfill(path=f)
            if n=='config.js':return rt.fulfill(body='',content_type='text/javascript')
            requested.append(n)
            if n=='fresh/api/work-status':
                section=parse_qs(u.query)['section'][0]
                return rt.fulfill(json={section:part([dict(card,goal='NEW OWNER')]) if section=='cards' else part([])})
            if n=='fresh/api/agenda':return rt.fulfill(status=503,json={})
            if n.startswith('fresh/'):n=n[6:]
            if n in ('api/spend','api/retention','api/frame-stats','api/mode'):return rt.fulfill(status=503,json={})
            if n=='api/anatomy':return rt.fulfill(json={'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']})
            if n=='api/chats':return rt.fulfill(json=[dict(peer_id=ROOM,kind='window',title=TITLE)])
            if n=='api/chat/'+ROOM:return rt.fulfill(json=[])
            if n=='api/memory-fold/window':return rt.fulfill(json={'hot':34,'offer_state':offers})
            if n=='api/agenda':return rt.fulfill(json=snapshot(path))
            if n=='api/work-status':
                query=parse_qs(u.query)
                if cases:
                    section=query['section'][0]
                    if section=='cards' and failed:return rt.fulfill(status=503,json={})
                    with patch.object(readers, 'config_path', return_value=config):
                        body=(work_status.check_archive(tree,query['check'][0],int(query['revision'][0]),evidence=query.get('evidence')==['1']) if 'check' in query
                              else work_status.snapshot(tree,{section:(0,'')},40))
                    assert 'SENTINEL' not in json.dumps(body)
                    return rt.fulfill(json=body)
                if 'cards_offset' in query:
                    assert query['cards_revision']==['r1']
                    return rt.fulfill(json={'cards':dict(part([dict(card, goal='Новая редакция')]),revision='r2',stale=True)})
                section=query['section'][0]
                return rt.fulfill(json={section:status[section]})
            return rt.fulfill(json={'api/chats':[],'api/runs':[],'api/board':{'board':'Перепроверить стоимость разгрузки.'},
                'api/chat/window':[],'api/forge/live':{'workers':[]},'api/run/'+run:{'id':run,'manifest':{'status':'in_doubt'},'events':[]}}.get(n,{}),status=404 if n=='api/pulse' else 200)
        page.route('**/*',route)
        page.goto('https://work.invalid/', timeout=30000)
        page.locator('#rail-nav [data-view=plans]').wait_for(state='attached')
        if small:page.locator('#toggle-rail').click()
        page.locator('#rail-nav [data-view=plans]').click()
        pane=page.locator('.forge-plans')
        pane.locator('.work-search').wait_for()
        jobs=pane.locator('[data-work=cards] .work-case')
        jobs.nth(1).locator('button').wait_for()
        assert jobs.count()==2 and FIRST in jobs.first.inner_text() and SECOND in jobs.last.inner_text()
        assert words['work.case.document'] in jobs.first.inner_text()
        assert words['work.case.reply'] in jobs.first.inner_text()
        assert words['work.case.no_reply'] in jobs.last.inner_text()
        assert '2030' in jobs.last.inner_text() or '2029' in jobs.last.inner_text()
        assert TITLE in jobs.first.locator('button').inner_text()
        assert not jobs.locator('code,details').count() and 'case-' not in pane.inner_text()
        page.evaluate('document.fonts.ready');page.wait_for_timeout(250)
        name=f'{browser.browser_type.name}-{width}-{theme}-{lang}'
        page.screenshot(path=output/(name+'-cases.png'))
        info=pane.evaluate('el=>[el.scrollWidth,el.clientWidth,document.documentElement.scrollWidth,innerWidth,Math.min(...[...el.querySelectorAll("button")].map(b=>b.getBoundingClientRect().height))]')
        print(name, info, flush=True)
        assert info[0]<=info[1]+1 and info[2]<=info[3] and info[4]>=(43 if small else 32)
        assert jobs.last.locator('button').evaluate('el=>el.getBoundingClientRect().bottom<=innerHeight')
        jobs.first.locator('button').click()
        page.locator('#main[data-view=talk]').wait_for()
        page.locator(f'.room[data-key="{ROOM}"][aria-current="true"]').wait_for(state='attached')
        page.wait_for_function('() => performance.getEntriesByType("resource").some(e=>e.name.includes("/api/chat/window-6111facd"))')
        assert 'api/chat/'+ROOM in requested
        page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'plans'}))")
        jobs.nth(1).locator('button').wait_for()
        refresh=pane.locator('.work-actions button').last
        key='continuity-report:'+write_case(tree,config,FIRST,'manual').parent.name+':notice:2'
        write_case(tree,config,FIRST,'manual',report=dict(state='unknown',notice_revision=2,text='SENTINEL',delivery_key=key))
        archive=rooms.archive_path(tree,ROOM);archive.parent.mkdir(exist_ok=True,parents=True)
        record=json.dumps(dict(timestamp='2026-12-26T15:12:13Z',outgoing=True,text='SENTINEL',delivery_key=key,
                               message_id=rooms.delivery_id(key),source_audience={'chat':ROOM,'is_dm':True,'owner':True}))+'\n'
        archive.write_text(record,encoding='utf8'); original=archive.read_bytes()
        refresh.click();jobs.first.get_by_text(words['work.case.paused'],exact=True).wait_for()
        assert words['work.case.notice_unknown'] in jobs.first.inner_text() and 'SENTINEL' not in pane.inner_text()
        verify=jobs.first.get_by_role('button',name=words['work.case.check'])
        verify.click();jobs.first.get_by_text(words['work.case.match']).wait_for()
        assert '2026' in jobs.first.locator('.work-evidence strong').inner_text()
        assert archive.read_bytes()==original and 'SENTINEL' not in pane.inner_text()
        assert jobs.first.evaluate('el=>el.scrollWidth <= el.clientWidth + 1')
        page.screenshot(path=output/(name+'-receipt.png'))
        archive.write_text(record*2,encoding='utf8');verify.click();jobs.first.get_by_text(words['work.case.conflict']).wait_for()
        archive.write_bytes(b'');verify.click();jobs.first.get_by_text(words['work.case.absent']).wait_for()
        assert not archive.read_bytes()
        linked, line = linked_case(tree, config, ROOM, notice=True)
        archive.write_bytes(line)
        refresh.click()
        linked_row = pane.locator('.work-line').filter(has_text='Сверить расчёт')
        linked_row.get_by_role('button',name=words['work.case.check']).click()
        linked_row.get_by_text(words['work.case.match']).wait_for()
        assert archive.read_bytes()==line and 'SENTINEL' not in pane.inner_text()
        assert words['work.case.notice_unknown'] in linked_row.inner_text()
        assert linked_row.evaluate('el=>el.scrollWidth <= el.clientWidth + 1')
        linked.unlink(); linked.parent.rmdir()
        write_case(tree,config,FIRST,'all',workers=[dict(forge_task='code-abcdef12',forge_agent='agent-abcdef1'+n) for n in '23'])
        refresh.click();jobs.filter(has_text=FIRST).get_by_text(words['work.case.workers'].replace('{received}','0').replace('{total}','2')).wait_for()
        write_case(tree,config,FIRST,'document',time_rule='both',when=1893456000,
                   next_move='<em>'+'A'*1200,
                   event=dict(chat_id=ROOM, ingress_id='note:20261201T130000000000Z__to__'+ROOM,
                              documents=[dict(path='SENTINEL')],text='SENTINEL'))
        refresh.click();received=jobs.filter(has_text=FIRST)
        received.get_by_text(words['work.case.document_in'],exact=False).wait_for()
        assert words['work.case.partial'] in received.inner_text() and not received.locator('em').count()
        assert received.evaluate('el=>el.scrollWidth <= el.clientWidth + 1')
        moved = tree/'moved/helene.json';moved.parent.mkdir();moved.write_bytes(config.read_bytes());config=moved
        refresh.click();pane.get_by_text(words['work.case.profile']).wait_for()
        assert pane.locator('[data-work=cards] h3 span').inner_text() == '…'
        assert jobs.count()==0 and FIRST not in pane.inner_text() and SECOND not in pane.inner_text()
        pane.get_by_text(words['work.profile.help']).click()
        pane.get_by_text(words['work.profile.review']).wait_for()
        page.screenshot(path=output/(name+'-profile.png'))
        config.write_text(json.dumps({'owner':{'name':'B'}}))
        refresh.click();pane.locator('[data-work=cards] .work-warning').wait_for()
        assert jobs.count()==0 and FIRST not in pane.inner_text() and SECOND not in pane.inner_text()
        failed=True
        refresh.click();pane.get_by_text(words['work.status_error'],exact=False).wait_for()
        assert not jobs.count()
        cases=False
        refresh.click();pane.get_by_text(card['goal'],exact=True).wait_for()
        page.screenshot(path=output/(name+'.png'))
        assert card['goal'] in pane.inner_text() and '12345' in pane.inner_text()
        assert 'api/board' not in requested
        pane.locator('.work-board > details > summary').click()
        pane.get_by_text('Перепроверить стоимость разгрузки.',exact=True).wait_for()
        assert pane.locator('.work-goal strong').count()==0
        rows=pane.locator('section:has(.work-search) .work-line')
        assert rows.count()==40
        tasks.append(dict(tasks[0],id='151',goal='Новое поручение'));save()
        for count in (80,120,150):
            pane.locator('.work-more').click();assert rows.count()==count
        assert len(set(rows.locator('.work-goal').all_text_contents()))==150
        pane.locator('.work-search').fill('№010');assert rows.count()==1
        status['files']['items'][0]['status']='expired'
        path.write_bytes(b'{')
        refresh=pane.locator('.work-actions button').last
        refresh.click();pane.locator('.work-warning').wait_for();assert rows.count()==1
        assert '№010' in rows.inner_text()
        pane.locator('[data-work=files]').get_by_text(words['work.verify'],exact=True).wait_for()
        assert not pane.locator('.work-goal strong').count()
        save();status['cards'].update(total=41,next_offset=40,items=[dict(card,id=f'case-{i}') for i in range(40)])
        refresh.click();pane.locator('.work-warning').wait_for(state='detached')
        pane.locator('.work-more').first.click();pane.get_by_text('Новая редакция',exact=True).wait_for()
        assert card['goal'] not in pane.inner_text()
        pane.locator('.work-search').fill('Новое поручение');assert rows.count()==1
        page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'anatomy'}))")
        warning=page.locator('[data-fold-warning]')
        warning.wait_for()
        assert warning.inner_text()==words['work.offers']
        offers='absent'
        page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'plans'}))")
        page.locator('.forge-plans').wait_for()
        page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'anatomy'}))")
        page.locator('#supervisor-box').wait_for()
        warning.wait_for(state='detached')
        assert requested.count('api/memory-fold/window') >= 2
        if switch:
            page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'plans'}))")
            pane.locator('.work-search').fill('Новое поручение')
            page.evaluate('''() => {
              window.switched=true; window.testSocket.onclose();
              document.dispatchEvent(new Event('visibilitychange'));
            }''')
            pane.get_by_text('NEW OWNER',exact=True).wait_for()
            pane.get_by_text(words['work.error'],exact=True).wait_for()
            assert not pane.locator('.work-search').count() and 'Новое поручение' not in pane.inner_text()
        assert not errors,errors
        page.close()


if __name__=='__main__':
    out=Path(sys.argv[1]);out.mkdir(exist_ok=True,parents=True)
    with sync_playwright() as w:
        for engine in sys.argv[2:] or ['msedge','webkit']:
            b=w.chromium.launch(channel='msedge') if engine=='msedge' else getattr(w,engine).launch()
            try:
                for width,theme,lang in [(1536,'light','ru'),(1536,'dark','ru'),(1280,'light','ru'),(414,'dark','ru'),(414,'light','fr'),(760,'dark','zh'),(390,'light','en')]:
                    check(b,width,theme,out,lang)
            finally:b.close()
