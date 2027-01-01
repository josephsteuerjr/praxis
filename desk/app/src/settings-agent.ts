import { matrixPreview, type MatrixStatus } from "../../ui-kit/matrix-preview";
import { t as uiText } from "../../lang/lang";
// Карточки МЕСТНОГО агента: модель, Telegram, ограда рук со службой, песочница,
// монтирование, управление компьютером, папка данных.
//
// ⚠ Почему это отдельный файл и почему он у Элен. Всё здесь читает и пишет
// helene.json, лежащий РЯДОМ С ОКНОМ, и спрашивает харнесс на этой же машине.
// У Praxis агент живёт на сервере: его настройки правятся там, а этот файл
// правил бы не тот конфиг — молча и правдоподобно. До 10.09 карточки жили в
// общем экране и прятались сорока четырьмя ветками `if (remote)`; заплатка
// работала, но означала, что окно Элен возит в себе логику Praxis, а Praxis —
// карточки агента, которого рядом нет.
//
// Каркас экрана — общий (`ui-kit/window/views/settings-frame.ts`), и правило
// «блоки конфига СЛИВАЮТСЯ, а не пересобираются» держится там же: всё, что
// пишется здесь, идёт через `keepBlock`.
import QRCode from "qrcode";
import { api, electron, shell } from "../../ui-kit/window/api";
import type { ServerBridge } from "../../ui-kit/window/server-bridge-config";
import { ANTHROPIC_PRESETS, BILLING_LABEL, clampEffort, effortPlan, endpointCredentialKey as keyScope, fastModeAvailability, type ModelDetails } from "../../ui-kit/providers";
import { keepBlock } from "../../ui-kit/window/config";
import { el, humanError, toast } from "../../ui-kit/window/lib";
import { button, card, chips, choice, field, setField, toggle } from "../../ui-kit/dom";
import { FAST_MODE_HINT, collectServiceTier, serviceTierChoices, serviceTierReceipt } from "../../ui-kit/service-tier";
import { S } from "../../ui-kit/window/state";
import { computerCard, storedComputer } from "./computer";
import { MODE_KEY, loadMode, type ModeState } from "../../ui-kit/window/mode";
import { modeCard } from "./modecard";
import { mountsCard, type LiveSandbox } from "./mounts";
import { voiceCard } from "./voicecard";
import { relayAccounts } from "./relay-accounts";
import { relayProxy } from "./relay-proxy";
import { agentsCard } from "./agentscard";
import { memoryStorageCard } from "../../ui-kit/window/views/memory-storage";
import "../../ui-kit/window/styles/memory-storage.css";
import { imagesCard } from "./imagescard";
import { extensionsCard } from "./extensionscard";
import { RELAY_PORT, relayBaseUrl, relayProbeUrl, newRelayKey } from "./relay";
import type { Config, Edition, EditionContext } from "../../ui-kit/window/views/settings-frame";
import { GROUP, inGroup } from "../../ui-kit/window/views/settings-frame";
import { serverEdition } from "../../remote/src/settings-server";
import { remoteComputerCard } from "./remote-computer";

type Provider = "api" | "anthropic" | "chatgpt" | "local";


/**
 * Годный ли Telegram-id владельца. То же правило, что в визарде
 * (setup/ui/src/scenes/keys.ts): только цифры. Плюс ноль — не id, а ровно то
 * значение, которое окно молча клало вместо пустого поля: гейт харнесса при
 * нём не пускает НИКОГО, и бот молчит на всё при зелёной шапке.
 */
function ownerIdOk(v: unknown): boolean {
  const s = String(v ?? "").trim();
  return /^\d+$/.test(s) && Number(s) > 0;
}

function providerOf(c: Config): Provider {
  if (["api", "anthropic", "chatgpt", "local"].includes(String(c.model?.provider || ""))) return c.model!.provider as Provider;
  if (String(c.model?.framework || "") === "anthropic") return "anthropic";
  const url = c.model?.base_url || "";
  if (c.relay?.enabled && [relayBaseUrl(Number(c.relay.port) || RELAY_PORT), relayProbeUrl(Number(c.relay.port) || RELAY_PORT)].includes(url.replace(/\/+$/, ""))) return "chatgpt";
  if (/127\.0\.0\.1|localhost/.test(url) && !c.relay?.enabled) return "local";
  return "api";
}

function renderModels(box: HTMLElement, models: string[], current: string, pick: (id: string) => void) {
  const known = models.includes(current.trim());
  const label = known || !models.length ? uiText("ui.app.src.settings.agent.6b5b2dcdd5") : uiText("ui.app.src.settings.agent.297baea812", {p0: String(current.trim() || "…")});
  chips(box, models.slice(0, 40).map((value) => ({ value })), current.trim(), pick, label);
}

