"""After desk/app build: replay the native startup and channel independently, offline."""
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect

DESK = Path(__file__).resolve().parents[1]


def check(browser, lang, theme, dist, output):
    words = json.loads((DESK / 'lang' / f'{lang}.json').read_text(encoding='utf8'))
    page = browser.new_page(viewport={'width': 1280, 'height': 800}, locale=lang,
                            color_scheme=theme, service_workers='block', has_touch=True)
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' else None)
    page.set_default_timeout(7000)
    page.add_init_script('''
      if (window.SpeechSynthesis) SpeechSynthesis.prototype.speak = () => {};
      window.WebSocket = class {constructor(){window.channel = this;}};
      window.DESK_CONFIG_OVERRIDE = {agent:'Jarvis',base:location.origin,key:'',lang:navigator.language,
        local_agent:!location.search.includes('remote')};
      window.owner = {agent_id:'one',supported:true,pid:42,runner_alive:true,stopped:false};
      window.retries = [];
      window.__HELENE__ = {shell:'python',platform:'windows',win(){},async invoke(cmd,args) {
        if(cmd==='owner_state') return structuredClone(owner);
        if(cmd==='memory_upgrade_retry') {
          retries.push(args);
          if (retries.length === 1) return {ok:false};
          delete owner.startup.memory_upgrade;
          return {ok:true};
        }
        if(cmd==='config_load') return {config:{agent:{name:'Jarvis',frame_language:'zh'},mode:'local'}};
        if(cmd==='app_info') return {platform:'windows',version:'3.7.1'};
        if(cmd==='agents_list') return [];
        return {};
      }};
    ''')
    state = dict(agent='Jarvis', owner='Test', level='ok', phrase='legacy literal', anatomy=True,
                 runner=dict(alive=True, busy=False, run='', pid=42, since=0), brain={}, alarms=[],
                 display_phrase=dict(schema='helene.agent-state.v1', kind='online', values={}))
    pending = []
    hold = True

    def route(rt):
        u = urlsplit(rt.request.url)
        assert u.netloc == 'header.invalid'
        name = u.path.strip('/') or 'index.html'
        file = (dist / name).resolve()
        if file.is_relative_to(dist) and file.is_file():
            return rt.fulfill(path=file)
        if name == 'config.js':
            return rt.fulfill(body='', content_type='text/javascript')
        if name == 'api/state' and hold:
            pending.append(rt)
            return
        return rt.fulfill(json={'api/state': state, 'api/rooms/freeze': dict(ok=True, key='window', rev=1),
                                'api/chats': [], 'api/chat/window': [], 'api/runs': [], 'api/models': [],
                                'api/forge/live': dict(workers=[]), 'api/phone/activity': dict(reviewers=[]),
                                'api/forge/tasks': dict(active=[], recent=[])}.get(name, {}))

    page.route('**/*', route)
    page.goto('https://header.invalid/', wait_until='domcontentloaded')
    text = page.locator('#head #state-text[role=status]')
    pill = page.locator('#head #state')
    alarm = page.locator('#alarm')
    chat = page.locator('.talk-notices')

    def no_restart():
        expect(chat.locator('[data-act=restart]')).to_have_count(0)
        expect(page.locator('#state-action')).to_be_hidden()

    def verify(label, level):
        expect(text).to_be_visible()
        expect(text).to_have_text(label)
        expect(pill).to_have_attribute('data-level', level)

    def refresh():
        page.evaluate("channel.onmessage({data:JSON.stringify({event:{t:'health'}})})")

    verify(words['shell.connecting'], 'off')
    expect(page.locator('#head-title')).to_have_text('Jarvis')
    # Startup progress is a native observation, before any /state or heartbeat.
    page.evaluate("owner.startup={state:'starting',phase:'code',elapsed:2,memory_upgrade:{state:'running',percent:37,stage:'import'}}")
    verify(words['memory.upgrade.running'].replace('{percent}', '37'), 'live')
    expect(pill.locator('.state-dot')).to_be_hidden()
    assert text.evaluate("e => getComputedStyle(e).getPropertyValue('--memory-progress')") == '37%'
    assert text.evaluate("e => getComputedStyle(e).backgroundSize") == '100% 2px'
    assert text.evaluate('e => e.scrollWidth <= e.clientWidth')
    page.screenshot(path=output / f'memory-{lang}.png')
    page.set_viewport_size(dict(width=375, height=800))
    page.locator('#head').screenshot(path=output / f'memory-narrow-{lang}.png')
    assert text.evaluate('''e => e.scrollWidth <= e.clientWidth &&
        e.getBoundingClientRect().bottom <= e.closest('#head').getBoundingClientRect().bottom''')
    page.set_viewport_size(dict(width=1280, height=800))
    page.evaluate('owner.startup.memory_upgrade.percent=81')
    verify(words['memory.upgrade.running'].replace('{percent}', '81'), 'live')
    no_restart()
    page.evaluate("owner.startup={state:'starting',phase:'recovery',elapsed:17}")
    phase = words['supervisor.startup.elapsed'].replace('{phase}', words['supervisor.startup.recovery']).replace('{seconds}', '17')
    verify(phase, 'live')
    # The runner writes anatomy before recovery and only then starts the reader.
    before_ready = dict(state, level='error', phrase='not running',
                        display_phrase=dict(schema='helene.agent-state.v1', kind='not_running', values={}),
                        runner=dict(alive=False, busy=False, run='', pid=0, ever=False),
                        action=dict(target='restart', label='restart'),
                        alarms=[dict(kind='reader_failed', text='reader diagnostic')])
    pending[0].fulfill(json=before_ready)
    expect(alarm).to_have_text('⚠ reader diagnostic')
    no_restart()
    expect(chat.locator('.notice.err')).to_have_count(0)
    page.evaluate('document.fonts.ready')
    pill.locator('.state-dot').wait_for()
    head = page.locator('#head')
    page.screenshot(path=output / f'start-{lang}.png')
    verify(phase, 'live')
    # Both the poll in progress and the last completed response predate ready.
    with page.expect_request('**/api/state'):
        refresh()
    with page.expect_request('**/api/state', timeout=5000):
        page.evaluate("owner.startup={state:'ready',phase:'ready',elapsed:0}")
    verify(words['shell.connecting'], 'off')
    no_restart()
    expect(alarm).to_have_text('⚠ reader diagnostic')
    hold = False
    pending[2].fulfill(json=state)
    verify(words['status.online'], 'ok')
    expect(alarm).to_be_hidden()
    with page.expect_request_finished(lambda request: request == pending[1].request):
        pending[1].fulfill(json=before_ready)
    page.evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
    verify(words['status.online'], 'ok')
    no_restart()
    assert not text.evaluate("e => getComputedStyle(e).getPropertyValue('--memory-progress')")
    page.evaluate("owner.startup.memory_upgrade={state:'failed',percent:0,stage:'deferred'}")
    offer = page.locator('.memory-notice')
    retry = offer.get_by_role('button', name=words['memory.upgrade.retry'])
    expect(offer).to_contain_text(words['memory.upgrade.failed'])
    expect(retry).to_be_visible()
    verify(words['status.online'], 'ok')
    page.screenshot(path=output / f'memory-retry-{lang}.png')
    retry.click()
    expect(page.locator('#toast')).to_have_text(words['memory.upgrade.unconfirmed'])
    retry.click()
    expect(page.locator('#toast')).to_have_text(words['memory.upgrade.queued'])
    expect(offer).to_be_hidden()
    assert page.evaluate('retries') == [{'agent_id': 'one'}] * 2
    # A fresh file is not proof that its PID belongs to this process.
    state['runner']['pid'] = 41
    refresh()
    verify(words['ui.ui.kit.window.main.9fae3d4ae8'], 'warn')
    no_restart()
    note = 'Launch failed <E42>'
    page.evaluate("note=>Object.assign(owner,{startup:{state:'stopped'},runner_alive:false,pid:null,note})", note)
    verify(words['status.not_running'], 'error')
    expect(pill).to_have_attribute('title', words['status.not_running'] + '\n' + note)
    expect(chat.locator('.notice.err pre')).to_have_text(note)
    no_restart()
    state.update(before_ready, anatomy=False, alarms=[])
    refresh()
    expect(chat.locator('[data-act=restart]')).to_be_visible()
    verify(words['status.not_running'], 'error')
    chat.locator('.notice-detail summary').click()
    expect(chat.locator('.notice.err pre')).to_be_visible()
    page.screenshot(path=output / f'failed-{lang}.png')
    page.evaluate("owner.startup=null")
    verify(words['status.reader_failed'], 'warn')
    no_restart()
    state.update(action=None, alarms=[dict(kind='reader_failed', text='failed reading state')])
    state['display_phrase'] = dict(schema='helene.agent-state.v1', kind='reader_failed', values={})
    page.evaluate("Object.assign(owner,{startup:{state:'ready',phase:'ready'},runner_alive:true,pid:42,note:''})")
    verify(words['status.reader_failed'], 'error')
    expect(alarm).to_have_text('⚠ failed reading state')
    no_restart()
    state.update(anatomy=True, alarms=[], runner=dict(alive=True, busy=False, run='', pid=42, since=0))
    state.update(level='live', activity=dict(run_id='turn', phase='model', event_seq=1, chat_id='window'))
    state['runner'].update(busy=True, run='turn')
    state['display_phrase']['kind'] = 'thinking'
    refresh()
    verify(words['ui.ui.kit.window.main.e497673800'], 'live')
    state['activity']['phase'] = 'tool'
    refresh()
    verify(words['ui.ui.kit.window.main.33639ee7ba'], 'live')
    head.screenshot(path=output / f'tool-{lang}.png')
    state['runner']['run'] = 'sleep'
    state['display_phrase']['kind'] = 'sleeping'
    refresh()
    verify(words['status.sleeping'], 'live')
    state['runner'].update(busy=False, run='')
    state.update(level='off', autonomy=dict(previous=True, paused=True, available=True, stopped=False),
                 alarms=[dict(kind='deaf_with_debt', text='noise'), dict(kind='inbox_stalled', text='check inbox')])
    state['display_phrase']['kind'] = 'paused'
    refresh()
    verify(words['ui.ui.kit.autonomy.7c68889f13'], 'off')
    expect(alarm).to_have_text('⚠ check inbox')
    expect(head.locator('button.chip')).to_be_visible()
    for width in (1280, 760, 480, 390, 375, 320):
        page.set_viewport_size(dict(width=width, height=800))
        head.screenshot(path=output / f'head-{width}-{lang}.png')
        size = head.evaluate('''h => {
          const r=h.getBoundingClientRect(), buttons=[...h.querySelectorAll('button')].filter(b=>b.offsetWidth);
          return [r.height, h.scrollWidth-h.clientWidth, h.querySelector('h1').offsetWidth,
            h.querySelector('#state-text').offsetWidth, buttons.length, buttons.every(b=>{
              const a=b.getBoundingClientRect();
              return a.width>=24 && a.left>=r.left && a.right<=r.right && a.top>=r.top && a.bottom<=r.bottom &&
                 b.contains(document.elementFromPoint(a.x+a.width/2,a.y+a.height/2));})];
        }''')
        # A complete short label (e.g. Chinese 已暂停) needs less than 40 px.
        assert (size[0] == (84 if width < 370 else 52) and size[1] <= 1 and size[2] >= 40
                and size[3] >= min(40, text.evaluate('e => e.scrollWidth')) > 0
                and size[4:] == [9, True]), (width, size)
    page.locator('.top-tools [data-view=skills]').click()
    expect(head.locator('.tool-back')).to_be_visible()
    verify(words['ui.ui.kit.autonomy.7c68889f13'], 'off')
    page.evaluate('channel.onclose()')
    verify(words['ui.ui.kit.window.main.ed91894ac4'], 'off')
    expect(pill).to_have_attribute('title', words['ui.ui.kit.window.main.ed91894ac4'])
    expect(alarm).to_be_hidden()
    page.evaluate('Object.assign(owner,{stopped:true, runner_alive:false})')
    verify(words['ui.ui.kit.window.session.9782bf486b'], 'off')
    state.update(before_ready, anatomy=False, alarms=[])
    page.goto('https://header.invalid/?remote', wait_until='domcontentloaded')
    verify(words['ui.ui.kit.window.main.b0bb72c7e7'], 'warn')
    no_restart()
    assert not errors, errors
    page.close()
    print(f'{lang} {theme}: memory upgrade + retry, recovery, late poll, PID mismatch, stopped, reader error, idle, model, tool, sleep, pause, offline, stop, remote; layout OK', flush=True)


if __name__ == '__main__':
    output = Path(sys.argv[1])
    output.mkdir(exist_ok=True, parents=True)
    dist = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else DESK / 'app/dist'
    channel = sys.argv[3] if len(sys.argv) > 3 else ('msedge' if sys.platform == 'win32' else None)
    with sync_playwright() as w:
        browser = w.chromium.launch(channel=channel,
                                    args=['--disable-audio-output', '--mute-audio', '--disable-background-mode'])
        try:
            for lang, theme in [('ru', 'dark'), ('fr', 'light'), ('en', 'light'), ('zh', 'dark')]:
                check(browser, lang, theme, dist, output)
        finally:
            browser.close()
