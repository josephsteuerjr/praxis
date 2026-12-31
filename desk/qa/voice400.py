"""Offline two-agent Settings checks against built Desk + Telegram Mini App.

python -B desk/qa/voice400.py --evidence <empty-folder> [--channel msedge]
Requires Playwright and desk/{app,miniapp}/dist. The synthetic controller retains
only settings sent by the UI. No real Telegram, profile, microphone or synthesis.
"""
import argparse
import copy
import json
import mimetypes
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK / 'tests'))
from codex_speech_browser_3112 import MODEL, ProgramFixture, silence
from program_views_browser_1211 import AGENTS

LABELS = json.loads((DESK / 'lang/ru.json').read_bytes())
NAMES = {a['id']: a['name'] for a in AGENTS}
KEY = 'dk-fixture-device-key'
DESKTOP = '''
const agents = %s;
const current = agents.find(a => a.id === sessionStorage.getItem('test.agent')) || agents[0];
window.DESK_CONFIG_OVERRIDE={agents, agent_id:current.id, agent:current.name,
  base:'/program/'+current.id, key:'%s', local_agent:true};
window.__HELENE__={shell:'python', platform:'win32', win:()=>{}, invoke:async(command,args)=>{
  const r=await fetch('/api/program/invoke',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({command,agent:current.id,arguments:args||{}})});
  const data=await r.json();
  if(command==='switch_agent'){sessionStorage.setItem('test.agent',data.agent_id);location.reload()}
  return data;
}};
''' % (json.dumps(AGENTS), KEY)


def make_config(name):
    cfg = copy.deepcopy(ProgramFixture.config)
    cfg['agent'].update(name=name, frame_language='en')
    cfg['model'].update(model=MODEL, base_url='http://127.0.0.1:5011/v1')
    cfg['voice'] = dict(enabled=True, long_audio=True, video_frames=9, recognition='auto',
                        speak=False, voice='xtts', tts_speaker='Ana Florence')
    return cfg


def state(v):
    # The backend only sends speaker names when the saved provider is XTTS.
    providers = [dict(id=p, title=LABELS[f'voice.{p}.title'], note=LABELS[f'voice.{p}.note'])
                 for p in ('xtts', 'fish')] + [dict(id='codex', title='ChatGPT', note='')]
    speech = dict(voice=v['voice'], enabled=v['speak'], ready=v['speak'], worker_ready=v['speak'],
                  catalog=providers, why='', library={'present': True}, fish={'configured': True})
    if v['voice'] == 'xtts':
        speech.update(speakers=['Ana Florence', 'Daisy Studious'], speaker=v['tts_speaker'])
    models = [dict(id=p, title=LABELS[f'voice.model.{p}.title'], note=LABELS[f'voice.model.{p}.note'],
                   installed=True) for p in ('small', 'turbo')]
    return dict(recognition=v['recognition'], enabled=v['enabled'], catalog=models, library={'present': True}, why='',
                ready=True, dir='C:/Fixture/models', installed={'model': 'turbo'}, speech=speech)


