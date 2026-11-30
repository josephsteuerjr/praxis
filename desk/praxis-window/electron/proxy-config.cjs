// Прокси Праксис — общее для окна и хранителя: где лежат настройки и состояние, как их
// прочитать, какие дороги до машины с tinyproxy есть и как узнать, жив ли местный прокси.
//
// Сам прокси — тот же приём, что у Джарвиса в Hélène («Helene Relay Proxy»): SSH-туннель до
// машины с tinyproxy открывает на этом компьютере HTTP-порт 127.0.0.1:<listen_port>, и через
// него окно и тело Праксис доходят до её сервера из России без VPN. Туннель держит хранитель
// (proxy-keeper.cjs) — обычно из задачи «Praxis Proxy» при входе в Windows.
//
// Дорог может быть две: первая и запасная. Каждая — либо по ключу (штатный OpenSSH Windows,
// ключ машины закреплён строкой known_hosts), либо по паролю (plink, ключ машины — отпечаток).
// Какая дорога открыта, зависит от оператора: в одной сети отрезан один сервер, в другой другой.
"use strict";
const fs = require("node:fs");
const net = require("node:net");
const path = require("node:path");

const FOLDER = path.join(process.env.LOCALAPPDATA, "Praxis", "DesktopWindow", "proxy");
const CONFIG = path.join(FOLDER, "config.json");
const STATUS = path.join(FOLDER, "status.json");
const TASK = "Praxis Proxy";

const DEFAULT_SSH = path.join(process.env.SystemRoot || "C:\\Windows", "System32", "OpenSSH", "ssh.exe");

const DEFAULTS = {
  server: "",              // первая дорога до машины с tinyproxy (SSH)
  port: 22,
  user: "",
  password: "",            // дорога по паролю: пароль SSH-учётной записи туннеля
  hostkey: "",             //   и отпечаток ключа машины (SHA256:…): не совпал — не входить
  identity: "",            // дорога по ключу: закрытый ключ OpenSSH (ssh.exe вместо plink, пароль не нужен)
  known_hosts: "",         //   и файл, где закреплён ключ машины — строка known_hosts для этого сервера
  ssh: "",                 //   ssh.exe; пусто — штатный OpenSSH Windows
  fallback: null,          // запасная дорога того же вида, по паролю: {server, port, user, password, hostkey}
  listen_port: 18890,      // местный HTTP-прокси
  remote_host: "127.0.0.1",
  remote_port: 8888,       // tinyproxy на той машине
  plink: "",               // путь к plink.exe для дорог по паролю; пусто — рядом с программой
  dial_listen: "",         // прозрачный выход для программ, которые о прокси не знают (тело Праксис):
  dial_target: "",         //   всё, что пришло на dial_listen, уходит через прокси к dial_target
};

const json = (file) => {
  try {
    const text = fs.readFileSync(file, "utf8");
    const value = JSON.parse(text.charCodeAt(0) === 0xFEFF ? text.slice(1) : text);
    return value && typeof value === "object" ? value : null;
  } catch { return null; }
};

