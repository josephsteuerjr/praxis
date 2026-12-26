"""Exercise the real Hélène chat notice, offline, after the desk/app build."""
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

DESK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK))
from localharness import product_notices


def check(browser, output, dist, width, theme, lang):
    page = browser.new_page(viewport={'width': width, 'height': 780}, locale=lang,
                            color_scheme=theme, service_workers='block')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.add_init_script('window.WebSocket=class {};window.DESK_CONFIG_OVERRIDE={agent:"Hélène",base:location.origin,key:""};')
    recipe = product_notices.recipe('telegram_partial', run='run-20261226T084511006871Z-ab77cab3',
                                    first='2147483647', count=1, total=2, next=2)
    row = dict(timestamp='2026-12-26T13:15:00Z', system=True, outgoing=False,
               text=product_notices.legacy(recipe), display_notice=recipe, sender_name='Hélène')
    expected = json.loads((DESK/'lang'/f'{lang}.json').read_text(encoding='utf8'))[
        'notice.telegram_partial'].format_map(recipe['values'])
    def handle(route):
        url = urlsplit(route.request.url)
        name = url.path.lstrip('/') or 'index.html'
        path = (dist/name).resolve()
        if url.netloc == 'notice.invalid' and path.is_relative_to(dist) and path.is_file():
            return route.fulfill(path=path)
        if name == 'config.js':
            return route.fulfill(body='',content_type='text/javascript')
        return route.fulfill(json={
            'api/chat/window': [row], 'api/chats': [], 'api/runs': [], 'api/forge/live': {'workers':[]},
            'api/anatomy': {'agent_name':'Hélène','tools':[],'transports':['window'],'knobs':{}},
        }.get(name,{}))
    page.route('**/*',handle)
    page.goto('https://notice.invalid/')
    page.get_by_text(expected, exact=True).first.wait_for(timeout=18000)
    page.evaluate('document.fonts.ready')
    page.wait_for_timeout(300)
    notice = page.get_by_text(expected,exact=True).first
    assert notice.evaluate('el=>el.scrollWidth<=el.clientWidth+1 && el.getBoundingClientRect().right<=innerWidth+1')
    page.screenshot(path=output / f'partial-{theme}-{lang}.png')
    assert not errors,errors
    page.close()


if __name__ == '__main__':
    output = Path(sys.argv[1]); output.mkdir(parents=True,exist_ok=True)
    dist = Path(sys.argv[2]).resolve() if len(sys.argv)>2 else DESK/'app/dist'
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='msedge') if sys.platform=='win32' else pw.chromium.launch()
        try:
            for args in ((1280,'light','ru'),(414,'dark','en')):
                check(browser, output, dist, *args)
        finally:
            browser.close()
