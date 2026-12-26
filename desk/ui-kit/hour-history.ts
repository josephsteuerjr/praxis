import { t, locale } from '../lang/lang';
import { fmtTime, hourRows } from './text';
import './hour-history.css';

type Hour = {timestamp:string; source_id:string; system:true; kind:'own_hour'; outcome:string; text?:string};
type Result = {rows:Hour[]; next_before:string; incomplete?:boolean};

// The conversation is a moving tail. Keep archive paging independent of the
// feed so that incoming messages never reposition a page the reader opened.
export function hourHistory(read:(path:string)=>Promise<unknown>, identity:()=>string) {
  const panel = document.createElement('details');
  panel.className = 'hour-history';
  const summary = document.createElement('summary');
  summary.textContent = t('hour.history');
  const controls = document.createElement('div');
  const earlier = document.createElement('button'), later = document.createElement('button');
  earlier.type = later.type = 'button';
  earlier.textContent = t('hour.earlier'); later.textContent = t('hour.later');
  const status = document.createElement('span'); status.setAttribute('role','status');
  const list = document.createElement('div'); list.className = 'hour-list';
  controls.append(earlier,later,status); panel.append(summary,controls,list);
  const initial = identity();
  let generation = 0, cursors:string[] = [], next = '';
  async function load(stack:string[]) {
    const ticket = ++generation;
    const current = () => ticket === generation && panel.isConnected && panel.open && identity() === initial;
    if (!current()) return;
    earlier.disabled = later.disabled = true;
    status.textContent = t('work.refreshing');
    try {
      const cursor = stack.at(-1);
      const page = await read('/api/chat/window?hours=only&hour_limit=60' + (cursor ? '&before='+encodeURIComponent(cursor) : '')) as Result;
      if (!current()) return;
      if (!Array.isArray(page?.rows) || typeof page.next_before !== 'string' ||
          page.rows.some(r=>r.system !== true || r.kind !== 'own_hour' || !Number.isFinite(Date.parse(r.timestamp)))) throw Error();
      const date = new Intl.DateTimeFormat(locale(), {year:'numeric',month:'long',day:'numeric'});
      const fragment = document.createDocumentFragment();
      let day = '';
      for (const row of [...page.rows].reverse()) {
        const label = date.format(new Date(row.timestamp));
        if (day !== label) {
          day = label;
          const heading = document.createElement('strong'); heading.textContent = day; fragment.append(heading);
        }
        const line = document.createElement('div');
        line.textContent = `${fmtTime(row.timestamp)} · ${hourRows([row])[0].text}`;
        fragment.append(line);
      }
      list.replaceChildren(fragment); list.scrollTop = 0;
      status.textContent = page.incomplete ? t('hour.partial') : t('hour.page', {count:page.rows.length});
      cursors = stack; next = page.next_before;
    } catch {
      if (!current()) return;
      status.textContent = t('hour.retry');
      list.replaceChildren(); cursors = []; next = '';
    } finally {
      if (current()) { earlier.disabled = !next; later.disabled = !cursors.length; }
    }
  }
  earlier.onclick = () => { if (next) void load([...cursors,next]); };
  later.onclick = () => { if (cursors.length) void load(cursors.slice(0,-1)); };
  panel.ontoggle = () => {
    if (panel.open) void load([]);
    else { generation++; list.replaceChildren(); status.textContent = ''; cursors = []; next = ''; }
  };
  return panel;
}