class Backend:
    def __init__(self, origin):
        self.origin = origin
        self.config = {a: make_config(name) for a, name in NAMES.items()}
        self.saves = {a: [] for a in NAMES}
        self.selected = 'maple'
        self.error = None
        self.stt_error = None
        self.calls, self.switches, self.external = [], [], []

    def route(self, r):
        req = r.request
        if not req.url.startswith(self.origin + '/'):
            self.external.append(urlsplit(req.url).hostname)
            return r.abort()
        path = urlsplit(req.url).path
        if path.startswith('/desk/') and not path.endswith('config.js'):
            root = (DESK / 'app/dist').resolve()
            file = (root / (path[len('/desk/'):] or 'index.html')).resolve()
            assert file.is_relative_to(root) and file.is_file(), path
            return r.fulfill(path=file, content_type=mimetypes.guess_type(file.name)[0])
        if path == '/api/program/invoke':
            body = req.post_data_json
            command, args = body['command'], body['arguments']
            agent = body.get('agent') or 'base'
            if command in ('program_bootstrap', 'switch_agent'):
                if command == 'switch_agent':
                    agent = args['id']
                    self.switches.append(agent)
                return r.fulfill(json=dict(agent_id=agent, agent=NAMES[agent], base='/program/' + agent,
                                           agents=AGENTS, local_agent=True))
            if command == 'agents_list':
                return r.fulfill(json=dict(agents=AGENTS, current=agent))
            history = self.saves[agent]
            revision = str(len(history) + 1)
            if command == 'config_load':
                return r.fulfill(json=dict(config=self.config[agent], mtime_ns=revision,
                                           tree='C:/Fixture/' + agent, path=f'C:/Fixture/{agent}/helene.json',
                                           exe_dir='C:/Fixture'))
            if command == 'config_save':
                assert args['mtimeNs'] == revision
                cfg = json.loads(args['config'])
                assert cfg['agent']['name'] == NAMES[agent]
                assert cfg['agent']['frame_language'] == 'en'
                self.config[agent] = cfg
                history.append(cfg['voice'])
                return r.fulfill(json=dict(ok=True, mtime_ns=str(len(history) + 1)))
        if path.endswith('/api/voice') or '/api/speech/codex' in path:
            agent = path.split('/')[2]
            assert path.startswith(f'/program/{agent}/api/')
            if path.endswith('/api/voice'):
                view = state(self.config[agent]['voice'])
                if self.stt_error == 'offline':
                    return r.fulfill(status=503, json={})
                if self.stt_error and view['recognition'] == 'codex':
                    view.update(ready=False, why=self.stt_error)
                return r.fulfill(json=view)
            assert req.headers.get('authorization') == 'Bearer ' + KEY and not urlsplit(req.url).query
            self.calls.append([agent, req.method, self.selected, self.error])
            if self.error:
                return r.fulfill(json=dict(ok=False, error=self.error))
            if req.method == 'GET':
                return r.fulfill(json=dict(ok=True, voices=['maple', 'cove'], selected=self.selected, model=MODEL))
            assert req.method == 'POST' and path.endswith('/preview')
            assert req.post_data_json['voice'] == self.selected and req.post_data_json['expected_model'] == MODEL
            return r.fulfill(json=silence())
        return r.continue_()


