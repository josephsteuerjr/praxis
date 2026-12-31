"""Assemble a platform from a clean source snapshot and pinned public inputs."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

from source_archive import path_name

FRONTS = ("app", "mobile", "miniapp", "remote", "setup/ui")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def extract_rows(z, prefix, rows, dest):
    for name, row in rows.items():
        target = dest / path_name(name)
        item = z.getinfo(prefix + name)
        if item.file_size != row["size"]:
            raise ValueError("Unexpected input size: " + name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with z.open(item) as src, target.open("xb") as out:
            shutil.copyfileobj(src, out)
        if digest(target) != row["sha256"]:
            raise ValueError("Package input digest differs: " + name)
        mode = row["mode"]
        target.chmod((int(mode, 8) if isinstance(mode, str) else mode) & 0o777)


def fronts(source, donor, work):
    import portable_sources
    tools = work / "tools"
    with zipfile.ZipFile(donor) as z:
        manifest = json.loads(z.read("Helene/verification/manifest.json"))
        native = manifest["bundled_executors"][sys.platform]
        extract_rows(z, "Helene/verification-tools/", native["files"], tools)
    node = tools / native["tools"]["node"]
    npm = tools / "npm/bin/npm-cli.js"
    user_config = work / "npm-user.conf"
    global_config = work / "npm-global.conf"
    user_config.touch()
    global_config.touch()
    env = {k: v for k, v in os.environ.items() if not k.lower().startswith("npm_config_")}
    env.update(npm_config_cache=str(tools / native["npm_cache"]), npm_config_offline="true",
               npm_config_userconfig=str(user_config), npm_config_globalconfig=str(global_config),
               PATH=str(node.parent) + os.pathsep + os.environ["PATH"])
    before = portable_sources.frontend_inputs(source)
    for name in FRONTS:
        directory = source / "desk" / name
        subprocess.run([node, npm, "ci", "--offline", "--include=optional", "--no-audit", "--no-fund"],
                       cwd=directory, env=env, check=True)
    shared = source / "desk/node_modules"
    modules = source / "desk/app/node_modules"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(modules), str(shared))
    else:
        shared.symlink_to(modules, target_is_directory=True)
    commands = []
    for name in FRONTS:
        subprocess.run([node, npm, "run", "build"], cwd=source / "desk" / name, env=env, check=True)
        commands.append({"cwd": "desk/" + name, "argv": ["npm", "run", "build"], "returncode": 0})
    receipt = work / "frontends.json"
    portable_sources.write_receipt(source, receipt, commands[:3], before=before)
    hashes = {}
    for name in ("app/dist", "mobile/dist", "miniapp/dist", "remote/dist", "setup/dist"):
        root = source / "desk" / name
        if not (root / "index.html").is_file():
            raise ValueError("Missing frontend output: " + name)
        for file in sorted(root.rglob("*")):
            if file.is_file():
                hashes[file.relative_to(source).as_posix()] = digest(file)
    return receipt, hashes


def _edition_test_skips(repository, manifest):
    """Publish reviewed case/reason pairs, never infer permission from a run."""
    policy = "desk/qa/update-test-skips.json"
    declarations = json.loads((repository / policy).read_bytes())
    sources = {name: lane["id"] for lane in manifest["lanes"]
               if lane["kind"] in ("unittest", "unittest-file") for name in lane["sources"]}
    additions = {host: {} for host in manifest["executor_locks"]}
    for name, declaration in declarations.items():
        # Check the composed live/ file, not its potentially shadowed upstream.
        if name not in sources or manifest["files"][name]["sha256"] != declaration["sha256"]:
            raise ValueError("Review changed test declaration: " + name)
        prefix = sources[name] + "::" + Path(name).stem + "."
        for group in declaration["skips"]:
            hosts, reason = set(group["platforms"]), group["reason"]
            if not hosts or hosts - {"linux", "darwin", "win32"} or not reason.strip():
                raise ValueError("Invalid test skip declaration: " + name)
            for case in group["cases"]:
                if not re.fullmatch(r"\w+\.test\w+", case):
                    raise ValueError("Expected exact unittest class and method: " + case)
                key = prefix + case
                for host in hosts.intersection(additions):
                    allowed = manifest["allowed_test_skips"].setdefault(host, {})
                    if key in additions[host] or allowed.setdefault(key, reason) != reason:
                        raise ValueError("Conflicting test skip declaration: " + key)
                    additions[host][key] = reason
    manifest["source_declared_edition_test_skips"] = {
        "source": policy, "source_sha256": manifest["files"][policy]["sha256"],
        "source_files": {name: row["sha256"] for name, row in declarations.items()},
        "allowed_test_skips": additions,
    }


def verification(source, donor, work, version):
    from localharness import source_verification_bundle as suite
    with zipfile.ZipFile(donor) as z:
        previous = json.loads(z.read("Helene/verification/manifest.json"))
        wheels = {}
        for native, dep in previous.get("dependencies", {}).items():
            root = work / "wheels" / native
            extract_rows(z, f"Helene/verification/dependencies/{native}/", dep["files"], root)
            (root / "wheels.json").write_text(json.dumps({"packages": dep["packages"]}))
            wheels[native] = root
        evidence = None
        if "retained_evidence" in previous:
            evidence = work / "retained"
            extract_rows(z, "Helene/verification/evidence-inputs/", previous["retained_evidence"]["files"], evidence)
    out = work / "verification"
    suite.build(source, out, version, previous["executor_locks"], wheelhouses=wheels,
                allowed_skips=previous["allowed_test_skips"], native=previous["native_lanes"],
                rebuild=previous["build_lanes"], scripts=previous["script_contracts"], retained_inputs=evidence)
    path = out / "manifest.json"
    data = json.loads(path.read_bytes())
    data["bundled_executors"] = previous["bundled_executors"]
    for key, value in previous.items():
        if key.startswith("source_declared_") and isinstance(value, dict):
            origin = value.get("source")
            if origin and data["files"].get(origin, {}).get("sha256") != value.get("source_sha256"):
                raise ValueError("Review changed source-bound test declarations: " + origin)
            for name, expected in value.get("source_files", {}).items():
                if data["files"].get(name, {}).get("sha256") != expected:
                    raise ValueError("Review changed test declaration: " + name)
            data[key] = value
    _edition_test_skips(out / "repository", data)
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf8")
    return out, digest(path)


def _requirements_by_name(raw):
    result = {}
    for row in raw.decode("utf8").splitlines():
        line = row.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"([A-Za-z0-9._-]+)(?:\[[^]]+\])?\s*==\s*([^\s#]+)", line)
        name = match.group(1) if match else re.split(r"[\s<>=!~\[;]", line, maxsplit=1)[0]
        if not name:
            raise ValueError("Unrecognized runtime dependency: " + line)
        result[re.sub(r"[._-]+", "-", name).lower()] = line
    return result


def _unsatisfied_requirements(python, requirements):
    code = """