/** Карточки местного агента и его часть записи в конфиг. */
export async function agentEdition(context: EditionContext): Promise<Edition> {
  // The connected server owns the agent settings; the local Windows config owns this window.
  if (context.saved.mode === "remote") {
    const edition = await serverEdition(context);
    edition.cards.push(await remoteComputerCard(context));
    return edition;
  }
  const { draft, loaded, platform, freshness } = context;
  // Агент живёт на macOS: службы Windows и тела тула `computer` там нет по
  // построению. Карточки про них не рисуются — не «недоступно», а нет
  // (решение владельца). Двойная страховка: движок на не-Windows и сам не
  // присылает ни опции службы, ни опции тела.
  const mac = platform === "macos";
  // Режим спрашиваем у трубы, а не разбираем конфиг сами: правила режима живут
  // в одном месте (localharness/modes.py), и второй разбор здесь разошёлся бы с
  // первым. Отказ трубы — не повод не открыть настройки: карточка скажет о нём
  // словами, остальные настройки работают.
  let modeLive: ModeState | null = null;
  let modeFail: unknown = null;
  try {
    modeLive = await loadMode();
  } catch (e) {
    modeFail = e;
  }
  // Снимок устройства нужен карточке монтирования: просьбы агента лежат в его
  // дереве (`memory/.state/mounts.json`), а приговор харнесса по каждой папке —
  // только у него. Отказ снимка настройки не закрывает: карточка скажет, чего
  // не знает. ⚠ Снимок пишется на СТАРТЕ харнесса (runner._write_anatomy), то
  // есть он не свежее последнего запуска — обещать по нему «сейчас» нельзя.
  let liveSandbox: LiveSandbox | null = null;
  let anatomyFail: unknown = null;
  try {
    const snap = await api<{ sandbox?: LiveSandbox }>("/api/anatomy");
    liveSandbox = snap && typeof snap.sandbox === "object" ? snap.sandbox || null : null;
  } catch (e) {
    anatomyFail = e;
  }
  // Просьбы агента — живьём из `/api/mode` (КОНТРАКТ A→B §2), когда канал их
  // отдаёт: снимок анатомии пишется один раз на старте и устаревает.
  if (modeLive?.mounts_live && Array.isArray(modeLive.mounts_live.requests)) {
    liveSandbox = { ...(liveSandbox || {}), mount_requests: modeLive.mounts_live.requests };
    anatomyFail = null;
  }
  let provider = providerOf(draft);
  const savedProvider = provider;
  let savedModelProvider = provider;
  let savedModelName = String(draft.model.model || '').trim();
  // Remember credentials by their complete route. Legacy tab keys have no
  // address provenance, so seed the old active key from its saved endpoint.
  const keyStore: Record<string, string> = { ...(draft.model.keys || {}) };
  const savedScope = keyScope(draft.model.framework || (savedProvider === "anthropic" ? "anthropic" : "openai"), draft.model.base_url || "");
  if (savedProvider === "chatgpt") {
    if (draft.model.key) keyStore.chatgpt = draft.model.key;
  } else if (draft.model.key !== undefined && (!draft.model.key_scope || draft.model.key_scope === savedScope)) {
    keyStore[savedScope] = draft.model.key;
  }
  const savedSpareScope = keyScope(draft.model.fallback_framework || draft.model.framework || "openai", draft.model.fallback_base_url || "", "fallback");
  if (draft.model.fallback_key !== undefined && (!draft.model.fallback_key_scope || draft.model.fallback_key_scope === savedSpareScope)) {
    keyStore[savedSpareScope] = draft.model.fallback_key;
  }
  const routeCredential = (label: string, scope: () => string, options: { placeholder?: string; local?: boolean } = {}) => {
    const key = () => {
      const saved = keyStore[scope()];
      const value = typeof saved === "string" ? saved.trim() : "";
      return options.local && value === "local" ? "" : value;
    };
    const input = field(label, key(), value => { keyStore[scope()] = value.trim(); },
      { type: "password", mono: true, placeholder: options.placeholder });
    return { input, key, refresh: () => setField(input, key()) };
  };
  const cards: HTMLElement[] = [];
  //  Заполняется на «Сохранить»: расписка читает его следом за collect.
  let noKeyNote = "";
  // --- модель
  const model = el("div");
  const pick = el("div", "choice");
  pick.setAttribute("role", "radiogroup");
  const panes: Record<Provider, HTMLElement> = { api: el("div"), anthropic: el("div"), chatgpt: el("div"), local: el("div") };
  const items: Array<[Provider, string, string]> = [
    ["api", uiText("ui.app.src.settings.agent.7a63ad80c1"), uiText("ui.app.src.settings.agent.56f4cbc5fd")],
    ["anthropic", "Anthropic API", uiText("ui.app.src.settings.agent.5c06578d8c")],
    ["chatgpt", uiText("ui.app.src.settings.agent.f4a43f895c"), uiText("ui.app.src.settings.agent.a98b31a41c")],
    ["local", uiText("ui.app.src.settings.agent.1ad4d6964d"), uiText("ui.app.src.settings.agent.bc2889d0ea")],
  ];
  const syncPick = () => {
    for (const b of pick.querySelectorAll<HTMLButtonElement>(".choice-item")) b.setAttribute("aria-checked", String(b.dataset.value === provider));
    for (const [k, pane] of Object.entries(panes)) pane.hidden = k !== provider;
  };
  for (const [value, title, text] of items) {
    const b = el("button", "choice-item");
    b.type = "button";
    b.setAttribute("role", "radio");
    b.dataset.value = value;
    b.append(el("span", "choice-title", title), el("span", "choice-text", text));
    b.addEventListener("click", () => {
      ++catalogGeneration;
      catalogLoading = false;
      provider = value;
      apiKey.refresh();
      anthKey.refresh();
      localKey.refresh();
      syncPick();
      syncEffort();
      syncFastMode();
      if (provider === 'chatgpt') void loadCodexModels();
      syncSpare();
    });
    pick.append(b);
  }
  const apiGrid = el("div", "form-grid three");
  apiGrid.style.marginTop = "14px";
  // gpt-5.2 реле не знает (SUPPORTED_MODELS её не содержит) и PLAN просил её
  // убрать: подставленная вслепую, она уезжала в конфиг как имя несуществующей.
  const apiDraft = { base_url: provider === "api" ? String(draft.model.base_url || "") : "https://api.openai.com/v1", model: provider === "api" ? String(draft.model.model || "") : "gpt-5.4" };
  const apiKey = routeCredential(uiText("ui.app.src.settings.agent.248f99a1d2"), () => keyScope("openai", apiDraft.base_url));
  const apiModelField = field(uiText("ui.app.src.settings.agent.f3bdf7cce3"), apiDraft.model, (v) => { apiDraft.model = v; syncEffort(); }, { mono: true });
  apiGrid.append(
    field(uiText("ui.app.src.settings.agent.da82e80563"), apiDraft.base_url, (v) => { apiDraft.base_url = v; apiKey.refresh(); syncEffort(); }, { mono: true }),
    apiModelField,
    apiKey.input,
  );
  const apiModels = el("div", "models");
  apiModels.hidden = true;
  const probeRow = el("div", "actions");
  probeRow.style.marginTop = "12px";
  const probeOut = el("span", "receipt");
  probeRow.append(
    button(uiText("ui.app.src.settings.agent.e4424a6df6"), "quiet", async () => {
      probeOut.className = "receipt";
      probeOut.textContent = uiText("ui.app.src.settings.agent.1bdd492f1c");
      try {
        const r = await shell<{ ok: boolean; note: string; models?: string[] }>("probe_model", { baseUrl: apiDraft.base_url, key: apiKey.key(), framework: "openai", refresh: true });
        probeOut.className = "receipt " + (r.ok ? "ok" : "err");
        probeOut.textContent = r.note;
        renderModels(apiModels, r.models || [], apiDraft.model, (id) => {
          apiDraft.model = id;
          setField(apiModelField, id);
        });
      } catch (e) {
        probeOut.className = "receipt err";
        probeOut.textContent = humanError(e).text;
      }
    }),
    probeOut,
  );
  panes.api.append(apiGrid, probeRow, apiModels);

  // --- Anthropic-совместимые (Anthropic, Z.ai)
  const anthDraft = { base_url: provider === "anthropic" ? String(draft.model.base_url || "") : "https://api.z.ai/api/anthropic", model: provider === "anthropic" ? String(draft.model.model || "") : "glm-5.3" };
  const anthKey = routeCredential(uiText("ui.app.src.settings.agent.248f99a1d2"), () => keyScope("anthropic", anthDraft.base_url), { placeholder: "sk-ant-…" });
  const anthGrid = el("div", "form-grid three");
  anthGrid.style.marginTop = "14px";
  const anthBase = field(uiText("ui.app.src.settings.agent.da82e80563"), anthDraft.base_url, (v) => { anthDraft.base_url = v; anthKey.refresh(); syncEffort(); }, { mono: true });
  const anthModelField = field(uiText("ui.app.src.settings.agent.f3bdf7cce3"), anthDraft.model, (v) => {
    anthDraft.model = v;
    // Шкала рассуждения зависит от модели (glm-* против остальных).
    syncEffort();
  }, { mono: true });
  anthGrid.append(anthBase, anthModelField, anthKey.input);
  const anthPresets = el("div", "actions");
  anthPresets.style.marginTop = "12px";
  // Кнопки провайдеров — из общей таблицы (ui-kit/providers.ts): адрес, модель
  // по умолчанию и честная строка про план и рассуждение.
  const presetNote = el("p", "field-hint", "");
  presetNote.style.marginTop = "8px";
  for (const preset of ANTHROPIC_PRESETS) {
    anthPresets.append(button(preset.label, "quiet", () => {
      anthDraft.base_url = preset.url;
      setField(anthBase, preset.url);
      anthKey.refresh();
      if (preset.model) {
        anthDraft.model = preset.model;
        setField(anthModelField, preset.model);
      }
      presetNote.textContent = `${preset.label} — ${BILLING_LABEL[preset.billing]}. ${preset.note}`;
      syncEffort();
    }));
  }
  const anthModels = el("div", "models");
  anthModels.hidden = true;
  const anthOut = el("span", "receipt");
  anthPresets.append(
    button(uiText("ui.app.src.settings.agent.e4424a6df6"), "quiet", async () => {
      anthOut.className = "receipt";
      anthOut.textContent = uiText("ui.app.src.settings.agent.1bdd492f1c");
      try {
        const r = await shell<{ ok: boolean; note: string; models?: string[] }>("probe_model", { baseUrl: anthDraft.base_url, key: anthKey.key(), framework: "anthropic", refresh: true });
        anthOut.className = "receipt " + (r.ok ? "ok" : "err");
        anthOut.textContent = r.note;
        renderModels(anthModels, r.models || [], anthDraft.model, (id) => { anthDraft.model = id; setField(anthModelField, id); syncEffort(); });
      } catch (e) {
        anthOut.className = "receipt err";
        anthOut.textContent = humanError(e).text;
      }
    }),
    anthOut,
  );
  panes.anthropic.append(anthGrid, anthPresets, presetNote, anthModels, el("p", "field-hint", uiText("ui.app.src.settings.agent.bf696eb271")));

  const subscriptions = relayAccounts();
  const relayConnection = relayProxy(draft.relay?.proxy, { bridge: String(draft.relay?.bridge_profile || '') });
  const applicationConnection = relayProxy(draft.network?.proxy, { application: true, bridge: String(draft.network?.bridge_profile || '') });
  const relayRefresh = subscriptions.refresh;
  let relayExecutable=String(draft.relay?.executable||'');
  const relayExecutableField=field(uiText("ui.app.src.settings.agent.536d9e28d6"),relayExecutable,v=>{relayExecutable=v;},{placeholder:uiText("ui.app.src.settings.agent.2c3cfbf2db")});
  const chatgptDraft = { model: provider === "chatgpt" ? String(draft.model.model || "gpt-5.6-sol") : "gpt-5.6-sol" };
  let codexModels: ModelDetails[] = [];
  let catalogLoading = false;
  let catalogGeneration = 0;
  const chatgptGrid = el("div", "form-grid two");
  chatgptGrid.style.marginTop = "14px";
  const chatgptModelField = field(uiText("ui.app.src.settings.agent.f3bdf7cce3"), chatgptDraft.model, (v) => {chatgptDraft.model = v;syncEffort();syncFastMode();}, { mono: true });
  chatgptGrid.append(chatgptModelField);
  const chatgptModels = el("div", "models");
  chatgptModels.hidden = true;
  const chatgptProbeRow = el("div", "actions");
  const chatgptProbeOut = el("span", "receipt");
  chatgptProbeRow.append(
    button(uiText("ui.app.src.settings.agent.38d48e4be9"), "quiet", async () => {
      await relayRefresh();
      await loadCodexModels(true);
    }),
    chatgptProbeOut,
  );
  panes.chatgpt.append(el("p", "field-hint", uiText("ui.app.src.settings.agent.4b1ac868c0")), chatgptGrid, chatgptProbeRow, chatgptModels);

  const localGrid = el("div", "form-grid three");
  localGrid.style.marginTop = "14px";
  const localDraft = { base_url: provider === "local" ? String(draft.model.base_url || "") : "http://127.0.0.1:11434/v1", model: provider === "local" ? String(draft.model.model || "") : "" };
  const localKey = routeCredential(uiText("ui.app.src.settings.agent.2d92d28b90"), () => keyScope("openai", localDraft.base_url), { local: true, placeholder: uiText("ui.app.src.settings.agent.9c1f6f097d") });
  const localModelField = field(uiText("ui.app.src.settings.agent.f3bdf7cce3"), localDraft.model, (v) => { localDraft.model = v; syncEffort(); }, { mono: true, placeholder: uiText("ui.app.src.settings.agent.ae5036bd22") });
  localGrid.append(field(uiText("ui.app.src.settings.agent.da82e80563"), localDraft.base_url, (v) => { localDraft.base_url = v; localKey.refresh(); }, { mono: true }), localModelField, localKey.input);
  const localModels = el("div", "models");
  localModels.hidden = true;
  const localProbeRow = el("div", "actions");
  localProbeRow.style.marginTop = "12px";
  const localProbeOut = el("span", "receipt");
  localProbeRow.append(
    button(uiText("ui.app.src.settings.agent.b46e85648e"), "quiet", async () => {
      localProbeOut.className = "receipt";
      localProbeOut.textContent = uiText("ui.app.src.settings.agent.25cd3cf450");
      try {
        const r = await shell<{ ok: boolean; note: string; models?: string[] }>("probe_model", { baseUrl: localDraft.base_url, key: localKey.key(), framework: "openai", refresh: true });
        localProbeOut.className = "receipt " + (r.ok ? "ok" : "err");
        localProbeOut.textContent = r.note;
        renderModels(localModels, r.models || [], localDraft.model, (id) => {
          localDraft.model = id;
          setField(localModelField, id);
        });
      } catch (e) {
        localProbeOut.className = "receipt err";
        localProbeOut.textContent = humanError(e).text;
      }
    }),
    localProbeOut,
  );
  panes.local.append(localGrid, localProbeRow, localModels, el("p", "field-hint", uiText("ui.app.src.settings.agent.1bba7d3ef3")));
  let effort = String(draft.model.reasoning_effort || "");
  let effortChanged = false;
  const effortRow = el("div", "models");
  effortRow.style.marginTop = "14px";
  const effortHint = el("p", "field-hint", "");
  effortHint.style.marginTop = "8px";
  const modelForEffort = () =>
    provider === "anthropic" ? anthDraft.model : provider === "api" ? apiDraft.model : provider === "local" ? localDraft.model : chatgptDraft.model;
  const urlForEffort = () => provider === "anthropic" ? anthDraft.base_url : provider === "api" ? apiDraft.base_url : provider === "local" ? localDraft.base_url : "";
  const codexEfforts = () => codexModels.find(model => model.id === chatgptDraft.model.trim())?.reasoning_efforts;
  async function loadCodexModels(refresh = false) {
    if (catalogLoading && !refresh || provider !== 'chatgpt') return;
    const generation = ++catalogGeneration;
    const baseUrl = relayProbeUrl(Number(draft.relay?.port) || RELAY_PORT);
    const current = () => generation === catalogGeneration && provider === 'chatgpt'
      && baseUrl === relayProbeUrl(Number(draft.relay?.port) || RELAY_PORT);
    catalogLoading = true;
    if (refresh) { chatgptProbeOut.className = 'receipt'; chatgptProbeOut.textContent = uiText("ui.app.src.settings.agent.85fd6f5cbe"); }
    try {
      // The public relay catalog needs no key; the port may belong to another process.
      const response = await shell<{ok:boolean; note:string; cached?:boolean; models?:string[]; model_details?:ModelDetails[]}>('probe_model', {
        baseUrl, key:'', framework:'openai', refresh,
      });
      if (!current()) return;
      if (response.ok && response.models?.length) {
        codexModels = response.model_details || [];
        renderModels(chatgptModels, response.models, chatgptDraft.model, id => {
          chatgptDraft.model = id; setField(chatgptModelField, id); syncEffort(); syncFastMode();
        });
        syncEffort(); syncFastMode();
      }
      chatgptProbeOut.className = 'receipt' + (!response.ok && savedProvider === 'chatgpt' ? ' err' : '');
      chatgptProbeOut.textContent = response.cached ? response.note : response.ok
        ? response.note + (subscriptions.authorized() ? uiText("ui.app.src.settings.agent.f99b5ef471") : uiText("ui.app.src.settings.agent.471c71eab9"))
        : savedProvider !== 'chatgpt' ? uiText("ui.app.src.settings.agent.6107241cf5") : response.note;
    } catch (error) {
      if (current()) { chatgptProbeOut.className = 'receipt err'; chatgptProbeOut.textContent = humanError(error).text; }
    } finally { if (generation === catalogGeneration) catalogLoading = false; }
  }
  subscriptions.element.addEventListener('relay-account-change', () => {
    ++catalogGeneration; catalogLoading = false; codexModels = [];
    chatgptModels.replaceChildren(); chatgptModels.hidden = true;
    syncEffort(); syncFastMode();
    void loadCodexModels();
  });
  const syncEffort = () => {
    const plan = effortPlan(provider, modelForEffort(), urlForEffort(), codexEfforts());
    effortRow.replaceChildren(el("span", "models-label", uiText("ui.app.src.settings.agent.0cd8556749")));
    for (const { value, label } of plan.chips) {
      const chip = el("button", "model-chip", label);
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(effort === value || provider === 'chatgpt' && effort === 'none' && value === ''));
      chip.addEventListener("click", () => {
        effort = value;
        effortChanged = true;
        for (const other of effortRow.querySelectorAll(".model-chip")) other.setAttribute("aria-pressed", String(other === chip));
      });
      effortRow.append(chip);
    }
    if (!plan.chips.length) {
      effortRow.append(el("span", "receipt", uiText("ui.app.src.settings.agent.7e59230022")));
      if (effort) effortRow.append(button(uiText("ui.app.src.settings.agent.fd0560ebbf"), 'quiet', () => {
        effort = '';effortChanged = true;syncEffort();
      }));
    }
    effortHint.textContent = plan.hint + (provider === 'chatgpt' && effort === 'none'
      ? uiText("ui.app.src.settings.agent.e62185e674")
      : effort && !plan.chips.some((chip) => chip.value === effort) ? uiText("ui.app.src.settings.agent.addd346de3", {p0: String(effort)}) : '');
  };
  let serviceTier = String(draft.model.service_tier || '');
  let serviceTierChanged = false;
  const fastMode = el('section', 'fast-mode');
  fastMode.dataset.fastMode = '';
  const fastHint = el('p', 'field-hint');
  const fastChoices = el('div');
  const fastAvailable = () => fastModeAvailability(codexModels.find(model => model.id === chatgptDraft.model.trim()));
  const syncFastMode = () => {
    fastMode.hidden = provider !== 'chatgpt';
    const available = fastAvailable();
    const options = serviceTierChoices(serviceTier, uiText("ui.app.src.settings.agent.cfab7eeca6"), available === true);
    const pick = choice(options.map(([value, title]) => ({
      value, title,
      text: value === '' ? uiText("ui.app.src.settings.agent.e9c10d614f") : value === 'default' ? uiText("ui.app.src.settings.agent.262c715723")
        : ['priority', 'fast'].includes(value) ? uiText("ui.app.src.settings.agent.bf4af9f5ad") : uiText("ui.app.src.settings.agent.2cc38d072b"),
    })), serviceTier, value => {serviceTier = value;serviceTierChanged = true;syncFastMode();});
    pick.el.setAttribute('aria-label', uiText("ui.app.src.settings.agent.c081cbfe41"));
    pick.el.style.setProperty('--fast-mode-columns', String(options.length));
    fastChoices.replaceChildren(pick.el);
    fastHint.textContent = FAST_MODE_HINT() + (available === null
      ? uiText("ui.app.src.settings.agent.662a16b1bb") : available === false
        ? uiText("ui.app.src.settings.agent.926cda0497")
        : uiText("ui.app.src.settings.agent.692bc1c9c0"));
    if (available !== true && ['priority','fast'].includes(serviceTier)) fastHint.textContent += uiText("ui.app.src.settings.agent.67240e13da");
  };
  fastMode.append(el('h4', '', uiText("ui.app.src.settings.agent.0a2afcf188")), fastChoices, fastHint,
    el('p', 'receipt', serviceTierReceipt(S.agentState?.brain?.service_tier_actual)));
  // Запасная и зрячая модели — ручки того же блока `model`, общие для всех провайдеров.
  // До 09.09 их можно было задать только правкой helene.json руками (boot.py их переносил,
  // окно — нет): владелец спросил «есть ли фолбэк в интерфейсе» — не было.
  let fallbackModel = String(draft.model.fallback_model || "");
  let visionModel = String(draft.model.vision_model || "");
  const frameworkOf = (p: Provider): "openai" | "anthropic" => (p === "anthropic" ? "anthropic" : "openai");
  let spareFramework = String(draft.model.fallback_framework || (frameworkOf(provider) === "anthropic" ? "openai" : "anthropic"));
  type Spare = "none" | "same" | "other";
  let spare: Spare = String(draft.model.fallback_key || draft.model.fallback_base_url || "").trim()
    ? "other" : fallbackModel.trim() ? "same" : "none";
  let spareUrl = String(draft.model.fallback_base_url || "");
  const spareCredential = routeCredential(uiText("ui.app.src.settings.agent.8171c96f1e"), () => keyScope(spareFramework, spareUrl, "fallback"),
    { placeholder: uiText("ui.app.src.settings.agent.97ed6f7914") });
  const sparePick = el("div", "choice");
  sparePick.setAttribute("role", "radiogroup");
  const sparePanes: Record<Spare, HTMLElement> = { none: el("div"), same: el("div"), other: el("div") };
  const spareOtherHint = el("p", "field-hint", "");
  const syncSpare = () => {
    for (const b of sparePick.querySelectorAll<HTMLButtonElement>(".choice-item")) b.setAttribute("aria-checked", String(b.dataset.value === spare));
    for (const [k, pane] of Object.entries(sparePanes)) pane.hidden = k !== spare;
    spareOtherHint.textContent =
      uiText("ui.app.src.settings.agent.3a33f132d0");
  };
  for (const [value, title, text] of [
    ["none", uiText("ui.app.src.settings.agent.43e5ab70f6"), uiText("ui.app.src.settings.agent.d1a6df0c8f")],
    ["same", uiText("ui.app.src.settings.agent.9f0bafeb36"), uiText("ui.app.src.settings.agent.8b85f1bc67")],
    ["other", uiText("ui.app.src.settings.agent.55cd8f709c"), uiText("ui.app.src.settings.agent.7a15b10009")],
  ] as Array<[Spare, string, string]>) {
    const b = el("button", "choice-item");
    b.type = "button";
    b.setAttribute("role", "radio");
    b.dataset.value = value;
    b.append(el("span", "choice-title", title), el("span", "choice-text", text));
    b.addEventListener("click", () => {
      spare = value;
      syncSpare();
    });
    sparePick.append(b);
  }
  // Одно значение — два поля (на разных панелях): ввод в одном отражается в другом,
  // иначе экран показывал старое имя, а сохранялось новое (ревью 25.09, A7 F5).
  const spareModelSame = field(uiText("ui.app.src.settings.agent.af919964b2"), fallbackModel, (v) => { fallbackModel = v; setField(spareModelOther, v); }, { mono: true, placeholder: uiText("ui.app.src.settings.agent.ae0363ff9c") });
  const spareModelOther = field(uiText("ui.app.src.settings.agent.d86d4e3fe9"), fallbackModel, (v) => { fallbackModel = v; setField(spareModelSame, v); }, { mono: true, placeholder: uiText("ui.app.src.settings.agent.5a255c9ad4") });
  sparePanes.same.append(spareModelSame);
  const spareUrlField = field(uiText("ui.app.src.settings.agent.38bc01d850"), spareUrl, (v) => { spareUrl = v; spareCredential.refresh(); }, { mono: true, placeholder: "https://api.z.ai/api/anthropic" });
  const spareGridOther = el("div", "form-grid two");
  spareGridOther.append(spareUrlField, spareModelOther);
  const spareProtocol = el("div", "models");
  const syncSpareProtocol = () => chips(spareProtocol, [{ value: "openai", label: uiText("ui.app.src.settings.agent.4254b12e13") }, { value: "anthropic", label: "Anthropic Messages" }], spareFramework,
    (value) => { spareFramework = value; spareCredential.refresh(); syncSpareProtocol(); }, uiText("ui.app.src.settings.agent.8374fd9384"));
  syncSpareProtocol();
  sparePanes.other.append(spareProtocol, spareGridOther, spareCredential.input, spareOtherHint);
  const spareBox = el("div");
  spareBox.style.marginTop = "14px";
  spareBox.append(el("span", "models-label", uiText("ui.app.src.settings.agent.8090aa36c9")), sparePick, sparePanes.none, sparePanes.same, sparePanes.other);
  const visionGrid = el("div", "form-grid two");
  visionGrid.style.marginTop = "14px";
  visionGrid.append(
    field(uiText("ui.app.src.settings.agent.7597a9977e"), visionModel, (v) => (visionModel = v), { mono: true, placeholder: uiText("ui.app.src.settings.agent.bbeb712006") }),
  );
  const spareHint = el("p", "field-hint",
    uiText("ui.app.src.settings.agent.4e893efc20") +
    uiText("ui.app.src.settings.agent.50407323dd") +
    uiText("ui.app.src.settings.agent.00aeea1710") +
    uiText("ui.app.src.settings.agent.d107a580b1"));
  spareHint.style.marginTop = "8px";
  model.append(pick, panes.api, panes.anthropic, panes.chatgpt, panes.local, effortRow, effortHint, fastMode, spareBox, visionGrid, spareHint);
  syncSpare();
  syncPick();
  syncEffort();
  syncFastMode();
  if (provider === 'chatgpt') void loadCodexModels();
  cards.push(inGroup(card(uiText("ui.app.src.settings.agent.f3bdf7cce3"), model), GROUP.brain));
  const subscriptionBody = el("div");
  subscriptionBody.append(subscriptions.element, relayExecutableField);
  cards.push(inGroup(card(uiText("ui.app.src.settings.agent.4738e3ba9f"), subscriptionBody), GROUP.brain));

  // --- Telegram: бот или свой аккаунт агента
  const tgBox = el("div");
  let tgMode: "bot" | "account" = draft.telegram.mode === "account" ? "account" : "bot";
  const tgPick = el("div", "choice");
  tgPick.setAttribute("role", "radiogroup");
  const tgPanes = { bot: el("div"), account: el("div") };
  const syncTg = () => {
    for (const b of tgPick.querySelectorAll<HTMLButtonElement>(".choice-item")) b.setAttribute("aria-checked", String(b.dataset.value === tgMode));
    tgPanes.bot.hidden = tgMode !== "bot";
    tgPanes.account.hidden = tgMode !== "account";
  };
  for (const [value, title, text] of [
    ["bot", uiText("ui.app.src.settings.agent.aa691043b4"), uiText("ui.app.src.settings.agent.17b753a432")],
    ["account", uiText("ui.app.src.settings.agent.df83af3f5c"), uiText("ui.app.src.settings.agent.e21a21393e")],
  ] as Array<["bot" | "account", string, string]>) {
    const b = el("button", "choice-item");
    b.type = "button";
    b.setAttribute("role", "radio");
    b.dataset.value = value;
    b.append(el("span", "choice-title", title), el("span", "choice-text", text));
    b.addEventListener("click", () => {
      tgMode = value;
      draft.telegram!.mode = value;
      syncTg();
    });
    tgPick.append(b);
  }
  // Предупреждение харнесса «telegram.owner_id не задан — ход не пойдёт ни от
  // кого» (localharness/botapi.py) уходило только в helene.log, которого
  // владелец не читает. Поднимаем его сюда, на глаза, ещё до «Сохранить».
  const tgWarn = el("p", "receipt err");
  const syncTgWarn = () => {
    const hasToken = !!String(draft.telegram!.bot_token || "").trim();
    tgWarn.hidden = !hasToken || ownerIdOk(draft.telegram!.owner_id);
    tgWarn.textContent = uiText("ui.app.src.settings.agent.d3e9a16fbc");
  };
  const ownerField = field(uiText("ui.app.src.settings.agent.add56e0ee1"), String(draft.telegram.owner_id || "") === "0" ? "" : String(draft.telegram.owner_id || ""), (v) => {
    draft.telegram!.owner_id = v;
    syncTgWarn();
  }, { mono: true, placeholder: uiText("ui.app.src.settings.agent.cc5a073f3a") });
  const tg = el("div", "form-grid two");
  tg.style.marginTop = "14px";
  tg.append(field(uiText("ui.app.src.settings.agent.81ff0c1357"), String(draft.telegram.bot_token || ""), (v) => {
    draft.telegram!.bot_token = v;
    syncTgWarn();
  }, { type: "password", mono: true, placeholder: uiText("ui.app.src.settings.agent.978a4520dd") }));
  tgPanes.bot.append(tg, tgWarn, el("p", "field-hint", uiText("ui.app.src.settings.agent.0c7f16d9c4")));
  syncTgWarn();
  // 25.09 (F): «печатает…» идёт всё время хода само; пост «думаю (ЧЧ:ММ)…» у долгого
  // хода — по желанию владельца, для бота и для аккаунта одинаково.
  let tgStatus = draft.telegram.status_message === true;
  const tgStatusRow = toggle(uiText("ui.app.src.settings.agent.5ccc0495ca"), tgStatus, (v) => (tgStatus = v));
  tgStatusRow.style.marginTop = "14px";
  const tgStatusHint = el("p", "field-hint",
    uiText("ui.app.src.settings.agent.fe33ded2dc") +
    uiText("ui.app.src.settings.agent.c2f5f3e04a") +
    uiText("ui.app.src.settings.agent.4e128cf327"));
  const acc = el("div", "form-grid three");
  acc.style.marginTop = "14px";
  acc.append(
    field("api_id", String(draft.telegram.api_id || ""), (v) => (draft.telegram!.api_id = v), { mono: true, placeholder: uiText("ui.app.src.settings.agent.11dcb377b6") }),
    field("api_hash", String(draft.telegram.api_hash || ""), (v) => (draft.telegram!.api_hash = v), { type: "password", mono: true }),
    field(uiText("ui.app.src.settings.agent.bb974ed212"), String(draft.telegram.phone || ""), (v) => (draft.telegram!.phone = v), { mono: true, placeholder: "+7…" }),
  );
  const accRow = el("div", "actions");
  accRow.style.marginTop = "12px";
  const accOut = el("span", "receipt");
  const codeField = field(uiText("ui.app.src.settings.agent.1b82d4050f"), "", (v) => (accCode = v), { mono: true, placeholder: "12345" });
  const passField = field(uiText("ui.app.src.settings.agent.27a75cd4c2"), "", (v) => (accPass = v), { type: "password", mono: true });
  let accCode = "";
  let accPass = "";
  const codeGrid = el("div", "form-grid two");
  codeGrid.style.marginTop = "12px";
  codeGrid.append(codeField, passField);
  codeGrid.hidden = true;
  const accCall = async (step: string) => {
    accOut.className = "receipt";
    accOut.textContent = uiText("ui.app.src.settings.agent.687c343dbb");
    try {
      const r = await shell<{ ok: boolean; state?: string; username?: string; name?: string; error?: string }>("telegram_account", {
        step,
        apiId: String(draft.telegram?.api_id || ""),
        apiHash: String(draft.telegram?.api_hash || ""),
        phone: String(draft.telegram?.phone || ""),
        code: accCode,
        password: accPass,
      });
      if (r.state === "authorized") {
        accOut.className = "receipt ok";
        accOut.textContent = uiText("ui.app.src.settings.agent.785fb51f7a", {p0: String(r.name || ""), p1: String(r.username ? "@" + r.username : "")}).trim();
        codeGrid.hidden = true;
      } else if (r.state === "code_sent" || r.state === "password_needed") {
        accOut.className = "receipt " + (r.ok ? "" : "err");
        accOut.textContent = r.error || uiText("ui.app.src.settings.agent.26186923a4");
        codeGrid.hidden = false;
      } else if (r.ok) {
        accOut.textContent = uiText("ui.app.src.settings.agent.5382269d78");
      } else {
        accOut.className = "receipt err";
        accOut.textContent = r.error || uiText("ui.app.src.settings.agent.8735f485c3");
      }
    } catch (e) {
      accOut.className = "receipt err";
      accOut.textContent = humanError(e).text;
    }
  };
  accRow.append(
    button(uiText("ui.app.src.settings.agent.94b683c81c"), "quiet", () => void accCall("send")),
    button(uiText("ui.app.src.settings.agent.af4aafe264"), "primary", () => void accCall("code")),
    button(uiText("ui.app.src.settings.agent.5690c2e63b"), "quiet", () => void accCall("logout")),
    accOut,
  );
  tgPanes.account.append(
    acc,
    accRow,
    codeGrid,
    el("p", "field-hint", uiText("ui.app.src.settings.agent.be67c540d7")),
  );
  const tgProxy = { ...(draft.telegram.proxy || {}) };
  const proxyFields = el("div", "form-grid two");
  proxyFields.style.marginTop = "12px";
  proxyFields.hidden = !tgProxy.enabled;
  proxyFields.append(
    field(uiText("ui.app.src.settings.agent.4289b17137"), String(tgProxy.url || ""), (v) => (tgProxy.url = v), { mono: true, placeholder: "https://…/helene/telegram" }),
    field(uiText("ui.app.src.settings.agent.8d611c515e"), String(tgProxy.key || ""), (v) => (tgProxy.key = v), { type: "password", mono: true }),
  );
  const proxyToggle = toggle(uiText("ui.app.src.settings.agent.e9efc66e29"), tgProxy.enabled === true, (v) => {
    tgProxy.enabled = v;
    proxyFields.hidden = !v;
  });
  proxyToggle.style.marginTop = "14px";
  // 2.8.12: the old HTTPS gateway is superseded by «Network and proxy»; it
  // stays visible only for an installation that still has it switched on.
  const gatewayHint = el("p", "field-hint", uiText("ui.app.src.settings.agent.89574bde85"));
  proxyToggle.hidden = gatewayHint.hidden = tgProxy.enabled !== true;
  const admission = String(draft.telegram.allow_from || "owner");
  const admissionHint = el("p", "field-hint", admission === "any"
    ? uiText("ui.app.src.settings.agent.506a3cd2c5")
    : admission === "listed"
      ? uiText("ui.app.src.settings.agent.48413fbfa0")
      : uiText("ui.app.src.settings.agent.1bb7ba6826"));
  tgBox.append(el("p", "field-hint", uiText("ui.app.src.settings.agent.16bcc4fad4")),
    admissionHint, tgPick, tgPanes.bot, tgPanes.account, ownerField, tgStatusRow, tgStatusHint,
    proxyToggle, proxyFields, gatewayHint);
  syncTg();
  if (tgMode === "account" && draft.telegram.api_id) void accCall("status");
  cards.push(inGroup(card("Telegram", tgBox), GROUP.connections));
  const matrix = matrixPreview(() => api<MatrixStatus>("/api/matrix/status"));
  cards.push(inGroup(card("Matrix", matrix), GROUP.connections));
  // 2.8.12 (owner, 20.11): «where the proxy comes from» and «who goes
  // through it» are separate. Hélène bridges are sources (the frame mounts
  // them into networkSources); Telegram and the relay each choose a route.
  const networkSettings = el('div');
  const networkSources = el('div', 'network-sources');
  const webRoute = choice([
    {value: "direct", title: uiText("route.direct")},
    {value: "system", title: uiText("route.system")},
    {value: "application", title: uiText("route.web.application")},
  ], String(draft.network?.web_route || "direct"), () => {
    networkSettings.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const webTitle = uiText("route.web.title");
  webRoute.el.setAttribute("aria-label", webTitle);
  const webSection = el("section", "network-route");
  webSection.append(el("h4", "", webTitle), webRoute.el);

  networkSettings.append(el('p', 'field-hint', uiText('network.intro')),
    el('h4', 'network-step', uiText('network.sources.title')), networkSources,
    el('p', 'field-hint', uiText('network.sources.external')),
    el('h4', 'network-step', uiText('network.routes.title')),
    applicationConnection.element, relayConnection.element, webSection);
  const loadSources = () => {
    if (!networkSettings.isConnected && sourcesLoaded) {
      document.removeEventListener('helene-bridges-changed', loadSources);
      return;
    }
    sourcesLoaded = true;
    if (electron?.shell !== 'python' || draft.mode === 'remote') {
      applicationConnection.setSources([]); relayConnection.setSources([]);
      return;
    }
    void shell<{ bridges: ServerBridge[] }>('server_bridge', { action: 'list' }).then(result => {
      const list = result.bridges.filter(row => row.ports?.local_proxy_port && row.phase !== 'error')
        .map(row => ({ id: row.id, name: row.name, port: row.ports.local_proxy_port }));
      applicationConnection.setSources(list); relayConnection.setSources(list);
    }).catch(() => { applicationConnection.setSources([]); relayConnection.setSources([]); });
  };
  let sourcesLoaded = false;
  loadSources();
  document.addEventListener('helene-bridges-changed', loadSources);
  cards.push(inGroup(card(uiText('connections.title'),networkSettings),GROUP.connections));

  // --- ограда рук (песочница | интерактивный) и ОТДЕЛЬНО от неё служба
  //
  // Карточка живёт отдельным файлом (../mode). Она же держит кнопки «Поставить
  // службу» / «Снять службу» и две галочки службы: служба — не режим, а опция
  // поверх любой ограды, и второй точки управления ею на экране нет. Ограду
  // служба не снимает: ровно эта склейка стоила владельцу молча снятой
  // песочницы.
  draft.sandbox = draft.sandbox || {};
  // Галочки службы берём ИЗ ФАЙЛА, а не из ответа трубы: труба отдаёт
  // действующие, а без установленной службы `session0` всегда false — писать по
  // ней значило бы молча стирать выбор владельца при первом же «Сохранить».
  const svcBlock = draft.service && typeof draft.service === "object" ? draft.service : {};
  const storedService = {
    session0: !!svcBlock.session0,
    // Умолчание брандмауэра — ДА: ключа нет = служба ставит правило сама
    // (modes.FIREWALL_DEFAULT). Прочитать его как false значило бы выключить
    // владельцу кнопку «Телефон», которой он не касался.
    firewall: svcBlock.firewall !== false,
  };
  const sandboxState = el("p", "field-hint");
  const mode = modeCard(modeLive, modeFail, storedService, (_name, sandbox, title) => {
    syncSandboxState(sandbox, title);
    mounts.setFence(sandbox, title);
    // Монтирование — дверь песочницы. Без ограды файловые руки и shell видят
    // всё, что доступно учётке (слово владельца 06.09), и карточке здесь нечего
    // показывать; список в конфиге живёт и оживает вместе с песочницей.
    mounts.el.hidden = !sandbox;
  }, mac || platform === "linux", platform === "linux", (base, fresh) => freshness.accept?.(base, fresh));
  cards.push(inGroup(mode.el, GROUP.rights));

  // --- песочница: сеть контейнера остаётся выбором владельца, ограду ставит режим
  const sb = el("div");
  const sbNet = toggle(uiText("ui.app.src.settings.agent.85a434ef5b"), draft.sandbox.network !== false, (v) => (draft.sandbox!.network = v));
  /**
   * Строка состояния ограды — БЕЗ единого утверждения о том, что ограда накрывает.
   *
   * ⚠ Здесь стояла своя строка, и в ней была неправда: «Окна ограда не трогает:
   * агент их видит и водит». Ограда до руки окон действительно не достаёт, но
   * самой руки в поставке нет ни в одном режиме — это проверено по коду (задача
   * C3) и снято из `modes.TEXTS` и `fence.WINDOWS_TRUTH`. На экране владельца
   * выдумка пережила исправление ровно потому, что была копией.
   *
   * Поэтому второй копии тут нет и не будет: что именно накрывает ограда,
   * написано ОДИН раз — в карточке «Режим» выше, словами `modes.TEXTS` прямо из
   * трубы. Здесь только название выбранной ограды (тоже из трубы) и то, что
   * делает соседний тумблер.
   */
  function syncSandboxState(on: boolean, title: string) {
    const named = title ? `«${title}»` : uiText("ui.app.src.settings.agent.1c24c840bf");
    sandboxState.textContent = on
      ? uiText("ui.app.src.settings.agent.ecafcb84c0", {p0: String(named)}) +
        uiText("ui.app.src.settings.agent.24c1c51f5f")
      : uiText("ui.app.src.settings.agent.02f924ff86", {p0: String(title ? named : uiText("ui.app.src.settings.agent.5d265c97f2"))}) +
        uiText("ui.app.src.settings.agent.56aa937c86");
  }
  syncSandboxState(mode.name() ? mode.sandbox() : draft.sandbox.enabled !== false, mode.title());
  sb.append(sandboxState, sbNet);
  cards.push(inGroup(card(uiText("ui.app.src.settings.agent.060a298fa5"), sb, uiText("ui.app.src.settings.agent.10586395f2")), GROUP.rights));

  // --- монтирование: папки владельца, открытые агенту сверх его дома
  //
  // Списка в окне не было вовсе: владелец правил `sandbox.mounts` руками, а
  // просьбы агента копились в `data/memory/.state/mounts.json` и были видны
  // только в анатомии. Карточка правит ЧЕРНОВИК; в файл всё уезжает общей
  // кнопкой «Сохранить», как и остальные настройки.
  const mounts = mountsCard(
    draft.sandbox,
    liveSandbox,
    anatomyFail,
    mode.name() ? mode.sandbox() : draft.sandbox.enabled !== false,
    mode.title() || modeLive?.title || "",
  );
  mounts.el.hidden = !(mode.name() ? mode.sandbox() : draft.sandbox.enabled !== false);
  cards.push(inGroup(mounts.el, GROUP.rights));

  // --- управление компьютером: опция ПОВЕРХ любого режима (06.09)
  //
  // Тело руки `computer` живёт снаружи ограды, поэтому карточка не прячется
  // ни в одном режиме. Тексты и четыре права — из трубы (`computer_option`),
  // живое состояние тела — из снимка харнесса (`computer_live`); окно
  // пишет ровно два ключа блока и сливает остальное. Система агента идёт
  // карточке: на macOS (тело есть с 0.8.0) она называет файлы без `.exe` и
  // рисует строки про два разрешения системы.
  const computer = computerCard(modeLive, storedComputer(draft.computer), platform);
  cards.push(inGroup(computer.el, GROUP.rights));

  // --- голос: единственная часть продукта, которой не хватает гигабайта
  //
  // Библиотека едет в рантайме, модель — нет (480 МБ у маленькой, 1,6 ГБ у
  // рабочей). Поэтому карточка не просто ставит галочку, а показывает, чего не
  // хватает, и качает это; состояние она спрашивает у канала (`/api/voice`),
  // тем же модулем, которым голос поднимает раннер.
  const voice = voiceCard(draft);
  cards.push(inGroup(voice.el, GROUP.brain));

  // --- агенты этой установки (11.09)
  //
  // Карточка стоит перед «Данными агента» намеренно: сразу за ней идёт папка
  // ЭТОГО агента, и владелец видит, чей дом ему показывают.
  const images = imagesCard(draft, () => { subscriptions.element.scrollIntoView({ block: "center" }); subscriptions.element.querySelector<HTMLButtonElement>("button:not(:disabled)")?.focus(); });
  cards.push(inGroup(images.el, GROUP.brain));
  cards.push(inGroup(agentsCard(mac, platform === "linux").el, GROUP.agent));
  const storage = await memoryStorageCard(() => S.agent);
  if (storage) cards.push(inGroup(storage, GROUP.agent));

  // --- расширения владельца (25.09, K): модули с манифестом, не патчи дерева
  cards.push(inGroup(extensionsCard(modeLive, loaded.tree).el, GROUP.agent));

  // --- данные
  //
  // Две строки, а не одна: рядом с домом агента — путь к его конституции
  // (soul/SOUL.md живёт в дереве всегда, но целого пути к ней не знал ни один
  // экран). Хвостовые разделители срезаем, чтобы строка не читалась
  // «C:\…\data\/soul/SOUL.md».
  const soulPath = String(loaded.tree || "").replace(/[\\/]+$/, "") + "/soul/SOUL.md";
  const data = el("div");
  const homeRow = el("div", "actions");
  homeRow.append(
    el("span", "mono", loaded.tree),
    button(uiText("ui.app.src.settings.agent.cfbf342a29"), "quiet", () => void shell("open_path", { path: loaded.tree }).catch((e) => toast(humanError(e).text))),
  );
  const soulRow = el("div", "actions");
  soulRow.style.marginTop = "8px";
  soulRow.append(
    el("span", "field-hint", uiText("ui.app.src.settings.agent.f2d87affaf")),
    el("span", "mono", soulPath),
    button(uiText("ui.app.src.settings.agent.7d0c4f43dc"), "quiet", () => void shell("open_path", { path: soulPath }).catch((e) => toast(humanError(e).text))),
  );
  data.append(homeRow, soulRow);
  cards.push(inGroup(card(uiText("ui.app.src.settings.agent.377f7639c2"), data, uiText("ui.app.src.settings.agent.1f0b5f9639")), GROUP.agent));

  return {
    cards,
    networkSettings,
    networkSources,
    bridgeUsage(id: string) {
      const used: string[] = [];
      if (applicationConnection.bridge() === id) used.push(uiText('network.usage.telegram'));
      if (relayConnection.bridge() === id) used.push(uiText('network.usage.relay'));
      if (draft.phone?.bridge_profile === id) used.push(uiText('network.usage.https'));
      return used;
    },
    // Четыре карточки, которые вместе решают, что агенту разрешено на этом
    // компьютере, впервые оказываются рядом: режим ограды, песочница,
    // смонтированные папки и управление компьютером. До этого они лежали в
    // общем списке из четырнадцати, вперемешку с моделью и телефоном.
    groups: [
      { id: GROUP.agent, label: uiText("ui.app.src.settings.agent.d5fd08be28") },
      { id: GROUP.brain, label: uiText("turn_activity.settings_models") },
      { id: GROUP.connections, label: uiText("turn_activity.settings_connections") },
      { id: GROUP.rights, label: uiText("turn_activity.settings_access") },
      { id: GROUP.look, label: uiText("turn_activity.settings_interface") },
      { id: GROUP.app, label: uiText("turn_activity.settings_application") },
    ],
    // Подпись у изданий разная: здесь имя агента правит того, кто живёт рядом.
    namesHint:
      uiText("ui.app.src.settings.agent.cb04782310") +
      uiText("ui.app.src.settings.agent.754eadeb96") +
      uiText("ui.app.src.settings.agent.954cdace82"),
    // Телефон подключается к ЭТОЙ машине: харнесс здесь.
    phoneBase: "",
    qrSvg: (text: string) =>
      QRCode.toString(text, { type: "svg", margin: 4, width: 240,
                              color: { dark: "#262320", light: "#00000000" } }),
    // Хвост расписки: что осталось сделать по режиму (поставить или снять
    // службу) и не забыт ли ключ модели. Пустой ключ — самая частая причина
    // «всё зелёное, а агент молчит»: в снимок состояния он не попадает, и
    // фраза состояния сказать про него не может.
    note: () => noKeyNote + mode.note(),
    didSave(saved: Config) {
      voice.didSave(saved);
      relayConnection.didSave();
      savedModelProvider = providerOf(saved);
      savedModelName = String(saved.model?.model || '').trim();
      effortChanged = false;
      serviceTier = String(saved.model?.service_tier || '');
      serviceTierChanged = false;
      if (saved.model?.service_tier !== undefined) draft.model.service_tier = saved.model.service_tier;
      else delete draft.model.service_tier;
      syncFastMode();
    },
    collect(out: Config): string {
        const voiceError = voice.validate();
        if (voiceError) return voiceError;
        out.model = keepBlock(out.model, { framework: "openai" });
        out.model.provider = provider;
        delete out.model.pinned;
        // Блок relay СЛИВАЕТСЯ, а не пересобирается: кроме enabled/port в нём
        // живут ручки, которых этот экран не знает (relay.instructions), и
        // `delete out.relay` стирал их при первом же «Сохранить».
        const relayBlock = { ...(draft.relay || {}) };
        const keys = { ...keyStore };
        if (provider === "api") {
          out.model.base_url = apiDraft.base_url.trim();
          out.model.model = apiDraft.model.trim();
          out.model.key = apiKey.key();
        } else if (provider === "local") {
          out.model.base_url = localDraft.base_url.trim();
          out.model.model = localDraft.model.trim();
          out.model.key = localKey.key() || "local";
        } else if (provider === "anthropic") {
          out.model.framework = "anthropic";
          out.model.base_url = anthDraft.base_url.trim();
          out.model.model = anthDraft.model.trim();
          out.model.key = anthKey.key();
        } else {
          // Порт — ИЗ КОНФИГА, не из константы: установщик мог выбрать не 5011
          // (см. relayBaseUrl в ../relay). Константа здесь возвращала 5011 и
          // уводила мозг в чужое реле при первом же «Сохранить».
          const relayPort = Number(relayBlock.port) || RELAY_PORT;
          out.model.base_url = relayBaseUrl(relayPort);
          out.model.model = chatgptDraft.model.trim() || "gpt-5.6-sol";
          // Ключ петли к реле держим постоянным: при уходе с подписки и возврате
          // здесь генерировался НОВЫЙ sk-frame-…, и живое реле, читавшее прежний
          // при старте, начинало отвечать 401.
          const relayKey = String(relayBlock.key || keys.chatgpt || "").trim() || newRelayKey();
          out.model.key = relayKey;
          keys.chatgpt = relayKey;
          out.relay = { ...relayBlock, enabled: true, port: relayPort };
        }
        // Не подписка: реле не поднимаем, но блок не сносим — иначе вместе с ним
        // исчезнут ручки, которых этот экран не знает.
        out.model.key_scope = keyScope(out.model.framework || "openai", out.model.base_url || "", provider === "chatgpt" ? "relay" : "");
        keys[out.model.key_scope] = out.model.key;
        if (provider !== "chatgpt") {
          if (Object.keys(relayBlock).length) out.relay = { ...relayBlock, enabled: false };
          else delete out.relay;
        }
        if (provider !== savedProvider || out.model.base_url !== draft.model.base_url) {
          delete out.model.provider_id;
          delete out.model.api_mode;
        }
        const proxyError = relayConnection.error();
        if (proxyError) return proxyError;
        out.relay = keepBlock(out.relay, { proxy: relayConnection.collect(), executable: relayExecutable.trim() || undefined });
        if (relayConnection.bridge()) out.relay.bridge_profile = relayConnection.bridge();
        else delete out.relay.bridge_profile;
        if (draft.network?.web_route || webRoute.value() !== "direct")
          out.network = keepBlock(out.network, { web_route: webRoute.value() });
        const networkError = applicationConnection.error();
        if (networkError) return networkError;
        const networkDraft = applicationConnection.collect();
        if (draft.network?.proxy || networkDraft.mode !== 'system' || applicationConnection.bridge())
          out.network = keepBlock(out.network, { proxy: networkDraft });
        if (out.network) {
          if (applicationConnection.bridge()) out.network.bridge_profile = applicationConnection.bridge();
          else delete out.network.bridge_profile;
        }
        const imageError = images.collect(out);
        if (imageError) return imageError;
        if (provider === "chatgpt") out.relay = keepBlock(out.relay, { key: out.model.key });
        const audioRelay=draft.voice?.codex_enabled === true || (voice.enabled() && ['auto','astra'].includes(String(draft.voice?.recognition)));
        if ((images.enabled() || audioRelay) && !String(out.relay?.key || "").trim()) {
          out.relay = keepBlock(out.relay, { key: keys.chatgpt || newRelayKey(), port: Number(relayBlock.port) || RELAY_PORT });
        }
        // Ключи неактивных провайдеров переживают смену вкладки.
        out.model.keys = keys;
        const selectedPlan = effortPlan(provider, modelForEffort(), urlForEffort(), codexEfforts());
        const routeChanged = provider !== savedModelProvider || modelForEffort().trim() !== savedModelName;
        if ((routeChanged || effortChanged) && effort && !selectedPlan.chips.some(chip => chip.value === effort)) {
          return uiText("ui.app.src.settings.agent.8ffdce2974");
        }
        const effortOut = effortChanged ? clampEffort(provider, modelForEffort(), effort, urlForEffort(), codexEfforts()) : effort;
        if (effortOut) out.model.reasoning_effort = effortOut;
        else delete out.model.reasoning_effort;
        collectServiceTier(out.model, serviceTier, serviceTierChanged);
        if (provider !== savedModelProvider && provider !== 'chatgpt') delete out.model.service_tier;
        if (routeChanged && provider === 'chatgpt' && fastAvailable() !== true && ['priority','fast'].includes(String(out.model.service_tier))) delete out.model.service_tier;
        // Запасная и зрячая модели: пустое поле — снять ручку, а не записать "".
        delete out.model.fallback_framework;
        delete out.model.fallback_base_url;
        delete out.model.fallback_key;
        delete out.model.fallback_key_scope;
        if (spare === "other" && !fallbackModel.trim()) {
          // Адрес и ключ без имени модели раньше сохранялись молча БЕЗ запасного —
          // введённый ключ пропадал без слова (ревью 25.09, A7 F6).
          return uiText("ui.app.src.settings.agent.f32408fdf6");
        }
        if (spare === "none" || !fallbackModel.trim()) {
          delete out.model.fallback_model;
          delete out.model.fallback_api_mode;
          delete out.model.fallback_provider_id;
        } else {
          out.model.fallback_model = fallbackModel.trim();
          if (spare === "same") {
            delete out.model.fallback_api_mode;
            delete out.model.fallback_provider_id;
          }
          if (spare === "other") {
            if (!spareUrl.trim() || !spareCredential.key()) {
              return uiText("ui.app.src.settings.agent.dc33e81cfa");
            }
            out.model.fallback_framework = spareFramework;
            out.model.fallback_base_url = spareUrl.trim();
            out.model.fallback_key = spareCredential.key();
            out.model.fallback_key_scope = keyScope(spareFramework, spareUrl, "fallback");
            keys[out.model.fallback_key_scope] = out.model.fallback_key;
            if (spareUrl.trim() !== String(draft.model.fallback_base_url || "").trim() || spareFramework !== draft.model.fallback_framework) {
              delete out.model.fallback_api_mode;
              delete out.model.fallback_provider_id;
            }
          }
        }
        if (visionModel.trim()) out.model.vision_model = visionModel.trim();
        else delete out.model.vision_model;
        // Telegram: токен без числового id — молчащий бот, а не «почти готово».
        // Гейт харнесса пускает ход только от владельца (telegram.allow_from),
        // и при owner_id = 0 не проходит НИКТО: бот в окне числится включённым,
        // шапка говорит «На связи», а на любое сообщение он молчит. Визард сюда
        // не пускает (setup/ui/src/scenes/keys.ts) — окно молча клало ноль.
        const ownerIdRaw = String(out.telegram?.owner_id ?? "").trim();
        const botToken = String(out.telegram?.bot_token || "").trim();
        if (botToken && !ownerIdOk(ownerIdRaw)) {
          return uiText("ui.app.src.settings.agent.9b2b901b75")
                 + uiText("ui.app.src.settings.agent.1c6036c7c3");
        }
        if (tgProxy.enabled) {
          try {
            const address = new URL(String(tgProxy.url || "").trim());
            if (address.protocol !== "https:" || address.username || address.password || address.search || address.hash || !String(tgProxy.key || "").trim()) throw new Error();
          } catch {
            return uiText("ui.app.src.settings.agent.ca8d94bcf3");
          }
        }
        out.telegram = keepBlock(out.telegram, { owner_id: ownerIdRaw ? Number(ownerIdRaw) || 0 : 0, mode: tgMode, status_message: tgStatus, proxy: tgProxy });
        // Ограда — в `agent_mode`, галочки службы — в `service`. Ключ `mode`
        // (местожительство харнесса: local | remote) не трогаем ни при каких
        // обстоятельствах: режим, записанный туда, оставляет окно без харнесса, а
        // службу — без старта.
        //
        // ⚠ `mode.name()` отдаёт ТОЛЬКО ограду: "sandbox" или "interactive".
        // Слово "service" в этот ключ не пишется больше никогда — служба не режим,
        // и запись её сюда как раз и снимала ограду молча.
        const picked = mode.name();
        if (picked) {
          out[MODE_KEY] = picked;
          // Две РАЗНЫЕ галочки, а не одна: `session0` — доступ агента к правам
          // системы (умолчание нет), `firewall` — ставит ли служба правило для
          // кнопки «Телефон» (умолчание да). На общем ключе кнопка «Телефон» под
          // службой была мертва, пока владелец не отдаст агенту права системы.
          out.service = keepBlock(out.service, { session0: mode.session0(), firewall: mode.firewall() });
        }
        // Ограду выставляет режим — той же раскладкой, что `modes.apply` делает
        // перед `fence.install`. Пишем её здесь, а не оставляем руннеру, чтобы
        // файл не противоречил сам себе между «Сохранить» и следующим стартом:
        // владелец открывает helene.json и видит выбранную ограду и согласную с
        // ней раскладку, а не расхождение, о котором харнесс потом напишет в
        // журнал.
        //
        // ⚠⚠ БЛОК СЛИВАЕТСЯ. Здесь стояла пересборка `{ enabled, network }`, и она
        // стирала `sandbox.mounts` и `sandbox.mounts_denied`: вся работа по
        // монтированию — и список папок, и записанные отказы владельца — умирала
        // при первом же «Сохранить», молча. Тот же класс, что был с `relay`.
        out.sandbox = keepBlock(out.sandbox, {
          enabled: picked ? mode.sandbox() : draft.sandbox?.enabled !== false,
          network: draft.sandbox?.network !== false,
          // Списки пишет карточка монтирования — она их и читала из этого же
          // блока, так что здесь они не появляются из ниоткуда, а возвращаются.
          mounts: mounts.mounts(),
          mounts_denied: mounts.denied(),
        });
        // Управление компьютером: два ключа от карточки, `port` и прочее — как
        // лежали. Права харнесс перечитывает на ходу, включение — перезапуском.
        out.computer = keepBlock(out.computer, { enabled: computer.enabled(), scopes: computer.scopes() });
        // Голос: три ручки владельца, остальное (язык, потоки, тип счёта) — как
        // лежало. Модель качается отдельно и в конфиг не пишется: в нём стоит
        // ВЫБОР, а что скачано — знает дерево.
        out.voice = keepBlock(out.voice, {
          ...draft.voice,
          enabled: voice.enabled(),
          model: voice.model(),
          keep_loaded: voice.keepLoaded(),
          // Речь — свои две ручки в том же блоке: слух и голос настраиваются
          // одной карточкой, но включаются порознь.
          speak: voice.speak(),
          voice: voice.speakVoice(),
        });
      const needKey = provider === "api" || provider === "anthropic";
      noKeyNote = needKey && !String(out.model?.key || "").trim()
        ? uiText("ui.app.src.settings.agent.c58f6fd250")
        : "";
      return "";
    },
  };
}
