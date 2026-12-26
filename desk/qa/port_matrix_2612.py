"""Offline Hélène source-selection gate. See desk/docs/port-matrix-2612.md."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
DESK = ROOT / 'desk'
sys.path[:0] = [str(ROOT / 'release'), str(DESK), str(DESK / 'installer'), str(DESK / 'server/updater')]
import build as release_build
import build_server_bundle as server
import deskpkg
from localharness import python_platform
import portable_refresh as desktop
import portable_sources as sources
import privacy
import source_archive
import updater

# Supported deliveries, not a list inferred from whichever ones survived an edit.
TARGETS = {
    'windows-x86_64': 'windows-x86_64', 'macos-arm64': 'macos-arm64',
    'macos-x86_64': 'macos-x86_64', 'debian-x86_64': 'linux-x86_64',
    'fedora-x86_64': 'linux-x86_64', 'server-linux-arm64': 'linux-arm64',
}
CLIENTS = {'app': 'static', 'mobile': 'mobile', 'miniapp': 'miniapp'}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def deliveries(core):
    lock = json.loads((ROOT / 'release/inputs.json').read_bytes())
    targets = lock['targets']
    require(targets.keys() == TARGETS.keys(), 'Review changed release targets')
    workflow = (ROOT / '.github/workflows/helene-release-kit.yml').read_text(encoding='utf8')
    choices = re.search(r'(?m)^\s*options:\s*\[([^\]]+)\]', workflow)
    matrix = re.search(r"inputs.target == 'all' && '(\[.*?\])'", workflow)
    require(choices and {s.strip() for s in choices[1].split(',')} == {'all', *targets}, 'CI target choices differ')
    require(matrix and sorted(json.loads(matrix[1])) == sorted(targets), 'CI all-target matrix differs')
    version = lock['version']  # Donor names, not a claim to have built a new version.
    assets = []
    for name, runtime in TARGETS.items():
        item = targets[name]
        require(item['size'] > 0 and re.fullmatch('[0-9a-f]{64}', item['sha256']) and
                item['url'].endswith('/' + item['asset']), 'Invalid donor declaration: ' + name)
        assets.append(dict(name=item['asset'], digest='sha256:' + item['sha256'],
                           browser_download_url=item['url'], size=item['size']))
        kind = name.split('-')[0]
        if kind == 'server':
            deps = server.requirements(core)
            require(item['host'] == name and b'pywebview' not in deps, 'Wrong server flavor')
        else:
            require(kind in desktop.PLATFORMS and item['host'] == runtime, 'Wrong builder: ' + name)
            flavor = kind if kind in ('debian', 'fedora') else None
            require(python_platform.asset_name(version, runtime, flavor) == item['asset'], 'Updater mismatch: ' + name)
            _, deps = desktop._requirements(ROOT, core, kind)
            require(b'pywebview' in deps, 'Missing desktop UI dependency: ' + name)
        require(deps.startswith(core['requirements.txt'].data) and
                set(deskpkg.DEPS_CHANNEL + deskpkg.DEPS_RUNNER) <= set(deps.decode().splitlines()),
                'Missing channel or runner dependency: ' + name)
    # x64 Linux servers also use the general ZIP when no separate server asset exists.
    for machine, name in [('aarch64', 'server-linux-arm64'), ('x86_64', 'windows-x86_64')]:
        row = updater.pick_release({'tag_name': 'v' + version, 'assets': assets}, 'Helene', machine=machine)
        require((row['asset'], row['sha256']) == (targets[name]['asset'], targets[name]['sha256']),
                'Wrong server update input: ' + machine)
    desktop_only = [a for a in assets if a['name'] != targets['server-linux-arm64']['asset']]
    try:
        updater.pick_release({'tag_name': 'v' + version, 'assets': desktop_only}, 'Helene', machine='arm64')
    except updater.UpdateError:
        pass
    else:
        raise ValueError('ARM server selected a desktop payload')
    return {name: row['asset'] for name, row in targets.items()}


def check_entries(entries, origins):
    require(entries.keys() == origins.keys(), 'Missing source attribution')
    seen = {}
    for name, entry in entries.items():
        source_archive.path_name(name)
        folded = unicodedata.normalize('NFD', name).casefold()
        require(seen.setdefault(folded, name) == name, f'Case/Unicode alias: {name} / {seen[folded]}')
        origin = origins[name]
        privacy.check(origin, entry.data)
        require(entry.data == (ROOT / origin).read_bytes(), 'Source bytes differ: ' + name)


def selection(built):
    core, origins = sources.compose_core(ROOT)
    app, apps = (sources.application if built else sources.application_sources)(ROOT)
    check_entries(core, origins)
    check_entries(app, apps)
    required = {'agent.py', 'memory_life.py', 'memory_provenance.py', 'frame_epoch.py',
                'group_compaction.py', 'frame_continuation.py', 'work_cases.py', 'work_origin.py',
                'work_delivery.py', 'work_agenda.py', 'work_hand.py', 'agenda_runs.py',
                'tool_language_registry.json', 'native_tool_language_registry.json',
                *(f'frame_text/{lang}.json' for lang in ('ru', 'en', 'fr', 'zh'))}
    # Cover the whole overlay, including additions not yet committed, not just anchor files.
    required.update(name for name in sources.scan(ROOT / 'helene/core')
                    if not name.startswith('relay/') and not name.endswith('.lock'))
    for name in sorted(required):
        require(origins.get(name) == 'helene/core/' + name, 'Missing or shadowed overlay: ' + name)
    for prefix in ('localharness', 'deskd', 'server', 'resources', 'resources/soul'):
        for name in sources.scan(DESK / prefix):
            rel = prefix + '/' + name
            dest = rel if prefix == 'server' else 'app/' + rel
            require(apps.get(dest) == 'desk/' + rel, 'Missing application source: ' + rel)
    config = json.loads(app['server/helene.server.json'].data)
    require(config['code'] == 'tree' and config['tree'] == 'data', 'Server code/profile layout changed')
    for name in (config['app'], config['runner'], 'app/deskapp.py', 'app/localharness/runner.py',
                 'app/localharness/case_dispatch.py', 'app/localharness/case_delivery.py',
                 'app/deskd/work_status.py', 'app/deskd/agenda.py', 'server/serverboot.py',
                 *(f'app/lang/{lang}.json' for lang in ('ru', 'en', 'fr', 'zh'))):
        require(name in app, 'Missing runtime entry: ' + name)
    require(sources.FRONTS == CLIENTS and set(release_build.FRONTS) == {*CLIENTS, 'remote', 'setup/ui'},
            'Review changed frontend mapping')
    inputs = sources.frontend_inputs(ROOT)
    for name in ('desk/ui-kit/window/views/plans.ts', 'desk/ui-kit/window/api.ts',
                 *(f'desk/{front}/src/main.ts' for front in CLIENTS)):
        require(name in inputs, 'Frontend input omitted: ' + name)
    if built:
        for front, target in CLIENTS.items():
            prefix = 'app/' + target + '/'
            dist = sources.scan(DESK / front / 'dist', strict=True)
            require({n.removeprefix(prefix) for n in app if n.startswith(prefix)} == dist.keys(),
                    'Browser file set differs: ' + front)
            for name, entry in dist.items():
                require(app[prefix + name] == entry and apps[prefix + name] == f'desk/{front}/dist/{name}',
                        'Browser output differs: ' + front + '/' + name)
            for route in (b'/api/work-status', b'/api/agenda'):
                require(any(route in entry.data for n, entry in dist.items() if n.endswith('.js')),
                        f'No Work API reference {route!r} in {front} JS')
    return core, app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--built', action='store_true', help='require and inspect the three local dist trees')
    parser.add_argument('--release-paths', action='store_true', help='also require HEAD names to pass source ZIP policy')
    args = parser.parse_args()
    core, app = selection(args.built)
    report = dict(scope='working tree selection, not native execution', core=len(core), application=len(app),
                  built_clients=list(CLIENTS) if args.built else None, donor_routes=deliveries(core),
                  server_x64='general ZIP fallback', native_qualified=False, release_paths_checked=False)
    if args.release_paths:
        for name in source_archive.rows(ROOT):
            privacy.check(name, b'')  # Name policy only. Source builds also check each blob.
        report['release_paths_checked'] = True
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
