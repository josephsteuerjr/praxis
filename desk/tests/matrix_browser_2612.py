"""After desk/app build: exercise owner settings in an offline synthetic shell."""
from pathlib import Path
import json
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

DESK = Path(__file__).resolve().parents[1]


def check(browser, width, theme, lang, mode, dist, output):
    page = browser.new_page(viewport={'width':width,'height':860}, locale=lang, color_scheme=theme,
                            service_workers='block')
    words = json.loads((DESK/'lang'/f'{lang}.json').read_text(encoding='utf8'))
    page.set_default_timeout(10000)
    errors, calls = [], []
    page.on('pageerror',lambda exc:errors.append(str(exc)))
    page.add_init_script('''
      window.WebSocket = class {};
      window.DESK_CONFIG_OVERRIDE = { agent:'Hélène', base:location.origin, key:'' };
      window.__HELENE__ = {shell:'electron',platform:'win32',win(){}, async invoke(cmd){
        if (cmd==='config_load') return {config:{owner:{name:'Joe'},agent:{name:'Hélène',frame_language:'fr'},
          model:{model:'sample'},voice:{enabled:false},telegram:{enabled:false},mode:'local',agent_mode:'sandbox'},
          path:'fixture/helene.json',tree:'fixture/data',exe_dir:'fixture',mtime_ns:1};
        if (cmd==='app_info') return {platform:'windows',version:'3.6.0',exe_dir:'fixture'};
        if (cmd==='agents_list') return [];
        if (cmd==='autostart_get') return false;
        if (cmd==='backup_list') return {dir:'fixture',items:[]};
        if (cmd==='owner_state') return {supported:true,agent_id:'main',runner_alive:true};
        return {};
      }};
    ''')
    account = dict(mxid='@'+'participant'*6+':matrix.invalid',device='DEVICE',server='https://matrix.invalid',updated=1798286400)
    def route(rt):
        u = urlsplit(rt.request.url)
        name = u.path.strip('/') or 'index.html'
        file = (dist/name).resolve()
        if u.netloc=='matrix-ui.invalid' and file.is_relative_to(dist) and file.is_file():
            return rt.fulfill(path=file)
        if name=='config.js': return rt.fulfill(body='',content_type='text/javascript')
        if name.startswith('api/matrix'):
            calls.append((name,rt.request.method))
            return rt.fulfill(json=dict(accounts=[account] if mode=='pilot' else [],mode=mode,recent=False,held=2 if mode=='pilot' else 0))
        return rt.fulfill(json={'api/chats':[],'api/chat/window':[],'api/runs':[],'api/models':[],
             'api/forge/live':{'workers':[]},'api/anatomy':{'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']},
             'api/mode':dict(name='sandbox',choices=[],notes=[],sandbox=True,source='fixture')}.get(name,{}))
    page.route('**/*',route)
    page.goto('https://matrix-ui.invalid/')
    page.locator('#rail-bottom [data-view=settings]').wait_for(state='attached')
    if width<760: page.locator('#toggle-rail').click()
    page.locator('#rail-bottom [data-view=settings]').click()
    page.locator('.settings-tab[data-group=connections]').click()
    box=page.locator('.mx-preview')
    expected=words['matrix.pilot.scope' if mode=='pilot' else 'matrix.empty']
    box.get_by_text(expected,exact=True).wait_for()
    if mode=='pilot':
        assert words['matrix.pilot.check'] in box.inner_text()
        assert words['matrix.pilot.held'].replace('{count}','2') in box.inner_text()
    else:
        assert words['matrix.pilot.scope'] not in box.inner_text()
    box.evaluate('el=>el.scrollIntoView({block:"center"})')
    page.evaluate('document.fonts.ready')
    page.wait_for_timeout(200)
    shot=output/f'matrix-{width}-{theme}-{lang}-{mode}.png'
    page.screenshot(path=shot)
    box.locator('summary').click()
    box.get_by_text(words['matrix.pilot.config'],exact=True).wait_for()
    assert box.locator('.mx-setup .btn').is_disabled()
    assert box.evaluate('el=>el.scrollWidth<=el.clientWidth+1 && document.documentElement.scrollWidth<=window.innerWidth+1')
    assert calls==[('api/matrix/status','GET')],calls
    assert not errors,errors
    print(shot,flush=True)
    page.close()


if __name__=='__main__':
    output=Path(sys.argv[1]);output.mkdir(exist_ok=True,parents=True)
    dist=Path(sys.argv[2]).resolve() if len(sys.argv)>2 else DESK/'app/dist'
    with sync_playwright() as w:
        browser=w.chromium.launch(channel='msedge') if sys.platform=='win32' else w.chromium.launch()
        try:
            for args in ((1280,'light','ru','pilot'),(414,'dark','fr','pilot'),(1280,'dark','en','local_history')):
                check(browser,*args,dist,output)
        finally:
            browser.close()
