"""Build only the dedicated Atlanta overlay from the verified v9 files."""
import hashlib
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
BASE = {
    "serverapp.py": "3cada1a5867b47bd65872d669896094047b47cc2bdbe75adf0dc381e29c38b5e",
    "serverapp.html": "2d5ed54b7b53a474ccd21443723325aeebfef3765377af7716ec4d152e184e10",
    "serverapp_static/atlanta.js": "e9021efa7e5fdd73af40686c0e6fdb36b27b93717ab4ed22154c43d3d6845843",
    "serverapp_static/atlanta.css": "8d99dcc24c77b070f49741bdebfa6c85fdf803b2ac8d70af588d9c0a285044ec",
    "serverapp_static/sw.js": "1a9bfda73750404590a516ae7fbc5576adef2844ff4877cdf53300b20f9497f3",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def replace(text, before, after, count=1):
    if text.count(before) != count:
        raise ValueError("unexpected upstream version")
    return text.replace(before, after)


def build(root, dest):
    data = {}
    for name, digest in BASE.items():
        file = (root / name).read_bytes()
        if sha(file) != digest:
            raise ValueError("review upstream changes to " + name)
        data[name] = file.decode("utf-8")
    del data["serverapp.py"]
    html = replace(data["serverapp.html"], "?v=9", "?v=10", 2)
    html = replace(html, "if (/tgWebApp/.test(location.hash) || window.TelegramWebviewProxy)",
                   'if (!location.hash.startsWith("#join=") && (/tgWebApp/.test(location.hash) || window.TelegramWebviewProxy))')
    html = replace(html, "Вставь ссылку связи: в ней лежит ключ этого устройства.", "Вставь ссылку для входа в Атланту.")
    html = replace(html, 'class="gate-input" type="text"', 'class="gate-input" type="password" autocomplete="off"')
    html = replace(html, 'placeholder="https://srv…/#s=…" aria-label="Ссылка связи"',
                   'placeholder="Ссылка для входа" aria-label="Ссылка для входа" enterkeyhint="go"')
    data["serverapp.html"] = html
    sw = replace(data["serverapp_static/sw.js"], "?v=9", "?v=10", 2)
    sw = replace(sw, 'if (url.origin !== location.origin) return;',
                 'if (url.origin !== location.origin || url.hash) return;')
    sw = replace(sw, 'c.put(req, r.clone());',
                 'c.put(url.pathname === "/" ? "/" : url.pathname + url.search, r.clone()).catch(() => {});')
    data["serverapp_static/sw.js"] = replace(sw, "atlanta-shell-v9", "atlanta-shell-v10")
    js = data["serverapp_static/atlanta.js"]
    start = js.index("async function linkFromText(text) {")
    end = js.index("/* ---", start)
    js = js[:start] + (HERE / "login.js").read_text(encoding="utf-8") + "\n" + js[end:]
    js = replace(js, "async function boot() {", "async function boot() {\n  pendingInvite = takeInvite();")
    js = replace(js, '  try { await api("/api/overview"); ok = true; } catch (_) {}',
                 '  if (sessionTok || TG) { try { await api("/api/overview"); ok = true; } catch (_) {} }')
    data["serverapp_static/atlanta.js"] = replace(js, "if (ok) startApp(); else showGate();",
                                                 'if (ok) { pendingInvite = ""; startApp(); } else showGate();')
    data["serverapp_static/atlanta.css"] += (HERE / "login.css").read_text(encoding="utf-8")
    data["pairing.py"] = (HERE / "pairing.py").read_text(encoding="utf-8")
    hashes = {}
    for name, text in data.items():
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        hashes[name] = sha(target.read_bytes())
    manifest = {"version": 10, "original": BASE, "output": hashes}
    (dest / "files.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode("ascii"))
    return manifest


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
