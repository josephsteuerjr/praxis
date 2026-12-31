"""Offline UI checks. All API replies are synthetic, never talk to the owner channel."""
from playwright.sync_api import sync_playwright
from pathlib import Path
from urllib.parse import urlparse,parse_qs
from zipfile import ZipFile
import mimetypes,json,time,sys
# python desk/praxis-window/qa/browser.py <directory containing ui.zip>
base=Path(sys.argv[1])
archive=ZipFile(base/'ui.zip')
fixture="""# Архитектура памяти

В библиотеке можно вернуться к старой заметке, проследить ход мысли и собрать материалы для следующей встречи.

## Наблюдения

В декабре мы вернулись к записям о первом запуске. Несколько деталей теперь выглядят иначе. **Особенно важно** сохранить контекст решений и точные ссылки на источники.

> Хорошая запись помогает продолжить разговор с того места, где он прервался.

## На следующей встрече

- Сверить план с журналом
- Заглянуть в мастерскую и проверить новые материалы
- Выбрать время для следующего чтения

""" + ('## Рабочие заметки\n\n'+'Вечером в библиотеке было тихо. На подоконнике стоял зелёный горшок, а на столе лежали заметки.\n\n'*8)*4
state={'agent':'Праксис','runner':{'alive':True,'ever':True},'phrase':'На связи','brain':{'last_call_at':time.time(),'model':'GPT'},'next_wake':'2026-12-18T14:20:00+04:00'}
files=['Александра','Антон','Архитектура памяти','Борис','Вера','Владимир','Геннадий','Глеб','Дмитрий','Елена','Жанна','Зоя','Иван','Ирина','Константин','Лев','Марина','Надежда','Павел','Татьяна','Юлия']+[f'Ян-{i:03}' for i in range(300)]
errors=[];writes=[]; tabs=[]
def mock(route):
    u=urlparse(route.request.url)
    key=u.path; q={k:v[0] for k,v in parse_qs(u.query).items()}
    if key.startswith('/api/'):
        path=q.get('path','')
        obj={}
        if key=='/api/state':obj=state
        if key=='/api/chats':obj=[dict(peer_id=str(i),title=name,kind='telegram') for i,name in enumerate(['Мастерская','Общий чат','Книжный клуб'])]
        if key.startswith('/api/chat/'):obj=[dict(timestamp='2026-12-18T10:15:00+04:00',outgoing=False,text='Как нам найти старую запись?'),dict(timestamp='2026-12-18T10:16:00+04:00',outgoing=True,text='Открой «Дневник» в библиотеке. Можно найти запись по имени или отсортировать файлы по дате изменения.')]
        if key.startswith(('/api/chat-turns/','/api/runs','/api/wakes','/api/tasks')):obj=[]
        if key=='/api/agenda':obj={'active':[],'total':0}
        if key=='/api/allowances':obj={'providers':[]}
        if key=='/api/window/files':
            data=[dict(path=p,kind="folder") for p in ['body','core','docs','hands','memory','soul','workspace']] if not path else [dict(path=path+'/'+name+'.md',kind='text',mtime=1797451500-i*25400) for i,name in enumerate(files)]
            if path=='memory/notes':data.insert(0,dict(path='memory/notes/events.jsonl',kind='text'))
            if q.get('q'):data=[x for x in data if q['q'].lower() in x['path'].lower()]
            start=int(q.get('offset','0'))
            obj=dict(items=data[start:start+250],total=len(data))
        if key=='/api/window/file':obj=dict(path=path,text=fixture,size=len(fixture.encode()),mtime_ns='1797451500111222333',readonly='people/' in path)
        if path=='memory/notes/events.jsonl' and key=='/api/window/file':
            obj.update(text=json.dumps(dict(text='<b>Тест</b>',event_type='created',ts=1730111000)),readonly=True)
        if route.request.method=='POST':
            writes.append((key,route.request.post_data_json))
            if key=='/api/md': return route.fulfill(status=409,json={'error':'conflict'})
        route.fulfill(json=obj);return
    file=key.removeprefix('/assets/praxis-window/')
    if file in archive.namelist():route.fulfill(body=archive.read(file),content_type='application/javascript' if file.endswith('.js') else mimetypes.guess_type(file)[0] or 'application/octet-stream')
    else:route.fulfill(status=404)
