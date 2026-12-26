import { t } from "../lang/lang";
import { el } from "./dom";
import "./matrix-preview.css";

type MatrixAccount = { server: string; mxid: string; device: string; updated: number };
export type MatrixStatus = { accounts: MatrixAccount[]; mode?: string; recent?: boolean; held?: number };

// Display only. The method switch changes copy, never configuration or authority.
// The phone has no access to the owner's account endpoint.
export function matrixPreview(read?: () => Promise<MatrixStatus>): HTMLElement {
  const box = el("div", "mx-preview");
  const heading = el("div", "mx-top");
  heading.append(el("strong", "", t("matrix.history")), el("span", "mx-tag", t("matrix.mode")));
  const accounts = el("div", "mx-accounts");
  accounts.setAttribute("aria-live", "polite");
  box.append(heading, accounts, el("p", "field-hint", t("matrix.read")));

  function pair(label: string, value: string) {
    const row = el("div", "mx-field");
    row.append(el("dt", "", label), el("dd", "", value));
    return row;
  }
  if (read) void read().then(({ accounts: rows, mode, recent, held }) => {
    const entries = rows.map(row => {
      const item = el("dl", "mx-grid");
      item.append(pair(t("matrix.identity"), row.mxid), pair(t("matrix.server"), row.server),
                  pair(t("matrix.device"), row.device),
                  pair(t("matrix.sync"), row.updated ? new Date(row.updated * 1000).toLocaleString() : "—"));
      return item;
    });
    if (entries.length) accounts.replaceChildren(...entries);
    else accounts.append(el("p", "field-hint", t("matrix.empty")));
    if (mode === "pilot") {
      heading.append(el("span", "mx-tag", t("matrix.pilot")));
      heading.after(el("p", "field-hint", t("matrix.pilot.scope")));
      if (!recent) accounts.before(el("p", "field-hint", t("matrix.pilot.check")));
    }
    if (held) accounts.after(el("p", "field-hint", t("matrix.pilot.held", { count: String(held) })));
  }).catch(() => accounts.replaceChildren(el("p", "field-hint", t("matrix.unknown"))));

  const setup = el("details", "mx-setup");
  const title = el("summary", "", t("matrix.setup"));
  title.append(el("span", "mx-tag", t("matrix.preview")));
  const fields = el("dl", "mx-grid mx-examples");
  fields.append(pair(t("matrix.server"), "https://matrix.example.org"),
                pair(t("matrix.identity"), "@name:example.org"));
  const methods = el("div", "mx-methods");
  methods.setAttribute("role", "group");
  methods.setAttribute("aria-label", t("matrix.method"));
  const hint = el("p", "field-hint");
  hint.setAttribute("aria-live", "polite");
  const choices = [t("matrix.password"), "SSO", "OAuth"].map((label, index) => {
    const b = el("button", "", label);
    b.type = "button";
    b.onclick = () => select(index);
    return b;
  });
  function select(index: number) {
    choices.forEach((b, i) => b.setAttribute("aria-pressed", String(i === index)));
    hint.textContent = index === 0 ? t("matrix.private") : t("matrix.external");
  }
  methods.append(...choices);
  select(0);
  const connect = el("button", "btn btn-primary", t("matrix.login"));
  connect.type = "button";
  connect.disabled = true;
  connect.title = t("matrix.read");
  setup.append(title, fields, el("div", "mx-caption", t("matrix.method")), methods, hint,
               el("div", "mx-caption", t("matrix.verification")),
               el("p", "field-hint", t("matrix.unverified") + " " + t("matrix.locked")), connect);
  if (read) title.after(el("p", "field-hint", t("matrix.pilot.config")));
  box.append(setup);
  return box;
}
