import { t as uiText } from "../../lang/lang";
// User-owned panel geometry. No task state or scroll writes belong here.
export function boundedWidth(value: number, available: number): number {
  return Math.round(Math.min(Math.max(220, available), Math.max(220, value)));
}

export function mountPanelWidths(app: HTMLElement): () => void {
  const cleanup: Array<() => void> = [];
  for (const side of ["rail", "panel"] as const) {
    const pane = app.querySelector<HTMLElement>(`#${side}`);
    if (!pane) continue;
    const claude = app.classList.contains("claude-layout");
    if (claude && side === "rail") continue;
    const minimum = claude ? 260 : 220;
    const maximumWidth = claude ? 560 : 700;
    const fallback = claude ? 340 : side === "rail" ? 300 : 380;
    const key = `frame.${side}.width`;
    const variable = `--${side}-w`;
    const handle = document.createElement("div");
    handle.className = `panel-resize panel-resize-${side}`;
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-label", side === "rail" ? uiText("ui.ui.kit.window.panel.widths.8c26f9730c") : uiText("ui.ui.kit.window.panel.widths.2f522e25b5"));
    app.append(handle);
    let desired = parseFloat(getComputedStyle(app).getPropertyValue(variable));
    if (!Number.isFinite(desired)) desired = fallback;
    try {
      const saved = Number(localStorage.getItem(key));
      if (Number.isFinite(saved) && saved >= minimum) desired = saved;
    } catch { /* Browser storage may be unavailable. Geometry still works. */ }
    const apply = () => {
      const other = app.querySelector<HTMLElement>(side === "rail" ? "#panel" : "#rail");
      const otherSide = side === "rail" ? "panel" : "rail";
      const occupied = app.classList.contains(`${otherSide}-collapsed`) || (otherSide === "panel" && !app.classList.contains("with-panel")) ? 0 : (other?.getBoundingClientRect().width || 0);
      // Leave enough room for prose and the composer before widening sidebars.
      // Overlay panels do not consume the conversation's grid width.
      const overlay = claude && app.clientWidth <= 1180;
      const maximum = overlay ? maximumWidth : Math.max(minimum, Math.min(maximumWidth, app.clientWidth - occupied - (claude ? 320 : 440)));
      const width = claude ? Math.round(Math.min(maximum, Math.max(minimum, desired))) : boundedWidth(desired, maximum);
      app.style.setProperty(variable, `${width}px`);
      handle.setAttribute("aria-valuemin", String(minimum));
      handle.setAttribute("aria-valuemax", String(maximum));
      handle.setAttribute("aria-valuenow", String(width));
    };
    const save = () => { try { localStorage.setItem(key, String(desired)); } catch { /* transient only */ } };
    let drag: { id: number; x: number; width: number } | null = null;
    const down = (e: PointerEvent) => {
      if (e.button !== 0) return;
      e.preventDefault();
      drag = { id: e.pointerId, x: e.clientX, width: pane.getBoundingClientRect().width };
      handle.setPointerCapture(e.pointerId);
      app.classList.add("resizing-panels");
    };
    const move = (e: PointerEvent) => {
      if (!drag || drag.id !== e.pointerId) return;
      desired = Math.min(maximumWidth, Math.max(minimum, drag.width + (e.clientX - drag.x) * (side === "rail" ? 1 : -1)));
      apply();
    };
    const end = () => {
      if (!drag) return;
      const id = drag.id;
      drag = null;
      if (handle.hasPointerCapture(id)) handle.releasePointerCapture(id);
      app.classList.remove("resizing-panels");
      desired = Number(handle.getAttribute("aria-valuenow"));
      save();
    };
    const keydown = (e: KeyboardEvent) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight" && e.key !== "Home" && e.key !== "End") return;
      e.preventDefault();
      apply(); // The opposite pane may have changed since this handle was last used.
      const current = Number(handle.getAttribute("aria-valuenow"));
      const maximum = Number(handle.getAttribute("aria-valuemax"));
      const next = current + (e.key === "ArrowRight" ? 20 : -20) * (side === "rail" ? 1 : -1);
      desired = e.key === "Home" ? minimum : e.key === "End" ? maximum
        : claude ? Math.min(maximum, Math.max(minimum, next)) : boundedWidth(next, maximum);
      apply(); save();
    };
    handle.addEventListener("pointerdown", down);
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", end);
    handle.addEventListener("pointercancel", end);
    handle.addEventListener("lostpointercapture", end);
    handle.addEventListener("keydown", keydown);
    handle.addEventListener("focus", apply);
    window.addEventListener("resize", apply);
    const appearance = () => { const raw=Number(localStorage.getItem(key));desired=Number.isFinite(raw)&&raw>=minimum?raw:fallback;apply(); };
    window.addEventListener("helene:appearance", appearance);
    const observer = new MutationObserver(apply);
    observer.observe(app, { attributes: true, attributeFilter: ["class"] });
    cleanup.push(() => observer.disconnect());
    apply();
    cleanup.push(() => {
      end(); window.removeEventListener("resize", apply);
      window.removeEventListener("helene:appearance", appearance);
      handle.removeEventListener("pointerdown", down);
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", end);
      handle.removeEventListener("pointercancel", end);
      handle.removeEventListener("lostpointercapture", end);
      handle.removeEventListener("keydown", keydown);
      handle.removeEventListener("focus", apply);
      handle.remove();
    });
  }
  return () => cleanup.forEach(fn => fn());
}