def exercise(browser, backend, mini, theme, folder, quiet):
    width, height = (390, 844) if mini else (1280, 900)
    prefix = f'{"miniapp" if mini else "desk"}-{theme}'
    ctx = browser.new_context(viewport=dict(width=width, height=height), device_scale_factor=2,
                              reduced_motion='reduce', color_scheme=theme, service_workers='block',
                              is_mobile=mini, has_touch=mini, locale='ru-RU')
    ctx.add_init_script(quiet)
    ctx.add_init_script('localStorage.setItem("helene.ui-language","ru"); window.__scenario={theme:"'+theme+'"};')
    if not mini:
        ctx.add_init_script(DESKTOP)
    ctx.route('**/*', backend.route)
    ctx.route_web_socket('**/*', lambda socket: socket.close())  # test the real HTTP fallback
    errors = []
    page = ctx.new_page()
    page.set_default_timeout(8000)
    page.on('pageerror', lambda e: errors.append(str(e)))
    card = page.locator('.voice-settings:has([data-codex-allow])')
    mode = card.locator('[data-recognition]')
    picker = card.locator('[data-recognition] + .paper-select-trigger')
    stt = card.locator('[data-codex-stt]')
    retry = stt.locator('..').get_by_role('button')
    speech = card.get_by_role('switch', name=LABELS['ui.app.src.voicecard.1551881f7b'], exact=True)
    providers = card.locator('.voice-providers')
    pane = card.locator('.codex-speech')
    refresh = pane.locator('[data-cs-refresh]')
    bind = pane.locator('[data-cs-bind]')
    sample = pane.locator('[data-cs-preview]')
    save = page.get_by_role('button', exact=True, name=LABELS['ui.ui.kit.window.views.settings.frame.b4d30cae52'])

    def center(item):
        item.evaluate('e => e.scrollIntoView({block:"center",behavior:"instant"})')

    def shot(name, item):
        page.screenshot(path=folder / f'{prefix}-{name}.png', scale='css')
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        assert not item.evaluate('e => e.scrollWidth > e.clientWidth+1')
        item.screenshot(path=folder / f'{prefix}-{name}@2x.png')

    def settings(agent):
        page.wait_for_load_state('networkidle')
        page.locator('#app:not([hidden])').wait_for()
        page.locator('.agent-current', has_text=NAMES[agent]).wait_for(state='attached')
        if mini:
            page.locator('#toggle-rail').click()
        page.locator('.agent-current', has_text=NAMES[agent]).wait_for()
        page.locator('[data-view="settings"]').click()
        page.locator('.settings-tab[data-group="brain"]').click()
        picker.wait_for()
        providers.wait_for()

    def switch(agent):
        if mini:
            page.locator('#toggle-rail').click()
        page.locator('.agent-current').click()
        with page.expect_event('domcontentloaded'):
            page.locator(f'.agent-row[data-id="{agent}"]').click()
        settings(agent)

    def choose(trigger, name):
        center(trigger)
        trigger.click()
        page.get_by_role('option', name=name, exact=True).click()

    def persist(agent, **expected):
        history = backend.saves[agent]
        count = len(history)
        with page.expect_response(lambda r: r.url.endswith('/api/program/invoke') and
                                  r.request.post_data_json['command'] == 'config_save'):
            save.click()
        save.locator('..').locator('.receipt.ok').wait_for()
        assert len(history) == count + 1 and history[-1].items() >= expected.items(), history
        assert history[-1]['video_frames'] == 9 and history[-1]['long_audio']

    def check(stt, tts, speak):
        expect(mode).to_have_value(stt)
        expect(providers.locator('[aria-checked="true"]')).to_have_attribute('data-value', tts)
        expect(speech).to_have_attribute('aria-checked', str(speak).lower())

    def switch_to_local():
        providers.locator('[data-value="xtts"]').click()
        expect(card.locator(':scope > p').filter(has_text=LABELS['voice.codex.save_local'])).to_be_visible()
        expect(card.locator('select:has(option[value="Daisy Studious"]) + button')).to_be_hidden()
        for key in ('af191218bf', 'adc537d82c'):
            expect(card.get_by_role('button', name=LABELS['ui.app.src.voicecard.'+key], exact=True)).to_be_disabled()

    try:
        page.goto(backend.origin + ('/tg/' if mini else '/desk/'), wait_until='networkidle')
        settings('base')
        if theme == 'light':
            check('auto', 'xtts', False)
            choose(card.locator('select:has(option[value="Ana Florence"]) + button'), 'Daisy Studious')
            speech.click()
            choose(picker, LABELS['media.local'])
            persist('base', recognition='whisper', speak=True, voice='xtts', tts_speaker='Daisy Studious')
            page.reload(wait_until='networkidle')
            settings('base')
            check('whisper', 'xtts', True)
            expect(card.locator('select:has(option[value="Ana Florence"]) + button')).to_have_text('Daisy Studious')
            choose(picker, LABELS['media.all'])
            providers.locator('[data-value="fish"]').click()
            choose(card.locator('select:has(option[value="s2.1-pro"]) + button'), 's2.1-pro')
            card.locator('input[maxlength="128"]').fill('fixture-voice')
            persist('base', recognition='astra', speak=True, voice='fish', fish_voice='fixture-voice',
                    fish_model='s2.1-pro', tts_speaker='Daisy Studious')
            page.reload(wait_until='networkidle')
            settings('base')
            check('astra', 'fish', True)
            expect(card.locator('input[maxlength="128"]')).to_have_value('fixture-voice')
            switch_to_local()
            center(providers)
            shot('fish-to-xtts', providers)
            providers.locator('[data-value="fish"]').click()
            center(picker)
            picker.click()
            menu = page.locator('.paper-select-menu')
            shot('modes', menu)
            page.get_by_role('option', name=LABELS['voice.codex.input'], exact=True).click()
            expect(stt).to_have_text(LABELS['voice.codex.off'])
            card.locator('[data-codex-allow]').click()
            expect(stt).to_have_text(LABELS['voice.codex.stt_save'])
            assert not backend.calls
            backend.stt_error = 'model_not_allowed'
            persist('base', recognition='codex', codex_enabled=True, voice='fish', speak=True)
            expect(stt).to_have_text(LABELS['voice.codex.stt_unavailable'])
            center(stt)
            shot('unavailable', stt.locator('..'))
            backend.stt_error = 'offline'
            retry.click()
            expect(stt).to_have_text(LABELS['voice.codex.stt_unknown'])
            backend.stt_error = None
            retry.click()
            expect(stt).to_have_text(LABELS['voice.codex.stt_local'])
            assert not retry.is_visible() and not backend.calls
            providers.locator('[data-value="codex"]').click()
            save.click()
            page.locator('.receipt.err').filter(has_text=LABELS['voice.codex.required']).first.wait_for()
            for error, label in [('subscription_needs_login', 'login'), ('bridge_busy', 'busy')]:
                backend.error = error
                refresh.click()
                pane.locator('.receipt.err').filter(has_text=LABELS['voice.codex.'+label]).wait_for()
                assert not bind.is_visible() and not sample.is_visible()
            backend.error = None
            refresh.click()
            expect(bind).to_contain_text('Maple')
            pane.locator('summary').click()
            expect(pane.locator('details p')).to_have_text('Cove')
            assert not pane.locator('details :is(button,input,select)').count()
            center(providers)
            shot('providers', providers)
            bind.click()
            backend.error = 'voice_not_selected'
            sample.click()
            pane.locator('.receipt.err').filter(has_text=LABELS['voice.codex.required']).wait_for()
            assert not sample.is_visible() and not pane.locator('audio').is_visible()
            assert len(backend.saves['base']) == 3
            backend.error = None
            refresh.click()
            sample.click()
            pane.locator('audio').wait_for()
            assert pane.locator('audio').evaluate('e => e.paused && e.src.startsWith("blob:")')
            persist('base', recognition='codex', speak=True, voice='codex', codex_voice='maple')
            refresh.click()
            sample.click()
            pane.locator('audio').wait_for()
            switch('second')
            check('auto', 'xtts', False)
            assert not pane.is_visible() and not pane.locator('audio').get_attribute('src')
            choose(picker, LABELS['media.local'])
            persist('second', recognition='whisper', speak=False, voice='xtts')
            choose(picker, LABELS['media.auto'])
            persist('second', recognition='auto', speak=False, voice='xtts')
            assert 'codex_voice' not in backend.saves['second'][-1]
            switch('base')
            assert backend.switches == ['second', 'base']
            assert all(call[0] == 'base' for call in backend.calls)
        # Dark run starts in an entirely new context, with the backend alone retained.
        check('codex', 'codex', True)
        expect(pane).to_contain_text('В настройках агента: Maple')
        assert not pane.locator('audio').get_attribute('src') and not sample.is_visible()
        if theme == 'dark':
            expect(stt).to_have_text(LABELS['voice.codex.stt_local'])
            center(stt)
            shot('local-check', stt)
            center(picker)
            picker.click()
            shot('modes', page.locator('.paper-select-menu'))
            page.keyboard.press('Escape')
            backend.selected = 'cove'
            refresh.click()
            expect(bind).to_contain_text('Cove')
            expect(pane).to_contain_text('В настройках агента: Maple')
            center(bind)
            shot('changed', pane.locator('.actions').first)
            assert backend.saves['base'][-1]['codex_voice'] == 'maple'
            bind.click()
            persist('base', recognition='codex', speak=True, voice='codex', codex_voice='cove')
            page.reload(wait_until='networkidle')
            settings('base')
            check('codex', 'codex', True)
            expect(pane).to_contain_text('В настройках агента: Cove')
            center(providers)
            shot('providers', providers)
            switch_to_local()
        assert not errors and not backend.external, (errors, backend.external)
    except BaseException:
        print(prefix, ascii(errors), ascii(backend.calls), ascii(backend.saves))
        page.screenshot(path=folder / f'{prefix}-failure.png', scale='css')
        raise
    finally:
        ctx.close()


