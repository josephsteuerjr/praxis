// Дороги хранителя прокси — чистая часть (proxy-config.cjs): как читаются настройки, какая
// дорога получается, чем она поднимается и почему не встала. Без сети и без Electron.
//
//   node desk/praxis-window/proxy/roads.test.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const folder = fs.mkdtempSync(path.join(os.tmpdir(), "praxis-roads-"));
process.env.LOCALAPPDATA = folder;                           // proxy-config.cjs считает свою папку от него при загрузке
const proxy = require("../electron/proxy-config.cjs");

const ED25519 = "AAAAC3NzaC1lZDI1NTE5AAAAIHo/xxcz8uaXVf2v31kB4Py4wmVLuJmDNFJ6twqoCDAP";
const RSA = "AAAAB3NzaC1yc2EAAAADAQABAAABgQDA1dEX6+vRdrNo2nvzQ9ewSNtqNBRmYi3PoFoL7N/FqYO99qtA8AQXX/AciurdpnjTOuTXU";
const pin = path.join(folder, "known hosts 207");            // с пробелом: путь уходит аргументом как есть
fs.writeFileSync(pin, [`one.example ssh-ed25519 ${ED25519}`, `other.example ssh-rsa ${RSA}`, "[other.example]:2222 rsa " + RSA].join("\n"));
const key = path.join(folder, "a key");
fs.writeFileSync(key, "-----BEGIN OPENSSH PRIVATE KEY-----\n");
const ssh = path.join(folder, "ssh.exe");
fs.writeFileSync(ssh, "");

const tests = [];
const test = (name, body) => tests.push([name, body]);

test("pinned host key: the server, its port form, the type and the algorithms", () => {
  assert.deepEqual(proxy.pinnedHostKey(pin, "one.example", 22), { type: "ssh-ed25519", algorithms: "ssh-ed25519", line: `one.example ssh-ed25519 ${ED25519}` });
  assert.equal(proxy.pinnedHostKey(pin, "other.example", 22).algorithms, "rsa-sha2-512,rsa-sha2-256,ssh-rsa");
  assert.equal(proxy.pinnedHostKey(pin, "other.example", 2222).type, "rsa");
  assert.equal(proxy.pinnedHostKey(pin, "one.example", 2222), null);      // тот же сервер на другом порту — другой ключ
  assert.equal(proxy.pinnedHostKey(pin, "nobody.example", 22), null);
  assert.equal(proxy.pinnedHostKey(path.join(folder, "absent"), "one.example", 22), null);
});

test("a road by key needs the key and the pinned host key; a road by password needs the pin", () => {
  const base = { server: "one.example", user: "root", identity: key, known_hosts: pin, ssh };
  assert.equal(proxy.readRoad(base).kind, "key");
  assert.equal(proxy.readRoad({ ...base, known_hosts: path.join(folder, "absent") }), null);
  assert.equal(proxy.readRoad({ ...base, identity: path.join(folder, "absent") }), null);
  assert.equal(proxy.readRoad({ ...base, server: "nobody.example" }), null);  // ключ этой машины не закреплён
  assert.equal(proxy.readRoad({ ...base, ssh: path.join(folder, "no-ssh.exe") }), null);
  const byPassword = { server: "two.example", user: "tinyproxy-client", password: "secret", hostkey: "SHA256:AbC+dEf0/9=", plink: ssh };
  assert.equal(proxy.readRoad(byPassword).kind, "password");
  assert.equal(proxy.readRoad(byPassword).hostkey, "SHA256:AbC+dEf0/9=");   // регистр base64 в пине — как записан: plink сверяет строку
  assert.equal(proxy.readRoad({ ...byPassword, hostkey: "" }), null);         // без пина ключа не входить
  assert.equal(proxy.readRoad({ ...byPassword, hostkey: "sha256:not a pin" }), null);
  assert.equal(proxy.readRoad({ ...byPassword, password: "" }), null);
  assert.equal(proxy.readRoad({ ...byPassword, user: "bad user" }), null);
});

test("config: the first road, the spare one, and nothing without a whole road", () => {
  const write = (value) => fs.writeFileSync(proxy.CONFIG, JSON.stringify(value));
  fs.mkdirSync(proxy.FOLDER, { recursive: true });
  write({ server: "one.example", user: "root", identity: key, known_hosts: pin, ssh, remote_host: "127.0.0.1", remote_port: 8888,
          dial_listen: "127.0.0.1:443", dial_target: "one.example:443",
          fallback: { server: "two.example", user: "tinyproxy-client", password: "secret", hostkey: "SHA256:abc=", plink: ssh } });
  const config = proxy.readConfig();
  assert.equal(config.roads.length, 2);
  assert.deepEqual(config.roads.map((one) => [one.kind, one.name, one.port]), [["key", "root@one.example", 22], ["password", "tinyproxy-client@two.example", 22]]);
  assert.equal(config.roads[0].algorithms, "ssh-ed25519");
  assert.equal(config.dial_target, "one.example:443");
  assert.equal(config.dial_listen, "127.0.0.1:443");
  assert.equal(config.proxy_url, "http://127.0.0.1:18890");

  // запасная — та же машина, что первая: второй раз её не пробуем
  write({ server: "two.example", user: "tinyproxy-client", password: "secret", hostkey: "SHA256:abc=", plink: ssh,
          fallback: { server: "two.example", user: "tinyproxy-client", password: "secret", hostkey: "SHA256:abc=" } });
  assert.equal(proxy.readConfig().roads.length, 1);

  // один сервер, две дороги — по ключу и по паролю: это разные дороги, и у каждой свой id
  write({ server: "one.example", user: "root", identity: key, known_hosts: pin, ssh,
          fallback: { server: "one.example", user: "root", password: "secret", hostkey: "SHA256:abc=", plink: ssh } });
  const twice = proxy.readConfig().roads;
  assert.deepEqual(twice.map((one) => one.kind), ["key", "password"]);
  assert.equal(twice[0].name, twice[1].name);
  assert.notEqual(twice[0].id, twice[1].id);

  // пароль был, но настройку привели к ключу, а ключа или пина нет: это не дорога, а «не настроено»
  write({ server: "one.example", user: "root", identity: key, known_hosts: pin.replace("207", "999") });
  assert.equal(proxy.readConfig(), null);
  write({ server: "one.example", user: "root" });
  assert.equal(proxy.readConfig(), null);
  write({ server: "one.example", user: "root", identity: key, known_hosts: pin, ssh, dial_listen: "127.0.0.1:443", dial_target: "not a pair" });
  assert.equal(proxy.readConfig().dial_listen, "");                           // выход задаётся только парой
});