with sync_playwright() as pw:
    b=pw.chromium.launch(channel="msedge",headless=True)
    page=b.new_page(viewport={"width":1440,"height":900},color_scheme='light',locale='ru-RU')
    page.route('**/*',mock)
    page.on('pageerror',lambda err: errors.append(str(err)[:160]))
    page.set_default_timeout(4000)
    click=page.click
    key=page.keyboard.press
    def shot(name):
        page.wait_for_timeout(320)
        page.evaluate('document.fonts.ready')
        page.screenshot(path=base/(name+'.png'))
        print(name,'errors',errors,flush=True)
    def size(w,h):page.set_viewport_size(dict(width=w,height=h));page.wait_for_timeout(160)
    page.goto('https://window.test/assets/praxis-window/index.html')
    page.evaluate("document.documentElement.classList.add('native')")
    shot('now')
    click('[data-dir=""]');shot('home')
    click('[data-dir="memory/people"]')
    click('.entry:nth-child(3)')
    page.wait_for_selector('.page-text h1')
    shot('reader')
    assert page.locator('.entry').count()==250
    click('.load-next')
    page.locator(".entry").nth(320).wait_for(state="attached")
    assert not page.locator('.read-actions [title="Править"]').count()
    click('[title="Настроить чтение"]')
    click('[title="Увеличить шрифт"]')
    click('[title="Увеличить шрифт"]')
    shot('style')
    key('Escape')
    key('Control+f');page.locator('.read-find input').fill('решений')
    page.wait_for_selector('mark.match')
    assert page.locator('mark.match').count()==1
    shot('find')
    key('Escape')
    click('[title="В избранное"]')
    click('[title="Оглавление"]')
    click('.toc .lib-btn:nth-child(4)')
    page.wait_for_timeout(200)
    assert page.locator('.read-scroll').evaluate('e=>e.scrollTop')>300
    key('F11');shot('focus')
    assert not page.locator('.explorer').is_visible()
    key('Escape')
    click('.close-document')
    page.wait_for_selector('.library-start')
    assert not page.locator('.page-text').count()
    click('[data-dir=":star"]')
    assert page.locator('.entry').count()==1
    click('.entry');page.wait_for_selector('.page-text h1')
    assert page.locator('.read-scroll').evaluate('e=>e.scrollTop')>100
    click('[data-dir="memory/people"]')
    page.locator('.file-query input').fill('Ян-299')
    page.wait_for_selector('.entry:has-text("Ян-299")')
    click('.entry:has-text("Ян-299")')
    click('#rail-theme');click('#rail-theme');size(1240,760)
    shot('dark')
    size(960,620);shot('small')
    click('.entry');shot('small-open')
    assert not page.locator('.explorer').is_visible()
    size(1440,900)
    click('#rail-theme')
    click('#new-letter');shot('chat')
    click('[data-dir=""]');click('[data-dir="memory/notes"]')
    click('.entry:has-text("events.jsonl")')
    page.wait_for_selector('.note-event')
    assert page.locator('.note-event div').inner_text()=='<b>Тест</b>' and page.locator('.note-event b').count()==0
    click('.entry:has-text("Архитектура памяти")')
    click('[title="Править"]')
    page.locator('.book-edit').fill('Черновик — **тест**')
    key('Control+s')
    page.wait_for_selector('.read-status:not(:empty)')
    assert page.locator('.book-edit').input_value()=='Черновик — **тест**'
    assert [a[1] for a in writes if a[0]=='/api/md']==[{'path':'memory/notes/Архитектура памяти.md','text':'Черновик — **тест**','mtime_ns':'1797451500111222333'}]
    page.once('dialog',lambda d:d.accept())
    click('[title="Отмена"]')
    page.reload()
    page.wait_for_selector('.page-text h1')
    assert page.locator('.page-text').evaluate('e=>getComputedStyle(e).fontSize')=='22px'
    for i in (1,2,3,4,5,6,7):
        key('Control+'+str(i));page.wait_for_timeout(170);tabs.append(page.locator('#app').get_attribute('data-view'))
    key('Control+6')
    key('Control+k')
    assert page.locator('.file-query input').evaluate('e=>e===document.activeElement')
    page.locator('.file-query input').fill('памяти')
    key('Enter')
    page.wait_for_selector('.entries .entry')
    page.wait_for_selector('.explorer > .lib-btn[aria-pressed="true"]')
    print('views',tabs,'errors',errors)
    assert not errors and len(set(tabs))==7
    p2=b.new_page()
    p2.route('**/*',mock)
    p2.add_init_script("new MutationObserver((_,ob)=>{if(document.documentElement){document.documentElement.lang='en';ob.disconnect()}}).observe(document,{childList:true})")
    p2.goto('https://window.test/assets/praxis-window/index.html')
    p2.click('[data-dir="memory/people"]')
    p2.click('.entry:nth-child(3)')
    assert p2.locator('.folder-title').inner_text()=='Dossiers'
    assert p2.locator('.page-text h1').inner_text()=='Архитектура памяти'
    print('independent UI language and literal document OK')
    b.close()
