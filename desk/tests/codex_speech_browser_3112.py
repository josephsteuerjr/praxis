"""Exercise the built Desk, Mini App and server voice settings without any accounts.

python desk/tests/codex_speech_browser_3112.py --evidence <temporary-directory>
Requires the three production builds and Playwright. Only synthetic configuration,
localhost and a muted half-second of PCM silence. Not a real phone/Relay test.
"""
import argparse
import base64
import copy
import io
import json
import mimetypes
import re
import threading
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from program_browser_1211 import ProgramFixture

DESK = Path(__file__).resolve().parents[1]
MODEL = 'gpt-6.3-astra'
DESKTOP = """
window.DESK_CONFIG_OVERRIDE={base:'', key:'dk-fixture-device-key', agent:'Fixture', local_agent:true};
window.__HELENE__={shell:'python', platform:'win32', win:()=>{}, invoke:async(command,args)=>{
  const r=await fetch('/api/program/invoke',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({command,arguments:args||{}})});
  return r.json();
}};
"""


def silence():
    out = io.BytesIO()
    with wave.open(out, 'wb') as audio:
        audio.setparams((1, 2, 24000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0' * 24000)
    return {'ok': True, 'mime': 'audio/wav', 'data': base64.b64encode(out.getvalue()).decode()}


def exercise(browser, origin, folder, edition, width, language):
    labels = json.loads((DESK / f'lang/{language}.json').read_bytes())
    config = copy.deepcopy(ProgramFixture.config)
    remote = edition == 'remote'
    mini = edition == 'miniapp'
    if remote:
        config.update(mode='remote', base=origin, key='dk-fixture-device-key')
    config['model'].update(model=MODEL, base_url='http://127.0.0.1:5011/v1')
    config['voice'] = dict(enabled=True, long_audio=True, recognition='auto', voice='fish', speak=False,
                           fish_voice='fixture', tts_speaker='Alice', video_frames=9)
    errors, calls, saves, deferred = [], [], [], []
    catalog = {'ok': True, 'voices': ['alloy', 'maple'], 'selected': 'maple', 'model': MODEL}
    context = browser.new_context(viewport={'width': width, 'height': 960}, reduced_motion='reduce')
    context.add_init_script('localStorage.setItem("helene.ui-language",' + json.dumps(language) + ')')
    if not mini:
        context.add_init_script(DESKTOP)
    page = context.new_page()
    page.set_default_timeout(7000)
    page.on('pageerror', lambda e: errors.append(str(e)))
    prefix = f'{edition}-{language}-{width}'

    def revision():
        return str(len(saves) + 1)

    def route(r):
        req = r.request
        if not req.url.startswith(origin + '/'):
            return r.abort()
        path = urlsplit(req.url).path
        if not mini and path.startswith('/desk/') and not path.endswith('config.js'):
            root = (DESK / edition / 'dist').resolve()
            file = (root / (path[len('/desk/'):] or 'index.html')).resolve()
            if not file.is_relative_to(root) or not file.is_file():
                return r.abort()
            return r.fulfill(path=file, content_type=mimetypes.guess_type(file.name)[0])
        if path == '/api/program/invoke':
            body = req.post_data_json
            if body['command'] == 'config_load':
                return r.fulfill(json={'config': config, 'mtime_ns': revision(), 'tree': 'C:/Fixture/data',
                                       'path': 'C:/Fixture/helene.json', 'exe_dir': 'C:/Fixture'})
            if body['command'] == 'config_save':
                args = body['arguments']
                assert not remote and args['mtimeNs'] == revision()
                config.update(json.loads(args['config']))
                saves.append(config['voice'])
                return r.fulfill(json={'ok': True, 'mtime_ns': revision()})
        if path.endswith('/api/agent-config') and remote:
            if req.method == 'GET':
                return r.fulfill(json={'ok': True, 'codex_speech': True, 'editable': ['voice'], 'path': 'fixture',
                                       'config': config, 'mtime_ns': revision()})
            body = req.post_data_json
            assert body['mtime_ns'] == revision() and list(body['config']) == ['voice']
            config.update(body['config'])
            saves.append(config['voice'])
            return r.fulfill(json={'saved': ['voice'], 'dropped': [], 'mtime_ns': revision(), 'note': ''})
        if path.endswith('/api/voice'):
            voice = config['voice']
            options = [{'id': name, 'title': name, 'note': ''} for name in ('xtts', 'fish', 'codex')]
            return r.fulfill(json={'recognition': voice['recognition'], 'catalog': [], 'library': {'present': True},
                                   'why': '', 'installed': {}, 'speech': {'voice': voice['voice'], 'catalog': options,
                                   'why': '', 'library': {'present': True}, 'fish': {'configured': False}}})
        if '/api/speech/codex' in path:
            assert req.headers.get('authorization') == 'Bearer dk-fixture-device-key'
            assert not urlsplit(req.url).query
            expected = ('/program/base' if mini else '') + '/api/speech/codex'
            calls.append((req.method, path))
            if (req.method, path) == ('GET', expected):
                return r.fulfill(json=catalog)
            assert (req.method, path) == ('POST', expected + '/preview')
            body = req.post_data_json
            assert re.fullmatch('[a-f0-9]{32}', body.pop('request_id'))
            assert body == {'voice': 'maple', 'expected_model': MODEL, 'text': 'Silent fixture'}
            if len(calls) > 3:
                deferred.append(r)
                return
            return r.fulfill(json=silence())
        return r.continue_()

    page.route('**/*', route)
    try:
        page.goto(origin + ('/tg/' if mini else '/desk/'), wait_until='networkidle')
        if width < 760:
            page.locator('#toggle-rail').click()
        page.locator('[data-view="settings"]').click()
        if not remote:
            page.locator('.settings-tab[data-group="brain"]').click()
        card = page.locator('.voice-settings').filter(has=page.locator('[data-codex-allow]'))
        mode = card.locator('[data-recognition]')
        allow = card.locator('[data-codex-allow]')
        provider = card.locator('.voice-providers [data-value="codex"]')
        speech = card.get_by_role('switch', name=labels['ui.app.src.voicecard.1551881f7b'], exact=True)
        save = page.get_by_role('button', exact=True, name=labels['ui.remote.src.serveragent.190e3e09f5' if remote
                                                               else 'ui.ui.kit.window.views.settings.frame.b4d30cae52'])
        pane = card.locator('.codex-speech')
        check = pane.locator('[data-cs-refresh]')
        bind = pane.locator('[data-cs-bind]')
        preview = pane.locator('[data-cs-preview]')
        audio = pane.locator('audio')
        picker = card.locator('[data-recognition] + .paper-select-trigger')
        picker.wait_for()
        assert mode.locator('option').evaluate_all('els=>els.map(e=>e.value)') == ['whisper', 'auto', 'astra', 'codex']
        assert card.locator('.voice-providers [data-value]').evaluate_all(
            'els=>els.map(e=>e.dataset.value)') == ['xtts', 'fish', 'codex']
        if not remote:
            assert card.locator('[data-hotkey]').count() == int(not mini)
            assert card.locator('[data-autoplay]').is_visible()
        assert provider.get_attribute('aria-disabled') == 'true'
        allow.click()
        picker.click()
        page.get_by_role('option', name=labels['voice.codex.input'], exact=True).click()
        card.get_by_text(labels['voice.codex.disclosure'], exact=True).wait_for()
        picker.evaluate('e=>e.scrollIntoView({block:"center"})')
        page.screenshot(path=folder / f'{prefix}-recognition.png')
        assert not calls and not saves
        save.click()
        page.wait_for_selector('.voice-providers [data-value="codex"][aria-disabled="false"]')
        assert len(saves) == 1 and saves[0]['recognition'] == 'codex' and not saves[0]['speak']
        assert saves[0]['voice'] == 'fish' and saves[0]['codex_enabled']
        provider.click()
        speech.click()
        save.click()
        page.locator('.receipt.err').filter(has_text=labels['voice.codex.required']).first.wait_for()
        assert len(saves) == 1 and not calls
        catalog.update(ok=False, error='subscription_needs_login')
        check.click()
        pane.get_by_text(labels['voice.codex.login'], exact=True).wait_for()
        assert not bind.is_visible() and not preview.is_visible()
        catalog.update(ok=True)
        check.click()
        bind.click()
        assert len(saves) == 1 and len(calls) == 2
        pane.locator('textarea').fill('Silent fixture')
        preview.click()
        audio.wait_for()
        assert audio.evaluate('a=>a.paused && a.src.startsWith("blob:")')
        audio.evaluate('a=>{a.muted=true;return a.play()}')
        page.wait_for_function('document.querySelector(".codex-speech audio").ended')
        pane.evaluate('e=>e.scrollIntoView({block:"center"})')
        page.screenshot(path=folder / f'{prefix}-sample.png')
        assert not page.evaluate('document.documentElement.scrollWidth>innerWidth')
        assert not pane.evaluate('e=>e.scrollWidth>e.clientWidth+1')
        assert len(calls) == 3 and len(saves) == 1
        save.click()
        audio.wait_for(state='hidden')
        assert len(saves) == 2 and saves[1]['speak'] and saves[1]['codex_voice'] == 'maple'
        assert saves[1]['fish_voice'] == 'fixture' and saves[1]['video_frames'] == 9 and saves[1]['long_audio']
        check.click()
        with page.expect_request('**/api/speech/codex/preview'):
            preview.click()
        allow.click()
        assert speech.get_attribute('aria-checked') == 'false' and check.is_disabled()
        assert len(deferred) == 1
        deferred.pop().fulfill(json=silence())
        success = save.locator('..').locator('.receipt.ok')
        save.click()
        success.wait_for()
        assert len(saves) == 3 and not saves[-1]['speak'] and not saves[-1]['codex_enabled']
        assert not audio.is_visible() and not audio.get_attribute('src')
        allow.click()
        assert speech.is_disabled() and check.is_disabled()
        save.click()
        page.wait_for_selector('[data-cs-refresh]:enabled')
        assert len(saves) == 4 and not saves[-1]['speak'] and saves[-1]['codex_enabled']
        speech.click()
        save.click()
        page.locator('.receipt.err').filter(has_text=labels['voice.codex.required']).first.wait_for()
        assert len(saves) == 4
        check.click()
        preview.wait_for()
        assert bind.is_hidden()  # The same account voice; no need to rebind.
        save.click()
        preview.wait_for(state='hidden')
        assert len(saves) == 5 and saves[-1]['speak'] and saves[-1]['codex_voice'] == 'maple'
        assert not errors, errors
        return {'edition': edition, 'language': language, 'width': width, 'saves': len(saves), 'calls': calls}
    except BaseException:
        print(prefix, ascii(errors), ascii(calls), len(saves))
        page.screenshot(path=folder / f'failure-{prefix}.png')
        raise
    finally:
        context.close()


def run(folder, channel):
    from playwright.sync_api import sync_playwright
    folder.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(('127.0.0.1', 0), ProgramFixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel=channel, headless=True, args=['--mute-audio'])
            try:
                cases = [('miniapp', 390, 'ru'), ('app', 1280, 'en'), ('remote', 1080, 'fr'), ('miniapp', 360, 'zh')]
                results = [exercise(browser, f'http://127.0.0.1:{server.server_port}', folder, *case) for case in cases]
                (folder / 'PASS.json').write_text(json.dumps(results, indent=2), encoding='utf8')
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--channel', default='msedge')
    args = parser.parse_args()
    run(args.evidence, args.channel)
