import { el, type Gate } from "../core";

const modes = {
  codex: ["Codex", "Через реле в OpenAI уйдут голосовые из всех чатов, включая группы. До 10 минут. Если запись длиннее или сервис недоступен, расшифровки не будет."],
  whisper: ["На сервере", "Звук остаётся на сервере Праксис."],
  auto: ["Авто", "Только записи из личного чата с владельцем могут уйти через реле в OpenAI. Остальные обрабатываются на сервере Праксис."],
  astra: ["Astra 6.3", "Через реле в OpenAI уйдут голосовые из всех чатов, включая группы. Если реле недоступно, запись обработает сервер Праксис."],
};
type Mode = keyof typeof modes;
type Settings = { recognition: Mode; revision: string; video_audio: boolean; video_frames: number };
type Reply = { ok: true; settings: Settings } | { ok: false; error: string };

// Входящие и голос ответов — две независимые настройки. Настройки видео и
// ревизию передаём без изменений: сервер принимает только полный снимок.
export function mountRecognition(root: HTMLElement, request: Gate["request"]): () => void {
  const lifetime = new AbortController();
  const field = el("label", "sys-field");
  const choice = el("select");
  choice.name = "recognition";
  for (const [mode, [label]] of Object.entries(modes)) choice.add(new Option(label, mode));
  choice.setAttribute("aria-describedby", "recognition-note");
  field.append(el("span", "muted", "Распознавание"), choice);
  const description = el("p");
  description.id = "recognition-note";
  const status = el("p", "muted");
  status.setAttribute("role", "status");
  const actions = el("div", "actions");
  const save = el("button", "chip", "Применить");
  const reload = el("button", "chip", "Прочитать заново");
  save.type = reload.type = "button";
  actions.append(save, reload);
  root.replaceChildren(field, description, actions, status);
  let saved: Settings | undefined;

  const show = () => {
    if (!saved) return;
    const mode = choice.value as Mode;
    description.textContent = modes[mode][1] + " Текст останется в истории.";
    save.disabled = mode === saved.recognition;
    status.textContent = save.disabled ? "" : `Сейчас: ${modes[saved.recognition][0]}. Изменения ещё не сохранены.`;
  };
  async function sync(body?: Settings) {
    choice.disabled = save.disabled = true;
    reload.hidden = true;
    status.className = "muted";
    status.textContent = body ? "Сохраняю…" : "Читаю настройки…";
    choice.selectedIndex = -1;
    description.textContent = "";
    try {
      const reply = await request<Reply>("/api/speech/perception", body, lifetime.signal);
      if (lifetime.signal.aborted) return;
      if (!reply.ok) throw new Error(reply.error);
      const value = reply.settings;
      if (!value?.revision || !Object.hasOwn(modes, value.recognition) || typeof value.video_audio !== "boolean"
        || !Number.isInteger(value.video_frames) || (body && value.recognition !== body.recognition)) throw new Error();
      saved = value;
      choice.value = value.recognition;
      choice.disabled = false;
      show();
      if (body) status.textContent = "Сохранено для следующих сообщений.";
    } catch (error) {
      if (lifetime.signal.aborted) return;
      saved = undefined;
      status.className = "err";
      status.textContent = error instanceof Error && error.message === "revision_conflict"
        ? "Настройки уже изменились. Проверьте текущий выбор."
        : body ? "Сохранение не подтверждено. Проверьте настройки." : "Не удалось прочитать настройки распознавания.";
      reload.hidden = false;
    }
  }
  choice.onchange = show;
  save.onclick = () => {
    if (saved && !save.disabled) void sync({ ...saved, recognition: choice.value as Mode });
  };
  reload.onclick = () => void sync();
  void sync();
  return () => lifetime.abort();
}