test("how a road is raised: arguments go as a list, the pin file with forward slashes", () => {
  const byKey = proxy.roadArguments({ kind: "key", identity: key, known_hosts: pin, algorithms: "ssh-ed25519", user: "root", server: "one.example", port: 2222 },
                                    "127.0.0.1:18890:127.0.0.1:8888", "unused");
  assert.equal(byKey.program, undefined);                                      // программа дороги берётся из её настроек, не из аргументов
  assert.ok(byKey.args.includes("BatchMode=yes") && byKey.args.includes("StrictHostKeyChecking=yes") && byKey.args.includes("ExitOnForwardFailure=yes"));
  assert.ok(byKey.args.includes(`UserKnownHostsFile=${pin.replace(/\\/g, "/")}`));
  assert.ok(byKey.args.includes("-N") && byKey.args.includes("-T") && byKey.args.includes("-i"));
  assert.equal(byKey.args[byKey.args.indexOf("-i") + 1], key);
  assert.equal(byKey.args[byKey.args.indexOf("-L") + 1], "127.0.0.1:18890:127.0.0.1:8888");
  assert.equal(byKey.args.at(-1), "root@one.example");
  assert.equal(byKey.args[byKey.args.indexOf("-p") + 1], "2222");
  assert.ok(!byKey.args.some((one) => /password/i.test(one)));

  const byPassword = proxy.roadArguments({ kind: "password", user: "tinyproxy-client", server: "two.example", port: 22, hostkey: "SHA256:abc=", plink: ssh },
                                         "127.0.0.1:18890:127.0.0.1:8888", path.join(folder, "plink.pw"));
  assert.equal(byPassword.program, ssh);
  assert.equal(byPassword.args[byPassword.args.indexOf("-pwfile") + 1], path.join(folder, "plink.pw"));
  assert.equal(byPassword.args[byPassword.args.indexOf("-hostkey") + 1], "SHA256:abc=");
  assert.equal(byPassword.args.at(-1), "two.example");
});

test("why a road did not rise: by what the client said", () => {
  const said = (lines, code = 255) => proxy.reason(lines, code);
  assert.equal(said(["ssh: connect to host 192.0.2.207 port 22: Connection timed out"]), "network");
  assert.equal(said(["ssh: connect to host 192.0.2.207 port 22: Connection refused"]), "network");
  assert.equal(said(["kex_exchange_identification: Connection closed by remote host"]), "network");
  assert.equal(said(["ssh_exchange_identification: read: Connection reset by peer"]), "network");
  assert.equal(said(["Host key verification failed."]), "hostkey");
  assert.equal(said(["WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"]), "hostkey");
  assert.equal(said(["root@192.0.2.207: Permission denied (publickey)."]), "auth");
  assert.equal(said(["Bad permissions. Try removing permissions for user: X", "@         WARNING: UNPROTECTED PRIVATE KEY FILE!          @"]), "auth");
  assert.equal(said(["Load key \"C:\\\\k\": invalid format"]), "auth");
  assert.equal(said(["channel_setup_fwd_listener_tcpip: cannot listen to port: 18890", "Could not request local forwarding."]), "forward");
  assert.equal(said(["FATAL ERROR: Network error: Connection timed out"], 1), "network");
  assert.equal(said(["FATAL ERROR: Host key fingerprint does not match configured fingerprint"], 1), "hostkey");
  assert.equal(said(["FATAL ERROR: Host key not in manually configured list"], 1), "hostkey");      // plink -hostkey с чужим отпечатком
  assert.equal(said(["FATAL ERROR: Unable to authenticate to server: Access denied"], 1), "auth");
  assert.equal(said(["FATAL ERROR: Server unexpectedly closed network connection"], 1), "exit");
  assert.equal(said(["something odd"], -1), "start");
});

let failed = 0;
for (const [name, body] of tests) {
  try { body(); console.log("ok   " + name); } catch (error) { failed++; console.log("FAIL " + name + "\n     " + String(error.message).split("\n").slice(0, 6).join("\n     ")); }
}
fs.rmSync(folder, { recursive: true, force: true });
console.log(failed ? `${failed} of ${tests.length} failed` : `${tests.length} passed`);
process.exit(failed ? 1 : 0);
