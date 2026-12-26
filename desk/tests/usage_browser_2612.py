"""On Now, the owner checks which cache figures and cost estimates are incomplete.

After the app build: python desk/tests/usage_browser_2612.py OUT [msedge webkit]
All API responses come from temporary data. No account or remote server needed.
"""
from pathlib import Path
import json
import os
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from t_usage_coverage_2612 import sample

DESK = Path(__file__).resolve().parents[1]


def check(browser, width, theme, output, lang):
    with TemporaryDirectory() as folder:
        data = sample(Path(folder))
    words = json.loads((DESK/'lang'/(lang+'.json')).read_text('utf8'))
    page = browser.new_page(viewport={'width':width,'height':850}, locale=lang,
                            color_scheme=theme, has_touch=width<=760, service_workers='block')
    page.set_default_timeout(8000)
    errors = []
    page.on('pageerror',lambda error:errors.append(str(error)))
    page.add_init_script('window.WebSocket=class {constructor(){window.testSocket=this}}')
    row = dict(calls=3, runs=2, cache_known_calls=1, measured_calls=2, total_tokens=81,
               output_tokens=4, cache_ratio=.5, errors=1, kinds={}, models={})
    summary = dict(row, fields_in_log={'chat':True}, bound_calls=3, unbound_calls=0)
    spend = dict(days=7, summary=summary, by_chat=[dict(row, title='Hélène',chat_id='123')],
                 by_person=[dict(row, name='Test',who='123',chats=[])], unbound=[], by_run=[], by_kind=[])
    def route(rt):
        u=urlsplit(rt.request.url)
        name=u.path.strip('/') or 'index.html'
        base=Path(os.environ.get('HELENE_TEST_DIST', DESK/'app/dist')).resolve(); f=(base/name).resolve()
        if u.netloc=='usage.invalid' and f.is_relative_to(base) and f.is_file():return rt.fulfill(path=f)
        if name=='config.js':return rt.fulfill(body='',content_type='text/javascript')
        values={'api/chats':[],'api/runs':[],'api/usage':data,'api/allowances':{'providers':[]},
                'api/spend':spend,'api/forge/live':{'workers':[]}, 'api/anatomy':{'agent_name':'Hélène','tools':[],'knobs':{},'transports':['window']},
                'api/memory-fold/window':{'hot':34,'offer_state':'absent'}, 'api/pulse':{'calls_day':3}}
        return rt.fulfill(json=values.get(name,{}),status=503 if name in ('api/frame-stats','api/mode','api/retention') else 200)
    page.route('**/*',route)
    page.goto('https://usage.invalid/',timeout=30000)
    page.locator('#rail-nav [data-view=plans]').wait_for(state='attached')
    page.evaluate("dispatchEvent(new CustomEvent('frame-go',{detail:'now'}))")
    panel=page.locator('.usage-panel').first
    panel.locator('.usage-summary').click()
    panel.locator('.usage-cost').wait_for()
    assert words['usage.request'] in panel.inner_text()
    assert words['usage.cost.partial'].split('{amount}')[1] in panel.inner_text()
    key=f'usage-{browser.browser_type.name}-{width}-{lang}-{theme}'
    page.evaluate('document.fonts.ready');page.wait_for_timeout(250)
    page.screenshot(path=output/(key+'-summary.png'))
    panel.locator('[data-usage] details > summary').click()
    labels = panel.locator('[data-usage] tbody tr td:last-child').all_text_contents()
    assert labels[1]=='0%' and labels[2].startswith('—'), labels
    assert panel.locator('[data-usage] .usage-fresh').count()==1
    panel.locator('[data-spend] details > summary').click()
    assert words['usage.errors'].replace('{count}', '1') in panel.inner_text()
    assert 'DO NOT ECHO' not in panel.inner_text()
    page.evaluate('document.fonts.ready');page.wait_for_timeout(250)
    panel.scroll_into_view_if_needed()
    page.screenshot(path=output/(key+'.png'))
    dims=panel.evaluate('el=>[el.scrollWidth,el.clientWidth,document.documentElement.scrollWidth,innerWidth]')
    print(key,dims,flush=True)
    assert dims[0]<=dims[1]+1 and dims[2]<=dims[3]
    assert not errors,errors
    page.close()


if __name__=='__main__':
    out=Path(sys.argv[1]);out.mkdir(exist_ok=True,parents=True)
    with sync_playwright() as w:
        for name in sys.argv[2:] or ['msedge','webkit']:
            browser=w.chromium.launch(channel='msedge') if name=='msedge' else getattr(w,name).launch()
            try:
                for width,theme,lang in [(1280,'light','ru'),(414,'dark','fr'),(760,'dark','zh'),(390,'light','en')]:
                    check(browser,width,theme,out,lang)
            finally:browser.close()
