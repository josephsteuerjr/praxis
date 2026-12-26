"""Offline Windows ZIP-to-ZIP smoke: one local change, real verification and startup rollback.

Run with Python 3.11+ and *trusted* portable Windows packages, for example:
python desk/qa/upgrade_wave5.py --old Helene-3.6.0.zip --new Helene-3.7.0.zip \
  --sha256 <publisher-sha256-of-new> --work C:\\qa\\unique-empty-location

Defaults to 3.6.0 -> 3.7.0; use --old-sha256, --from-version, --to-version
for a different compatible direct-update pair, including same-version rehearsal.
Use a new (absent) short directory per run. Leaves evidence and both expanded
packages there. The desktop/agent, network and semantic reviewer are NOT run.
The reviewer fixture checks exact one-file composition; never use its synthetic
profile/receipts with an actual installation. Tests use the publisher's normal
selection and executor, not a replacement suite. No interactive trial or commit.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import zipfile

OLD_SHA = '19c704f6437f82659e4eb5815238df7bb9c5db6b9ef962cec7e9174981d02c97'
FILE = 'keat_control.py'
EDIT = b'\n# Disposable update fixture: authored local setting\nLOCAL_LABEL = "violet"\n'
DATA = {'settings.json': b'{"label":"violet"}\n', 'memory/owner.bin': b'KEEP\x00MEMORY'}


def check(ok, message):
    if not ok:
        raise AssertionError(message)


def report(event, **values):
    print(json.dumps({'event': event, **values}, sort_keys=True), flush=True)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load(path):
    return json.loads(path.read_text(encoding='utf8'))


def inspect_install(old, tree, expected, version):
    from localharness import app_migration, source_merge, update_composition
    check(load(old/'python-app.json')['version'] == version, 'wrong installed version')
    agent, = app_migration.discover(old)['agents']
    code = Path(agent['code']).resolve()
    check(code.is_relative_to(old) and Path(agent['tree']).resolve() == tree, 'profile or source moved outside target')
    check(source_merge.signature(source_merge.inventory(code)) == expected['core'], 'selected source inventory changed')
    check(source_merge.signature(update_composition.app_inventory(old/'app')) == expected['app'], 'application inventory changed')
    for name, content in DATA.items():
        check((tree/name).read_bytes() == content, 'changed owner data: ' + name)
    if 'config' in expected:
        check(digest(old/'helene.json') == expected['config'], 'old configuration not restored')


def start(old, tree, root, archive, version):
    from localharness import code_transition, source_merge, program_state, python_updates, source_admission
    from localharness import update_source, update_composition, python_platform, update_extensions
    from localharness.package_notice import write
    for name, data in DATA.items():
        (tree/name).parent.mkdir(parents=True, exist_ok=True)
        (tree/name).write_bytes(data)
    write(old/'helene.json', {'mode': 'local', 'code': str(old/'tree'), 'tree': str(tree), 'setup_complete': False})
    with (old/'tree'/FILE).open('ab') as stream:
        stream.write(EDIT)
    before = {'core': source_merge.signature(source_merge.inventory(old/'tree')),
              'app': source_merge.signature(update_composition.app_inventory(old/'app')),
              'config': digest(old/'helene.json')}
    inspect_install(old, tree, before, installed_version)
    write(root/'before.json', before)
    dest = program_state.staging(old, 'wave5')
    check(dest.resolve().is_relative_to(root) and program_state.staging_belongs(old, dest), 'invalid stage')
    dest.mkdir()
    python_updates._extract(archive, dest)
    new = dest/'Helene'
    check(load(new/'python-app.json')['version'] == version, 'wrong incoming version')
    report('unpacked', version=version)
    source_admission.activate(new)
    update_source.select(old, new, 'preserve', by='window', require_review=True)
    python_platform.require_runtime(new, old)
    update_extensions.check(old, new, force=False)
    plan = code_transition.preflight(old, new, notify=False)
    row, = plan['plans']
    check(plan['state'] == 'needs_resolution' and row['state'] == 'waiting_agent', 'not held before agent')
    directory = Path(row['directory'])
    check(directory.is_relative_to(tree) and Path(row['source']) == old/'tree', 'wrong selected plan')
    check(not load(directory/'pipeline.json').get('review_id'), 'unexpected reviewer')
    inspect_install(old, tree, before, installed_version)
    write(root/'paths.json', {'new': str(new), 'directory': str(directory)})
    report('held_before_finish', plan=directory.name)


def expected_merge(directory, new):
    from localharness import source_merge, update_composition
    plan = source_merge.validate_inputs(directory)
    def edited(side):
        inventory = dict(plan['files'][side])
        body = (directory/side/FILE).read_bytes()
        inventory[FILE] = {**inventory[FILE], 'sha256': hashlib.sha256(body + EDIT).hexdigest()}
        return inventory
    check(not plan['conflicts'] and plan['files']['local'] == edited('base'), 'not exactly the isolated owner edit')
    check(plan['files']['incoming'] == load(new/'code-upstream.json')['files'], 'upstream mismatch')
    result = source_merge.inventory(directory/'result')
    check(result == edited('incoming'), 'merged core must equal incoming plus exactly the owner edit')
    app = update_composition.app_inventory(update_composition.app_root(directory))
    check(app == update_composition.app_inventory(new/'app'), 'unrequested application edits')
    return {'core': source_merge.signature(result), 'app': source_merge.signature(app)}


class FixtureForge:
    """Only the model/Forge boundary is scripted. No invented launcher or pipeline result."""
    SELF_REVIEW_API = SOURCE_UPDATE_API = 1

    def __init__(self, root, new, directory):
        self.root, self.new, self.directory = root, new, directory

    def _unit_dir(self, task, kind, unit):
        return self.root/task/kind/unit

    def _unit_state(self, directory):
        return load(Path(directory)/'state.json')

    def self_review_task(self, task, snapshot, sha, worker, parallel):
        from localharness.self_review import validate_snapshot
        subject = validate_snapshot(snapshot, sha)
        check(not subject.get('gaps'), 'offline review snapshot incomplete')
        check(subject['merge_identity']['plan_id'] == self.directory.name, 'reviewing wrong merge')
        expected_merge(self.directory, self.new)
        self.sha = sha

    def agent(self, task, action, agent_id, **kwargs):
        from localharness.package_notice import write
        check(action == 'spawn', 'unexpected reviewer command')
        unit = self._unit_dir(task, 'agents', agent_id)
        unit.mkdir(parents=True)
        write(unit/'request.json', {'brief': kwargs['brief']})
        decision = {'verdict': 'clear', 'subject_sha256': self.sha, 'findings': [], 'gaps': [],
                    'summary': 'OFFLINE QA FIXTURE ONLY: exact incoming code plus one known owner edit; no semantic judgment.'}
        write(unit/'result.json', {'status': 'done', 'complete': True, 'snapshot_verified': True,
                                   'subject_sha256': self.sha, 'result': json.dumps(decision)})
        write(unit/'state.json', {'status': 'done'})
        return 'offline fixture'


def verify(old, tree, root, new, directory, version, lanes):
    from localharness import source_update_host, source_update as pipeline, self_review, owner_stop
    from localharness import update_composition, source_update_launcher as launcher
    from localharness.package_notice import write
    binding = source_update_host.verified_runtime(new)
    binding['plan_id'] = directory.name
    owner_stop.configure(tree)
    operation = pipeline.ensure(tree, old, old/'tree', directory, version, coordinator=binding)
    operation['verification_executor'] = {'parallel_lanes': lanes}
    pipeline._persist(directory, operation)
    update_composition.prepare(directory, operation)
    write(root/'after.json', expected_merge(directory, new))
    progress = directory/'pipeline.json'
    pipeline.command(tree, 'finish')
    op = load(progress)
    check(op['state'] == 'verification_requested', op.get('finish_error') or op['state'])
    report('verification_requested', lanes=lanes)
    forge = FixtureForge(root/'qa-critic', new, directory)
    service = self_review.Service(tree, old/'tree', old, forge, coordinator=binding)
    while op['state'] == 'verification_requested':
        pipeline.tick(tree, forge, service, coordinator=binding)
        op = load(progress)
        if op['state'] == 'verification_requested':
            time.sleep(1)
    check(op['state'] == 'review_requested', op.get('error') or op.get('verification_error') or op['state'])
    try:
        pipeline.validate_ready(directory)
    except ValueError as exc:
        check('no current reviewed candidate' in str(exc), str(exc))
    else:
        raise AssertionError('verification allowed installation without review')
    inspect_install(old, tree, load(root/'before.json'), installed_version)
    report('held_without_review')
    verified = launcher.validate(op, directory)
    execution, = verified['executions'].values()
    report('actual_battery', tier=execution['selection']['tier'], lanes=execution['lane_states'],
           cases=execution['case_states'], execution_pass=execution['execution_pass'],
           diagnostic=execution['test_diagnostic'][:320], receipt=execution['receipt_sha256'])
    check(verified['execution_pass'], 'red verification: no fixture approval')
    pipeline.tick(tree, forge, service, coordinator=binding)
    op = load(progress)
    check(op['state'] == 'reviewing', op.get('error') or op['state'])
    service.tick(review_ids={op['review_id']})
    pipeline.tick(tree, forge, service, coordinator=binding)
    op = load(progress)
    check(op['state'] == 'ready_to_apply', op.get('error') or op['state'])
    pipeline.validate_ready(directory)
    report('offline_fixture_review', subject=op['subject_sha256'])


def stage(phase, archive, version, lanes):
    root = Path.cwd().resolve()
    old, tree = root/'Helene', root/'d'
    check(Path.home().resolve() == root/'u', 'profile not isolated')
    import localharness.python_source_updater as updater
    check(Path(updater.__file__).resolve().is_relative_to(root), 'host code imported')
    if phase == 'start':
        return start(old, tree, root, archive, version)
    paths = load(root/'paths.json')
    new, directory = Path(paths['new']), Path(paths['directory'])
    if phase == 'verify':
        return verify(old, tree, root, new, directory, version, lanes)
    if phase == 'prepare':
        from localharness import code_transition
        code_transition.validate(new)
        check(code_transition.preflight(old, new, notify=False)['state'] == 'ready', 'old host lost review')
        prepared = updater.prepare_install(old, new)
        check(not prepared['note']['copied_data'], 'unexpected profile copy')
        inspect_install(old, tree, load(root/'before.json'), installed_version)
        report('prepared')
    elif phase == 'apply':
        updater.install(old, new)
        check(updater.active_update(old).is_file(), 'no pending startup journal')
        inspect_install(old, tree, load(root/'after.json'), version)
        report('applied', version=version)
    elif phase == 'rollback':
        inspect_install(old, tree, load(root/'after.json'), version)
        check(updater.recover_startup(old), 'interrupted startup not recovered')
        check(not updater.active_update(old).exists(), 'pending startup journal remains')
        report('interrupted_startup_recovered')
    elif phase == 'restored':
        inspect_install(old, tree, load(root/'before.json'), installed_version)
        check(not updater.recover_startup(old), 'rollback replayed')
        report('restored', version=installed_version, owner_edit=True, data_unchanged=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--old', type=Path, required=True)
    parser.add_argument('--new', type=Path, required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--old-sha256', default=OLD_SHA)
    parser.add_argument('--from-version', default='3.6.0')
    parser.add_argument('--to-version', default='3.7.0')
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--lanes', type=int, default=2, choices=range(1, 13))
    args = parser.parse_args()
    check(os.name == 'nt', 'Windows only')
    root, old, new = args.work.resolve(), args.old.resolve(strict=True), args.new.resolve(strict=True)
    check(digest(old) == args.old_sha256.lower() and digest(new) == args.sha256.lower(), 'unexpected package digest')
    version = args.to_version
    for package, expected in ((old, args.from_version), (new, version)):
        with zipfile.ZipFile(package) as archive:
            check(json.loads(archive.read('Helene/python-app.json'))['version'] == expected, 'unexpected package version')
    report('archives', old=args.old_sha256, new=args.sha256, from_version=args.from_version, version=version)
    root.mkdir()
    with zipfile.ZipFile(old) as archive:
        archive.extractall('\\\\?\\' + str(root))
    env = {key: value for key, value in os.environ.items() if key.upper() in {
        'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE', 'NUMBER_OF_PROCESSORS',
        'PROCESSOR_ARCHITECTURE', 'OS', 'PROCESSOR_IDENTIFIER'}}
    for key, relative in dict(USERPROFILE='u', HOME='u', APPDATA='u/AppData/Roaming',
                              LOCALAPPDATA='u/AppData/Local', TEMP='t', TMP='t', PRAXIS_BASE='d').items():
        (root/relative).mkdir(parents=True, exist_ok=True)
        env[key] = str(root/relative)
    windows = Path(env['SYSTEMROOT'])
    env.update(QA_FROM_VERSION=args.from_version, PATH=os.pathsep.join(map(str, (windows/'System32', windows, windows/'System32/WindowsPowerShell/v1.0'))),
               HELENE_CONFIG=str(root/'Helene/helene.json'), PRAXIS_LLM_READ_ONLY_CONFIG='1',
               PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1', PIP_NO_INDEX='1', npm_config_offline='true')
    for phase in ('start', 'verify', 'prepare', 'apply', 'rollback', 'restored'):
        program = Path(load(root/'paths.json')['new']) if phase in ('verify', 'apply') else root/'Helene'
        subprocess.run([program/'runtime/python.exe', '-B', '-s', Path(__file__).resolve(),
                        '_phase', phase, new, version, str(args.lanes)], cwd=root, env=env, check=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['_phase']:
        installed_version = os.environ.get('QA_FROM_VERSION', '3.6.0')
        stage(sys.argv[2], Path(sys.argv[3]), sys.argv[4], int(sys.argv[5]))
    else:
        main()