const port = (value, fallback) => Number.isInteger(value) && value >= 1 && value <= 65535 ? value : fallback;
const text = (value) => typeof value === "string" ? value.trim() : "";
const plain = (value) => value.length > 0 && value.length < 260 && !/[\s"'\\]/.test(value);

/** Имена алгоритмов host key, которыми OpenSSH соглашается на ключ такого типа из known_hosts. */
const HOST_KEY_ALGORITHMS = {
  "ssh-ed25519": "ssh-ed25519", rsa: "rsa-sha2-512,rsa-sha2-256,ssh-rsa", "ssh-rsa": "rsa-sha2-512,rsa-sha2-256,ssh-rsa",
};

/** Что стоит в known_hosts для этого сервера: тип ключа и сама строка. null — сервер там не закреплён. */
function pinnedHostKey(file, server, serverPort) {
  let lines;
  try { lines = fs.readFileSync(file, "utf8").split(/\r?\n/); } catch { return null; }
  // как сам OpenSSH: порт 22 — имя сервера, другой порт — «[сервер]:порт»
  const wanted = serverPort === 22 ? server : `[${server}]:${serverPort}`;
  for (const line of lines) {
    const fields = line.trim().split(/\s+/);
    if (fields.length < 3 || fields[0].startsWith("@") || fields[1].startsWith("|")) continue;
    if (!fields[0].split(",").includes(wanted)) continue;
    if (!/^(ssh-ed25519|rsa|ecdsa-sha2-nistp(256|384|521)|ssh-rsa)$/i.test(fields[1])) continue;
    const type = fields[1].toLowerCase();
    return { type, algorithms: HOST_KEY_ALGORITHMS[type] || type, line: line.trim() };
  }
  return null;
}

/** Одна дорога из настроек. null — записана не целиком: по такой не входят. */
function readRoad(raw) {
  const server = text(raw.server), user = text(raw.user);
  if (!/^[0-9a-z.:-]+$/i.test(server) || !plain(server)) return null;
  if (!/^[0-9a-z_-]+$/i.test(user) || !plain(user)) return null;
  const serverPort = port(raw.port, 22);
  const name = `${user}@${server}`;                      // как дорога названа человеку; сам хранитель различает дороги по id

  if (text(raw.identity)) {
    const known = pinnedHostKey(text(raw.known_hosts), server, serverPort);
    if (!known || !fs.existsSync(text(raw.identity))) return null;
    const ssh = text(raw.ssh) || DEFAULT_SSH;
    if (!fs.existsSync(ssh)) return null;
    return { kind: "key", id: `key:${name}:${serverPort}`, name, server, port: serverPort, user, identity: text(raw.identity),
             known_hosts: text(raw.known_hosts), algorithms: known.algorithms, ssh };
  }
  const hostkey = text(raw.hostkey);                      // как записан: base64 в нём чувствителен к регистру
  // без пина ключа не входить
  if (!/^sha256:[0-9a-z+/]+={0,2}$/i.test(hostkey) || !text(raw.password)) return null;
  return { kind: "password", id: `password:${name}:${serverPort}`, name, server, port: serverPort, user, password: raw.password,
           hostkey, plink: text(raw.plink) || path.join(__dirname, "plink.exe") };
}

/** Настройки прокси. null — прокси не настроен или настроен неполно: тогда ходим напрямую. */
function readConfig() {
  const value = json(CONFIG);
  if (!value) return null;
  const config = { ...DEFAULTS };
  for (const key of Object.keys(DEFAULTS)) if (typeof value[key] === typeof DEFAULTS[key]) config[key] = value[key];
  const first = readRoad(config);
  if (!first) return null;
  const spare = value.fallback && typeof value.fallback === "object"
    ? readRoad({ ...DEFAULTS, plink: config.plink, ...value.fallback }) : null;
  config.roads = [first, ...(spare && spare.id !== first.id ? [spare] : [])];
  config.listen_port = port(config.listen_port, DEFAULTS.listen_port);
  config.remote_port = port(config.remote_port, DEFAULTS.remote_port);
  if (!/^[0-9a-z.:-]+$/i.test(config.remote_host)) config.remote_host = DEFAULTS.remote_host;
  // прозрачный выход — только парой «где слушать → куда вести», оба «адрес:порт»; иначе его нет
  const endpoint = (value) => /^[0-9a-z.]+:[0-9]{1,5}$/i.test(value) && port(Number(value.split(":").pop()), 0) ? value : "";
  config.dial_target = endpoint(config.dial_target);
  config.dial_listen = config.dial_target ? endpoint(config.dial_listen) : "";
  if (!config.dial_listen) config.dial_target = "";
  config.proxy_url = `http://127.0.0.1:${config.listen_port}`;
  return config;
}

/** Чем поднять дорогу: программа и её аргументы (spawn получает их списком — без ручных кавычек). */
function roadArguments(road, forward, passwordFile) {
  if (road.kind === "key") {
    return { program: road.ssh, args: [
      "-F", "NUL", "-N", "-T",
      "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1",
      "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes", "-o", `HostKeyAlgorithms=${road.algorithms}`,
      "-o", "GlobalKnownHostsFile=NUL", "-o", `UserKnownHostsFile=${road.known_hosts.replace(/\\/g, "/")}`,
      "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=2",
      "-i", road.identity, "-p", String(road.port), "-L", forward, `${road.user}@${road.server}`,
    ] };
  }
  return { program: road.plink, args: [
    "-ssh", "-batch", "-noagent", "-noshare", "-N", "-T", "-P", String(road.port), "-l", road.user,
    "-pwfile", passwordFile, "-hostkey", road.hostkey, "-L", forward, road.server,
  ] };
}

/** Почему дорога не встала или упала: по тому, что сказал клиент. */
function reason(lines, code) {
  const text = lines.join("\n");
  if (/host key/i.test(text) && /not accept|not in |does not match|breach|mismatch|different/i.test(text)) return "hostkey";
  if (/host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|no .*host key is known/i.test(text)) return "hostkey";
  if (/access denied|authentication refused|password authentication failed|unable to authenticate|permission denied/i.test(text)) return "auth";
  if (/UNPROTECTED PRIVATE KEY FILE|bad permissions|invalid format|no such identity|too many authentication failures/i.test(text)) return "auth";
  if (/local port|forwarding not permitted|administratively prohibited|cannot listen|could not request local forwarding/i.test(text)) return "forward";
  if (/refused|timed out|unreachable|no route|network error|connect to host|connection closed by|connection reset|broken pipe/i.test(text)) return "network";
  return code === -1 ? "start" : "exit";
}

/** Состояние хранителя туннеля (см. proxy-keeper.cjs) или null, если он не писал его. */
function readStatus() {
  const value = json(STATUS);
  return value && typeof value === "object" && typeof value.state === "string" ? value : null;
}

/** Слушает ли кто-нибудь местный порт прокси. */
function alive(listen, timeout = 400) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: "127.0.0.1", port: listen });
    const done = (yes) => { socket.destroy(); resolve(yes); };
    socket.setTimeout(timeout, () => done(false));
    socket.once("connect", () => done(true));
    socket.once("error", () => done(false));
  });
}

/** Отвечает ли прокси: tinyproxy за туннелем отвечает на свою служебную страницу. */
function answers(listen, timeout = 5000) {
  return new Promise((resolve) => {
    const socket = net.connect({ host: "127.0.0.1", port: listen });
    let data = "";
    const done = (yes) => { socket.destroy(); resolve(yes); };
    socket.setTimeout(timeout, () => done(false));
    socket.once("error", () => done(false));
    socket.once("connect", () => socket.write("GET http://tinyproxy.stats/ HTTP/1.0\r\nHost: tinyproxy.stats\r\n\r\n"));
    socket.on("data", (piece) => {
      data += piece.toString("latin1");
      if (/\r\n/.test(data)) done(/^HTTP\/1\.[01] 200\b/.test(data));
    });
  });
}

module.exports = { FOLDER, CONFIG, STATUS, TASK, DEFAULTS, DEFAULT_SSH, readConfig, readRoad, pinnedHostKey, roadArguments,
                   reason, readStatus, alive, answers };
