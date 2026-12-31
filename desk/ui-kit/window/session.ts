import { t as uiText } from "../../lang/lang";
/** Observable lifecycle contracts. No timers, DOM or inferred text state here. */
export interface OwnerState {
  startup?: RunnerStartup;
  agent_id?: string;
  supported: boolean;
  stopped: boolean;
  runner_alive: boolean | null;
  pid: number;
  note: string;
  /** Флаг из конфига ЭТОГО агента (1.4.1): снятый агент — не «сломанный
   *  движок», а погашенный. Старая оболочка поля не шлёт — undefined. */
  enabled?: boolean;
  /** Служебная ли установка (1.4.1): гашение/подъём исполняет служба, и окно
   *  говорит об этом вместо молчаливого «горит». */
  service?: boolean;
}

export interface RunnerStartup {
  state: string; phase: string; elapsed: number;
  memory_upgrade?: { state: 'running' | 'failed'; percent: number; stage: string };
}
export function startupWords(startup?: RunnerStartup): string {
  if (!startup || startup.state === "ready" || startup.state === "stopped") return "";
  const phases: Record<string,string> = {
    launch: uiText("supervisor.startup.launch"), layout: uiText("supervisor.startup.layout"),
    code: uiText("supervisor.startup.code"), sandbox: uiText("supervisor.startup.sandbox"),
    services: uiText("supervisor.startup.services"), recovery: uiText("supervisor.startup.recovery"),
    ready: uiText("supervisor.startup.unconfirmed")
  };
  return uiText("supervisor.startup.elapsed", {phase: phases[startup.phase] || phases.launch, seconds: String(startup.elapsed)});
}

export interface EngineOperation {
  agent_id?: string;
  action: "stop" | "resume" | "restart";
  started: number;
  previousPid: number;
  accepted: boolean;
  acceptedAt?: number;
}

export function engineOperationObserved(op: EngineOperation, owner: OwnerState | null,
    channelReady: boolean, readerAlive: boolean, pid: number, stateReadStarted = 0): boolean {
  if (!op.accepted) return false;
  if (op.agent_id && owner?.agent_id && op.agent_id !== owner.agent_id) return false;
  if (op.action === "stop") return owner?.stopped === true && owner.runner_alive === false;
  if (stateReadStarted < (op.acceptedAt ?? op.started)) return false;
  if (owner?.stopped || !channelReady || !readerAlive) return false;
  if (owner?.supported && (owner.runner_alive !== true || owner.pid !== pid)) return false;
  if (op.action === "restart") return op.previousPid > 0 && pid > 0 && pid !== op.previousPid;
  return true;
}

export function engineWords(owner: OwnerState | null, op: EngineOperation | null): string {
  if (!owner?.stopped && op?.action !== 'stop' && owner?.startup && owner.startup.state !== 'ready') {
    const progress = startupWords(owner.startup);
    if (progress) return progress;
  }
  if (op?.action === 'restart' && owner?.startup) return uiText('supervisor.restart.running');
  // Restart — не мгновенное действие: движок принимает просьбу и выходит на
  // границе ТЕКУЩЕГО хода (06.10, живая жалоба владельца «харнесс не
  // торопится»). Молчаливое «Перезапускается…» в это время неотличимо от
  // зависания — говорим прямо, чего ждём.
  if (op) return op.action === "stop" ? uiText("ui.ui.kit.window.session.8c37f21b90")
    : op.action === "resume" ? uiText("ui.ui.kit.window.session.fa6fb80316") : uiText("ui.ui.kit.window.session.16c5f6c752");
  // Снятый агент (1.4.1, живой случай 06.10): флаг enabled=false в конфиге, а
  // процессы при служебной установке держит служба до своего перезапуска.
  // Прежде окно молчало — кнопка «Остановить движок» выглядела сломанной, хотя
  // движок честно жив. Говорим состояние словами, и объясняем, кто исполнит.
  if (owner && owner.enabled === false && !owner.stopped) {
    return owner.service
      ? uiText("ui.ui.kit.window.session.178c4d60c2")
      : uiText("ui.ui.kit.window.session.8832b08d7a");
  }
  if (owner?.stopped) return owner.runner_alive === false ? uiText("ui.ui.kit.window.session.9782bf486b")
    : owner.runner_alive === true ? uiText("ui.ui.kit.window.session.8c37f21b90") : uiText("ui.ui.kit.window.session.4b5e73b6a4");
  return "";
}

export interface CurrentActivity {
  run_id: string;
  chat_id: string;
  kind: string;
  phase: string;
  tool: string;
}

export function activityWords(activity: CurrentActivity | null | undefined): string {
  if (!activity) return "";
  return activity.phase === "model" ? uiText("ui.ui.kit.window.session.2dd96b5034") : uiText("ui.ui.kit.window.session.88331fc7fe");
}

export function sameRoom(a: string, b: string, defaultRoom: string, legacyRoom: string): boolean {
  return a === b || ((a === defaultRoom || a === legacyRoom) && (b === defaultRoom || b === legacyRoom));
}

export function interruptReceiptMatches(id: string, receipt: Record<string, unknown> | null | undefined): boolean {
  return !!id && receipt?.id === id;
}
