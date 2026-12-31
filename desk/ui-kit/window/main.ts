import { t as uiText, UiError } from "../../lang/lang";
import {headerPhrase,stateActionLabel,stateAlarmText} from '../status';
// Окно как таковое: полка слева (разделы и чаты), переписка в центре, ход агента
// справа; состояние агента одной фразой в шапке; настройки экраном, а не файлом.
// Большой надписи с именем продукта нет — только подпись внизу полки (слово
// владельца 07.09).
//
// ⚠ ПОЧЕМУ ЭТО ФУНКЦИЯ, А НЕ СКРИПТ. До 10.09 файл был телом окна Элен и
// выполнялся при импорте, а издание к серверу поднималось тем же файлом с ветками
// `cfg.needs_remote` внутри. Теперь окно поднимает ИЗДАНИЕ: `start()` строит всё
// общее, а издание приносит своё — экран настроек и, если нужно, перехват
// первого запуска. Веток про удалённый харнесс здесь нет ни одной.
import "./styles/app.css";
// Облик «Почерк» (28.09) — слоем поверх: токены, линии, почерк, лента в em.
import "./styles/paper.css";
// Колонка ходов справа (28.09, переделана целиком).
import "./styles/turns.css";
import { reviewActivity } from "./review-activity";
import { ApiError, api, cfg, channelURL, connect, electron, inTauri, onConnection, onEvent, post, shell } from "../../ui-kit/window/api";
import { mountRoomControl } from "../room-control";
import * as scroll from "./scroll";
import * as look from "./look";
import { mountPanelWidths } from "./panel-widths";
import { activityWords, engineOperationObserved, engineWords, type EngineOperation, type OwnerState } from "./session";
import { watchShellVersion } from "../../ui-kit/version";
import { setResultFetcher } from "../../ui-kit/steps";
import { bindFail, esc, failHTML, fmtAge, fmtDur, fmtK, fmtTs, humanError, q, safeRender, toast } from "../../ui-kit/window/lib";
import { LOCAL_AGENT, LEGACY_WINDOW_KEY, PRODUCT_NAME, S, setLocalAgent, setProductName, WINDOW_ROOM, foreignHarness, isWindowRoom, runIsRecent, type AgentState, type Pending, type Room, type View } from "../../ui-kit/window/state";
import { hostInfo } from "../../ui-kit/window/host";
import { clientIsMac, kbdLabel, platformOf } from "../../ui-kit/platform";
import { buildRooms, createRoom, deleteRoom, fetchRooms, renameRoom } from "../../ui-kit/window/rooms";
import { mountSwitch } from "../../ui-kit/window/agents";
import { mountWindowMedia, pickPaperFiles } from "./paper-files";
import { mountTextMenu } from "./text-menu";
import { mountPaperSelects } from '../paper-select';
import * as panel from "../../ui-kit/window/panel";
import * as now from "../../ui-kit/window/views/now";
import * as talk from "../../ui-kit/window/views/talk";
import * as wakes from "../../ui-kit/window/views/wakes";
import * as plans from "../../ui-kit/window/views/plans";
import * as frame from "../../ui-kit/window/views/frame";
import * as files from "../../ui-kit/window/views/files";
import * as journal from "../../ui-kit/window/views/journal";
import * as anatomy from "../../ui-kit/window/views/anatomy";
import { mountVoiceComposer, mountVoiceAttachment } from "./voice-composer";
import * as turnActivity from "./turn-activity";
import * as learn from "../../ui-kit/window/views/learn";
import * as settings from "../../ui-kit/window/views/settings-frame";
import { releaseNotice, type ReleaseSummary } from './release-notice';
import { cleanupNotice, type CleanupStatus } from './cleanup-notice';
import './styles/release-notice.css';
import './styles/interface-refresh.css';
import './styles/claude-layout.css';
import { initializeLocale, locale } from '../../lang/lang';
import { localizeMarkup } from '../../lang/markup';

/** Чем издание отличается от голого окна. */
export interface WindowOptions {
  /** Издание экрана «Настройки»: какие карточки рисовать и что писать в конфиг. */
  settingsEdition: settings.EditionFactory;
  /**
   * Перехват первого запуска. Вернуло `true` — издание заняло экран собой, и
   * окно к каналу НЕ подключается: связываться пока не с кем.
   *
   * Нужен Praxis: у него нет установщика по замыслу (поставка распаковывается),
   * и адрес сервера спрашивается прямо в окне. У Элен харнесс рядом, и первый
   * запуск перехватывать незачем.
   */
  firstRun?: (view: HTMLElement) => boolean;
  /**
   * Как зовётся ЭТО приложение, пока канал не сказал иначе.
   *
   * Нужно потому, что приложений два: «Hélène», вшитая в общий слой, подписывала
   * бы Praxis чужим именем — в заголовке окна, на полке и в служебных плашках
   * чата. Живое имя из канала (`cfg.product`) главнее.
   */
  productName: string;
  /**
   * Живёт ли агент на ЭТОЙ машине. У Элен — да, у окна к серверу — нет.
   *
   * По этому флагу гейтятся карточки, которые за каналом не про что: папки
   * этого компьютера, управление им. По умолчанию `true`, чтобы старое
   * издание не потеряло свои карточки молча.
   */
  localAgent?: boolean;
  /** Compact IDE navigation in the shape of the ClaudeXor workstation. */
  claudeLayout?: boolean;
}

