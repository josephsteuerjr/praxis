"""Exercise the built desktop renderer with an offline shell fixture; no real endpoints."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect


SHELL = '''
window.commands=[];
window.WebSocket = class { constructor(url){window.socket=this;window.socketURL=url;} };
const mode = location.search.slice(1);
window.DESK_CONFIG_OVERRIDE={agent:'Atlas',agent_id:'main',lang:'ru',local_agent:mode==='local',
    discover_server:mode==='rotate'||mode==='offline', control_only:mode==='held',
    transport_base:mode==='offline'?location.origin+'/proxy':undefined,
    base:mode==='held'?'':location.origin+'/old',key:mode==='held'?'':'fixture-key'};
window.__HELENE__={shell:'python',platform:'windows',win(){},async invoke(command,args={}) {
  commands.push([command,args.action]);
  switch(command){
    case 'app_info':return {version:'3.10.0',platform:'windows'};
    case 'owner_state':return {stopped:true,runner_alive:false,supported:true,agent_id:'main'};
    case 'config_load':return {config:{mode:'remote',base:location.origin+'/old',key:'fixture-key'},path:'/fixture/helene.json',agent_id:'main',mtime_ns:'1'};
    case 'server_connection':return [];
    case 'server_transfer':
      if(args.action==='locate')return mode==='offline'?new Promise(()=>{}):{ok:true,base:location.origin+'/fresh'};
      if(args.action==='status')return {pending:true,host:'vps.invalid',config_path:'/fixture/helene.json',return:{}};
      if(args.action==='return-scope')return {ok:true,compatible:true,scope:{roots:[],projects:[],unavailable:[]}};
      break;
    case 'autostart_get':return false;
    case 'voice_shortcuts':return {active:false};
    case 'agents_list':return {agents:[],current:'main'};
  }
  return {};
}};
'''


def check(browser, dist, output, mode):
    page = browser.new_page(viewport={'width': 1152, 'height': 820}, locale='ru', service_workers='block')
    page.set_default_timeout(12000)
    errors, requests, messages = [], [], []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.add_init_script(SHELL)
    stopped = True

    def route(r):
        nonlocal stopped
        u = urlsplit(r.request.url)
        if u.netloc != '127.0.0.1:46001':
            errors.append('unexpected host'); return r.abort()
        if u.path == '/config.js':
            return r.fulfill(body='', content_type='text/javascript')
        f = (dist/(u.path.strip('/') or 'index.html')).resolve()
        if f.is_relative_to(dist) and f.is_file():
            return r.fulfill(path=f)
        if '/api/' not in u.path:
            return r.fulfill(status=404, json={})
        requests.append(u.path)
        path = u.path[u.path.index('/api/'):]
        if path == '/api/panic':
            if r.request.method == 'POST': stopped = True
            return r.fulfill(json={'stopped':stopped, 'ok':True, 'latched':stopped})
        if path == '/api/say':
            messages.append(r.request.post_data_json)
            return r.fulfill(json={'ok':True})
        if path == '/api/state':
            return r.fulfill(json={'agent':'Atlas','anatomy':True,'level':'ok','phrase':'Online',
                                   'runner':{'alive':not stopped,'busy':False},'alarms':[]})
        return r.fulfill(json=[] if path in ('/api/chat/window','/api/chats','/api/runs') else {})

    page.route('**/*', route)
    try:
        page.goto('http://127.0.0.1:46001/?'+mode)
        page.locator('#rail-bottom [data-view=settings]').wait_for()
        if mode in ('offline', 'held'):
            page.locator('#rail-bottom [data-view=settings]').click()
            placement = page.get_by_role('heading', name='Размещение агента', exact=True).locator('..')
            placement.get_by_role('button', name='Открыть управление сервером').click()
            placement.get_by_role('button', name='Вернуть агента с сервера').click()
            check_button = placement.get_by_role('button', name='Проверить, что вернётся')
            check_button.click()
            page.wait_for_function("commands.some(([cmd,a])=>cmd==='server_transfer'&&a==='return-scope')")
            if mode == 'held': assert not requests, requests
            else: assert all(p.startswith('/proxy/') for p in requests), requests
        elif mode == 'rotate':
            expect(page.locator('#state-text')).to_contain_text('аварийный стоп')
            assert page.locator('#send').is_disabled()
            page.locator('#say').fill('after-server-resume')
            page.locator('#say').press('Enter')
            assert not messages
            stopped = False  # explicit Resume at the server, no local Resume
            page.evaluate("socket.onmessage({data:JSON.stringify({event:{t:'health'}})})")
            expect(page.locator('#send')).to_be_enabled(timeout=12000)
            page.locator('#send').click()
            page.wait_for_function("document.querySelector('#say').value===''")
            expect(page.locator('#send')).to_be_enabled()
            assert messages == [{'text':'after-server-resume'}], messages
            page.locator('.room-panic').click()
            expect(page.locator('#state-text')).to_contain_text('аварийный стоп')
            assert page.locator('#send').is_disabled()
            assert stopped and requests and all(p.startswith('/fresh/') for p in requests), requests
        else:
            button = page.locator('[data-engine-power]')
            expect(button).to_be_visible()
            expect(button).to_have_text('Возобновить')
            expect(page.locator('#send')).to_be_disabled()
            button.click()
            page.wait_for_function("commands.some(([cmd,a])=>cmd==='owner_control'&&a==='resume')")
        if mode != 'local':
            assert not page.evaluate("commands.some(([cmd])=>['owner_state','owner_control','engine_restart'].includes(cmd))")
        assert not errors, errors
        print(mode, 'OK', flush=True)
    finally:
        if output:
            output.mkdir(exist_ok=True, parents=True)
            page.screenshot(path=output/(mode+'.png'))
        page.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist', type=Path, default=Path(__file__).resolve().parents[1]/'app/dist')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--channel', default='msedge')
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel=args.channel or None, headless=True, args=['--disable-background-networking'])
        try:
            for mode in ('rotate', 'offline', 'held', 'local'):
                check(browser, args.dist.resolve(), args.output, mode)
        finally:
            browser.close()
