"""Build the edition's headless relay from the same sealed source as the application."""
from pathlib import Path
import base64
import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import tomllib
import wave
import zipfile


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def probe(command):
    def check(samples, allowed):
        stream = io.BytesIO()
        with wave.open(stream, "wb") as w:
            w.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            w.writeframes(bytes(samples * 2))
        data = base64.b64encode(stream.getvalue()).decode("ascii")
        content = [{"type": "image_url", "image_url": {"url": "https://example.org/a.jpg"}},
                   {"type": "input_audio", "input_audio": {"format": "wav", "data": data}},
                   {"type": "text", "text": "test"}]
        request = {"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": content}]}
        result = subprocess.run([*command, "check-media"], input=json.dumps(request).encode(),
                                capture_output=True, timeout=120)
        if allowed:
            if result.returncode or json.loads(result.stdout) != {
                    "parts": ["input_image", "input_audio", "input_text"], "completion": True}:
                raise RuntimeError("Packaged relay rejected a complete 600-second clip")
        elif result.returncode == 0 or b"invalid media" not in result.stderr:
            raise RuntimeError("Missing audio duration fence")
    check(9600000, True)
    check(9600001, False)


def edition_pin(source):
    # The published release pin identifies the upstream, not Hélène's local
    # modifications. Bind the latter separately to the sealed source archive.
    pin = json.loads((source / "desk/localharness/relay-release.json").read_bytes())
    src = source / "release/embedded-relay"
    package = tomllib.loads((src / "Cargo.toml").read_text(encoding="utf8"))["package"]
    lock = tomllib.loads((src / "Cargo.lock").read_text(encoding="utf8"))["package"]
    versions = [p["version"] for p in lock if p["name"] == "praxis-relay" and "source" not in p]
    if (package["name"] != "praxis-relay" or versions != [package["version"]]
            or package["version"] != pin["version"]
            or pin["source_commit"] != "d50169b610e0243ce8b61961038603fed6f4bdf0"):
        raise ValueError("Embedded relay source and standalone release pin disagree")
    return pin


def compile_relay(source, work, target, server):
    pin = edition_pin(source)
    src = source / "release/embedded-relay"
    out = work / "relay"
    out.mkdir()
    with zipfile.ZipFile(out / "source.zip", "x", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(src.rglob("*")):
            if path.is_file():
                info = zipfile.ZipInfo(path.relative_to(src).as_posix())
                z.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    env = dict(os.environ, CARGO_TARGET_DIR=str(work / "rust"), CARGO_INCREMENTAL="0")
    # Relay's test fixtures share process state. Use its standalone CI order;
    # keep the names of failures visible even when no passport can be written.
    tests = subprocess.run(["cargo", "test", "--lib", "--locked", "--", "--test-threads=1"],
                           cwd=src, env=env, stdout=subprocess.PIPE)
    log = tests.stdout
    if tests.returncode:
        print(log.decode("utf8", "replace"), flush=True)
        tests.check_returncode()
    print(log.decode("utf8", "replace").splitlines()[-2:])
    cmd = ["cargo", "build", "--release", "--locked"]
    build = work / "rust"
    launcher = []
    if server and platform.machine().lower() not in ("arm64", "aarch64"):
        triple = "aarch64-unknown-linux-gnu"
        cmd.extend(["--target", triple])
        env.update(CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER="aarch64-linux-gnu-gcc",
                   CC_aarch64_unknown_linux_gnu="aarch64-linux-gnu-gcc",
                   PKG_CONFIG_ALLOW_CROSS="1",
                   PKG_CONFIG_LIBDIR_aarch64_unknown_linux_gnu="/usr/lib/aarch64-linux-gnu/pkgconfig")
        build /= triple
        launcher = ["qemu-aarch64", "/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1",
                    "--library-path", "/usr/lib/aarch64-linux-gnu:/lib/aarch64-linux-gnu"]
    subprocess.run(cmd, check=True, cwd=src, env=env)
    for name in ("NOTICE", "LICENSE", "LICENSE-APACHE", "README.md"):
        shutil.copyfile(src / name, out / name)
    name = "praxis-relay-headless" + (".exe" if os.name == "nt" else "")
    shutil.copy2(build / "release" / name, out / name)
    probe([*launcher, str(out / name)])
    origin = json.loads((source / "RELEASE-ORIGIN.json").read_bytes())
    passport = dict(product="praxis-relay", version=pin["version"], edition="helene-" + origin['version'],
                    base_commit=pin["source_commit"], upstream_commit=pin["source_commit"],
                    source_commit=origin['commit'], source_archive_sha256=digest(out / "source.zip"),
                    native_platform=target, binary=dict(name=name, sha256=digest(out / name)),
                    qualification=dict(scope="cargo test --locked --lib, check-media", audio_limit=600,
                                       tests_sha256=hashlib.sha256(log).hexdigest()))
    if server:
        passport.update(format="helene-server-relay.v1", target=target, sha256=digest(out / name))
    (out / "BUILD-PASSPORT.json").write_text(json.dumps(passport, indent=2), encoding="utf8")
    return out