export function start(opts: WindowOptions): void {
  initializeLocale(cfg.lang);
  localizeMarkup();
  setProductName(opts.productName);
  setLocalAgent(opts.localAgent !== false && cfg.local_agent !== false);
  // A transferred agent has its own server latch. The computer's Stop stays
  // set until a separate local Resume; neither is evidence about the other.
  // Only Hélène's owner windows set local_agent=false: the native shell and
  // the signed VPS Mini App pairing (which has no desktop bridge).
  const remoteWindow = opts.localAgent !== false && cfg.local_agent === false;
  let remoteStopped: boolean | null = null;
  let remoteStopping = false;
  // Ordinary launches open Now. A newly created subscription agent continues
  // the owner's explicit setup choice at its sign-in controls.
  const initialView: View = cfg.needs_subscription_login ? 'settings' : opts.claudeLayout ? 'talk' : 'now';
  S.view = initialView;


  // Длинный результат руки или её слово дочитываются файлом прогона по кнопке в ленте шагов.
  setResultFetcher((run, rid) => api(`/api/run/${encodeURIComponent(run)}/result/${encodeURIComponent(rid)}`));

  // «Вид» владельца (палитра, фактура, движение) — до первой отрисовки и до физики.
  look.apply(look.load());
  const view = q<HTMLElement>("#view");
  // Страницы разделов живут в постоянном узле внутри #view: на нём физика прокрутки
  // (ui-kit/feed, 28.09) рисует перетяг края, а #view остаётся нативной прокруткой.
  const viewInner = document.createElement("div");
  viewInner.id = "view-inner";
  view.replaceChildren(viewInner);
  scroll.mountView(view, viewInner);
  const app = q<HTMLElement>("#app");
  app.classList.toggle("claude-layout", opts.claudeLayout === true);
  const mainBox = document.querySelector<HTMLElement>("#main");
  const disposeMedia = mountWindowMedia(app, opts.localAgent !== false);
  const disposeTextMenu = mountTextMenu(app);
  const disposeSelects = mountPaperSelects(app);
  const railBox = q<HTMLElement>("#rail");
  const railNav = q<HTMLElement>("#rail-nav");
  const railBottom = q<HTMLElement>("#rail-bottom");
  const railSign = q<HTMLElement>("#rail-sign");
  const roomsBox = q<HTMLElement>("#rooms");
  const roomAdd = q<HTMLButtonElement>("#room-add");
  const headKicker = q<HTMLElement>("#head-kicker");
  const headTitle = q<HTMLElement>("#head-title");
  const statePill = q<HTMLElement>("#state");
  const stateText = q<HTMLElement>("#state-text");
  const workBadge=q<HTMLElement>("#review-activity");
  workBadge.setAttribute('role','button');workBadge.tabIndex=0;
  const openWork=()=>dispatchEvent(new CustomEvent('frame-live-runs'));
  workBadge.addEventListener('click',openWork);
  workBadge.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openWork();}});
  const refreshReviewActivity = reviewActivity(workBadge,
    () => api("/api/self-review?activity=1"), () => cfg.base + "\n" + cfg.key + "\n" + cfg.agent);
  const stateAction = q<HTMLButtonElement>("#state-action");
  statePill.dataset.level = "off";
  stateText.setAttribute("role", "status");
  if (opts.claudeLayout) {
    // Keep the compact shell's controls in their existing places. Only the
    // state line moves out of the generic window's hidden control strip.
    statePill.after(stateAction);
    headTitle.after(statePill);
  }
  const pulseBox = q<HTMLElement>("#pulse");
  const alarmBox = q<HTMLElement>("#alarm");
  const memoryNotice = document.createElement('div');
  memoryNotice.className = 'alarm memory-notice';
  memoryNotice.hidden = true;
  const retryMemory = document.createElement('button');
  retryMemory.type = 'button';
  retryMemory.textContent = uiText('memory.upgrade.retry');
  memoryNotice.append(uiText('memory.upgrade.failed'), ' ', retryMemory);
  alarmBox.after(memoryNotice);
  const composer = q<HTMLElement>("#composer");
  const composerTarget = q<HTMLElement>("#composer-target");
  const composerNote = q<HTMLElement>("#composer-note");
  const say = q<HTMLTextAreaElement>("#say");
  const send = q<HTMLButtonElement>("#send");
  const attachBtn = q<HTMLButtonElement>("#attach");
  const attachInput = q<HTMLInputElement>("#attach-input");
  const composerFiles = q<HTMLElement>("#composer-files");
  const composerBox = q<HTMLElement>(".composer-box");

  const activityRow = document.createElement("div");
  activityRow.className = "composer-status";
  const activityLabel = document.createElement("span");
  activityLabel.className = "composer-activity";
  activityLabel.setAttribute("aria-live", "polite");
  const turnControls = document.createElement("div");
  turnControls.className = "composer-turn-controls";
  const composerMeta = document.createElement("div");
  composerMeta.className = "composer-meta";
  if (opts.claudeLayout) {
    send.before(turnControls);
    composerMeta.append(composerTarget, activityRow);
    composer.prepend(composerMeta);
  } else {
    activityRow.append(activityLabel, turnControls);
    composerMeta.append(composerTarget, activityRow);
    composer.prepend(composerMeta);
  }
  talk.mountTurnControls(turnControls);

  const engineControls = document.createElement("div");
  engineControls.className = "engine-controls";
  engineControls.innerHTML = uiText("ui.ui.kit.window.main.afb0cc90ae");
  document.querySelector(".head-side")?.append(engineControls);
  let heldRoom = "";
  const locked = () => !!heldRoom && heldRoom===JSON.stringify([cfg.base,cfg.key,cfg.agent,S.room]);
  const syncRoom = mountRoomControl(document.querySelector("#head")!, {
    identity: () => JSON.stringify([cfg.base,cfg.key,cfg.agent]), agent: () => S.agent || cfg.agent || "",
    room: () => S.rooms.find(r=>r.key===S.room)?.stub ? "" : S.room, name: () => S.roomName || S.room,
    read:path=>api(path),write:(path,value)=>post(path,value),panic:async()=>{
      if (remoteWindow) { remoteStopping = true; syncComposer(); }
      try { return await post<{ok:boolean;latched?:boolean}>("/api/panic",{}); }
      finally {
        if (remoteWindow) {
          remoteStopping = false;
          remoteStopped = null;
          syncComposer();
          void refreshState(true); // discard any pre-Stop read, including a lost reply
        }
      }
    },toast,
    onFreeze: (room,held) => {
      heldRoom=held ? JSON.stringify([cfg.base,cfg.key,cfg.agent,room]) : "";
      if (room===S.room) syncComposer();
    },
  });
  if (opts.claudeLayout) {
    pulseBox.hidden = true;
    workBadge.hidden = true;
  }
  const powerButton = engineControls.querySelector<HTMLButtonElement>("[data-engine-power]")!;
  const restartButton = engineControls.querySelector<HTMLButtonElement>("[data-engine-restart]")!;
  // The compact layout hides the legacy strip. A local return under Stop
  // needs an explicit Resume even on machines without a tray.
  const compactResume = opts.claudeLayout && LOCAL_AGENT && electron?.presentation !== 'miniapp';
  if (compactResume) {
    powerButton.classList.add('state-action');
    document.querySelector('#head .head-copy')?.after(powerButton);
  }
  let ownerState: OwnerState | null = null;
  let engineOperation: EngineOperation | null = null;
  let engineFailure = "";
  let unconfirmedOperation: EngineOperation | null = null;
  let channelAvailable = false;
  let awaitingFirstState = true;
  let awaitingOwner = inTauri && LOCAL_AGENT;
  let awaitingReadyRead = false;
  let stateNotice: talk.StateNotice | null = null;
  let usingReader = false;
  let stateReadStarted = 0;
  let ownerReading = false;
  const stopped = () => !!cfg.control_only || (remoteWindow ? remoteStopping || remoteStopped !== false : !!ownerState?.stopped);
  powerButton.addEventListener("click", () => void controlEngine(ownerState?.stopped ? "resume" : "stop"));
  restartButton.addEventListener("click", () => void restartHarness());

  function paintEngineControls() {
    powerButton.hidden = !ownerState?.supported || !!(compactResume && !ownerState.stopped);
    // Installation-wide stop remains usable if this profile is disabled:
    // another profile or a privileged job may still run.
    {
      powerButton.textContent = ownerState?.stopped ? uiText("ui.ui.kit.window.main.07c7b8b814") : uiText("ui.ui.kit.window.main.0d4f3f205a");
      powerButton.title = ownerState?.stopped ? uiText("ui.ui.kit.window.main.bb294fee13") : uiText("ui.ui.kit.window.main.0641d4f8e0");
      powerButton.classList.toggle("emergency-stop", !ownerState?.stopped);
    }
    powerButton.disabled = engineOperation?.action === "stop";
    restartButton.hidden = foreignHarness();
    restartButton.disabled = !!engineOperation || stopped();
    restartButton.title = stopped() ? uiText("ui.ui.kit.window.main.8575c5d179") : uiText("ui.ui.kit.window.main.5fef4b795f");
    syncComposer();
  }

  async function refreshOwner() {
    if (!inTauri || !LOCAL_AGENT || ownerReading) return;
    ownerReading = true;
    const base = cfg.base, key = cfg.key;
    try {
      const state = await shell<OwnerState>("owner_state");
      if (cfg.base === base && cfg.key === key) {
        const previous = ownerState;
        ownerState = state;
        if (LOCAL_AGENT && state?.startup?.state === 'ready' &&
            (previous?.startup?.state !== 'ready' || previous.pid !== state.pid || previous.agent_id !== state.agent_id)) {
          // Even a pending /state may describe the previous process or predate
          // the first heartbeat. Don't wait for it or publish it after ready.
          awaitingReadyRead = true;
          void refreshState(true);
        }
      }
    }
    catch { if (cfg.base === base && cfg.key === key) ownerState = null; } // Older/remote shells do not expose a seed stop.
    finally { ownerReading = false; awaitingOwner = false; }
    reconcileEngine();
    renderState(S.agentState, channelAvailable);
    paintActivity();
  }

  function reconcileEngine() {
    const op = engineOperation || unconfirmedOperation;
    if (op && engineOperationObserved(op, ownerState, channelAvailable && !awaitingReadyRead,
        !!S.agentState?.runner?.alive, S.agentState?.runner?.pid || ownerState?.pid || 0, stateReadStarted)) {
      engineOperation = null;
      unconfirmedOperation = null;
      engineFailure = "";
      toast(op.action === "stop" ? uiText("ui.ui.kit.window.main.9782bf486b") : op.action === "resume" ? uiText("ui.ui.kit.window.main.0042a140e5") : uiText("ui.ui.kit.window.main.3781602f31"));
    } else if (engineOperation && op?.accepted && Date.now() - op.started >
        (ownerState?.startup?.state === "starting" ? 600_000 : 60_000)) {
      unconfirmedOperation = op;
      engineOperation = null;
      // Слово обязано объяснить, ЧТО именно тянется (06.10): движок выходит на
      // границе хода, и «ещё не подтверждён» без причины читался как зависание.
      engineFailure = op.action === "stop" ? uiText("ui.ui.kit.window.main.6fed4e8dc0") : op.action === "resume"
        ? uiText("ui.ui.kit.window.main.9fae3d4ae8") : uiText("ui.ui.kit.window.main.b044ebb16a");
      toast(engineFailure);
    }
    paintEngineControls();
  }

  async function controlEngine(action: EngineOperation["action"]) {
    if (engineOperation && action !== "stop") return;
    if (!LOCAL_AGENT && action !== "restart") return;
    if (stopped() && action === "restart") { toast(uiText("ui.ui.kit.window.main.8575c5d179")); return; }
    const op: EngineOperation = { action, agent_id: ownerState?.agent_id, started: Date.now(),
      previousPid: S.agentState?.runner?.pid || ownerState?.pid || 0, accepted: false };
    engineOperation = op;
    unconfirmedOperation = null;
    engineFailure = "";
    paintEngineControls();
    renderState(S.agentState, channelAvailable);
    paintActivity();
    try {
      if (action === "restart") {
        let accepted = false;
        try {
          const answer = await post<{ ok?: boolean; note?: string }>("/api/supervisor/restart", { target: "all" });
          accepted = answer?.ok === true;
          if (!accepted) throw new ApiError(answer?.note || uiText("ui.ui.kit.window.main.42e379a9fe"), 409);
        } catch (error) {
          if (!inTauri || !LOCAL_AGENT) throw error;
          if (error instanceof ApiError && error.status && error.status < 500
              && error.status !== 404 && error.status !== 405) throw error;
          await shell("engine_restart");
          accepted = true;
        }
        if (!accepted) throw new UiError(uiText("ui.ui.kit.window.main.42e379a9fe"));
      } else {
        await shell("owner_control", { action: action === "stop" ? "panic" : "resume" });
      }
      if (engineOperation !== op) return;
      op.accepted = true;
      op.acceptedAt = Date.now();
      void refreshOwner();
      void refreshState();
    } catch (error) {
      if (engineOperation !== op) return;
      engineOperation = null;
      engineFailure = humanError(error).text;
      toast(engineFailure);
      paintEngineControls();
      paintActivity();
      void refreshOwner();
      renderState(S.agentState, channelAvailable);
    }
  }

  function paintActivity() {
    const blocked = stopped() || !!engineOperation || !channelAvailable || !usingReader;
    const target = blocked ? null : talk.currentTurn();
    send.hidden = opts.claudeLayout === true && !!target && !say.value.trim();
    if (!opts.claudeLayout) {
      activityLabel.textContent = blocked ? "" : activityWords(S.agentState?.activity);
      activityLabel.title = !blocked && S.agentState?.activity?.tool ? S.agentState.activity.tool : "";
    }
    talk.onStateChange(blocked, opts.claudeLayout === true && !!say.value.trim(), stateNotice);
    readQueued.hidden = blocked || !target || !(say.value.trim() || attachments.length
      || S.pending.some(p => p.room === S.room && p.state === "queued"));
    syncComposerNote();
  }


  // ---------------------------------------------------------------- вложения (0.5.0)
  // Картинка к реплике: скрепка, вставка из буфера, перетаскивание. Файл уезжает в
  // /api/say как base64 рядом с текстом; канал кладёт его в desk_inbox, руннер — в
  // медиа-спул, дерево — в кадр, а модель переключается на зрячую до вызова.
  // Только то, что модель читает (PNG/JPEG/WebP/GIF), до четырёх и до 8 МБ.
  // Голосовое (0.6.0) — запись микрофона тем же путём: руннер расшифровывает её
  // whisper-ом, как голосовые из Telegram, и кладёт текст в реплику.
  interface Attachment { name: string; mime: string; data: string; url: string; size: number; kind: "image" | "audio" | "file"; seconds?: number }
  const ATTACH_MIME = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
  const AUDIO_MIME = new Set(["audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav", "audio/x-wav"]);
  const ATTACH_MAX = 16;
  const ATTACH_BYTES = 64 * 1024 * 1024;
  const ATTACH_TOTAL = 128 * 1024 * 1024;
  let attachments: Attachment[] = [];
  const baseMime = (t: string) => String(t || "").split(";", 1)[0].trim().toLowerCase();

  function fileToBase64(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
      const r = new FileReader();
      r.onerror = () => reject(r.error);
      r.onload = () => resolve(String(r.result || "").split(",", 2)[1] || "");
      r.readAsDataURL(file);
    });
  }

  async function addFiles(files: Iterable<File>, seconds?: number) {
    for (const f of files) {
      const mime = baseMime(f.type);
      const kind: Attachment["kind"] = AUDIO_MIME.has(mime) ? "audio" : ATTACH_MIME.has(mime) ? "image" : "file";
      if (f.size > ATTACH_BYTES) { toast(uiText("ui.ui.kit.window.main.2d2c11fb7c", {p0: String(f.name || uiText("ui.ui.kit.window.main.48d8c3e9ee"))})); continue; }
      if (attachments.reduce((sum, item) => sum + item.size, 0) + f.size > ATTACH_TOTAL) { toast(uiText("ui.ui.kit.window.main.7224c25402")); continue; }
      if (attachments.length >= ATTACH_MAX) { toast(uiText("ui.ui.kit.window.main.b6979ce602", {p0: String(ATTACH_MAX)})); break; }
      try {
        const data = await fileToBase64(f);
        attachments.push({ name: f.name || (kind === "audio" ? "voice" : "file"), mime, data, url: URL.createObjectURL(f), size: f.size, kind, seconds });
      } catch (e) {
        toast(uiText("ui.ui.kit.window.main.f750546f2d") + humanError(e).text);
      }
    }
    paintFiles();
    paintActivity();
  }

  function dropFile(i: number) {
    const [gone] = attachments.splice(i, 1);
    if (gone) URL.revokeObjectURL(gone.url);
    paintFiles();
    paintActivity();
  }

  function clearFiles() {
    for (const a of attachments) URL.revokeObjectURL(a.url);
    attachments = [];
    paintFiles();
    paintActivity();
  }

  let voiceAttachmentCleanup: Array<() => void> = [];
  function paintFiles() {
    for(const dispose of voiceAttachmentCleanup)dispose();voiceAttachmentCleanup=[];
    composerFiles.hidden = attachments.length === 0;
    composerFiles.innerHTML = attachments
      .map((a, i) => a.kind === "audio"
        ? uiText("ui.ui.kit.window.main.ac7da1328e", {p0: String(i), p1: String(a.seconds ? fmtDur(a.seconds) : uiText("ui.ui.kit.window.main.6e70042869")), p2: String(i)})
        : uiText("ui.ui.kit.window.main.f234ea5db4", {p0: String(a.kind === "image" ? `<img src="${a.url}" alt="">` : `<span class="chip-ico" aria-hidden="true">📄</span>`), p1: String(esc(a.name)), p2: String(fmtK(a.size)), p3: String(i)}))
      .join("");
    composerFiles.querySelectorAll<HTMLElement>('[data-voice-attachment]').forEach(node=>{voiceAttachmentCleanup.push(mountVoiceAttachment(node,attachments[Number(node.dataset.voiceAttachment)].url));});
    composerFiles.querySelectorAll<HTMLButtonElement>("button[data-i]").forEach((b) => {
      b.addEventListener("click", () => dropFile(Number(b.dataset.i)));
    });
  }

  attachBtn.setAttribute("aria-label", uiText("ui.ui.kit.window.main.8bec1fdea7"));
  attachBtn.title = uiText("ui.ui.kit.window.main.c61cd3cd89");
  let pickingFiles = false;
  attachBtn.addEventListener("click", async () => {
    if (pickingFiles) return;
    pickingFiles = true;
    try {
      const selected = await pickPaperFiles(opts.localAgent !== false, ATTACH_MAX - attachments.length,
        ATTACH_TOTAL - attachments.reduce((s,a) => s + a.size, 0));
      await addFiles(selected);
    } catch (e) { toast(uiText("ui.ui.kit.window.main.d7196d35ca") + humanError(e).text); }
    finally { pickingFiles = false; }
  });
  attachInput.addEventListener("change", () => {
    void addFiles(attachInput.files ? Array.from(attachInput.files) : []);
    attachInput.value = "";
  });

  // Shared recording owner: release sends in the window and globally; Shift pauses.
  const micBtn = document.querySelector<HTMLButtonElement>("#mic");
  const voiceComposer = micBtn ? mountVoiceComposer({mic: micBtn, composer: composerBox,
    target: () => locked() || S.room.startsWith("mx-") || stopped() || engineOperation || S.rooms.find(r=>r.key===S.room)?.stub ? null
      : {agent:S.agent,room:S.room,name:S.roomName || S.agent,route:channelURL('/api/say')},
    send: async (blob,target) => {
      if(S.agent!==target.agent || stopped() || engineOperation) throw Error(uiText("ui.ui.kit.window.main.839575fb26"));
      const mime=baseMime(blob.type), ext=mime==='audio/mp4'?'m4a':mime==='audio/ogg'?'ogg':'webm';
      const file=new File([blob],`voice-${Date.now()}.${ext}`,{type:mime});
      const payload:Record<string,unknown>={text:'',attachments:[{name:file.name,mime,data:await fileToBase64(file)}]};
      if(target.room!==WINDOW_ROOM)payload.chat=target.room;
      if(target.route!==channelURL('/api/say'))throw Error(uiText("ui.ui.kit.window.main.ba7c95841f"));
      const response=await fetch(target.route,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      if(!response.ok)throw Error(uiText("ui.ui.kit.window.main.c1ff9772fb")+response.status+uiText("ui.ui.kit.window.main.8c494f551b"));
      talk.afterSend();
    },
  }) : null;
  function syncMicButton(){voiceComposer?.sync();}
  say.addEventListener("paste", (e) => {
    const items = e.clipboardData?.items;
    if (!items) return;
    const files: File[] = [];
    for (const it of Array.from(items)) {
      if (it.kind === "file") {
        const f = it.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length) {
      e.preventDefault();
      void addFiles(files);
    }
  });
  for (const ev of ["dragenter", "dragover"] as const) {
    composerBox.addEventListener(ev, (e) => {
      if (e.dataTransfer?.types.includes("Files")) {
        e.preventDefault();
        composerBox.classList.add("dropping");
      }
    });
  }
  composerBox.addEventListener("dragleave", () => composerBox.classList.remove("dropping"));
  composerBox.addEventListener("drop", (e) => {
    composerBox.classList.remove("dropping");
    if (e.dataTransfer?.files?.length) {
      e.preventDefault();
      void addFiles(Array.from(e.dataTransfer.files));
    }
  });
  const panelBox = q<HTMLElement>("#panel");
  const menu = q<HTMLElement>("#menu");

  // look.apply above restores the owner's theme before first render. The
  // system theme is the default, not a second override after restoration.

  // Веб-версия окна (Praxis за каналом) обновляется сама, когда на сервере новая
  // сборка; в оболочке helene:// сверка тихо не срабатывает — там статика с диска.
  if (!inTauri) watchShellVersion();

  // ---------------------------------------------------------------- окно

  if (electron) {
    // Electron: шапка тянет окно через -webkit-app-region (app.css, html.electron).
    const bridge = electron;
    document.documentElement.classList.add("native", "electron");
    for (const b of document.querySelectorAll<HTMLButtonElement>(".win")) {
      const action = b.dataset.win as "minimize" | "maximize" | "close";
      if (action === "close" && bridge.minimizeOnClose) {
        b.dataset.i18nAriaLabel = "shell.minimize";
        b.setAttribute("aria-label", uiText("shell.minimize"));
        b.title = uiText("shell.minimize");
        b.dataset.i18nTitle = "shell.minimize";
      }
      b.addEventListener("click", () => bridge.win(action));
    }
    // The frameless pywebview window has no native resize border on Windows/Linux.
    if (bridge.shell === "python" && bridge.presentation !== "miniapp") {
      import("./native-resize").then(({ installNativeResize, installHeaderToggle, installNativeDrag,
                                        NATIVE_RESIZE_PLATFORMS, NATIVE_DRAG_PLATFORMS }) => {
        if (!NATIVE_RESIZE_PLATFORMS.includes(String(bridge.platform))) return;
        const invoke = (command: string, args: Record<string, unknown>) => bridge.invoke(command, args);
        // The header's drag area (python_app: HEADER_DRAG_SELECTOR).
        const header = "#chrome, .chrome-drag, .rail-sign";
        if (NATIVE_DRAG_PLATFORMS.includes(String(bridge.platform))) {
          // Keep the responsive system caption drag. Frameless edge hit-test
          // messages are ignored on reported Windows 10 installations; the
          // coalesced resize API fixes the opposite edge on every platform.
          installNativeResize(invoke);
          installNativeDrag(invoke, () => bridge.win("maximize"), header);
        } else {
          installNativeResize(invoke);
          installHeaderToggle(() => bridge.win("maximize"), header);
        }
      });
    }
  } else if (inTauri) {
    document.documentElement.classList.add("native");
    import("@tauri-apps/api/window").then(({ getCurrentWindow }) => {
      const w = getCurrentWindow();
      for (const b of document.querySelectorAll<HTMLButtonElement>(".win")) {
        const action = b.dataset.win;
        b.addEventListener("click", () => {
          if (action === "minimize") void w.minimize();
          else if (action === "maximize") void w.toggleMaximize();
          else void w.close();
        });
      }
    });
  }

  // ---------------------------------------------------------------- разделы

  const ICONS: Record<View, string> = {
    now: '<path d="M3.5 10h3l2-5 3 10 2-5h3"/>',
    wakes: '<circle cx="10" cy="10.5" r="5.5"/><path d="M10 7.5v3l2 1.5M6 3.5 3.5 5.5M14 3.5l2.5 2"/>',
    talk: '<path d="M4 5.5h12v8H8l-4 3z"/>',
    plans: '<rect x="3.5" y="4" width="13" height="12" rx="2"/><path d="M6.5 2.8v2.5M13.5 2.8v2.5M6.5 8h7M6.5 11h4"/>',
    frame: '<path d="M3.5 6.5V4.8c0-.7.6-1.3 1.3-1.3h1.7M13.5 3.5h1.7c.7 0 1.3.6 1.3 1.3v1.7M16.5 13.5v1.7c0 .7-.6 1.3-1.3 1.3h-1.7M6.5 16.5H4.8c-.7 0-1.3-.6-1.3-1.3v-1.7"/><circle cx="10" cy="10" r="2.6"/>',
    skills: '<path d="M3.5 4.5h4v11h-4zM7.5 4.5h4v11h-4zM12.5 5.5l3.5-1 3 10-3.5 1z"/>',
    files: '<path d="M5 3.5h7l3 3V16a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1Z"/><path d="M11.8 3.8v3h3M6.7 10h6.6M6.7 13h4.5"/>',
    journal: '<path d="M10 3.2 17 16H3L10 3.2Z"/><path d="M10 7.5v4M10 14.1v.1"/>',
    anatomy: '<circle cx="10" cy="10" r="6.7"/><path d="M10 9v4M10 6.7v.1"/>',
    learn: '<path d="M4 4.5h5a2 2 0 0 1 2 2V16a1.6 1.6 0 0 0-1.6-1.6H4Z"/><path d="M16 4.5h-3.4a2 2 0 0 0-1.6.8V16a1.6 1.6 0 0 1 1.6-1.6H16Z"/>',
    settings: '<circle cx="10" cy="10" r="2.6"/><path d="M10 2.8v2M10 15.2v2M2.8 10h2M15.2 10h2M4.9 4.9l1.4 1.4M13.7 13.7l1.4 1.4M4.9 15.1l1.4-1.4M13.7 6.3l1.4-1.4"/>',
  };

  const ALL_SECTIONS: Array<{ id: View; label: string; kicker: string; key: string }> = [
    { id: "now", label: uiText("ui.ui.kit.window.main.460b59b99f"), kicker: uiText("ui.ui.kit.window.main.abdba51964"), key: "1" },
    { id: "talk", label: uiText("ui.ui.kit.window.main.917bb52293"), kicker: "", key: "2" },
    { id: "plans", label: uiText("ui.ui.kit.window.main.03cc1c2d5a"), kicker: uiText("ui.ui.kit.window.main.f7f4f61413"), key: "3" },
    { id: "wakes", label: uiText("ui.ui.kit.window.main.9643f15ecb"), kicker: uiText("ui.ui.kit.window.main.a23d443fdd"), key: "4" },
    { id: "frame", label: uiText("ui.ui.kit.window.main.ec399d9949"), kicker: uiText("ui.ui.kit.window.main.41fc4fab01"), key: "5" },
    { id: "files", label: uiText("ui.ui.kit.window.main.9088ca9c0d"), kicker: uiText("ui.ui.kit.window.main.d656da2a59"), key: "6" },
    { id: "journal", label: uiText("ui.ui.kit.window.main.97c459a6bb"), kicker: uiText("ui.ui.kit.window.main.f653a5b597"), key: "7" },
    { id: "anatomy", label: uiText("ui.ui.kit.window.main.6da215b1bd"), kicker: uiText("ui.ui.kit.window.main.119b1e1d7d"), key: "8" },
  ];
  const LEARN_SECTION = { id: "learn" as View, label: uiText("ui.ui.kit.window.main.d76df572cb"), kicker: uiText("ui.ui.kit.window.main.1959124974"), key: "9" };
  const SYSTEM_SHORTCUT = { id: "anatomy" as View, label: uiText("ui.ui.kit.window.main.6da215b1bd"), kicker: uiText("ui.ui.kit.window.main.119b1e1d7d"), key: "4" };
  const FRAME_SECTION = { id: "frame" as View, label: uiText("ui.ui.kit.window.views.learn.0216bc169a"), kicker: "", key: "3" };
  const SKILLS_SECTION = { id: "skills" as View, label: uiText("ui.ui.kit.window.views.anatomy.29db437a92"), kicker: "", key: "5" };
  const CLAUDE_SHORTCUTS: Array<{ id: View; label: string; kicker: string; key: string }> = [
    { id: "talk", label: uiText("ui.ui.kit.window.main.917bb52293"), kicker: "", key: "1" },
    { id: "files", label: uiText("ui.ui.kit.window.main.9088ca9c0d"), kicker: uiText("ui.ui.kit.window.main.d656da2a59"), key: "2" },
    FRAME_SECTION,
    SYSTEM_SHORTCUT,
    SKILLS_SECTION,
    { id: "plans", label: uiText("work.title"), kicker: "", key: "6" },
  ];
  const SECTIONS = opts.claudeLayout ? CLAUDE_SHORTCUTS : ALL_SECTIONS;
  // Подвал отдельно от рабочих сочетаний, чтобы не дублировать основную навигацию.
  // VIEW_SECTIONS сохраняет имена системных разделов и при компактной полке.
  const TOP_LINKS = opts.claudeLayout ? [SYSTEM_SHORTCUT, CLAUDE_SHORTCUTS[1], FRAME_SECTION, SKILLS_SECTION] : [];
  const FOOT: Array<{ id: View; label: string; kicker: string; key: string }> = [
    ...(opts.claudeLayout ? [] : [LEARN_SECTION]),
    { id: "settings", label: uiText("ui.ui.kit.window.main.985b5e0f2c"), kicker: uiText("ui.ui.kit.window.main.a4a859dc61"), key: "," },
  ];
  const VIEW_SECTIONS = [...SECTIONS, ...ALL_SECTIONS, LEARN_SECTION, ...FOOT];
  const toolScreen = (id: View) => opts.claudeLayout === true && (id === "frame" || id === "skills");
  let returnFromToolScreen: View = "talk";

  // Подписи клавиш — по КЛАВИАТУРЕ, на которой открыто окно (⌘ на Mac): это
  // знает браузер, и ответа оболочки ждать не надо. Обработчик ниже слушает и
  // metaKey, и ctrlKey, так что подпись и жест совпадают на обеих.
  const clientMac = clientIsMac(navigator);

  function railButton(id: View, label: string, key: string): HTMLButtonElement {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "rail-item";
    b.dataset.view = id;
    b.setAttribute("aria-label", label);
    b.title = label;
    b.innerHTML = `<svg viewBox="0 0 20 20" aria-hidden="true">${ICONS[id]}</svg><span>${esc(label)}</span><kbd>${esc(kbdLabel("Ctrl+" + key, clientMac))}</kbd>`;
    b.addEventListener("click", () => {
      if (opts.claudeLayout && S.view === "talk" && id === "files") openInspector(id);
      else void show(id);
    });
    return b;
  }

  if (opts.claudeLayout) {
    roomAdd.classList.add("new-chat");
    roomAdd.innerHTML = `<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 4.5v11M4.5 10h11" /></svg><span>${esc(roomAdd.getAttribute("aria-label") || "")}</span>`;
    railNav.append(roomAdd);
    const plansLink = CLAUDE_SHORTCUTS.find(s => s.id === "plans")!;
    railNav.append(railButton(plansLink.id, plansLink.label, plansLink.key));
  }
  if (!opts.claudeLayout) for (const s of SECTIONS) railNav.append(railButton(s.id, s.label, s.key));
  for (const f of FOOT) railBottom.append(railButton(f.id, f.label, f.key));
  // Кого показывает окно — первой строкой полки, и только когда агентов в
  // установке больше одного (см. agents.ts).
  mountSwitch(q<HTMLElement>("#rail"));

  // Панели сворачиваются как в IDE и помнят состояние.
  const railBtn = q<HTMLButtonElement>("#toggle-rail");
  const panelBtn = q<HTMLButtonElement>("#toggle-panel");
  const panelOverlay = matchMedia("(max-width:1180px)");
  const mobileWindow = () => opts.claudeLayout === true && matchMedia("(max-width:760px)").matches;
  const railLabel = railBtn.getAttribute("aria-label") || "";
  const railTitle = kbdLabel(railBtn.title, clientMac);
  let toolBack: HTMLButtonElement | undefined;
  type InspectorTab = "steps" | "files";
  let inspectorTab: InspectorTab = "steps";
  let inspectorOwner: HTMLButtonElement = panelBtn;
  const inspectorButtons = new Map<InspectorTab, HTMLButtonElement>();
  const inspectorViews = new Map<InspectorTab, HTMLElement>();
  let inspectorHeading: HTMLElement;
  if (opts.claudeLayout) {
    railBtn.classList.add("edge-button");
    railBtn.setAttribute("aria-controls", "rail");
    railBtn.insertAdjacentHTML("beforeend", `<svg class="chats-icon" viewBox="0 0 20 20" aria-hidden="true">${ICONS.talk}</svg>`);
    panelBtn.classList.add("edge-button");
    const tools = document.createElement("div");
    tools.className = "top-tools";
    q<HTMLElement>("#head").prepend(railBtn);
    toolBack = document.createElement("button");
    toolBack.type = "button";
    toolBack.className = "edge-button tool-back";
    toolBack.hidden = true;
    toolBack.setAttribute("aria-label", uiText("window.tool_back"));
    toolBack.title = uiText("window.tool_back");
    toolBack.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M15 10H5m0 0 4-4m-4 4 4 4"/></svg>';
    toolBack.addEventListener("click", async () => {
      const screen = S.view;
      const destination = returnFromToolScreen;
      await show(destination, { quiet: true });
      if (S.view === destination) tools.querySelector<HTMLButtonElement>(`[data-view="${screen}"]`)?.focus({ preventScroll: true });
    });
    railBtn.after(toolBack);
    for (const link of TOP_LINKS) tools.append(railButton(link.id, link.label, link.key));
    tools.append(panelBtn);
    q<HTMLElement>("#head").append(tools);
    inspectorButtons.set("steps", panelBtn);
    inspectorButtons.set("files", tools.querySelector<HTMLButtonElement>('[data-view="files"]')!);
    for (const button of inspectorButtons.values()) button.setAttribute("aria-controls", "panel");
    const header = document.createElement("div");
    header.className = "inspector-head";
    inspectorHeading = document.createElement("h2");
    const close = document.createElement("button");
    close.type = "button";
    close.className = "turns-close edge-button";
    close.setAttribute("aria-label", uiText("turn_activity.close_panel"));
    close.title = uiText("turn_activity.close_panel");
    close.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5.5 5.5 9 9M14.5 5.5l-9 9" /></svg>';
    close.addEventListener("click", closeInspector);
    header.append(inspectorHeading, close);
    panelBox.replaceChildren(header);
    for (const tab of inspectorButtons.keys()) {
      const body = document.createElement("section");
      body.className = `inspector-body inspector-${tab}`;
      inspectorViews.set(tab, body);
      panelBox.append(body);
    }
    turnActivity.mountSide(inspectorViews.get("steps")!);
  }
  // Подсказки кнопок из index.html написаны с Ctrl+ — на Mac переписываем на ⌘.
  for (const b of [railBtn, panelBtn, roomAdd]) b.title = kbdLabel(b.title, clientMac);
  function readFlag(key: string): boolean {
    try {
      return localStorage.getItem(key) === "1";
    } catch {
      return false;
    }
  }
  // Движение — ТОЛЬКО когда рычаг дёрнул человек. Восстановление из памяти при запуске
  // и смена вкладки обязаны быть мгновенными: владелец просил панели плавные, а вкладки
  // быстрые, и это разные требования.
  function syncInert() {
    const overlay = opts.claudeLayout === true && S.view === "talk"
      && !app.classList.contains("panel-collapsed") && matchMedia("(max-width:1180px)").matches;
    const mobile = mobileWindow();
    if (opts.claudeLayout && !mobile) app.classList.remove("narrow-navigation");
    const navigation = mobile && app.classList.contains("narrow-navigation");
    if (opts.claudeLayout) {
      railBtn.title = mobile ? uiText("shell.chats") : railTitle;
      railBtn.setAttribute("aria-label", mobile ? uiText("shell.chats") : railLabel);
      railBtn.setAttribute("aria-pressed", String(mobile ? navigation : !app.classList.contains("rail-collapsed")));
      if (mobile) railBtn.setAttribute("aria-expanded", String(navigation));
      else railBtn.removeAttribute("aria-expanded");
    }
    railBox.inert = overlay || (mobile ? !navigation : app.classList.contains("rail-collapsed"));
    panelBox.inert = app.classList.contains("panel-collapsed");
    view.inert = overlay || navigation;
    composer.inert = overlay || navigation;
  }
  function setMobileNavigation(open: boolean, focus = false) {
    app.classList.toggle("narrow-navigation", open);
    syncInert();
    if (!focus) return;
    if (open) (railBox.querySelector<HTMLButtonElement>('.room-select[aria-current="true"]') || roomAdd).focus({ preventScroll: true });
    else railBtn.focus({ preventScroll: true });
  }
  function setCollapsed(which: "rail" | "panel", on: boolean, animate = false) {
    app.classList.toggle("no-anim", !animate);
    if (animate) {
      // Класс вернётся сам, когда ход закончится; таймер — страховка на случай, когда
      // transitionend не придёт (панель уже была в этом положении).
      const done = () => app.classList.add("no-anim");
      app.addEventListener("transitionend", function once(e: TransitionEvent) {
        if (e.propertyName !== "--rail-track" && e.propertyName !== "--panel-track") return;
        app.removeEventListener("transitionend", once);
        done();
      });
      window.setTimeout(done, 600);
    }
    app.classList.toggle(which + "-collapsed", on);
    try {
      // A transient sheet on a small screen should not replace the dock preference.
      if (!(which === "panel" && opts.claudeLayout && panelOverlay.matches))
        localStorage.setItem("frame." + which, on ? "1" : "0");
    } catch {
      // без хранилища панели просто не запомнятся
    }
    (which === "rail" ? railBtn : panelBtn).setAttribute("aria-pressed", String(!on));
    if (which === "panel" && opts.claudeLayout) syncInspector();
    syncInert();
  }
  function syncInspector() {
    const open = S.view === "talk" && !app.classList.contains("panel-collapsed");
    for (const [tab, button] of inspectorButtons) {
      if (tab !== "steps" && S.view !== "talk") button.removeAttribute("aria-pressed");
      else button.setAttribute("aria-pressed", String(open && tab === inspectorTab));
      inspectorViews.get(tab)!.hidden = tab !== inspectorTab;
    }
    const button = inspectorButtons.get(inspectorTab)!;
    inspectorHeading.textContent = inspectorTab === "steps" ? uiText("ui.ui.kit.steps.b517109e50") : button.getAttribute("aria-label");
    turnActivity.inspectWorkers(open && inspectorTab === "steps");
    if (!open || inspectorTab === "steps") return;
    const body = inspectorViews.get(inspectorTab)!;
    const key = [cfg.base, cfg.key, cfg.agent].join("\n");
    if (body.dataset.scope === key) return;
    body.dataset.scope = key;
    const root = document.createElement("div");
    body.replaceChildren(root);
    void safeRender(root, () => files.renderSide(root));
  }
  function openInspector(tab: InspectorTab, toggle = true) {
    if (mobileWindow()) setMobileNavigation(false);
    if (toggle && inspectorTab === tab && !app.classList.contains("panel-collapsed")) {
      closeInspector();
      return;
    }
    const changed = inspectorTab !== tab;
    inspectorTab = tab;
    inspectorOwner = inspectorButtons.get(tab)!;
    if (changed) panelBox.scrollTop = 0;
    setCollapsed("panel", false, true);
    if (matchMedia("(max-width:1180px)").matches) {
      panelBox.tabIndex = -1;
      panelBox.focus({ preventScroll: true });
    }
  }
  function closeInspector() {
    setCollapsed("panel", true, true);
    inspectorOwner.focus({ preventScroll: true });
  }
  setCollapsed("rail", readFlag("frame.rail"));
  setCollapsed("panel", readFlag("frame.panel") || (opts.claudeLayout === true && matchMedia("(max-width:1180px)").matches));
  const syncPanelMode = () => {
    if (!opts.claudeLayout) return;
    const hadFocus = panelBox.contains(document.activeElement);
    setCollapsed("panel", panelOverlay.matches || readFlag("frame.panel"));
    if (hadFocus && app.classList.contains("panel-collapsed")) inspectorOwner.focus({preventScroll:true});
  };
  panelOverlay.addEventListener("change", syncPanelMode);
  const disposeWidths = mountPanelWidths(app);
  const appearanceChanged = () => scroll.preserve(() => {
    look.apply(look.load());
    scroll.restoreZoom();
    for (const side of ["rail","panel"] as const) {
      const collapsed = side === "panel" && opts.claudeLayout && panelOverlay.matches
        ? app.classList.contains("panel-collapsed") : readFlag("frame."+side);
      app.classList.toggle(side+"-collapsed",collapsed);
      (side === "rail" ? railBtn : panelBtn).setAttribute("aria-pressed",String(!collapsed));
    }
    if (opts.claudeLayout) syncInspector();
    syncInert();
    window.dispatchEvent(new Event("resize"));
  });
  const colorScheme=matchMedia("(prefers-color-scheme: dark)");
  window.addEventListener("helene:appearance",appearanceChanged);
  window.addEventListener("resize",syncInert);
  colorScheme.addEventListener("change",appearanceChanged);
  window.addEventListener("pagehide", (event: PageTransitionEvent) => {
    if (!event.persisted) { disposeWidths(); panelOverlay.removeEventListener("change",syncPanelMode); disposeMedia(); disposeTextMenu(); disposeSelects(); window.removeEventListener("helene:appearance",appearanceChanged); window.removeEventListener("resize",syncInert); colorScheme.removeEventListener("change",appearanceChanged); }
  });
  function togglePanel(which: "rail" | "panel") {
    if (which === "rail" && mobileWindow()) {
      if (S.view === "talk" && !app.classList.contains("panel-collapsed")) setCollapsed("panel", true);
      setMobileNavigation(!app.classList.contains("narrow-navigation"), true);
      return;
    }
    if(!opts.claudeLayout && which==='rail' && matchMedia('(max-width:760px)').matches){
      const open=app.classList.toggle('narrow-navigation');
      if(open){app.classList.remove('narrow-activity');panelBtn.setAttribute('aria-pressed','false');}
      railBtn.setAttribute('aria-pressed',String(open));return;
    }
    if(!opts.claudeLayout && which==='panel' && matchMedia('(max-width:760px)').matches){
      const open=app.classList.toggle('narrow-activity');
      app.classList.remove('narrow-navigation');
      railBtn.setAttribute('aria-pressed','false');
      panelBtn.setAttribute('aria-pressed',String(open));
      if(open){panelBox.tabIndex=-1;panelBox.focus({preventScroll:true});}
      return;
    }
    const opening = app.classList.contains(which + "-collapsed");
    setCollapsed(which, !opening, true);
    // Focus without scrolling the history or changing the draft/selection.
    if (opts.claudeLayout && which === "panel" && opening && matchMedia("(max-width:1180px)").matches) {
      panelBox.tabIndex = -1;
      panelBox.focus({ preventScroll: true });
    } else if (S.view === "talk") say.focus({ preventScroll: true });
  }
  railBtn.addEventListener("click", () => togglePanel("rail"));
  if (!opts.claudeLayout) railBox.addEventListener('click',e=>{if((e.target as Element).closest('button'))app.classList.remove('narrow-navigation');});
  document.addEventListener('keydown',event=>{
    if(event.key!=='Escape')return;
    if(opts.claudeLayout && S.view==='talk' && matchMedia('(max-width:1180px)').matches && !app.classList.contains('panel-collapsed')){
      closeInspector();event.preventDefault();
    }else if(app.classList.contains('narrow-activity')){
      app.classList.remove('narrow-activity');panelBtn.setAttribute('aria-pressed','false');panelBtn.focus();event.preventDefault();
    }else if(app.classList.contains('narrow-navigation')){
      if (mobileWindow()) setMobileNavigation(false, true);
      else { app.classList.remove('narrow-navigation');railBtn.setAttribute('aria-pressed','false');railBtn.focus(); }
      event.preventDefault();
    }
  });
  document.addEventListener('click',event=>{
    const target=event.target as Element;
    if(app.classList.contains('narrow-activity') && !target.closest('#panel,#toggle-panel')){
      app.classList.remove('narrow-activity');panelBtn.setAttribute('aria-pressed','false');
    }
    if(app.classList.contains('narrow-navigation') && !target.closest('#rail,#toggle-rail')){
      if (mobileWindow()) setMobileNavigation(false);
      else { app.classList.remove('narrow-navigation');railBtn.setAttribute('aria-pressed','false'); }
    }
  });
  panelBtn.addEventListener("click", () => opts.claudeLayout ? openInspector("steps") : togglePanel("panel"));
  addEventListener("frame-live-action", (event) => {
    const button = document.querySelector("[data-live-runs]");
    if (button) button.textContent = uiText("ui.ui.kit.window.main.cb7ef50958", {p0: String((event as CustomEvent<string>).detail)});
  });
  addEventListener("frame-live-runs", async () => {
    if(S.view!=='talk')await show('talk');
    if (opts.claudeLayout) {
      turnActivity.showActive();
      openInspector("steps", false);
      return;
    }
    setCollapsed("panel", false, true);
    if(!opts.claudeLayout && matchMedia('(max-width:760px)').matches){app.classList.add('narrow-activity');panelBtn.setAttribute('aria-pressed','true');}
    void panel.revealLiveRun();
  });

  document.addEventListener("keydown", (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey) return;
    if (e.shiftKey) return;
    if (e.code === "KeyB") {
      e.preventDefault();
      railBtn.click();
    } else if (e.code === "KeyJ") {
      e.preventDefault();
      // Панель живёт только на «Чате». `click()` на скрытой кнопке срабатывает, и без
      // этой строки Ctrl+J на любой другой вкладке молча переворачивал состояние,
      // которого не видно, и запоминал его.
      if (S.view !== "talk") return;
      panelBtn.click();
    } else if (e.code === "KeyN") {
      e.preventDefault();
      void newRoom();
    } else if (e.code === "Comma") {
      e.preventDefault();
      void show("settings");
    } else if (e.code === "Digit9") {
      // Подвал полки: раздел «Что поручить». Ctrl+1…8 остаются за SECTIONS —
      // это мышечная память, её не двигают.
      e.preventDefault();
      void show("learn");
    } else if (/^Digit[1-8]$/.test(e.code)) {
      const s = SECTIONS[Number(e.code.slice(5)) - 1];
      if (s) {
        e.preventDefault();
        if (opts.claudeLayout && S.view === "talk" && s.id === "files") openInspector(s.id);
        else void show(s.id);
      }
    }
  });

  function syncRail() {
    for (const b of document.querySelectorAll<HTMLButtonElement>(".rail-item,.settings-system-link")) {
      b.setAttribute("aria-current", b.dataset.view === S.view ? "page" : "false");
    }
  }

  const views: Record<View, { render: (root: HTMLElement) => Promise<void> }> = {
    now,
    talk,
    plans,
    wakes,
    frame: { render: (root: HTMLElement) => frame.render(root, opts.claudeLayout ? S.room : undefined) },
    skills: { render: (root: HTMLElement) => files.render(root, { tree: true, skills: true }) },
    files: { render: (root: HTMLElement) => files.render(root, { tree: opts.claudeLayout === true }) },
    journal,
    anatomy,
    learn,
    // Экран настроек — общий каркас плюс ИЗДАНИЕ. Карточки местного агента
    // приносит `agentEdition`: они читают и пишут helene.json рядом с окном и
    // спрашивают харнесс на этой же машине. У Praxis здесь стоит своё издание.
    settings: { render: async (root: HTMLElement) => {
      await settings.render(root, opts.settingsEdition);
      if (!opts.claudeLayout) return;
      const nav = root.querySelector<HTMLElement>(".settings-nav");
      if (!nav || nav.querySelector(".settings-system-links")) return;
      const box = document.createElement("details");
      box.className = "settings-system-links";
      const title = document.createElement("summary");
      title.className = "settings-nav-heading";
      title.textContent = uiText("turn_activity.system_sections");
      box.append(title);
      const links: Array<[View, string]> = [
        ["anatomy", uiText("ui.ui.kit.window.main.6da215b1bd")],
        ["wakes", uiText("ui.ui.kit.window.main.9643f15ecb")],
        ["journal", uiText("ui.ui.kit.window.main.97c459a6bb")],
        ["learn", uiText("ui.ui.kit.window.main.d76df572cb")],
        ["now", uiText("ui.ui.kit.window.main.460b59b99f")],
      ];
      for (const [view, label] of links) {
        const link = document.createElement("button");
        link.type = "button";
        link.className = "settings-system-link";
        link.dataset.view = view;
        link.textContent = label;
        link.addEventListener("click", () => void show(view));
        box.append(link);
      }
      nav.append(box);
    } },
  };

  // Диктору говорим отдельной строкой: aria-live на #view зачитывал бы весь чат
  // заново каждые полторы секунды.
  const liveRegion = q<HTMLElement>("#live");
  function announce(text: string) {
    liveRegion.textContent = text;
  }

  // Два конкурирующих show() (клик по полке во время незавершённого чтения)
  // писали в один #view; поколение отсекает опоздавшего.
  let showSeq = 0;

  /**
   * @param quiet — «обнови содержимое», а не «покажи другой раздел»: без
   *   промежуточного «читаю…» и с сохранением прокрутки.
   */
  // ⚠ 17.09. РАЗДЕЛ — ЖИВОЙ УЗЕЛ, А НЕ ПЕРЕРИСОВАННАЯ СТРОКА.
  //
  // Раньше `show()` синхронно выжигал #view словом «читаю…» ДО всякой сети, а `.empty`
  // схлопывает страницу в одно центрированное слово и разворачивает обратно. Это и был
  // «рывок»: на каждый щелчок по вкладке окно схлопывалось и распрямлялось, даже когда
  // содержимое уже было прочитано секунду назад.
  //
  // Теперь у каждого раздела свой узел: он отсоединяется и возвращается целым, вместе со
  // своей прокруткой. Картинка встаёт в том же кадре, что и щелчок; перечитывание идёт
  // фоном и подменяет содержимое молча.
  const pages = new Map<View, HTMLElement>();
  const scrolls = new Map<View, { top: number; pinned: boolean }>();

  function pageFor(id: View): HTMLElement {
    let page = pages.get(id);
    if (!page) {
      page = document.createElement("div");
      page.className = "page";
      page.dataset.page = id;
      if (id === "settings") {
        const changed = () => {
          page!.dataset.settingsDirty = "1";
          page!.dataset.settingsRevision = String(Number(page!.dataset.settingsRevision || 0) + 1);
        };
        page.addEventListener("input", changed);
        page.addEventListener("change", changed);
        page.addEventListener("click", (event) => {
          if ((event.target as HTMLElement).closest('[role="radio"], [role="switch"]')) changed();
        });
      }
      pages.set(id, page);
    }
    return page;
  }

  /** Держит ли страница несохранённый ввод владельца. */
  function isDirty(page: HTMLElement): boolean {
    if (page.dataset.settingsDirty === "1") return true;
    const active = document.activeElement;
    if (active instanceof HTMLElement && page.contains(active)
        && (active.isContentEditable || active.matches("input, textarea, select"))) {
      return true;
    }
    return [...page.querySelectorAll<HTMLTextAreaElement>("textarea")]
      .some((t) => t.value !== t.defaultValue);
  }

  function dropPage(id: View) {
    pages.delete(id);
    scrolls.delete(id);
  }

  /**
   * Где раздел открывается, если владелец в нём ещё не листал.
   *
   * ⚠ ЖИВОЙ СЛУЧАЙ 17.09. Переписка открывалась НАЧАЛОМ архива — сообщением
   * девятидневной давности, — и до сегодняшней реплики надо было крутить колесо
   * полминуты. `talk` в конце своего рендера честно просил конец, но просил у
   * своего узла, а прокручивается общий `#view`, и каркас следом ставил 0.
   * Лента живёт последней репликой: у неё дом — низ, у остальных — верх.
   */
  function homeScroll(id: View): number {
    const saved = scrolls.get(id);
    if (saved !== undefined) return id === "talk" && saved.pinned ? view.scrollHeight : saved.top;
    return id === "talk" ? view.scrollHeight : 0;
  }

  async function show(id: View, opts: { quiet?: boolean; openAgents?: boolean } = {}) {
    // Раздела с таким именем может не быть: сюда ведут и строки из состояния харнесса, и
    // разметка. Раньше это кончалось пустым экраном с «Не получилось» и `reading 'render'`
    // в подробностях — сообщением, по которому владельцу нечего понять. Лучше показать
    // «Сейчас» и назвать промах вслух.
    if (!views[id]) {
      toast(uiText("ui.ui.kit.window.main.8399c356b4", {p0: String(id)}));
      id = "now";
    }
    const gen = ++showSeq;
    const from = S.view;
    if (toolScreen(id) && !toolScreen(from)) returnFromToolScreen = from;
    if (from === "now" && id !== "now") now.dispose();
    // Plans owns mounted-only polling and in-flight detail reads. Its cached
    // page survives navigation, its network/listeners must not survive it.
    if (from === "plans" && id !== "plans") plans.dispose();
    if (from === 'talk' && id !== 'talk') {
      talk.leaveRoom();
      if (app.classList.contains("claude-layout")) turnActivity.pause();
      else panel.dispose();
    }
    // Прокрутку помним, только если в #view правда лежит узел ТОГО раздела: в него умеет
    // писать напрямую ветка отказа загрузки комнат, и чужая прокрутка уехала бы в память.
    if (from !== id && pages.get(from)?.parentNode === viewInner) {
      scrolls.set(from, { top: view.scrollTop, pinned: scroll.view()?.pinned ?? false });
    }
    S.view = id;
    if (from !== id || !opts.quiet) {
      app.classList.remove("narrow-navigation", "narrow-activity");
      if (!app.classList.contains("claude-layout") && matchMedia("(max-width:760px)").matches) {
        railBtn.setAttribute("aria-pressed", "false");
        panelBtn.setAttribute("aria-pressed", "false");
      }
    }
    syncRail();
    if (toolBack) {
      railBtn.hidden = toolScreen(id);
      toolBack.hidden = !toolScreen(id);
    }
    const section = VIEW_SECTIONS.find((s) => s.id === id);
    headKicker.textContent = section ? section.kicker : "";
    if (id !== "talk") {
      headTitle.textContent = section?.label ?? "";
      headTitle.classList.remove("hand");
    }
    const talking = id === "talk";
    composer.hidden = !talking;
    panelBox.hidden = !talking;
    app.classList.toggle("with-panel", talking);
    panelBtn.hidden = !talking;
    if (app.classList.contains("claude-layout")) syncInspector();
    syncInert();
    const page = pageFor(id);
    const blank = !page.firstChild;
    const resetMobileSettings = () => {
      if (id === "settings" && from !== id && !isDirty(page)) {
        page.querySelector<HTMLElement>(".settings")?.dispatchEvent(new CustomEvent("settings-mobile-root"));
      }
    };
    // Читающий конец ленты не должен уезжать от новой реплики. Меряем ДО подмены
    // содержимого: после неё высота уже другая, и «был ли внизу» не спросить.
    // 03.12: порог 80 px на разделе, который выше окна на 20–79 px, считал «в конце»
    // даже с самого верха — и каждое фоновое обновление уводило раздел вниз.
    const wasAtEnd = view.scrollHeight - view.scrollTop - view.clientHeight < 8;
    // Смена вкладки — мгновенная: движение владелец просил у панелей, а не здесь.
    app.classList.add("no-anim");
    const mounting = viewInner.firstChild !== page;
    if (mounting) viewInner.replaceChildren(page);
    // The section the window shows, for CSS (interface-refresh.css #head). A :has() over the
    // feed asked the same question and re-styled #main on every DOM change (2.8.7).
    if (mainBox && mainBox.dataset.view !== id) mainBox.dataset.view = id;
    // Focus on entry, before asynchronous history arrives. Polling/reconnect
    // must not take focus back from a selection, menu or another input.
    if (talking && mounting && !opts.quiet) {
      syncComposer();
      if (!say.disabled) say.focus({ preventScroll: true });
    }
    // Лента чата липнет к низу и масштабируется; её узел масштаба ставит сама talk.render.
    if (!talking) scroll.sectionShown(false, null);
    else scroll.sectionShown(true, page.querySelector<HTMLElement>(".talk-zoom"));
    if (blank && !(talking && app.classList.contains("claude-layout"))) page.classList.add("page-in");
    // Re-selecting a section (including reconnect) is a refresh, not navigation.
    // Restore through the physics owner: DOM scroll events arrive too late to
    // prevent an old follow/animation target from overwriting the saved position.
    if (mounting) {
      const scroller = scroll.view();
      if (scroller) scroller.scrollTo(homeScroll(id), false);
      else view.scrollTop = homeScroll(id);
    }
    // Начатую правку фоновое перечитывание не сносит: у «Файлов» это открытый редактор,
    // у «Настроек» — заполненная форма. Раньше их стирало молча, через полсекунды после
    // того, как владелец увидел свой текст на месте.
    dispatchEvent(new CustomEvent("frame-section", { detail: id }));
    resetMobileSettings();
    if (!blank && isDirty(page)) {
      announce(section?.label ?? "");
      return;
    }
    try {
      // Deliver the intent before any async read: Now owns it for this mount,
      // including refreshes that supersede its first render, and retires it on leave.
      if (id === 'now') await now.render(page, {openAgents: opts.openAgents});
      else await views[id].render(page);
      if (gen !== showSeq) return;
      if (id === "settings") {
        dispatchEvent(new CustomEvent("frame-section", { detail: id }));
        resetMobileSettings();
      }
      // Chat physics owns the bottom/anchor while rendering. The owner may also
      // have scrolled during await: a measurement from before it is obsolete.
      if (!talking && mounting && !opts.quiet) scroll.view()?.scrollTo(homeScroll(id), false);
      else if (!talking && opts.quiet && !blank && !mounting && wasAtEnd) scroll.view()?.scrollTo(view.scrollHeight, false);
      announce(section?.label ?? "");
    } catch (e) {
      if (gen !== showSeq) return;
      page.innerHTML = failHTML(e);
      bindFail(page, () => void show(id));
      announce(humanError(e).text);
    } finally {
      page.classList.remove("page-in");
    }
  }

  // ---------------------------------------------------------------- комнаты

  let roomPicked = false;
  //: Ключ комнаты, чьё имя правят прямо сейчас. Пока он занят, список не
  //: перерисовывается: `replaceChildren` вынес бы поле правки вместе со строкой,
  //: а удалённый из DOM input НЕ шлёт blur — правка пропадала бы молча. Список
  //: перерисовывают события хода (`loadRooms` на каждый run), так что попасть под
  //: это можно было просто медленно печатая.
  let renaming = "";
  function selectRoom(room: Room) {
    if (mobileWindow()) setMobileNavigation(false);
    roomPicked = true;
    if (room.key === S.room) {
      void show("talk", { quiet: true });
      return;
    }
    talk.leaveRoom();
    S.room = room.key;
    S.roomName = room.name;
    void syncRoom(true);
    renderRooms();
    // ⚠ Единственное место, где сохранённый узел соврал бы: комната сменилась, а в «Чате»
    // на кадр осталась бы чужая переписка. Узел и прокрутку выбрасываем.
    dropPage("talk");
    void show("talk");
  }

  function roomButton(room: Room): HTMLElement {
    const b = document.createElement("div");
    b.className = "room" + (room.stub ? " stub" : "");
    b.dataset.key = room.key;
    b.setAttribute("aria-current", String(room.key === S.room));
    // Имя агента над его комнатой — его почерком; остальные — гротеском.
    const hand = room.key === WINDOW_ROOM;
    const select = document.createElement("button");
    select.type = "button";
    select.className = "room-select";
    select.setAttribute("aria-label", room.name);
    select.title = room.name;
    const initial = Array.from(room.name.trim()).slice(0, 2).join("").toUpperCase() || "?";
    select.innerHTML =
      `<span class="dot ${room.live ? "live" : ""}"></span>` +
      `<span class="room-initial" aria-hidden="true">${esc(initial)}</span>` +
      `<span class="room-name${hand ? " hand" : ""}" title="${esc(room.name)}">${esc(room.name)}</span>` +
      (room.count && !hand ? `<span class="room-count">${room.count}</span>` : "");
    b.append(select);
    if (room.kind === "window" && room.key !== WINDOW_ROOM) {
      const more = document.createElement("button");
      more.type = "button";
      more.className = "icon-btn room-more";
      more.setAttribute("aria-label", uiText("ui.ui.kit.window.main.536378f272"));
      more.innerHTML = '<svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="5" cy="10" r="1.3"/><circle cx="10" cy="10" r="1.3"/><circle cx="15" cy="10" r="1.3"/></svg>';
      more.addEventListener("click", (e) => {
        e.stopPropagation();
        openMenu(room, more.getBoundingClientRect());
      });
      b.append(more);
      b.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        openMenu(room, new DOMRect(e.clientX, e.clientY, 0, 0));
      });
    }
    select.addEventListener("click", () => selectRoom(room));
    return b;
  }

  let roomsError = "";
  function renderRooms() {
    if (renaming) return;
    const nodes: HTMLElement[] = [];
    let group = "";
    for (const room of S.rooms) {
      if (room.kind !== "window" && group !== room.kind) {
        group = room.kind;
        const label = document.createElement("div");
        label.className = "rooms-group";
        label.textContent = room.kind==="matrix" ? "Matrix" : "Telegram";
        nodes.push(label);
      }
      nodes.push(roomButton(room));
    }
    if (roomsError) {
      const error = document.createElement("div");
      error.className = "rooms-group";
      error.setAttribute("role", "status");
      error.textContent = roomsError;
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "room";
      retry.textContent = uiText("ui.ui.kit.window.main.fd9d2354e5");
      retry.addEventListener("click", () => void loadRooms());
      nodes.push(error, retry);
    }
    roomsBox.replaceChildren(...nodes);
    roomAdd.hidden = false;
  }

  let roomsReading: { identity: string; promise: Promise<void> } | null = null;
  let lastRoomsAttempt = 0;
  function loadRooms(): Promise<void> {
    const identity = cfg.base + "\n" + cfg.key;
    if (roomsReading?.identity === identity) return roomsReading.promise;
    lastRoomsAttempt = Date.now();
    const flight = { identity, promise: Promise.resolve() };
    flight.promise = readRooms(identity).finally(() => {
      if (roomsReading === flight) roomsReading = null;
    });
    roomsReading = flight;
    return flight.promise;
  }
  async function readRooms(identity: string) {
    const before = S.rooms.find((r) => r.key === S.room);
    const { runs, chats, chatsError } = await fetchRooms();
    if (identity !== cfg.base + "\n" + cfg.key) return;
    const previousRuns = S.runs;
    S.runs = runs;
    if (opts.claudeLayout && S.view === "talk") turnActivity.sync();
    now.runsChanged(previousRuns);
    roomsError = chatsError || "";
    if (chats === undefined && S.rooms.length) {
      renderRooms();
      return; // A failed catalog cannot erase known chats.
    }
    S.rooms = buildRooms(runs, chats);
    plans.roomsChanged();
    // Чужой харнесс (Praxis): комната окна у неё пуста — чат открывается
    // на самой свежей комнате, пока владелец не выбрал сам.
    if (foreignHarness() && !roomPicked && S.room === WINDOW_ROOM) {
      const fresh = S.rooms.find((r) => r.kind === "telegram" && r.count > 0) ?? S.rooms.find((r) => r.kind === "telegram");
      if (fresh) {
        S.room = fresh.key;
        S.roomName = fresh.name;
      }
    }
    const current = S.rooms.find((r) => r.key === S.room);
    if (current) S.roomName = current.name;
    else if (S.room !== WINDOW_ROOM) {
      // Комнату убрали (другое окно, харнесс) — возвращаемся в основную.
      S.room = WINDOW_ROOM;
      S.roomName = S.agent;
    }
    renderRooms();
    const after = S.rooms.find((r) => r.key === S.room);
    if (before && after && before.key === after.key
        && (before.count !== after.count || before.mtime !== after.mtime
          || before.archiveStamp !== after.archiveStamp)) {
      talk.onArchiveEvent();
    }
  }

  async function newRoom() {
    try {
      const room = await createRoom(uiText("ui.ui.kit.window.main.c44ad59fc3"));
      S.rooms.splice(S.rooms.findIndex((r) => r.kind === "telegram") < 0 ? S.rooms.length : S.rooms.findIndex((r) => r.kind === "telegram"), 0, room);
      // Новая комната сразу первой среди чатов окна, после основной.
      const i = S.rooms.indexOf(room);
      S.rooms.splice(i, 1);
      S.rooms.splice(1, 0, room);
      selectRoom(room);
      if (room.stub) {
        toast(uiText("ui.ui.kit.window.main.83822ae462"));
      }
      if (mobileWindow()) setMobileNavigation(true);
      startRename(room);
    } catch (e) {
      toast(uiText("ui.ui.kit.window.main.1796b31ce1") + humanError(e).text);
    }
  }
  roomAdd.addEventListener("click", () => void newRoom());

  /** Переименование на месте: поле вместо имени, Enter — сохранить, Esc — отмена. */
  function startRename(room: Room) {
    const b = roomsBox.querySelector<HTMLElement>(`.room[data-key="${CSS.escape(room.key)}"]`);
    const name = b?.querySelector<HTMLElement>(".room-name");
    if (!b || !name) return;
    renaming = room.key;
    const input = document.createElement("input");
    input.className = "field-input";
    input.value = room.name;
    input.style.height = "26px";
    input.style.flex = "1";
    input.style.minWidth = "0";
    input.style.padding = "0 8px";
    input.style.fontSize = "13px";
    name.replaceWith(input);
    input.focus();
    input.select();
    let done = false;
    const finish = async (save: boolean) => {
      if (done) return;
      done = true;
      const value = input.value.trim();
      if (save && value && value !== room.name) {
        try {
          await renameRoom(room, value);
          // Пока правили, список мог перечитаться: в S.rooms уже ДРУГОЙ объект с
          // тем же ключом, и без этой строки новое имя показалось бы только после
          // следующего чтения канала.
          const live = S.rooms.find((r) => r.key === room.key);
          if (live) live.name = room.name;
          if (S.room === room.key) S.roomName = room.name;
          // Заголовок и панель хода носят имя комнаты — перерисовать тихо.
          if (S.view === "talk" && S.room === room.key) void show("talk", { quiet: true });
        } catch (e) {
          toast(humanError(e).text);
        }
      }
      renaming = "";
      renderRooms();
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        void finish(true);
      } else if (e.key === "Escape") {
        e.preventDefault();
        void finish(false);
      }
      e.stopPropagation();
    });
    input.addEventListener("blur", () => void finish(true));
    input.addEventListener("click", (e) => e.stopPropagation());
  }

  function openMenu(room: Room, at: DOMRect) {
    menu.replaceChildren();
    const item = (text: string, cls: string, fn: () => void) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = cls;
      b.textContent = text;
      b.addEventListener("click", () => {
        closeMenu();
        fn();
      });
      menu.append(b);
    };
    item(uiText("ui.ui.kit.window.main.194306e208"), "", () => startRename(room));
    item(uiText("ui.ui.kit.window.main.5b1564c730"), "danger", () => void removeRoom(room));
    menu.hidden = false;
    const x = Math.min(at.left, innerWidth - menu.offsetWidth - 8);
    const y = Math.min(at.bottom + 4, innerHeight - menu.offsetHeight - 8);
    menu.style.left = x + "px";
    menu.style.top = y + "px";
    // ⚠ Закрывать меню НА ЛЮБОМ pointerdown нельзя, и это стоило самих пунктов.
    // Нажатие на «Переименовать» — тоже pointerdown: он всплывал до document,
    // меню пряталось (display:none), и к моменту отпускания кнопки под курсором
    // был уже другой элемент. Браузер шлёт click общему предку — то есть мимо
    // пункта, и его обработчик не звался НИКОГДА. Снаружи это выглядело как
    // «переименовать и удалить чат нельзя» (жалоба 15.09). Своё нажатие меню
    // пропускает; закрывает его пункт сам, отработав.
    setTimeout(() => document.addEventListener("pointerdown", closeMenuOnAway), 0);
    document.addEventListener("keydown", closeMenuOnEsc);
  }

  function closeMenu() {
    menu.hidden = true;
    document.removeEventListener("pointerdown", closeMenuOnAway);
    document.removeEventListener("keydown", closeMenuOnEsc);
  }
  function closeMenuOnAway(e: PointerEvent) {
    if (e.target instanceof Node && menu.contains(e.target)) return;
    closeMenu();
  }
  function closeMenuOnEsc(e: KeyboardEvent) {
    if (e.key === "Escape") closeMenu();
  }

  async function removeRoom(room: Room) {
    try {
      await deleteRoom(room);
      S.rooms = S.rooms.filter((r) => r.key !== room.key);
      if (S.room === room.key) {
        S.room = WINDOW_ROOM;
        S.roomName = S.agent;
        void show("talk");
      }
      renderRooms();
      toast(room.stub ? uiText("ui.ui.kit.window.main.98df934a13") : uiText("ui.ui.kit.window.main.4a9ae59241"));
    } catch (e) {
      toast(humanError(e).text);
    }
  }

  // ---------------------------------------------------------------- состояние

  /**
   * Перезапуск честно: если агента держит служба Windows, оболочка своих детей не
   * поднимала, и перезапуск окна — нулевое действие.
   */
  async function restartHarness(scope = 'engine') {
    if (scope==='application' || scope==='window' || cfg.needs_local_setup) {
      await shell("restart_self", {full:scope==='application'}).catch((e) => toast(humanError(e).text));
      return;
    }
    await controlEngine("restart");
  }

  /**
   * Чужой харнесс (Praxis): сердцебиения Hélène нет, и канал честно
   * отвечает «Не запущен». Для окна это не тревога, а другой способ судить о
   * жизни: свежий вызов модели и идущие прогоны.
   */
  function foreignState(s: AgentState): { level: string; phrase: string } {
    const running = S.runs.find((r) => r.status === "running" && runIsRecent(r));
    if (running) return { level: "live", phrase: uiText("ui.ui.kit.window.main.533b75df32") + (running.chat_title ? ` · ${running.chat_title}` : "") };
    const at = s.brain?.last_call_at;
    if (!at) return { level: "warn", phrase: uiText("ui.ui.kit.window.main.b0bb72c7e7") };
    const ageMin = (Date.now() / 1000 - at) / 60;
    const age = fmtAge(at);
    const when = age === uiText("ui.ui.kit.window.main.556f1e91d5") ? age : uiText("ui.ui.kit.window.main.5993487c07", {p0: String(age)});
    if (ageMin < 15) return { level: "ok", phrase: uiText("ui.ui.kit.window.main.c1f3a6d603", {p0: String(when)}) };
    return { level: "warn", phrase: uiText("ui.ui.kit.window.main.66661d74a2", {p0: String(age)}) };
  }

  const previous = document.createElement("button");
  previous.type = "button";
  previous.className = "chip";
  previous.hidden = true;
  previous.textContent = uiText("room.previous");
  previous.title = uiText("room.previous_hint");
  document.querySelector("#head .head-copy")?.after(previous);
  previous.onclick = async () => {
    const identity=JSON.stringify([cfg.base,cfg.key,cfg.agent]);
    if (!LOCAL_AGENT || foreignHarness() || previous.hidden || previous.disabled) return;
    previous.disabled=true;
    try {
      const row = await post<{ok:boolean;note?:string}>("/api/previous-start",{});
      if(identity===JSON.stringify([cfg.base,cfg.key,cfg.agent])) toast(row.note || uiText("room.changed"));
    } catch { toast(uiText("room.unavailable")); }
    finally { previous.disabled=false; void refreshState(); }
  };
  function paintStatus(level: string, phrase: string, detail = "", action: AgentState['action'] = null) {
    statePill.dataset.level = level;
    if (stateText.textContent !== phrase) stateText.textContent = phrase;
    statePill.title = detail && detail !== phrase ? `${phrase}\n${detail}` : phrase;
    stateNotice = level === 'warn' || level === 'error' ? {level, phrase, action, detail} : null;
    stateAction.hidden = !action;
    stateAction.onclick = null;
    if (action) {
      stateAction.textContent = stateActionLabel(action);
      stateAction.onclick = () => {
        if (action.target === "settings") void show("settings");
        else if (action.target === "restart") void restartHarness();
      };
    }
  }
  retryMemory.onclick = async () => {
    const agent_id = ownerState?.agent_id;
    if (!agent_id || memoryNotice.hidden || retryMemory.disabled) return;
    retryMemory.disabled = true;
    try {
      const result = await shell<{ok: boolean}>('memory_upgrade_retry', {agent_id});
      if (agent_id !== ownerState?.agent_id) return;
      if (result?.ok === true) {
        memoryNotice.hidden = true;
        toast(uiText('memory.upgrade.queued'));
      } else toast(uiText('memory.upgrade.unconfirmed'));
    } catch { toast(uiText('memory.upgrade.unconfirmed')); }
    finally { retryMemory.disabled = false; void refreshOwner(); }
  };
  function renderState(s: AgentState | null, connected: boolean) {
    // A late failure loading the room list cannot revoke a successful state read.
    if (!s && !connected && channelAvailable) return;
    previous.hidden = true;
    usingReader = false;
    paintPulse(connected);
    const alarms = connected ? s?.alarms || [] : [];
    const readerErrors = alarms.filter(a => a.kind === 'reader_failed');
    // Reading the health log can itself fail while the process is starting.
    // This diagnostic is independent of whether we trust a runner heartbeat.
    paintAlarms(readerErrors);
    const owner = LOCAL_AGENT && ownerState?.supported ? ownerState : null;
    const upgrade = owner?.runner_alive && !owner.stopped && engineOperation?.action !== 'stop'
      ? owner.startup?.memory_upgrade : undefined;
    memoryNotice.hidden = !(upgrade?.state === 'failed' && owner?.startup?.state === 'ready' &&
      owner.agent_id && !engineOperation && electron?.presentation !== 'miniapp');
    if (upgrade?.state === 'running' && owner?.startup?.state === 'starting' &&
        Number.isInteger(upgrade.percent) && upgrade.percent >= 0 && upgrade.percent <= 100) {
      paintStatus('live', uiText('memory.upgrade.running', {percent: String(upgrade.percent)}));
      stateText.style.setProperty('--memory-progress', `${upgrade.percent}%`);
      statePill.classList.add('memory-progress');
      return;
    }
    statePill.classList.remove('memory-progress');
    stateText.style.removeProperty('--memory-progress');
    if (remoteWindow && connected && stopped()) {
      paintStatus('off', remoteStopping ? uiText('room.stopping') : remoteStopped === true
        ? uiText('ui.ui.kit.autonomy.a9d6e7647a') : uiText('ui.ui.kit.window.views.forge.panel.6f86cfc2f7'));
      return;
    }
    const words = engineWords(ownerState, engineOperation);
    if (words) {
      const level = ownerState?.startup?.state === 'unconfirmed' ? 'warn'
        : engineOperation || ownerState?.runner_alive ? 'live' : 'off';
      const restart = level === 'warn' && connected && !engineOperation && !ownerState?.stopped && s?.action?.target === 'restart';
      paintStatus(level, words, ownerState?.note, restart ? s.action : null);
      return;
    }
    if (owner?.runner_alive === false && owner.startup?.state === 'stopped') {
      paintStatus('error', uiText('status.not_running'), owner.note,
        connected && s?.action?.target === 'restart' ? s.action : null);
      return;
    }
    // Native status may itself be unavailable. No startup observation is not
    // proof of a dead process; preserve its diagnostic without offering restart.
    if (owner?.runner_alive === false && !owner.startup && owner.note) {
      paintStatus('warn', uiText('status.reader_failed'), owner.note);
      return;
    }
    if (engineFailure) {
      paintStatus('warn', engineFailure);
      return;
    }
    if (awaitingOwner || awaitingReadyRead) {
      paintStatus('off', uiText('shell.connecting'));
      return;
    }
    if (!connected) {
      paintStatus('off', awaitingFirstState ? uiText('shell.connecting') : uiText('ui.ui.kit.window.main.ed91894ac4'));
      return;
    }
    if (!s) return;
    if (owner?.startup?.state === 'ready' && (!s.runner?.alive || (owner.pid && s.runner.pid !== owner.pid))) {
      if (readerErrors.length) paintStatus('error', uiText('status.reader_failed'));
      else paintStatus('warn', uiText('ui.ui.kit.window.main.9fae3d4ae8'), owner.note);
      return;
    }
    if (foreignHarness() && !readerErrors.length) {
      const f = foreignState(s);
      paintStatus(f.level, f.phrase, uiText('ui.ui.kit.window.main.50aad3b112'));
      stateNotice = null; // Remote activity is an estimate, not an engine fault.
      return;
    }
    usingReader = true;
    previous.hidden = !(LOCAL_AGENT && !foreignHarness() && s.autonomy?.previous &&
      s.autonomy.paused && s.autonomy.available && s.autonomy.stopped===false);
    paintStatus(s.level, headerPhrase(s), '', s.action);
    if (stateNotice) stateNotice.fromReader = true;
    // Legacy silence heuristics aren't evidence that the inbox is stalled.
    paintAlarms(alarms.filter(a => a.kind !== 'long_silence' && a.kind !== 'deaf_with_debt'));
  }
  function paintAlarms(alarms: AgentState['alarms']) {
    alarmBox.hidden = !alarms.length;
    alarmBox.innerHTML = alarms.map((a) => `<span>⚠ ${esc(stateAlarmText(a))}</span>`).join(" · ");
  }

  let stateReading: object | null = null;
  let lastStateAttempt = 0;
  async function refreshState(afterReady = false) {
    if (stateReading && !afterReady) return;
    const read = stateReading = {};
    lastStateAttempt = Date.now();
    const started = lastStateAttempt;
    const identity = cfg.base + "\n" + cfg.key;
    try {
      const [s, panic] = await Promise.all([
        api<AgentState>("/api/state"),
        remoteWindow ? api<{stopped?:boolean | null}>("/api/panic").catch(() => null) : null,
      ]);
      if (stateReading !== read || identity !== cfg.base + "\n" + cfg.key) return;
      if (remoteWindow) remoteStopped = s.autonomy?.stopped === true || (panic?.stopped ?? null);
      awaitingReadyRead = false;
      awaitingFirstState = false;
      const wasBusy = !!S.agentState?.runner?.busy;
      S.agentState = s;
      stateReadStarted = started;
      channelAvailable = true;
      // Имя: снимок харнесса знает его лучше всех; без снимка (чужой харнесс)
      // имя даёт config.js страницы — иначе Праксис звалась бы «Агент».
      const named = s.anatomy === false && (cfg.agent || "").trim() ? (cfg.agent || "").trim() : s.agent;
      if (named) {
        s.agent = named;
        S.agent = named;
        // Комната окна — по имени агента: переименовали в настройках — сменилась
        // и она, в списке и в шапке, если открыта именно она.
        const win = S.rooms.find((r) => r.key === WINDOW_ROOM);
        if (win && win.name !== s.agent) {
          win.name = s.agent;
          if (S.room === WINDOW_ROOM) {
            S.roomName = s.agent;
            if (S.view === "talk") headTitle.textContent = s.agent;
          }
          renderRooms();
        }
      }
      // Связь берём настоящую: api() умеет уйти на HTTP-фолбэк при мёртвом сокете.
      reconcileEngine();
      renderState(s, channelAvailable);
      paintActivity();
      paintRailSign();
      const busy = foreignHarness()
        ? S.runs.some((r) => r.status === "running" && runIsRecent(r))
        : !!s.runner?.busy && !!s.runner?.alive;
      if (busy || wasBusy) {
        if (opts.claudeLayout) turnActivity.sync();
        else panel.tick(busy);
      }
      // Ход закончился при молчаливом WS: HTTP-поллинг видит busy→idle —
      // дёргаем ленту сами, иначе ответ ждёт ручного refresh (11.10).
      if (wasBusy && !busy) talk.onRunEvent("");
      now.tick();
    } catch {
      if (stateReading !== read || identity !== cfg.base + "\n" + cfg.key) return;
      awaitingReadyRead = false;
      awaitingFirstState = false;
      channelAvailable = false;
      if (remoteWindow) { remoteStopped = null; syncComposer(); }
      renderState(S.agentState, false);
      paintActivity();
    } finally {
      if (stateReading === read) stateReading = null;
    }
  }

  // Последняя строка расхода и время, когда её подтвердили. При обрыве связи
  // цифры не выдаём за текущие.
  let pulseHTML = "";
  let pulseStamp = "";
  let pulseLast = "";
  function paintPulse(connected: boolean) {
    if (!pulseHTML) {
      pulseBox.textContent = "";
      return;
    }
    pulseBox.classList.toggle("stale", !connected);
    pulseBox.innerHTML = connected ? pulseHTML : uiText("ui.ui.kit.window.main.d7cfd663e1", {p0: String(esc(pulseStamp)), p1: String(pulseHTML)});
  }

  async function refreshPulse() {
    try {
      const p = await api("/api/pulse");
      const l = p.last || {};
      if (!l.ts) {
        pulseHTML = "";
        pulseBox.textContent = "";
        return;
      }
      const total = (l.in || 0) + (l.cached || 0) + (l.cc || 0);
      const share = total && l.measured?.in != null && l.measured?.cache_read != null
        ? Math.round((100 * l.measured.cache_read) / total) : null;
      // The header identifies the model; detailed usage remains in the tooltip,
      // context disclosure and System. Keep the conversation visually primary.
      pulseHTML =
        uiText("ui.ui.kit.window.main.7048ed82c7", {p0: String(esc(l.model || "")), p1: String(l.err && l.ok !== true ? uiText("ui.ui.kit.window.main.0adb6d8dc1") : "")});
      pulseLast = (share == null ? uiText('usage.last.unknown', {at: String(fmtTs(l.ts))}) :
        uiText("ui.ui.kit.window.main.5793d3e71d", {p0: String(fmtTs(l.ts)), p1: String(share)})) +
        uiText("ui.ui.kit.window.main.473a8defb3", {p0: total || l.measured?.in != null ? String(fmtK(total)) : '—',
          p1: l.out || l.measured?.out != null ? String(fmtK(l.out || 0)) : '—'});
      pulseStamp = new Date().toLocaleTimeString(locale(), { hour: "2-digit", minute: "2-digit" });
      pulseBox.title = pulseLast;
      if (p.calls_day != null) {
        pulseBox.title = pulseLast + uiText("ui.ui.kit.window.main.500e95b10d", {p0: String(p.calls_day)}) +
          (p.cache_day != null ? uiText("ui.ui.kit.window.main.69dce3c3dd", {p0: String(p.cache_day)}) : "") +
          (p.cache_now != null ? uiText("ui.ui.kit.window.main.571b495c72", {p0: String(p.cache_now)}) : "");
      }
      paintPulse(S.connected);
    } catch {
      paintPulse(false);
    }
  }

  // ---------------------------------------------------------------- композер

  // Черновик переживает падение канала и закрытие окна.
  const draftKey = (room: string) => "frame.draft." + room;
  function saveDraft(room: string, text: string) {
    try {
      if (text) localStorage.setItem(draftKey(room), text);
      else localStorage.removeItem(draftKey(room));
    } catch {
      // без хранилища черновик живёт до перезапуска
    }
  }
  function readDraft(room: string): string {
    try {
      return localStorage.getItem(draftKey(room)) || "";
    } catch {
      return "";
    }
  }
  function autoGrow() {
    say.style.height = "auto";
    say.style.overflowY = "hidden";
    const height = say.scrollHeight;
    composerBox.classList.toggle("multiline", height > 34);
    // Fractional line boxes at Windows scaling must not create an empty scrollbar.
    say.style.height = Math.min(height + 1, 180) + "px";
    say.style.overflowY = height > 180 ? "auto" : "hidden";
  }

  function syncComposerNote() {
    composerNote.textContent = [...S.pending].reverse().find(p => p.room === S.room)?.note || "";
  }
  addEventListener("frame-pending", () => { syncComposerNote(); paintActivity(); });
  let composerRoom = "";
  function syncComposer() {
    const room = S.rooms.find((r) => r.key === S.room);
    composerTarget.textContent = isWindowRoom(S.room) ? "" : uiText("ui.ui.kit.window.main.5a6cd515aa", {p0: String(S.roomName)});
    say.placeholder = room?.stub ? uiText("ui.ui.kit.window.main.577c3d895b") : isWindowRoom(S.room) ? uiText("ui.ui.kit.window.main.2834f2a6ac") : uiText("ui.ui.kit.window.main.15b5779ec1", {p0: String(S.roomName)});
    const readOnly = S.room.startsWith("mx-");
    if (readOnly) { composerTarget.textContent="Matrix"; say.placeholder=uiText("matrix.read"); }
    if (locked()) {
      composerTarget.textContent=uiText("room.frozen");
      say.placeholder=uiText("room.thaw")+" · ❄";
    }
    say.readOnly=locked();
    say.disabled = !!room?.stub || readOnly;
    const blocked = locked() || readOnly || stopped() || !!engineOperation;
    send.disabled = !!room?.stub || sending || blocked;
    attachBtn.disabled = !!room?.stub || blocked;
    syncMicButton();
    // Черновик подставляем только при настоящей смене комнаты: событие
    // frame-room летит на каждой перерисовке чата.
    if (composerRoom !== S.room) {
      saveDraft(composerRoom, composerRoom ? say.value : "");
      composerRoom = S.room;
      say.value = readDraft(S.room);
      syncComposerNote();
      autoGrow();
    }
  }

  say.addEventListener("input", () => {
    autoGrow();
    saveDraft(S.room, say.value);
    paintActivity();
  });
  // Первый замер мог пройти до стилей (dev-сервер подключает CSS асинхронно) —
  // поле раздувалось до потолка. Перемеряем, когда страница собралась.
  addEventListener("load", autoGrow);
  function onComposerKeydown(e: KeyboardEvent) {
    // sending и isComposing: без них два быстрых Enter давали два хода агента по
    // одному тексту, а Enter подтверждения IME при кириллице отправлял недописанное.
    if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && !e.isComposing && !e.repeat && !e.defaultPrevented && !sending) {
      e.preventDefault();
      void doSend();
    }
  }
  say.addEventListener("keydown", onComposerKeydown);
  send.addEventListener("click", () => void doSend());
  const readQueued = document.createElement("button");
  readQueued.type = "button"; readQueued.className = "notice-action"; readQueued.textContent = uiText("ui.ui.kit.window.main.472a148430");
  readQueued.hidden = true;
  readQueued.title = uiText("ui.ui.kit.window.main.549be13db7");
  activityRow.append(readQueued);
  readQueued.addEventListener("click", async () => {
    if (sending) return;
    const target = talk.currentTurn();
    if (!target) return;
    readQueued.disabled = true;
    try {
      if ((say.value.trim() || attachments.length) && !(await doSend())) return;
      if (talk.currentTurn()?.key !== target.key) { toast(uiText("ui.ui.kit.window.main.6b1c13e101")); return; }
      const receipt = await post("/api/interrupt-step", { run_id: target.run_id });
      toast(String(receipt?.note || uiText("ui.ui.kit.window.main.fd0121b78c")));
    } catch (e) { toast(humanError(e).text); }
    finally { readQueued.disabled = false; }
  });

  let sending = false;
  let pendSeq = 0;

  /** Куда делась реплика владельца — словами, по настоящему состоянию агента. */
  function sendNote(chat: string, midturn: boolean, sleeping = false): string {
    // Ревью 26.09 (W3 S1): сон — не ход; записка ждёт его конца, а не «читается сейчас».
    if (sleeping) return uiText("ui.ui.kit.window.main.b89927dd5a");
    if (chat && !isWindowRoom(chat)) return midturn ? uiText("ui.ui.kit.window.main.b52c4f8fa9", {p0: String(S.roomName)}) : uiText("ui.ui.kit.window.main.cb71b203d4", {p0: String(S.roomName)});
    if (midturn) return uiText("ui.ui.kit.window.main.a2ee0ebb6e");
    const st = S.agentState;
    // «Квитанции не было ни разу» — это не «агент выключен», а «этот агент окно не
    // читает»: так выглядит окно к серверу, где записка ложится в дерево и ждёт
    // читателя, которого там нет. Обещать «прочитает в следующий ход» здесь — врать.
    if (st && st.runner && st.runner.ever === false) return uiText("ui.ui.kit.window.main.0f88b1a5b5");
    if (st && st.runner && !st.runner.alive) return uiText("ui.ui.kit.window.main.542ca765de");
    return uiText("ui.ui.kit.window.main.7ab25e77b2");
  }

  async function doSend() {
    if (locked()) { toast(uiText("room.thaw")+" · ❄"); return; }
    if (S.room.startsWith("mx-") || sending || stopped() || engineOperation) return;
    if(voiceComposer && voiceComposer.session.state!=="idle" && !say.value.trim() && !attachments.length){await voiceComposer.session.send();return String(voiceComposer.session.state)==="idle";}
    const typedText = say.value.trim();
    const files = attachments.slice();
    if (!typedText && !files.length) return;
    // Пустая реплика с картинкой — тоже реплика: в ленте и в памяти она названа словами.
    const voices = files.filter((f) => f.kind === "audio").length;
    const text = typedText || (files.length === 1
      ? (voices ? uiText("ui.ui.kit.window.main.0b30bca027") : uiText("ui.ui.kit.window.main.0b830a7eec"))
      : voices === files.length ? uiText("ui.ui.kit.window.main.507c8bf0d9", {p0: String(files.length)}) : voices ? uiText("ui.ui.kit.window.main.a746ed6e63", {p0: String(files.length)}) : uiText("ui.ui.kit.window.main.ed5f5b353c", {p0: String(files.length)}));
    const room = S.room;
    const returnFocus = document.activeElement === send;
    const current = S.rooms.find((r) => r.key === room);
    if (current?.stub) {
      toast(uiText("ui.ui.kit.window.main.897744de8d"));
      return;
    }
    const chat = room === WINDOW_ROOM ? "" : room;
    // Канал принимает записку в telegram-комнату и без бота, а руннер потом молча
    // выбрасывает её. Состояние это знает заранее — спрашиваем его.
    if (chat && !isWindowRoom(chat) && S.agentState?.telegram && !S.agentState.telegram.enabled) {
      toast(uiText("ui.ui.kit.window.main.46f883d1b0", {p0: String(S.roomName)}));
      return;
    }
    // Оптимистичное эхо: реплика ложится в ленту сразу.
    const pending: Pending = {
      id: ++pendSeq,
      room,
      text,
      at: new Date().toISOString(),
      state: "sending",
      note: uiText("ui.ui.kit.window.main.2af38e008e"),
    };
    S.pending.push(pending);
    sending = true;
    send.disabled = true;
    const typed = say.value;
    say.value = "";
    autoGrow();
    saveDraft(room, "");
    talk.paintPending();
    const slow = window.setTimeout(() => {
      if (pending.state === "sending") {
        pending.note = uiText("ui.ui.kit.window.main.353bca1e88");
        talk.paintPending();
      }
    }, 5000);
    try {
      const payload: Record<string, unknown> = { text: typedText };
      if (chat) payload.chat = chat;
      if (files.length) payload.attachments = files.map((a) => ({ name: a.name, mime: a.mime, data: a.data }));
      const data = await post("/api/say", payload);
      pending.source_id = typeof data?.source_id === "string" ? data.source_id : undefined;
      if (files.length) clearFiles();
      pending.state = "queued";
      pending.note = sendNote(chat, !!data?.midturn, !!data?.sleeping);
      syncComposerNote();
      talk.paintPending();
      if (opts.claudeLayout && returnFocus && S.room === room && !say.disabled
          && (document.activeElement === send || document.activeElement === document.body)) {
        say.focus({ preventScroll: true });
      }
      talk.afterSend();
    } catch (e) {
      // Текст не теряем: пузырь убираем, набранное возвращаем в поле.
      S.pending = S.pending.filter((p) => p.id !== pending.id);
      talk.paintPending();
      if (S.room === room) {
        say.value = typed;
        autoGrow();
        saveDraft(room, typed);
        say.focus();
      } else {
        saveDraft(room, typed);
      }
      toast(uiText("ui.ui.kit.window.main.f540c1e81c") + humanError(e).text);
    }
    clearTimeout(slow);
    sending = false;
    syncComposer();
    paintActivity();
    return pending.state === "queued";
  }

  // ---------------------------------------------------------------- события

  // Native agent switches rebuild the window. Discovery can change the
  // server in place, even while the old schedule search still has focus.
  addEventListener('frame-server-changed', () => {
    if (remoteWindow) {
      remoteStopped = null;
      syncComposer();
      void refreshState(true);
      if (S.view === 'settings') void show('settings', { quiet: true });
    }
    plans.dispose();
    dropPage('plans');
    if (S.view === 'plans') void show('plans');
  });

  onConnection((ok) => {
    S.connected = ok;
    if (ok) {
      void refreshState(remoteWindow);
      void loadRooms().then(() => {
        if (S.view === "talk") void show("talk");
      });
      void refreshPulse();
    } else {
      channelAvailable = false;
      if (remoteWindow) { remoteStopped = null; syncComposer(); }
      renderState(S.agentState, false);
      paintActivity();
    }
  });

  let skipsTimer = 0;
  let skipsPaintedAt = 0;
  function paintJournal() {
    skipsPaintedAt = Date.now();
    if (S.view === "journal") void show("journal", { quiet: true });
  }
  onEvent((ev) => {
    if (ev.t === "chats") {
      void loadRooms().then(() => talk.onArchiveEvent()).catch(() => {});
    }
    if (ev.t === "health") void refreshState();
    if (ev.t === "llm") {
      void refreshPulse();
      if (opts.claudeLayout) turnActivity.schedule();
      else panel.onLlm();
      now.onEvent("llm");
    }
    if (ev.t === "run") {
      if (ev.run_id) S.evCache.delete(String(ev.run_id));
      void loadRooms().then(() => now.onEvent("run"));
      talk.onRunEvent(String(ev.run_id ?? ""));
      void refreshState();
    }
    // Сервер просит перечитать состояние целиком (переполнение очереди сторожа).
    // Раньше событие не обрабатывалось вовсе — лента ждала ручного refresh.
    if (ev.t === "lost") {
      void loadRooms();
      talk.onRunEvent("");
      void refreshState();
    }
    // Дебаунс под штормом откладываний: журнал — экран ровно для этого случая.
    if (ev.t === "skips" && S.view === "journal") {
      clearTimeout(skipsTimer);
      if (Date.now() - skipsPaintedAt > 3000) paintJournal();
      else skipsTimer = window.setTimeout(paintJournal, 1500);
    }
  });

  // ---------------------------------------------------------------- старт

  S.agent = (cfg.agent || "").trim() || uiText("ui.ui.kit.window.main.d5fd08be28");
  if (S.room === WINDOW_ROOM) S.roomName = S.agent;
  // Подпись внизу полки и заголовок вкладки — имя продукта хостинга: у издания к
  // серверу это «Praxis» (config.js), у Hélène — Hélène (слово владельца 07.09).
  const product = (cfg.product || "").trim() || PRODUCT_NAME;
  railSign.textContent = product;
  document.title = product;
  // Версию говорит оболочка (`app_info`). Её нет ровно там, где окно открыто
  // браузером — Praxis на сервере, — и подпись оставалась одним именем продукта.
  // Тогда версию берём у канала: он называет свой пакет desk в /api/state.
  let shellVersion = "";
  function paintRailSign(): void {
    const v = shellVersion || S.agentState?.desk?.version || "";
    railSign.textContent = v ? `${product} ${v}` : product;
  }
  // Система агента: в оболочке окно живёт на той же машине, что и агент, поэтому
  // до ответа `app_info` берём слово клиента — иначе первый рендер «Системы» и
  // «Что поручить» проходил бы с открытым затвором, с Windows-словами на Mac, и
  // не перерисовывался. В браузере (Пульт) хост — сервер, там слово клиента
  // ничего не значит: остаётся "" , и не прячется ничего.
  if (inTauri && clientMac) S.platform = "macos";
  if (electron?.platform === "linux") S.platform = "linux";
  // Тот же ответ несёт систему агента (`platform`): по ней экраны прячут то,
  // чего на ней нет. Один вызов на окно — host.ts кэширует. Старая оболочка
  // поля не шлёт — тогда остаётся слово клиента. Если затвор от ответа
  // изменился, открытый раздел перерисовывается.
  void hostInfo().then((i) => {
    if (!i) return;
    shellVersion = i.version || "";
    const was = S.platform;
    S.platform = platformOf(i) || S.platform;
    paintRailSign();
    if (was !== S.platform) void show(S.view, { quiet: true });
  });
  syncComposer();
  addEventListener("frame-room", () => { syncComposer(); paintActivity(); });
  addEventListener("frame-go", (e) => {
    const target = (e as CustomEvent<View | {view: View; openAgents?: boolean}>).detail;
    return show(typeof target === 'string' ? target : target.view,
      {openAgents: typeof target !== 'string' && target.view === 'now' && target.openAgents});
  });
  addEventListener("frame-restart", (event) => void restartHarness((event as CustomEvent).detail?.scope));
  addEventListener("frame-open-room", (e) => {
    const d = (e as CustomEvent<{ key: string; name: string }>).detail;
    const room = S.rooms.find((r) => r.key === d.key) ?? { key: d.key, name: d.name, kind: isWindowRoom(d.key) ? "window" : "telegram", live: false, count: 0, mtime: 0 } as Room;
    selectRoom(room);
  });
  // Ссылки с карточки хода (ui-kit/steps): открыть место в чате; надиктовать агенту просьбу в композер.
  function roomFor(key: string): Room {
    const k = key === LEGACY_WINDOW_KEY || key === WINDOW_ROOM ? WINDOW_ROOM : key;
    return S.rooms.find((r) => r.key === k) ?? ({ key: k, name: isWindowRoom(k) ? S.agent : k, kind: isWindowRoom(k) ? "window" : "telegram", live: false, count: 0, mtime: 0 } as Room);
  }
  addEventListener("steps-open", (e) => {
    const d = (e as CustomEvent<{ room: string; at: string }>).detail;
    selectRoom(roomFor(d.room));
    // Лента рисуется асинхронно: прыгаем, когда сообщение уже в DOM.
    let tries = 0;
    const hop = () => { if (talk.jumpTo(d.at) || ++tries > 20) return; window.setTimeout(hop, 150); };
    window.setTimeout(hop, 150);
  });
  addEventListener("steps-compose", (e) => {
    const d = (e as CustomEvent<{ room: string; text: string }>).detail;
    selectRoom(roomFor(d.room));
    window.setTimeout(() => { say.value = d.text; say.dispatchEvent(new Event("input")); say.focus(); }, 250);
  });
  /**
   * Рамка задачи из раздела «Что поручить» — в поле ввода.
   *
   * ⚠ Комната — ВСЕГДА окно этого агента, а не `S.room`: последним выбранным
   * мог остаться чат живого человека, и рамка с пропусками («Познакомься:
   * <имя> — <кто это мне>») приземлилась бы прямо ему, вместе с курсором.
   *
   * ⚠ Черновик не затирается: человек мог уже что-то писать. Рамка встаёт
   * следом за написанным, а не вместо него.
   */
  addEventListener("frame-template", (e) => {
    const text = String((e as CustomEvent<string>).detail || "");
    if (!text) return;
    selectRoom(roomFor(WINDOW_ROOM));
    window.setTimeout(() => {
      const had = say.value.replace(/\s+$/, "");
      say.value = had ? had + "\n\n" + text : text;
      say.dispatchEvent(new Event("input"));
      say.focus();
      say.setSelectionRange(say.value.length, say.value.length);
    }, 250);
  });
  /**
   * Первый запуск Praxis к своему серверу: адрес и ключ спрашиваются в окне.
   *
   * У варианта Praxis установщика нет по замыслу — поставка распаковывается. До
   * 0.5.0 окно с пустым адресом открывалось «как есть» и билось об ошибки связи,
   * а человек должен был догадаться отредактировать helene.json рядом с exe.
   * Пишем тем же путём, что «Настройки»: config_save → restart_self.
   */

  // Первый запуск издания: занял экран — окно не подключается и комнат не
  // грузит, потому что подключаться пока не к чему.
  window.dispatchEvent(new Event('helene:ui-ready'));
  if (opts.firstRun?.(view)) return;
  if (electron?.shell === 'python') {
    const cleanup = document.createElement('section'); q<HTMLElement>('#head').after(cleanup);
    cleanupNotice(cleanup, () => shell<CleanupStatus>('cleanup_status'));
  }
  if (LOCAL_AGENT && electron?.shell === 'python') {
    const notice=document.createElement('section');q<HTMLElement>('#head').after(notice);
    releaseNotice(notice, () => shell<ReleaseSummary>('update_background'), async sha256 => {
      await shell('update_ready_restart', {sha256});
    }, () => {
      try { localStorage.setItem('settings.group',settings.GROUP.app); } catch {}
      void show('settings').then(() => settings.focusUpdates(pageFor('settings'), true));
    }, error => toast(humanError(error).text));
  }
  if (LOCAL_AGENT && cfg.needs_local_setup) {
    // The local engine intentionally waits for a configured provider/model.
    // Native settings remain available without a running agent or API channel.
    void show("now");
    stateText.textContent = uiText("ui.ui.kit.window.main.91451ad81a");
    statePill.dataset.level = "warn";
    stateAction.hidden = true;
    return;
  }
  connect();
  void refreshState();
  // The configured window has a page even when Stop keeps the channel offline.
  // Room reads enrich Now, never gate its first render or take back navigation.
  // Reconnection and the ordinary room poll below own subsequent retries.
  void show(initialView);
  const firstShowSeq = showSeq;
  void loadRooms()
    .then(() => { if (showSeq === firstShowSeq) return show(initialView, { quiet: true }); })
    .catch(() => { renderState(null, false); });
  void refreshPulse();
  void refreshOwner();
  if (!opts.claudeLayout) void refreshReviewActivity();
  setInterval(() => void refreshOwner(), 2000);
  setInterval(() => {
    if (!opts.claudeLayout && !document.hidden) void refreshReviewActivity();
    const active = !!engineOperation || (channelAvailable && !!S.agentState?.runner?.busy);
    if (Date.now() - lastStateAttempt >= (active ? 1500 : 8000)) void refreshState();
    // Lost/silent WS must not freeze passive messages while the agent is paused.
    // Poll cheap room metadata; fetch the visible archive only when it changes.
    if (!document.hidden && Date.now() - lastRoomsAttempt >= 8000) {
      void loadRooms().catch(() => {});
    }
  }, 1500);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void loadRooms().then(() => talk.onArchiveEvent()).catch(() => {});
  });
  setInterval(() => void refreshPulse(), 20000);
}

