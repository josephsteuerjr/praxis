// Inside the Atlanta application closure. No automatic redemption on page load.
let pendingInvite = "";
let gateBusy = false;
let malformedInvite = false;
function readInvite(text) {
  const input = (text || "").trim();
  if (/^[A-Za-z0-9_-]{43}$/.test(input)) return input;
  try {
    const url = new URL(input);
    if (url.origin !== location.origin || url.pathname !== "/" || url.username || url.password || url.search) return "";
    return /^#join=([A-Za-z0-9_-]{43})$/.exec(url.hash)?.[1] || "";
  } catch (_) { return ""; }
}
function takeInvite() {
  if (!location.hash.startsWith("#join=")) return "";
  const code = readInvite(location.href);
  history.replaceState(null, "", location.pathname + location.search);
  malformedInvite = !code;
  return code;
}
addEventListener("hashchange", () => {
  if (!location.hash.startsWith("#join=")) return;
  const code = takeInvite();
  if (authed || gateBusy) return;
  pendingInvite = code;
  if (!$("#gate").hidden) showGate();
});
function presentInvite(code) {
  pendingInvite = code;
  $("#gateLink").value = "";
  $("#gateLink").hidden = !!code;
  $("#gateLinkBtn").textContent = code ? "Подключить" : "Войти";
  $("#gatePaste").textContent = code ? "Другая ссылка" : "Вставить из буфера";
  $("#gateTitle").textContent = code ? "Открыть Атланту" : "Ключ от города";
  $("#gateMsg").textContent = code
    ? "Нажми «Подключить», чтобы войти. Если значок на экране «Домой» попросит ключ, вставь туда эту же ссылку."
    : "Вставь ссылку для входа. После установки на iPhone ту же ссылку можно использовать ещё раз.";
  $("#gateErr").hidden = true;
}
async function connectInvite(code) {
  const stop = new AbortController();
  const timeout = setTimeout(() => stop.abort(), 15000);
  try {
    // A second tab may have connected while the confirmation screen was open.
    const saved = storedToken();
    if (saved) {
      const check = await fetch("/api/session", {headers:{Authorization:"Bearer "+saved},
        credentials:"same-origin",cache:"no-store",signal:stop.signal});
      if (check.ok) {
        const body = await check.json();
        if (!body.token) throw new Error();
        sessionTok = body.token; saveToken(sessionTok);
        pendingInvite = ""; $("#gateLink").value = "";
        startApp(); return;
      }
      if (check.status !== 403 && check.status !== 401) throw new Error();
    }
    try {
      localStorage.setItem("atlanta.storage-check", "1");
      localStorage.removeItem("atlanta.storage-check");
    } catch (_) {
      gateSay("Включи хранение данных сайта и повтори. Вход пока не использован.");
      return;
    }
    const res = await fetch("/api/install/redeem", {
      method:"POST", credentials:"omit", mode:"same-origin", referrerPolicy:"same-origin", cache:"no-store", redirect:"error",
      headers:{"Content-Type":"application/json"}, body:JSON.stringify({code}), signal:stop.signal
    });
    if (res.status === 410) {
      presentInvite("");
      gateSay("Срок ссылки истёк или оба входа использованы. Нужна новая ссылка.");
      return;
    }
    if (!res.ok) throw new Error();
    const body = await res.json();
    if (!body.token) throw new Error();
    sessionTok = body.token;
    saveToken(sessionTok);
    pendingInvite = ""; $("#gateLink").value = "";
    startApp();
  } catch (_) {
    gateSay("Не удалось подтвердить вход. Проверь связь и повтори.");
  } finally { clearTimeout(timeout); }
}
async function linkFromText(text) {
  if (gateBusy || authed) return;
  const code = pendingInvite || readInvite(text);
  const old = !code && extractToken(text);
  if (!code && !old) return gateSay("Скопируй ссылку целиком и вставь её сюда.");
  gateBusy = true;
  const primary = $("#gateLinkBtn"), paste = $("#gatePaste");
  primary.disabled = paste.disabled = true;
  gateSay("Проверяю доступ…", true);
  try {
    if (code) { await connectInvite(code); return; }
    // Keep previously issued v9 links usable. Don't replace a valid local key with invalid text.
    const previous = sessionTok;
    sessionTok = old;
    try { await api("/api/overview"); }
    catch (_) { sessionTok = previous; return gateSay("Ключ не подошёл или истёк."); }
    saveToken(sessionTok); $("#gateLink").value = "";
    startApp();
  } finally { gateBusy = false; primary.disabled = paste.disabled = false; }
}
function showGate() {
  if (authed) return;
  $("#app").hidden = true; $("#gate").hidden = false;
  const inp = $("#gateLink");
  presentInvite(pendingInvite);
  if (malformedInvite) gateSay("Ссылка неполная. Скопируй её целиком.");
  $("#gateLinkBtn").onclick = () => linkFromText(inp.value);
  inp.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); void linkFromText(inp.value); } };
  $("#gatePaste").onclick = async () => {
    if (pendingInvite) { presentInvite(""); inp.focus(); return; }
    try {
      const text = await navigator.clipboard.readText();
      if (authed || gateBusy) return;
      const code = readInvite(text);
      if (code) presentInvite(code);
      else { inp.value = text; inp.focus(); }
    } catch (_) { gateSay("Вставь ссылку в поле вручную."); }
  };
}
