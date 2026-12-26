"""Real current web bundle with the test timeline, no external endpoints."""
import json,sys,tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit,parse_qs
from playwright.sync_api import sync_playwright
from t_hours_2612 import fixture,readers

DESK=Path(__file__).resolve().parents[1]
DIST=DESK/'app/dist'

def check(browser,output,width,lang):
    page=browser.new_page(viewport={'width':width,'height':794 if width>600 else 550},locale=lang,timezone_id='Europe/Samara',color_scheme='light' if width>600 else 'dark',service_workers='block')
    page.set_default_timeout(9000)
    errors=[]
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.add_init_script('window.WebSocket=class {}; window.DESK_CONFIG_OVERRIDE={agent:"Hélène",base:location.origin,key:""};')
    with tempfile.TemporaryDirectory() as td:
        root=Path(td);messages=fixture(root)
        with patch.object(readers,'tree',return_value=root),patch.object(readers,'chat_tail',return_value=messages):
            rows=readers.window_timeline(250)
    words=json.loads((DESK/'lang'/f'{lang}.json').read_text('utf8'))
    def handle(route):
        url=urlsplit(route.request.url);name=url.path.lstrip('/') or 'index.html';p=(DIST/name).resolve()
        if url.netloc!='feed.invalid':return route.abort()
        if p.is_relative_to(DIST) and p.is_file():return route.fulfill(path=p)
        if name=='config.js':return route.fulfill(body='',content_type='text/javascript')
        if name=='api/chat/window':return route.fulfill(json=rows if parse_qs(url.query).get('hours')==['1'] else messages)
        return route.fulfill(json={'api/chats':[],'api/runs':[],'api/forge/live':{'workers':[], 'history':[['code-11223344','agent-99112233'],['code-11223344','agent-55112233']]},'api/anatomy':{'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']}}.get(name,{}))
    page.route('**/*',handle);page.goto('https://feed.invalid/')
    page.get_by_text(words['hour.event.failed'],exact=True).first.wait_for()
    page.evaluate('document.fonts.ready')
    assert 'PRIVATE' not in page.locator('body').inner_text()
    assert page.get_by_text(words['hour.event.done'],exact=False).count()==2
    assert page.get_by_text(words['hour.event.done'],exact=False).first.inner_text().count(',') == 1
    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
    if width>600:
        box=page.locator('.worker-archive').first
        box.locator('summary').wait_for();assert not box.evaluate('el=>el.open')
        box.locator('summary').click();page.wait_for_timeout(1700)
        assert box.evaluate('el=>el.open && el.scrollWidth<=el.clientWidth+1')
        assert 'liveness.json' in box.inner_text() and 'agent-99112233' in box.inner_text()
    page.screenshot(path=output/f'{browser.browser_type.name}-{width}-{lang}.png')
    assert not errors,errors
    page.close()

if __name__=='__main__':
    output=Path(sys.argv[1]);output.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as pw:
        for engine in (pw.chromium,pw.webkit):
            browser=engine.launch(**({'channel':'msedge'} if engine.name=='chromium' and sys.platform=='win32' else {}))
            try:
                for width, lang in [(1536,'ru'),(414,'ru'),(1280,'en'),(414,'zh'),(1280,'fr')]:
                    check(browser,output,width,lang);print(engine.name,width,lang,flush=True)
            finally:browser.close()
