"""Offline owner-window checks against the built bundle, with real alert recipes."""
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
from t_alerts_371 import AlertFixture, DESK, readers


def snapshots():
    fixture = AlertFixture()
    try:
        fixture.setUp()
        state = readers.state()
        fixture.note()
        stalled = readers.state()
        assert not state['alarms'] and stalled['alarms'][0]['kind'] == 'inbox_stalled'
        # Old channels still send these two diagnostic hints to a newer window.
        for view in (state, stalled):
            view['alarms'].extend({'kind': kind, 'text': 'OLD_HINT'} for kind in ('deaf_with_debt','long_silence'))
        return state, stalled
    finally:
        fixture.doCleanups()


def check(browser, dist, output, language, theme, states):
    page = browser.new_page(viewport={'width':1621, 'height':820}, locale=language,
                            service_workers='block', color_scheme=theme)
    # The idle state refresh runs every 8 s plus up to one scheduler tick.
    page.set_default_timeout(18000)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.add_init_script('window.WebSocket=class {}; window.DESK_CONFIG_OVERRIDE={agent:"Hélène",base:location.origin,key:""};')
    words = json.loads((DESK/'lang'/f'{language}.json').read_text(encoding='utf8'))
    team, agent = 'code-abcdef12', 'agent-01234567'
    old = {'id':team, 'status':'done', 'goal':'Проверить расчёт', 'agents':[
        {'id':agent,'role':'worker','model':'fixture','status':'done','request_status':'done',
         'subtask':'Сверить суммы','liveness':{'state':'exited','archived_error':True}}]}
    worker = {'workers':[], 'history':[[team, agent]], 'incomplete':True, 'workers_incomplete':False}
    api = {'api/state':states[0], 'api/forge/live':worker, 'api/chats':[], 'api/runs':[], 'api/chat/window':[],
           'api/forge/tasks':{'active':[], 'recent':[old], 'next_cursor':None},
           'api/forge/events':{'events':[], 'generation':'', 'has_more':False, 'next_offset':0},
           'api/forge/control':{'commands':[]}, 'api/phone/activity':{'reviewers':[], 'recent_reviewers':[]},
           'api/anatomy':{'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']}}
    calls = []
    def handle(route):
        url = urlsplit(route.request.url)
        name = url.path.lstrip('/') or 'index.html'
        path = (dist/name).resolve()
        if url.netloc != 'alerts.invalid': return route.abort()
        if path.is_relative_to(dist) and path.is_file(): return route.fulfill(path=path)
        if name == 'config.js': return route.fulfill(body='',content_type='text/javascript')
        calls.append(name)
        return route.fulfill(json=api.get(name,{}))
    page.route('**/*', handle)
    page.goto('https://alerts.invalid/')
    page.locator('#panel .activity-empty').first.wait_for()
    notice = page.locator('#panel .worker-warning')
    banner = page.locator('#alarm')
    page.wait_for_timeout(1700)
    assert 'api/state' in calls and 'api/forge/live' in calls
    assert not notice.is_visible() and not banner.is_visible()
    assert agent not in page.locator('#panel').inner_text()
    def shot(stage):
        assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
        page.screenshot(path=output/f'{language}-{theme}-{stage}.png')
    shot('idle')
    worker['workers_incomplete'] = True
    api['api/state'] = states[1]
    notice.wait_for()
    banner.wait_for()
    assert words['turn_activity.unverified'] == notice.inner_text()
    assert words['status.alarm.inbox'].replace('{minutes}', '33') in banner.inner_text()
    assert 'OLD_HINT' not in banner.inner_text()
    shot('waiting')
    worker['workers_incomplete'] = False
    api['api/state'] = states[0]
    banner.wait_for(state='hidden')
    notice.wait_for(state='hidden')
    page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:{view:'now',openAgents:true}}))")
    for selector in ('.forge-recent', '.forge-task', '.forge-unit', '.forge-observation'):
        page.locator('.now-agents '+selector+' > summary').first.click()
    details = page.locator('.now-agents .forge-observation')
    details.scroll_into_view_if_needed()
    assert team+'/'+agent in details.inner_text() and 'liveness.json' in details.inner_text()
    assert 'liveness.json' not in page.locator('.now-agents .forge-unit > summary').inner_text()
    assert details.evaluate('el => el.scrollWidth <= el.clientWidth + 1')
    shot('archive')
    assert not errors, errors
    page.close()


if __name__ == '__main__':
    output = Path(sys.argv[1]).resolve()
    output.mkdir(exist_ok=True, parents=True)
    dist = Path(sys.argv[2]).resolve() if len(sys.argv)>2 else DESK/'app/dist'
    states = snapshots()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(**({'channel':'msedge'} if sys.platform=='win32' else {}))
        try:
            for language, theme in [('ru','dark'), ('en','light')]:
                check(browser,dist,output,language,theme,states)
                print(language,theme,'ok')
        finally:
            browser.close()