import importlib.metadata as md
import json
import sys
from pip._vendor.packaging.requirements import Requirement
missing = []
for line in json.load(sys.stdin):
    line = line.split('#', 1)[0].strip()
    if not line:
        continue
    requirement = Requirement(line)
    try:
        installed = md.version(requirement.name)
    except md.PackageNotFoundError:
        missing.append(line)
    else:
        if not requirement.specifier.contains(installed, prereleases=True):
            missing.append(line)
print(json.dumps(missing))
"""
    done = subprocess.run([str(python), "-I", "-c", code], input=json.dumps(requirements),
                          text=True, capture_output=True, check=True,
                          env={**os.environ, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    return json.loads(done.stdout)


def dependency_overlay(donor, source, work, platform):
    import deskpkg
    import portable_refresh

    flavor = "linux" if platform in ("debian", "fedora") else platform
    current = ("\n".join(deskpkg.requirements(flavor)) + "\n").encode()
    current_core = (source / "helene/core/requirements.txt").read_bytes()
    with zipfile.ZipFile(donor) as archive:
        previous = archive.read("Helene/app/requirements-desk.txt")
        combined = archive.read("Helene/requirements.txt")
        old_core = combined.split(b"\n# H\xc3\xa9l\xc3\xa8ne channel/runtime\n", 1)[0]
        if previous == current and old_core.rstrip() == current_core.rstrip():
            return None, ""
        old = {**_requirements_by_name(old_core), **_requirements_by_name(previous)}
        new = {**_requirements_by_name(current_core), **_requirements_by_name(current)}
        if old == new:
            return None, ""
        donor_runtime = work / "runtime-input"
        for info in archive.infolist():
            name = info.filename.removeprefix("Helene/")
            if not name.startswith("runtime/") or info.is_dir():
                continue
            target = donor_runtime / path_name(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
            target.chmod((info.external_attr >> 16) & 0o777 or 0o644)
    python = donor_runtime / ("runtime/python.exe" if platform == "windows" else "runtime/bin/python3")
    if not python.is_file():
        raise ValueError("The donor has no packaged Python for dependency installation")
    site = donor_runtime / "runtime/Lib/site-packages"
    if platform != "windows":
        found = list((donor_runtime / "runtime/lib").glob("python*/site-packages"))
        if len(found) != 1:
            raise ValueError("Cannot identify the donor runtime site-packages")
        site = found[0]
    if not site.is_dir():
        raise ValueError("The donor runtime site-packages is missing")
    changed = {name for name in old.keys() & new.keys() if old[name] != new[name]}
    additions = set(new) - set(old)
    # 3.3 declared av for the optional Whisper component only. The desktop
    # interpreter has no PyAV payload. Never overlay an existing copy or
    # replace a donor version, including partially installed shared libraries.
    if ("av" in changed and old["av"] == "av<15" and new["av"] == "av==18.0.0"
            and not any(re.match(r"^av(?:$|[.-])", p.name, re.I) for p in site.iterdir())):
        changed.remove("av")
        additions.add("av")
    affected = sorted(changed | additions)
    unsatisfied = _unsatisfied_requirements(python, [new[name] for name in affected])
    unsatisfied_names = set(_requirements_by_name("\n".join(unsatisfied).encode()))
    bad_changed = sorted(changed & unsatisfied_names)
    if bad_changed:
        raise ValueError("Changed runtime dependency versions need a new native donor: " + ", ".join(bad_changed))
    stale = sorted(unsatisfied_names - additions)
    if stale:
        raise ValueError("The donor runtime does not satisfy its declared dependencies: " + ", ".join(stale))
    unpinned = sorted(name for name in additions & unsatisfied_names if "==" not in new[name])
    if unpinned:
        raise ValueError("New runtime dependencies must have exact == pins: " + ", ".join(unpinned))
    missing = unsatisfied
    if not missing:
        return None, ""
    overlay = work / "runtime-overlay"
    target = overlay / site.relative_to(donor_runtime)
    target.mkdir(parents=True)
    subprocess.run([str(python), "-m", "pip", "install", "--only-binary=:all:",
                    "--no-compile", "--no-warn-script-location", "--target", str(target), *missing], check=True,
                   env={**os.environ, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    files = {}
    for file in sorted(target.rglob("*")):
        if file.is_symlink():
            raise ValueError("Runtime overlay accepts regular files only")
        if not file.is_file():
            continue
        name = (Path("runtime") / file.relative_to(overlay / "runtime")).as_posix()
        if (donor_runtime / name).exists():
            raise ValueError("New runtime dependency collides with donor payload: " + name)
        files[name] = {"sha256": digest(file), "size": file.stat().st_size,
                       "mode": "100755" if file.stat().st_mode & 0o100 else "100644"}
    if not files:
        raise ValueError("Dependency installation produced an empty runtime overlay")
    manifest = overlay / "manifest.json"
    manifest.write_text(json.dumps({"format": "helene-portable-runtime-overlay.v1", "platform": platform,
        "inputs": {"requested": missing, "donor_sha256": digest(donor),
                   "requirements_sha256": hashlib.sha256(current).hexdigest()}, "files": files},
        indent=2, sort_keys=True), encoding="utf8")
    return overlay, portable_refresh.digest(manifest)


def build(source, work, output, version, target, inputs, fetch):
    import portable_refresh
    from build_server_bundle import build as server_build
    item = inputs["targets"][target]
    donor = fetch(item)
    is_server = target == "server-linux-arm64"
    pin = json.loads((source / "desk/localharness/relay-release.json").read_bytes())
    donor_pin = inputs.get("relay", pin)
    with zipfile.ZipFile(donor) as z:
        meta = json.loads(z.read("Helene/python-app.json"))
        relay = json.loads(z.read("Helene/relay-product/BUILD-PASSPORT.json"))
        if meta.get("version") != inputs["version"] or relay["version"] != donor_pin["version"]:
            raise ValueError("Input version or bundled relay differs from the pinned release")
        expected = {"debian-x86_64":"linux-x86_64", "fedora-x86_64":"linux-x86_64",
                    "server-linux-arm64":"linux-arm64"}.get(target, target)
        if meta.get("target") != expected or bool(meta.get("server")) != is_server:
            raise ValueError("Wrong input platform for " + target)
        if (meta.get("distribution") == "fedora") != target.startswith("fedora-"):
            raise ValueError("Wrong desktop distribution for " + target)
        if relay["native_platform"] != expected or relay["source_commit"] != inputs["source_commit"]:
            raise ValueError("Relay architecture or input release differs from target")
        commit, filename, wanted = relay["base_commit"], relay["binary"]["name"], relay["binary"]["sha256"]
        if is_server and (relay.get("format") != "helene-server-relay.v1" or relay.get("target") != expected
                          or filename != "praxis-relay-headless" or relay.get("sha256") != wanted):
            raise ValueError("Inconsistent server relay passport")
        if commit != donor_pin["source_commit"] or "/" in path_name(filename):
            raise ValueError("Qualify an input with the selected relay first")
        with z.open("Helene/relay-product/" + filename) as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != wanted:
                raise ValueError("Native relay bytes differ from the build passport")
    system = {"win32":"windows", "darwin":"macos", "linux":"linux"}.get(sys.platform)
    arch = {"amd64":"x86_64", "aarch64":"arm64"}.get(platform.machine().lower(), platform.machine().lower())
    host = f"{system}-{arch}"
    if not is_server and host != item["host"]:
        raise ValueError(f"Run {target} on {item['host']} (current host {host})")
    if target.startswith("fedora-") and platform.freedesktop_os_release().get("ID") != "fedora":
        raise ValueError("Use a Fedora builder for the Fedora desktop")
    tool_target = target if not is_server else {"linux-x86_64":"debian-x86_64"}.get(host, host)
    if tool_target not in inputs["targets"]:
        raise ValueError("Cross-assemble the ARM server on a supported desktop builder")
    tool_input = donor if tool_target == target else fetch(inputs["targets"][tool_target])
    from embedded import compile_relay
    native_relay = compile_relay(source, work, expected, is_server)
    passport = json.loads((native_relay / "BUILD-PASSPORT.json").read_bytes())
    if passport["version"] != pin["version"] or passport["base_commit"] != pin["source_commit"]:
        raise ValueError("Compiled relay does not match the edition pin")
    receipt, output_hashes = fronts(source, tool_input, work)
    if is_server:
        relay = native_relay
        built = server_build(source, work / "server", version=version, arch="arm64", relay=relay)
    else:
        bundle, bundle_hash = verification(source, donor, work, version)
        kind = target.split("-")[0]
        bootstrap = None
        if kind == "windows":
            from windows_archive_entry import bootstrap_matches, launcher
            with zipfile.ZipFile(donor) as archive:
                previous = json.loads(archive.read("Helene/helene-bootstrap.json"))
            if not bootstrap_matches(previous, source/"desk") or previous.get("icon_sha256") != digest(source/"desk/shell/icons/icon.ico"):
                manifest = source/"desk/python-launcher/Cargo.toml"
                subprocess.run(["cargo", "fetch", "--locked", "--manifest-path", str(manifest)], check=True)
                native = work/"windows-bootstrap"
                native.mkdir()
                bootstrap = launcher(native)
        overlay, overlay_sha256 = dependency_overlay(donor, source, work, kind)
        vps = os.environ.get('HELENE_VPS_RELAY')
        if not vps and target != 'debian-x86_64':
            raise ValueError('Set HELENE_VPS_RELAY to the Linux x64 relay from this same commit (release/README.md)')
        plan, changes, removed = portable_refresh.plan(
            donor, source, version, kind, expected_sha256=item["sha256"], frontend_receipt=receipt,
            verification_bundle=bundle, verification_sha256=bundle_hash, windows_bootstrap=bootstrap,
            runtime_overlay=overlay, runtime_overlay_sha256=overlay_sha256, relay_dir=native_relay,
            vps_relay_dir=Path(vps) if vps else native_relay)
        built = work / item["asset"].replace(inputs["version"], version, 1)
        portable_refresh.build(donor, built, plan, changes, removed, expected_plan=plan["sha256"])
    with zipfile.ZipFile(built) as z:
        origin = json.loads(z.read("Helene/RELEASE-ORIGIN.json"))
        for file in native_relay.iterdir():
            if z.read("Helene/relay-product/" + file.name) != file.read_bytes():
                raise ValueError("Embedded relay drift in package: " + file.name)
        if not is_server:
            metadata = json.loads(z.read("Helene/python-app.json"))
            if metadata.get("bundled_relay_source_commit") != passport["upstream_commit"]:
                raise ValueError("Final desktop archive points to different relay sources")
        guide = z.read("Helene/START-HERE.md").decode()
        if (origin["version"] != version or origin["source_commit"] != json.loads((source/"RELEASE-ORIGIN.json").read_bytes())["commit"]
                or origin["source_archive"] not in guide or origin["map"] not in guide
                or hashlib.sha256(z.read("Helene/" + origin["map"])).hexdigest() != origin["map_sha256"]):
            raise ValueError("Final archive entry does not match its sources")
    shutil.copyfile(built, output / built.name)
    return {"asset": built.name, "sha256": digest(built), "size": built.stat().st_size,
            "target": target, "source_commit": origin["source_commit"], "built_on": host,
            "frontends": output_hashes, "input_sha256": item["sha256"]}
