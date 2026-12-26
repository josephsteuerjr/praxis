"""Exercise 246 synthetic hours through the real built clients and an offline channel."""
from pathlib import Path
import json
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit, parse_qs
from playwright.sync_api import sync_playwright
from t_hours_wave4 import manifest, readers, own_hours
from miniapp_browser_0511 import SDK

DESK = Path(__file__).resolve().parents[1]


def check(browser, out, front, width, theme, lang):
    page = browser.new_page(viewport={'width': width, 'height': 794 if width > 600 else 640},
                            locale=lang, timezone_id='Europe/Samara', color_scheme=theme, service_workers='block')
    page.set_default_timeout(10000)
    page.add_init_script('window.WebSocket=class {};window.DESK_CONFIG_OVERRIDE={base:location.origin,agent:"Hélène",key:""}')
    if front != 'app':
        page.add_init_script(SDK)
    errors, sizes = [], []
    page.on('pageerror', lambda e: errors.append(str(e)))
    with TemporaryDirectory() as td:
        root = Path(td)
        ids = [manifest(root, i, status='failed' if i == 3 else 'done').parent.name for i in range(246)]
        state = root/'memory/.state'
        state.mkdir()
        if front=='app':  # The other clients start with no hints at all.
            (state/'turns.jsonl').write_text(''.join(json.dumps(dict(kind='task_window',run_id=i))+'\n' for i in ids[9:]))
        dist = (DESK/front/'dist').resolve()
        def route(rt):
            u = urlsplit(rt.request.url)
            if u.netloc!='history.invalid': return rt.abort()
            path = u.path.lstrip('/') or 'index.html'
            if front=='mobile': path=path.removeprefix('m/') or 'index.html'
            file = (dist/path).resolve()
            if file.is_relative_to(dist) and file.is_file(): return rt.fulfill(path=file)
            if path=='config.js': return rt.fulfill(body='',content_type='text/javascript')
            if path=='pair/telegram': return rt.fulfill(json=dict(key='mock',agent='Hélène'))
            if path=='api/program/invoke':
                return rt.fulfill(json={'program_bootstrap':dict(agent_id='base',agent='Hélène',base='',lang=lang),
                    'appearance_read':dict(values={}), 'app_info':dict(platform='win32'),
                    'agents_list':dict(agents=[],current='base')}.get(rt.request.post_data_json['command'],{}))
            if path=='api/chat/window':
                q = parse_qs(u.query)
                if q.get('hours')==['only']:
                    result = own_hours.page(root,int(q['hour_limit'][0]),q.get('before',[''])[0])
                    sizes.append(len(result['rows']))
                    return rt.fulfill(json=result)
                with patch.object(readers,'tree',return_value=root), patch.object(readers,'chat_tail',return_value=[dict(timestamp='2026-12-11T14:30:00Z',text='Проверь смету утром.')]):
                    return rt.fulfill(json=readers.window_timeline(120,250,fast=True) if q.get('fast')==['1'] else [])
            return rt.fulfill(json={'api/chats':[], 'api/runs':[], 'api/forge/live':{'workers':[]},
                'api/anatomy':{'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']}}.get(path,{}))
        page.route('**/*',route)
        page.goto('https://history.invalid/m/' if front=='mobile' else 'https://history.invalid/')
        page.get_by_text('Проверь смету утром.',exact=True).first.wait_for()
        pane = page.locator('.hour-history:visible').first
        pane.locator('summary').click()
        lines = pane.locator('.hour-list div')
        lines.nth(59).wait_for(state='attached')
        earlier, later = pane.locator('button').first,pane.locator('button').last
        for n in range(5):
            if n:
                last = lines.first.inner_text()
                earlier.click()
                page.wait_for_function('(old)=>document.querySelector(".hour-list div")?.textContent!==old',arg=last)
            assert lines.count()==(6 if n==4 else 60)
        assert earlier.is_disabled() and later.is_enabled() and sizes==[60,60,60,60,6]
        words = json.loads((DESK/'lang'/(lang+'.json')).read_text('utf8'))
        assert words['hour.event.failed'] in pane.inner_text() and 'PRIVATE' not in page.locator('body').inner_text()
        page.evaluate('document.fonts.ready');pane.evaluate('el=>el.scrollIntoView({block:"start"})');page.wait_for_timeout(450)
        assert pane.evaluate('el=>el.scrollWidth<=el.clientWidth+1 && document.documentElement.scrollWidth<=innerWidth')
        name = f'{browser.browser_type.name}-{front}-{width}-{theme}-{lang}'
        page.screenshot(path=out/(name+'.png'))
        later.click(); lines.nth(59).wait_for(state='attached')
        pane.locator('summary').click()
        page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'wakes'}))")
        page.locator('#main[data-view=wakes]').wait_for()
        page.locator('.hour-history:visible summary').click()
        page.locator('.hour-history:visible .hour-list div').nth(59).wait_for(state='attached')
        assert not errors, errors
        print(name,sizes,flush=True)
        page.close()


if __name__=='__main__':
    dest=Path(sys.argv[1]); dest.mkdir(exist_ok=True,parents=True)
    with sync_playwright() as pw:
        for engine in (pw.chromium,pw.webkit):
            browser=engine.launch(**({'channel':'msedge'} if engine.name=='chromium' and sys.platform=='win32' else {}))
            try:
                for case in [('app',1536,'light','ru'),('app',1536,'dark','ru'),('app',414,'dark','fr'),('miniapp',390,'light','ru'),('mobile',390,'dark','zh')]:
                    check(browser,dest,*case)
            finally: browser.close()
