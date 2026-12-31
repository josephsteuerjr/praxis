import labels from "./window-labels.json";
import { el } from "./core";

const lang = document.documentElement.lang.split("-")[0] as keyof typeof labels;
export type Label = keyof typeof labels.ru;
export const caption = (key: Label) => (labels[lang] ?? labels.ru)[key];

export const icons = {
  all: '<path d="M3 7V5a1 1 0 0 1 1-1h5l2 2h9a1 1 0 0 1 1 1v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM3 10h18"/>',
  people: '<circle cx="9" cy="8" r="3.5"/><path d="M2 20c0-4 3-6 7-6s7 2 7 6M16 5a3.5 3.5 0 0 1 0 6.5M18 14c3 .8 4 3 4 5"/>',
  journal: '<path d="M6 3h13v18H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2ZM4 17h15M9 3v14M12 7h4"/>',
  notes: '<path d="M14 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-9M18 3l3 3-10 10-4 1 1-4z"/>',
  workspace: '<rect x="2" y="7" width="20" height="13" rx="2"/><path d="M8 7V4h8v3M2 12h20M10 12v2h4v-2"/>',
  soul: '<path d="M12 21 4 13C-2 6 7-1 12 6c5-7 14 0 8 7Z"/>',
  favorites: '<path d="m12 3 2.8 5.7 6.3.9-4.6 4.5 1.1 6.3-5.6-3-5.6 3 1.1-6.3-4.6-4.5 6.3-.9Z"/>',
  recent: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  text: '<path d="M6 3h8l5 5v13H5V3zM14 3v5h5M9 12h6M9 16h5"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="9" cy="9" r="1.5"/><path d="m3 18 5-4 3 2 5-6 5 6"/>',
  locked: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 1 1 8 0v3M12 15v2"/>',
  find: '<circle cx="10" cy="10" r="6.5"/><path d="m15 15 6 6"/>',
  write: '<path d="M5 12h14M12 5v14"/>',
  close: '<path d="m6 6 12 12M18 6 6 18"/>',
  up: '<path d="M12 20V4M5 11l7-7 7 7"/>',
  prev: '<path d="m6 15 6-6 6 6"/>',
  next: '<path d="m6 9 6 6 6-6"/>',
  forward: '<path d="m9 6 6 6-6 6"/>',
  back: '<path d="m15 6-6 6 6 6"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-1 5M20 4v7h-7"/>',
  sort: '<path d="M4 6h11M4 11h8M4 16h5M18 8v12m-3-3 3 3 3-3"/>',
  copy: '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M15 5V3H3v13h2"/>',
  focus: '<path d="M4 10V4h6M14 4h6v6M20 14v6h-6M10 20H4v-6"/>',
  exit: '<path d="M10 4v6H4M14 4v6h6M20 14h-6v6M4 14h6v6"/>',
  outline: '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
  source: '<path d="m7 7-5 5 5 5M17 7l5 5-5 5M14 4l-4 16"/>',
  shelf: '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M10 4v16"/>',
  location: '<path d="M4 12h16M13 5l7 7-7 7"/>',
};
export type Icon = keyof typeof icons;
export const glyph = (name: Icon) => '<svg class="line-icon" viewBox="0 0 24 24" aria-hidden="true">'+icons[name]+'</svg>';
export function btn(label: string, icon?: Icon, click?: () => void, show = !icon) {
  const b = el("button", "lib-btn");
  b.type = "button";
  b.title = label;
  b.setAttribute("aria-label", label);
  if (icon) b.innerHTML = glyph(icon);
  if (show) b.append(el("span", "", label));
  if (click) b.onclick = click;
  return b;
}
export const places = {
  all: "", people: "memory/people", journal: "memory/journal", notes: "memory/notes",
  workspace: "workspace", soul: "soul", favorites: ":star", recent: ":recent",
};
export type Place = keyof typeof places;
export const shortcuts = Object.keys(places) as Place[];
export const labelFor = (path: string) => {
  const name = shortcuts.find(k => places[k] === path);
  return name ? caption(name) : path.split("/").pop()!;
};
export function recall<T>(key: string, fallback: T): T {
  try { return JSON.parse(localStorage.getItem("praxis.window." + key) ?? "null") ?? fallback; } catch { return fallback; }
}
export function store(key: string, value: unknown) {
  try { localStorage.setItem("praxis.window." + key, JSON.stringify(value)); } catch { /* private window */ }
}