class Fixture(ProgramFixture):
    def reply(self, *args, **kwargs):
        try:
            super().reply(*args, **kwargs)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # Reloading the window cancels unrelated background polling.
            self.close_connection = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence', required=True, type=Path)
    parser.add_argument('--channel', default='msedge')
    parser.add_argument('--quiet-js', type=Path, help='Additional browser_quiet.js function, if available')
    args = parser.parse_args()
    args.evidence.mkdir(exist_ok=True, parents=True)
    quiet = ('if(window.speechSynthesis) window.speechSynthesis.speak=()=>{};')
    if args.quiet_js:
        quiet = args.quiet_js.read_text('utf8').strip() + '("chromium")'
    with ThreadingHTTPServer(('127.0.0.1', 0), Fixture) as server, sync_playwright() as pw:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with pw.chromium.launch(channel=args.channel or None, headless=True,
                                    args=['--disable-audio-output', '--mute-audio']) as browser:
                results = {'browser': browser.version}
                for mini in (False, True):
                    backend = Backend(f'http://127.0.0.1:{server.server_port}')
                    for theme in ('light', 'dark'):
                        exercise(browser, backend, mini, theme, args.evidence, quiet)
                    results['miniapp' if mini else 'desk'] = dict(saves=backend.saves, calls=backend.calls,
                                                                   switches=backend.switches)
        finally:
            server.shutdown()
    (args.evidence / 'voice400.json').write_text(json.dumps(results, indent=2), encoding='utf8')
    print('Desk & Mini App: separate agent choices, failures, rebind and fresh UI verified')


if __name__ == '__main__':
    main()
