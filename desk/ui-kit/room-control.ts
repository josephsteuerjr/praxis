import { t } from "../lang/lang";
import "./room-control.css";

type Policy = { key: string; rev: number; frozen: boolean; syncing?: boolean; ok: boolean };
type Controls = {
  identity: () => string; room: () => string; name: () => string; agent: () => string;
  read: (path: string) => Promise<Policy>;
  write: (path: string, value: unknown) => Promise<Policy>;
  panic: () => Promise<{ ok: boolean; latched?: boolean }>;
  toast: (note: string) => void;
  onFreeze?: (room:string,frozen:boolean) => void;
};
const path = "/api/rooms/freeze";
export function mountRoomControl(parent: Element, opt: Controls) {
  const box = document.createElement("div");
  box.className = "room-control";
  const snow = document.createElement("button"), stop = document.createElement("button");
  const label = document.createElement("span");
  label.setAttribute("role","status");
  snow.type = stop.type = "button";
  stop.className = "room-panic";
  stop.textContent = "!";
  snow.className = "room-snow";
  snow.textContent = "❄";
  snow.disabled = true;
  box.append(snow,stop,label);
  parent.prepend(box);
  let snapshot: Policy | undefined, previous = "", writing = "", epoch = 0, last = 0;
  let panicFor: string | null = null;
  const stamp = () => JSON.stringify([opt.identity(),opt.room()]);
  let delivered="";
  const frozenRooms = new Set<string>();
  let installation = opt.identity();
  const draw = () => {
    if (!box.isConnected) return;
    if (installation!==opt.identity()) { installation=opt.identity(); frozenRooms.clear(); }
    const frozen = !!(snapshot?.frozen || snapshot?.syncing);
    const hint = !snapshot ? t("room.unavailable") : (snapshot.syncing ? t("room.syncing") : frozen ? t("room.thaw") : t("room.freeze")) + " " + opt.name();
    snow.title = hint;
    snow.setAttribute("aria-label",hint);
    snow.setAttribute("aria-pressed",String(frozen));
    snow.disabled = !snapshot || !!snapshot.syncing || writing === stamp();
    stop.title = t("room.panic") + " · " + opt.agent();
    stop.setAttribute("aria-label",stop.title);
    stop.disabled = panicFor === opt.identity();
    label.textContent = snapshot?.syncing ? t("room.syncing") : frozen ? t("room.frozen") : "";
    if (stamp()===previous && snapshot) {
      if (frozen) frozenRooms.add(opt.room()); else frozenRooms.delete(opt.room());
      const key=previous+String(frozen);
      if (key!==delivered) { delivered=key; opt.onFreeze?.(opt.room(),frozen); }
    }
    document.querySelectorAll<HTMLElement>(".room[data-key]").forEach(el => {
      el.classList.toggle("room-locked",frozenRooms.has(el.dataset.key || ""));
    });
  };
  async function sync(force=false) {
    const id = stamp();
    if (previous !== id) {
      previous = id;
      snapshot = undefined;
      last = 0;
      ++epoch;
    }
    draw();
    if (!opt.room() || writing === id || (!force && Date.now()-last<5000)) return;
    last = Date.now();
    const seq = ++epoch;
    try {
      const row = await opt.read(path+"?room="+encodeURIComponent(opt.room()));
      if (seq===epoch && stamp()===id) snapshot = row?.ok && row.key ? row : undefined;
    } catch { if (seq===epoch && stamp()===id) snapshot=undefined; }
    if (seq===epoch && stamp()===id) draw();
  }
  snow.onclick = async () => {
    if (!snapshot || snapshot.syncing || previous!==stamp() || writing===previous) return;
    const id = previous, current = snapshot, seq = ++epoch;
    writing=id; draw();
    try {
      const row = await opt.write(path,{room:opt.room(),key:current.key,rev:current.rev,
        frozen:!current.frozen,id:Array.from(crypto.getRandomValues(new Uint32Array(4)),x=>x.toString(16).padStart(8,"0")).join("")});
      if (stamp()!==id || seq!==epoch) return;
      snapshot = row?.key === current.key ? row : undefined;
      if (!row?.ok || !snapshot) opt.toast(t("room.changed"));
    } catch { if (stamp()===id && epoch===seq) { snapshot=undefined; opt.toast(t("room.unavailable")); } }
    finally { if (writing===id) writing=""; if (box.isConnected) void sync(true); }
  };
  stop.onclick = async () => {
    const agent = opt.identity();
    if (agent===panicFor) return;
    panicFor=agent; draw();
    opt.toast(t("room.stopping"));
    try {
      const row = await opt.panic();
      if (opt.identity()===agent) opt.toast(row?.ok && row.latched ? t("room.latched") : t("room.unknown"));
    } catch { if (opt.identity()===agent) opt.toast(t("room.unknown")); }
    finally { if (panicFor===agent) panicFor=null; draw(); }
  };
  void sync();
  const timer = setInterval(()=>{ if (!box.isConnected) clearInterval(timer); else void sync(); },1500);
  return sync;
}
