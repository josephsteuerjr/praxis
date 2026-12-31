"""Server-native frozen review and A/L/B/M candidates; never applies live code.

Review evidence and author disposition are independent records. A critic's
findings never become a hidden permission gate for ordinary Praxis work.
"""
from __future__ import annotations
from contextlib import contextmanager, nullcontext
from datetime import datetime
import hashlib
import inspect
import json
import os
import errno
import stat
from pathlib import Path
import re
import subprocess
import uuid
import threading

from catalog_families import PreflightRefusal
import forge
import forge_runtime as runtime
from forge_outcome import (critic_assignment, critic_identity, critic_object,
                           critic_report, critic_version, result_stop_issue, review_result)

EXCLUDED={'.git','memory','soul','workspace','secrets','.secrets','credentials','sessions','logs',
          'backups','node_modules','target','__pycache__','.venv','venv','.state','.pytest_cache','.mypy_cache','.ruff_cache'}
SIDES={'A','L','B','M','candidate','evidence','base','diff'}
# A private-key header counts only with key material after it (64 base64 characters,
# wrapped lines and escaped newlines allowed). Credential-floor tests carry the bare
# header as a fixture; matching it refused every complete-source review (20.11).
SECRET=re.compile(rb'(?:sk-[A-Za-z0-9_-]{32,}|gh[pousr]_[A-Za-z0-9]{32,}'
                  rb'|-----BEGIN [A-Z ]*PRIVATE KEY-----(?:(?:\s|\\[nr])*[A-Za-z0-9+/=]){64})')
_OBSERVED={}
_TICK_LOCK=threading.Lock()


class _InvalidReviewInput(ValueError):
    """Deterministic validation failure; not by itself proof of no effect."""


@contextmanager
def _preflight(*, enabled=True):
    """Translate only explicit validation failures in a pre-write region."""
    try:
        yield
    except _InvalidReviewInput as exc:
        if not enabled:
            raise
        raise PreflightRefusal(str(exc)) from exc


@contextmanager
def _admission_preflight(task_id, refusal=''):
    # Early fences precede migration; once migration can write, even a
    # deterministic validation error cannot establish an effect-free refusal.
    write_possible=False

    def mark_policy_write():
        nonlocal write_possible
        write_possible=True

    try:
        reason=forge._admission_reason(task_id,before_policy_write=mark_policy_write)
        if reason:raise _InvalidReviewInput(refusal or reason)
        yield
    except _InvalidReviewInput as exc:
        if write_possible:
            raise
        raise PreflightRefusal(str(exc)) from exc


def digest(raw):return hashlib.sha256(raw).hexdigest()
def encoded(value):return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()


def _root_identity(root):
    p=Path(root)
    if p.is_symlink():raise _InvalidReviewInput('review source root was redirected')
    stat=p.stat()
    return {'device':stat.st_dev,'inode':stat.st_ino}


def _input_root(task_id,root):
    source=Path(root)
    if source.is_symlink():raise _InvalidReviewInput('linked review root is not a source snapshot')
    source=source.resolve()
    if any(part in {'secrets','.secrets','credentials','sessions'} for part in source.parts):
        raise _InvalidReviewInput('private source root excluded')
    protected=any(source.is_relative_to((forge.BASE/name).resolve()) for name in ('memory','soul'))
    if protected:
        own=(forge._task_dir(task_id)/'reviews').resolve()
        relative=source.relative_to(own) if source.is_relative_to(own) else None
        if relative is None or len(relative.parts)!=2 or relative.parts[1] not in SIDES:
            raise _InvalidReviewInput('private/runtime memory is not a review source')
        directory,record=_record(task_id,relative.parts[0])
        if record['kind']=='merge':validate_merge(directory,record['input_sha256'])
        else:validate_snapshot(directory,record['subject_sha256'])
    if not source.is_dir():raise _InvalidReviewInput('review source root is missing or not a directory')
    _root_identity(source)
    return source


def inside(root,path):
    base=Path(root).resolve()
    value=base/str(path)
    if value.is_symlink() or not value.resolve().is_relative_to(base):raise _InvalidReviewInput('review path escaped snapshot')
    return value


# Only names directly under this directory can use the descriptor. Keep the
# full containment check for nested paths, missing entries and non-POSIX hosts.
@contextmanager
def _snapshot_root(root):
    if os.name != 'posix' or os.open not in os.supports_dir_fd or not hasattr(os, 'O_NOFOLLOW'):
        yield None
        return
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise _InvalidReviewInput('missing or linked review root') from exc
    try:
        yield fd
        if not os.path.samestat(os.fstat(fd), os.stat(root, follow_symlinks=False)):
            raise _InvalidReviewInput('review root changed during snapshot')
    finally:
        os.close(fd)


def _direct(fd, name):
    return fd is not None and name not in ('', '.', '..') and '/' not in name


def _read_member(root, fd, name):
    if not _direct(fd, name):
        path = inside(root, name)
        if not path.is_file():
            raise _InvalidReviewInput(f'missing review file: {name}')
        return path.read_bytes(), path.stat().st_mode & 0o777

    def opener(path, flags):
        try:
            return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP, errno.EISDIR):
                raise _InvalidReviewInput(f'missing or linked review file: {name}') from exc
            raise

    try:
        with open(name, 'rb', opener=opener) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise _InvalidReviewInput(f'not a regular review file: {name}')
            data = stream.read()
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not os.path.samestat(info, current):
                raise _InvalidReviewInput(f'review file replaced: {name}')
            return data, current.st_mode & 0o777
    except IsADirectoryError as exc:
        raise _InvalidReviewInput(f'not a regular review file: {name}') from exc


def _write_member(root, fd, name, data, mode):
    if not _direct(fd, name):
        dest = inside(root, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open('xb') as stream:
            stream.write(data)
        dest.chmod(mode)
        return
    with open(name, 'xb', opener=lambda path, flags: os.open(
            path, flags | os.O_NOFOLLOW, dir_fd=fd)) as stream:
        stream.write(data)
        os.fchmod(stream.fileno(), mode)


def _contains_secret(data):
    # Locate the literal prefixes in C. SECRET alone decides a match, including
    # wrapped private keys. Avoid running its alternatives at every byte.
    for prefix in (b'sk-', b'gh', b'-----BEGIN '):
        pos = data.find(prefix)
        for _ in range(32):
            if pos == -1:
                break
            if SECRET.match(data, pos):
                return True
            pos = data.find(prefix, pos+1)
        else:
            # Dense prefix runs are cheaper to scan with the original regex.
            return SECRET.search(data) is not None
    return False


def _walk_error(exc):
    # A skipped subtree is not proof of absence, even on a second identical walk.
    raise exc


def inventory(root,paths=None):
    root=Path(root).resolve()
    if not root.is_dir():raise _InvalidReviewInput('review source root is missing')
    selected=set(paths) if paths is not None else None
    rows={}
    for directory,dirs,files in os.walk(root,followlinks=False,onerror=_walk_error):
        if any((Path(directory)/n).is_symlink() for n in dirs if n not in EXCLUDED):
            raise _InvalidReviewInput('linked source directory cannot be silently omitted')
        dirs[:]=sorted(n for n in dirs if n not in EXCLUDED and not (Path(directory)/n).is_symlink())
        for name in sorted(files):
            p=Path(directory)/name
            rel=p.relative_to(root).as_posix()
            if selected is not None and rel not in selected:continue
            if name.startswith('.env') or name.lower().endswith(('.key','.pem','.session')):continue
            if not stat.S_ISREG(p.lstat().st_mode):
                raise _InvalidReviewInput(f'not a regular review file: {rel}')
            data=p.read_bytes()
            if _contains_secret(data):raise _InvalidReviewInput(f'possible credential in review source: {rel}')
            rows[rel]={'sha256':digest(data),'size':len(data),'mode':p.stat().st_mode&0o777,
                       'exists':True}
    if selected is not None:
        for name in selected:
            member = Path(name)
            if not member.parts or member.anchor or '..' in member.parts or member.as_posix() != name:
                raise _InvalidReviewInput('invalid selected review path')
            path = inside(root, name)
            if any(part in EXCLUDED for part in member.parts):raise _InvalidReviewInput('private review input excluded')
            if name not in rows:
                try:
                    path.lstat()
                except FileNotFoundError:
                    rows[name]={'exists':False,'sha256':None,'size':0,'mode':None}
                else:
                    raise _InvalidReviewInput('selected entry was excluded or is not a file')
    return rows


def _task_directory(task_id):
    task=forge._task_dir(task_id)
    if task.parent!=forge.TASKS_DIR or task.is_symlink() or not task.resolve().is_relative_to(forge.TASKS_DIR.resolve()):
        raise _InvalidReviewInput('review task root redirected')
    if not forge.get(task_id):raise _InvalidReviewInput(f'нет coding-задачи {task_id}')
    if (task/'reviews').is_symlink():raise _InvalidReviewInput('review directory redirected')
    return task


@contextmanager
def _review_lock(task_id):
    # Root-mutex files and lock leases are bookkeeping for existing tasks;
    # unlike admission-policy migration, they don't change review/task state.
    with _preflight():
        _task_directory(task_id)
    with forge._mutation_lock(task_id,create_task_dir=False):
        yield


def _directory(task_id,review_id):
    if not isinstance(review_id,str) or not re.fullmatch(r'(?:review|merge)-[0-9a-f]{16}',review_id):raise _InvalidReviewInput('invalid review id')
    return inside(_task_directory(task_id)/'reviews',review_id)


def _record(task_id,review_id):
    directory=_directory(task_id,review_id)
    record=runtime._read(directory/'record.json')
    if not isinstance(record,dict) or record.get('task_id')!=task_id or record.get('id')!=review_id:
        raise _InvalidReviewInput('review record identity mismatch')
    if record.get('kind')!=review_id.split('-',1)[0]:
        raise _InvalidReviewInput('review record kind does not match its id')
    return directory,record


def _require_kind(record,kind):
    if record['kind']!=kind:raise _InvalidReviewInput(f'expected a {kind} id')


def _review_manifests(roots,paths=None):
    return {side:inventory(root,None if side=='evidence' else paths) for side,root in roots.items()}


def required_files(subject):
    """One coverage contract for the critic, replay and both receipt readers."""
    manifests = subject['manifests']
    if subject.get('scope') == 'proposal diff':
        import forge_review_diff
        if (not {'base', 'candidate', 'diff'} <= manifests.keys() <= {'base', 'candidate', 'diff', 'evidence'}
                or set(manifests['diff']) != {forge_review_diff.PATCH}
                or manifests['diff'][forge_review_diff.PATCH]['exists'] is not True):
            raise _InvalidReviewInput('incomplete proposal review subject')
        opaque = set(subject['proposal']['opaque'])
        return opaque | {f'{side}/{name}' for side in ('diff', 'evidence')
                         for name, row in manifests.get(side, {}).items() if row['exists']}
    return {f'{side}/{name}' for side, rows in manifests.items()
            for name, row in rows.items() if row['exists']}


def _freeze(directory,roots,manifests,*,generated=None):
    # After mkdir even an explicit validation failure can leave partial bytes.
    directory.mkdir(parents=True)
    for side,rows in manifests.items():
        if side not in SIDES:raise ValueError('unsupported review side')
        (directory/side).mkdir(parents=True,exist_ok=True)
        files = generated.get(side) if generated is not None else None
        source = nullcontext() if files is not None else _snapshot_root(roots[side])
        with source as src, _snapshot_root(directory/side) as dst:
            for name,row in rows.items():
                if not row['exists']:continue
                data,mode=files[name] if files is not None else _read_member(roots[side],src,name)
                if digest(data)!=row['sha256'] or mode!=row['mode']:
                    raise ValueError('review input changed during freeze')
                _write_member(directory/side,dst,name,data,mode)


def _subject_manifest(directory, expected):
    raw = (directory / 'subject.json').read_bytes()
    if digest(raw) != expected:
        raise _InvalidReviewInput('review subject identity changed')
    return json.loads(raw)


def _require_absent(root, member):
    """Only ENOENT proves absence. Never cross links or swallow access errors."""
    top = root.lstat()
    if not stat.S_ISDIR(top.st_mode) or getattr(top, "st_reparse_tag", 0):
        raise _InvalidReviewInput("invalid frozen directory")
    here = root
    for part in member.parts:
        here = here / part
        try:
            info = here.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_reparse_tag", 0):
            raise _InvalidReviewInput("frozen absence changed")
    raise _InvalidReviewInput("frozen absence changed")


def validate_snapshot(directory, expected, *, reader=None):
    """Use the receipt reader's budget and final change check when supplied."""
    directory = Path(directory)
    if reader is None:
        subject = _subject_manifest(directory, expected)
    else:
        subject, sha = reader.read(directory / "subject.json")
        if sha != expected:
            raise _InvalidReviewInput("review subject identity changed")
    for side, rows in subject["manifests"].items():
        if side not in SIDES:
            raise _InvalidReviewInput("unsupported review side")
        root = directory / side
        with _snapshot_root(root) as fd:
            for name, row in rows.items():
                member = Path(name)
                if not member.parts or member.anchor or ".." in member.parts or member.as_posix() != name:
                    raise _InvalidReviewInput("invalid frozen review path")
                if row["exists"]:
                    if reader is None:
                        data, mode = _read_member(root, fd, name)
                    else:
                        data = reader.raw(root / member)
                        mode = (root / member).lstat().st_mode & 0o777
                    if digest(data) != row["sha256"] or mode != row["mode"]:
                        raise _InvalidReviewInput(f"frozen review source changed: {side}/{name}")
                elif reader is not None:
                    reader.require_absent(root / member)
                else:
                    _require_absent(root, member)
    return subject


def _prepare_inputs(task_id,root,previous_review_id,merge_id,review_id,*,candidate_manifest=None):
    directory=_directory(task_id,review_id)
    roots={'candidate':_input_root(task_id,root)}
    prior=None
    verification={'state':'not_run','qualified':False}
    verification_source=None
    if previous_review_id:
        prior=status(task_id,previous_review_id)
        verification_source=previous_review_id
    if merge_id:
        merged,operation=_record(task_id,merge_id)
        if not operation.get('finished'):raise _InvalidReviewInput('merger must finish an exact candidate before review')
        validate_merge(merged,operation['input_sha256'])
        if candidate_signature(merged)!=operation['candidate_sha256']:raise _InvalidReviewInput('merged candidate changed')
        roots={side:merged/side for side in ('A','L','B','M')}
        verification_source=merge_id
    if verification_source:
        import forge_battery
        tested=forge_battery.status(task_id,verification_source)
        current=roots.get('M',roots.get('candidate'))
        if tested['qualified'] and tested['candidate_sha256']==digest(encoded(
                inventory(current) if candidate_manifest is None else candidate_manifest)):
            proof,_=_record(task_id,verification_source)
            roots['evidence']=proof/'verification/evidence'
            verification={k:tested.get(k) for k in ('state','qualified','candidate_sha256','report')}
            verification['source_review_id']=verification_source
    return directory,roots,prior,verification


def _same_verification(task_id, verification, roots, manifests, paths):
    """The frozen rows and the current full composition must agree with the actual run."""
    import forge_battery
    tested = forge_battery.status(task_id, verification['source_review_id'])
    if not tested['qualified'] or tested['report'] != verification['report']:
        return False
    side = 'M' if 'M' in manifests else 'candidate'
    full = tested['manifest']
    sha = digest(encoded(full))
    if sha != tested['candidate_sha256'] or sha != verification['candidate_sha256']:
        return False
    expected = full
    if paths is not None:
        # An excluded dependency changing invalidates the old tests, too.
        if inventory(roots[side]) != full:
            return False
        absent = {'exists':False, 'sha256':None, 'size':0, 'mode':None}
        expected = {name:full.get(name, absent) for name in paths}
    if manifests[side] != expected:
        return False
    evidence = manifests['evidence']
    report = tested['report']
    return (evidence.get('report.json', {}).get('sha256') == digest(runtime._json_bytes(report))
            and all(evidence.get(log['file'], {}).get('sha256') == log['sha256']
                    for log in report['logs']))


def _resume_work(task_id):
    # Under the coordinator mutex. The preparation itself is activity:
    # don't leave a durable reservation with a lost parent on interruption.
    forge._revive_if_lost(task_id)
    status = (forge.get(task_id) or {}).get('status')
    if status == 'lost' or status not in forge.LIVE_TASK_STATUSES:
        raise RuntimeError('review coordinator not available for publication')


def _publish_work(directory, record):
    """New coordinator activity only. Polls and replay of an old reservation don't count."""
    _resume_work(record['task_id'])
    runtime.atomic_json(directory/'record.json', record)


def prepare(task_id,*,criteria='',previous_review_id='',paths=None,merge_id=''):
    task,root,error=forge._task_root(task_id)
    if error:raise PreflightRefusal(error)
    with _review_lock(task_id):
        review_id='review-'+uuid.uuid4().hex[:16]
        with _preflight():
            for identifier,kind in ((previous_review_id,'review'),(merge_id,'merge')):
                if identifier:_require_kind(_record(task_id,identifier)[1],kind)
        proposal, manifests, generated = None, {}, None
        with _admission_preflight(task_id):
            if not merge_id and (task.get('proposal_id') or task.get('isolation') == 'proposal-worktree'):
                import forge_review_diff
                proposal, manifests, generated = forge_review_diff.prepare(task, _input_root(task_id, root), paths)
                # The path assertion above is not a slice of the frozen candidate.
                paths = None
            directory,roots,prior,verification=_prepare_inputs(task_id,root,previous_review_id,merge_id,review_id,
                                                               candidate_manifest=manifests.get('candidate'))
            manifests.update(_review_manifests({s:p for s,p in roots.items() if s not in manifests},paths))
            if verification['qualified'] and not _same_verification(task_id,verification,roots,manifests,paths):
                raise _InvalidReviewInput('tested composition changed before review freeze')
        _freeze(directory,roots,manifests,generated=generated)
        subject={'schema':1,'task_id':task_id,'id':review_id,'criteria':criteria,
                 'scope':'selected paths' if paths is not None else 'complete nonprivate source roots',
                 'manifests':manifests,'previous_review':prior,'merge_id':merge_id,
                 'verification':verification}
        if proposal is not None:
            subject.update(scope=forge_review_diff.SCOPE, proposal=proposal)
        raw=encoded(subject)
        (directory/'subject.json').write_bytes(raw)
        record={'schema':1,'id':review_id,'task_id':task_id,'subject_sha256':digest(raw),
                'created':forge._now(),'criteria':criteria,'units':[],'review_task_id':'',
                'kind':'review','previous_review_id':previous_review_id,'merge_id':merge_id,
                'sources':{s:str(p) for s,p in roots.items()},'selected_paths':paths,
                'source_identities':{s:_root_identity(p) for s,p in roots.items()}}
        _publish_work(directory, record)
    return status(task_id,review_id)


def start(task_id,review_id,*,critics=1,max_iters=0,model=''):
    import forge_wire
    if type(critics) is not int or not 1<=critics<=8:raise PreflightRefusal('explicit critic count must be 1..8')
    with _preflight():
        _require_kind(_record(task_id,review_id)[1],'review')
    with _review_lock(task_id):
        with _preflight():
            directory,record=_record(task_id,review_id)
            _require_kind(record,'review')
        with _admission_preflight(task_id,'task control forbids review start'):
            subject=validate_snapshot(directory,record['subject_sha256'])
            if record['units']:return status(task_id,review_id)
            # Bind every reservation to the certified model, never the ambient
            # voice. A changed policy is rechecked at the worker and wire.
            try:
                model = forge_wire.policy(None, {'model':model})['model']
            except ValueError as exc:
                raise _InvalidReviewInput('review route unavailable: ' + str(exc)) from exc
        tid='code-'+uuid.uuid4().hex[:8]
        script=str(Path(__file__).with_name('forge_review_worker.py'))
        bound=forge.self_review_task(tid,str(directory),record['subject_sha256'],script,max_active_workers=critics)
        bound.update(coordinator_task_id=task_id,coordinator_review_id=review_id)
        forge._save_task(bound)
        # Publish the bound review task before spawn. A crash never invents a
        # fresh set of critics; readback retains unknown/partial admission.
        record['review_task_id']=tid
        record['units']=[{'id':'agent-'+uuid.uuid4().hex[:8],'status':'reserved'} for _ in range(critics)]
        _publish_work(directory, record)
    # The assignment, unlike a protocol-wide prompt change, replays verbatim
    # for already issued reviews (whose candidate could be the draft).
    brief = 'Review frozen subject ' + record['subject_sha256']
    if subject.get('proposal', {}).get('projection') == 'integration':
        brief += ('. The draft differs from the predicted integration. diff/changes.patch compares '
                  'the target tip with that integration; candidate contains its dependencies, not the draft’s.')
    for index,unit in enumerate(record['units']):
        result=forge.agent(tid,'spawn',agent_id=unit['id'],role='reviewer',max_iters=max_iters,
                           model=model,brief=('Integration review. ' if index==0 else 'Adversarial independent review. ')
                           +brief)
        # After reservation, do not translate even validation exceptions.
        with forge._mutation_lock(task_id,create_task_dir=False):
            _,current=_record(task_id,review_id)
            if current['review_task_id']!=tid:raise ValueError('review reservation identity changed')
            actual=next(row for row in current['units'] if row['id']==unit['id'])
            actual['admission']=result
            request_path=forge._unit_dir(tid,'agents',unit['id'])/'request.json'
            actual['status']='admitted' if request_path.exists() else 'unknown'
            if actual['status']=='admitted':
                actual['assignment_sha256']=critic_version(critic_object(request_path.read_bytes()),actual)
            runtime.atomic_json(directory/'record.json',current)
    return status(task_id,review_id)


_CRITIC_FILES = ("request.json", "checkpoint.json", "result.json", "events.jsonl", "stop-request.json", "stop.json")


def _critic_inputs(where):
    if any(p.is_symlink() for p in (where, where.parent, where.parent.parent)):
        raise _InvalidReviewInput("redirected critic")
    return {**{name: _input_stamp(where / name) for name in _CRITIC_FILES},
            "task.json": _input_stamp(where.parent.parent / "task.json"),
            "usage": _input_stamp(where.parent.parent / "usage-ledger.jsonl")}


def _critic_path(record, uid):
    tid = record["review_task_id"]
    if (not re.fullmatch(r"code-[0-9a-f]{8}", tid) or tid == record["task_id"]
            or not re.fullmatch(r"agent-[0-9a-f]{8}", uid)):
        raise _InvalidReviewInput("invalid critic identity")
    return forge._unit_dir(tid, "agents", uid)


def _retry_leads(saved, result, subject_sha):
    # A final response can follow a rejected note. Never let a damaged
    # diagnostic change the canonical report or its publication identity.
    from forge_review_windows import DIFF_PROTOCOLS, stamp
    book = (saved or {}).get('review_book')
    if (isinstance(book, dict) and isinstance(book.get('retry_findings'), list)
            and book['retry_findings'] and book.get('subject_sha256') == subject_sha
            and saved.get('generation') == result.get('generation') and book.get('protocol') in DIFF_PROTOCOLS):
        try:
            if stamp(saved)['review_chain_sha256'] == result.get('review_chain_sha256'):
                return book['retry_findings']
        except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
            return None


def _critic_outcome(record, subject, *, lost_notes=None, leads=None):
    """Project each critic with the same Stop evidence as the linked reader."""
    critics, guards = [], []
    expected = required_files(subject)
    for unit in record["units"]:
        uid = unit["id"]
        sha = ""
        try:
            where = _critic_path(record, uid)
            inputs = _critic_inputs(where)
            guards.append((len(critics), where, inputs))
            child = critic_object(inputs["task.json"][0].read_bytes())
            request = critic_object(inputs["request.json"][0].read_bytes())
            if (child.get("id") != record["review_task_id"]
                    or child.get("coordinator_task_id") != record["task_id"]
                    or child.get("coordinator_review_id") != record["id"]
                    or not critic_assignment(child, request, uid)
                    or child["self_review"].get("subject_sha256") != record["subject_sha256"]
                    or sum(u["id"] == uid for u in record["units"]) != 1):
                raise _InvalidReviewInput("wrong_critic")
            checkpoint = inputs["checkpoint.json"]
            saved = critic_object(checkpoint[0].read_bytes()) if checkpoint[1] is not None else None
            critic_version(request, unit, saved)
            try:
                raw = (where / "result.json").read_bytes()
            except FileNotFoundError:
                result = {}
                execution = forge._unit_state(where).get("status", "unknown")
                # The result may have arrived during the custody lookup.
                if execution == "done":
                    execution = "unknown"
            else:
                sha = digest(raw)
                requested = inputs["stop-request.json"][1] is not None
                stop = None
                if inputs["stop.json"][1] is not None:
                    stop = critic_object((where / "stop.json").read_bytes())
                issue = result_stop_issue(requested, stop, sha)
                if issue:
                    raise _InvalidReviewInput(issue)
                result = critic_object(raw)
                execution = result.get("status")
                if not critic_identity(child, uid, record["subject_sha256"], result):
                    raise _InvalidReviewInput("wrong_critic_result")
            if not isinstance(execution, str) or not execution:
                raise ValueError("invalid critic execution")

            def reads():
                import forge_review_chain
                import work_receipts
                guarded = work_receipts._Reader(where.parents[2])
                try:
                    book = forge_review_chain.proof(
                        where, subject, request, result, sha, raw=guarded.raw)
                    guarded.finish()
                    return book
                except work_receipts._Unresolved as exc:
                    raise ValueError("review proof unavailable: " + str(exc)) from exc

            value = critic_report(uid, execution, sha, result, record["subject_sha256"], expected, reads)
            # Keep diagnostics outside the published, content-addressed outcome.
            # The signed-off answer can be insufficient even when the working
            # book identified a specific issue. Preserve both, including for v5.
            if leads is not None and execution == 'done' and value['verdict'] != 'clear':
                notes = {name: result[name] for name in ('review_findings', 'review_questions')
                         if isinstance(result.get(name), list) and result[name]}
                if provisional := _retry_leads(saved, result, record['subject_sha256']):
                    notes['retry_findings'] = provisional
                if notes:
                    leads[uid] = dict(result_sha256=sha, source='critic working notes, not a verdict',
                                      independently_verified=False, **notes)
            if (lost_notes is not None and saved and execution in {'lost', 'stopped', 'error'}
                    and not result.get('partial_review')):
                from forge_review_windows import interrupted
                book = saved.get("review_book")
                if isinstance(book, dict) and book.get("subject_sha256") == record["subject_sha256"]:
                    note = interrupted(saved).get("partial_review")
                    if note:
                        lost_notes[uid] = note
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError) as exc:
            # An unreadable envelope proves neither terminality nor success.
            # Keep sibling reports visible and let a repaired file be re-read.
            value = dict(unit_id=uid, execution="unknown", result_sha256=sha,
                         verdict="insufficient", error=str(exc) if isinstance(exc, _InvalidReviewInput)
                         else "invalid critic result: " + type(exc).__name__)
        critics.append(value)
    for index, where, previous in guards:
        try:
            if previous == _critic_inputs(where):
                continue
        except (OSError, ValueError):
            pass
        if lost_notes is not None:
            lost_notes.pop(critics[index]["unit_id"], None)
        if leads is not None:
            leads.pop(critics[index]['unit_id'], None)
        critics[index] = dict(unit_id=critics[index]["unit_id"], execution="unknown",
                              result_sha256="", verdict="insufficient", error="critic changed during review")
    return review_result(record, critics), len(expected)


def status(task_id,review_id):
    directory,record=_record(task_id,review_id)
    if record['kind']=='merge':
        stale=stale_merge_inputs(record)
        return {**record,'candidate_sha256':candidate_signature(directory),'stale_inputs':stale,
                'current_eligibility':'stale' if stale else 'current'}
    subject=validate_snapshot(directory,record['subject_sha256'])
    stale=[]
    for side,source in record.get('sources',{}).items():
        try:
            if _root_identity(source)!=record.get('source_identities',{}).get(side):
                stale.append(side);continue
            if side == 'candidate' and subject['scope'] == 'proposal diff':
                import forge_review_diff
                if not forge_review_diff.current(subject['proposal'], source):stale.append(side)
            elif inventory(source,None if side=='evidence' else record.get('selected_paths'))!=subject['manifests'][side]:stale.append(side)
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):stale.append(side)
    if record.get('merge_id'):
        _,merge_record=_record(task_id,record['merge_id'])
        stale.extend('merge/'+s for s in stale_merge_inputs(merge_record))
    verification=subject.get('verification',{'state':'not_run','qualified':False})
    if verification.get('qualified'):
        try:
            valid = _same_verification(task_id,verification,record['sources'],subject['manifests'],
                                       record.get('selected_paths'))
        except (OSError,ValueError,KeyError,TypeError):
            valid = False
        if not valid:
            stale.append('verification')
            verification=dict(verification, qualified=False, state='stale')
    disposition = runtime._read(directory/'author-disposition.json',None)
    lost_notes, leads = {}, {}
    report, expected_files = _critic_outcome(record, subject, lost_notes=lost_notes, leads=leads)
    verdicts, outcome = report['critics'], report['verdict']
    return {**({'review_leads':leads} if leads else {}),
            **record,'verdict':outcome,'critics':verdicts,'scope':subject['scope'],
            **({'unverified_checkpoint_notes':lost_notes} if lost_notes else {}),
            **({'proposal':subject['proposal']} if subject['scope']=='proposal diff' else {}),
            'expected_files':expected_files,'stale_sources':stale,'current_eligibility':'stale' if stale else 'current',
            'verification':verification,
            'tested_and_reviewed':bool(verification.get('qualified') and outcome=='clear' and not stale),
            'author_disposition':disposition}


def list_reviews(task_id):
    """Discover IDs without reading any source, snapshot, result or disposition."""
    folder = _task_directory(task_id) / 'reviews'
    rows, incomplete = [], []
    for directory in sorted(folder.iterdir()) if folder.is_dir() else ():
        rid = directory.name
        if not re.fullmatch(r'(?:review|merge)-[0-9a-f]{16}', rid):
            continue
        path = directory / 'record.json'
        try:
            if directory.is_symlink() or path.is_symlink() or not path.is_file():
                incomplete.append(rid)
                continue
            _, record = _record(task_id, rid)
            created = record['created']
            if not isinstance(created, str) or not re.fullmatch(
                    r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)', created, re.ASCII):
                incomplete.append(rid)
                continue
            datetime.fromisoformat(created.replace('Z', '+00:00'))
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            incomplete.append(rid)
            continue
        rows.append({'id': rid, 'kind': record['kind'], 'created': created, 'checked': False})
    rows.sort(key=lambda row: row['created'], reverse=True)
    return {'task_id': task_id, 'reviews': rows, 'incomplete_directories': incomplete,
            'checked': False, 'hint': 'IDs only. Use status with review_id for verdict and eligibility.'}


def reviews(task_id):
    """Name every review and merge of a task, newest first; ``status`` needs no prior id."""
    folder=_task_directory(task_id)/'reviews'
    rows=[];incomplete=[]
    for directory in (sorted(folder.iterdir()) if folder.is_dir() else []):
        if not directory.is_dir() or not re.fullmatch(r'(?:review|merge)-[0-9a-f]{16}',directory.name):continue
        if not (directory/'record.json').exists():
            incomplete.append(directory.name);continue
        try:
            value=status(task_id,directory.name)
            row={'id':directory.name,'kind':value.get('kind'),'created':value.get('created'),
                 'verdict':value.get('verdict'),'finished':value.get('finished'),
                 'current_eligibility':value.get('current_eligibility')}
        except (OSError,ValueError,KeyError,TypeError) as exc:
            row={'id':directory.name,'error':f'{type(exc).__name__}: {exc}'}
        rows.append({k:v for k,v in row.items() if v is not None})
    rows.sort(key=lambda row:str(row.get('created','')),reverse=True)
    return {'task_id':task_id,'reviews':rows,'incomplete_directories':incomplete,
            'hint':'pass review_id for the full record of one review or merge'}


def _decision_signature(run_id, call_id, task_id, review_id, value):
    if not all(isinstance(part, str) and part for part in (run_id, call_id)):
        return None
    return digest(encoded(["praxis.review-decision.v1", run_id, call_id, task_id, review_id,
                           value["subject_sha256"], value["decision"], value["reason"],
                           value["critic_evidence_sha256"]]))


def decision_receipt(run_id, call_id, args):
    """Prove only the disposition written by this exact durable tool call."""
    try:
        task_id, review_id = args["task_id"], args["review_id"]
        directory, record = _record(task_id, review_id)
        path = directory / "author-disposition.json"
        if path.is_symlink() or not path.is_file():
            return None
        value = runtime._read(path)
        if (not isinstance(value, dict) or not isinstance(value.get("source_call_sha256"), str)
                or record["subject_sha256"] != args["expected_subject_sha256"]
                or value["subject_sha256"] != record["subject_sha256"]
                or value["decision"] != args["decision"] or value["reason"] != args["reason"]):
            return None
        signature = _decision_signature(run_id, call_id, task_id, review_id, value)
        if not signature or value["source_call_sha256"] != signature:
            return None
        return dict(forge_task_id=task_id, review_id=review_id, decision=value["decision"],
                    subject_sha256=value["subject_sha256"], source_call_sha256=signature)
    except (KeyError, OSError, ValueError, TypeError):
        return None


def decide(task_id,review_id,expected_subject_sha256,decision,reason,*,execution=None):
    if decision not in ('accept','defer','reject','override') or not isinstance(reason,str) or not reason.strip():
        raise PreflightRefusal('explicit decision and reason required')
    with _review_lock(task_id):
        with _preflight():
            directory,record=_record(task_id,review_id)
            _require_kind(record,'review')
            evidence=status(task_id,review_id)
        if record['subject_sha256']!=expected_subject_sha256:raise PreflightRefusal('review subject changed')
        value={'schema':1,'subject_sha256':expected_subject_sha256,'decision':decision,'reason':reason,
               'critic_evidence_sha256':digest(encoded(evidence['critics'])),'at':forge._now()}
        path=directory/'author-disposition.json'
        if path.exists():
            prior=runtime._read(path)
            if any(prior[k]!=value[k] for k in value if k!='at'):raise PreflightRefusal('author decision already bound; retain original')
            return prior
        if execution and execution.get("tool") == "coding_review":
            signature = _decision_signature(execution.get("run_id"), execution.get("call_id"),
                                            task_id, review_id, value)
            if signature:
                value["source_call_sha256"] = signature
        runtime.atomic_json(path,value)
        forge._event(task_id,'review_author_disposition',review_id=review_id,**value)
    return value


def candidate_signature(directory):return digest(encoded(inventory(Path(directory)/'M')))


def stale_merge_inputs(record):
    stale=[]
    for side,source in record.get('sources',{}).items():
        try:
            if _root_identity(source)!=record.get('source_identities',{}).get(side):
                stale.append(side);continue
            if inventory(source)!=record['inputs'][side]:stale.append(side)
        except (OSError,ValueError):stale.append(side)
    return stale


def validate_merge(directory,expected,*,current=False):
    record=runtime._read(Path(directory)/'record.json')
    if (record.get('input_sha256') != expected or not isinstance(record.get('inputs'), dict)
            or set(record['inputs']) != {'A','L','B'} or digest(encoded(record['inputs'])) != expected):
        raise _InvalidReviewInput('merge input identity changed')
    for side in ('A','L','B'):
        if inventory(Path(directory)/side)!=record['inputs'][side]:raise _InvalidReviewInput('frozen merge input changed')
    if current and stale_merge_inputs(record):raise _InvalidReviewInput('original A/L/B inputs changed; prepare a new bound candidate')
    return record


def _merge_plan(manifests):
    chosen, conflicts = {}, set()
    def key(side, name):
        row = manifests[side].get(name, {})
        return bool(row.get('exists')), row.get('sha256'), row.get('mode')
    for name in sorted(set().union(*manifests.values())):
        a, l, b = (key(side, name) for side in ('A','L','B'))
        if l != a and b != a and l != b:
            conflicts.add(name)
        side = 'B' if l == a else 'L'
        if manifests[side].get(name, {}).get('exists'):
            chosen[name] = side

    # A textual per-path merge can select a regular file and its descendants.
    # Leave both shapes out of M. Resolve absent paths first, then materialise
    # the chosen files with the existing path-level CAS operations.
    competing = set(chosen) | conflicts
    collisions = set()
    for name in competing:
        for parent in Path(name).parents:
            prefix = parent.as_posix()
            if prefix in competing:
                collisions.update((prefix, name))
    for name in collisions:
        chosen.pop(name, None)
    return chosen, sorted(conflicts | collisions)


def prepare_merge(task_id,base,local,incoming,*,criteria=''):
    sources={'A':base,'L':local,'B':incoming}
    if any(not isinstance(p,(str,Path)) or not str(p).strip() for p in sources.values()):
        raise PreflightRefusal('nonblank base, local and incoming roots are required')
    with _review_lock(task_id):
        review_id='merge-'+uuid.uuid4().hex[:16]
        with _preflight():
            directory=_directory(task_id,review_id)
            roots={s:_input_root(task_id,p) for s,p in sources.items()}
        with _admission_preflight(task_id,'task control forbids merge'):
            manifests=_review_manifests(roots)
            chosen,conflicts=_merge_plan(manifests)
        _freeze(directory,roots,manifests)
        (directory/'M').mkdir()
        for name,selected in chosen.items():
            row=manifests[selected][name]
            p=inside(directory/'M',name);p.parent.mkdir(parents=True,exist_ok=True)
            p.write_bytes(inside(directory/selected,name).read_bytes());p.chmod(row['mode'])
        record={'schema':1,'kind':'merge','id':review_id,'plan_id':digest(review_id.encode()),'task_id':task_id,'inputs':manifests,
                'sources':{'A':str(Path(base).resolve()),'L':str(Path(local).resolve()),'B':str(Path(incoming).resolve())},
                'source_identities':{s:_root_identity(p) for s,p in roots.items()},
                'input_sha256':digest(encoded(manifests)),'criteria':criteria,'conflicts':conflicts,
                'resolved':[],'finished':False,'created':forge._now(),'merge_task_id':'','unit_id':''}
        _publish_work(directory, record)
    return status(task_id,review_id)


def rework_merge(task_id,merge_id,criteria):
    if not isinstance(criteria,str) or not criteria.strip():raise PreflightRefusal('concrete repair/review findings required')
    with _preflight():
        previous,old=_record(task_id,merge_id)
        _require_kind(old,'merge')
        validate_merge(previous,old['input_sha256'])
    value=prepare_merge(task_id,previous/'A',previous/'L',previous/'B',criteria=criteria)
    directory,record=_record(task_id,value['id'])
    # New immutable attempt preserves original A/L/B and starts from reviewed M.
    import shutil
    if (directory/'M').exists():shutil.rmtree(directory/'M')
    if (previous/'M').exists():shutil.copytree(previous/'M',directory/'M')
    record.update(previous_merge_id=merge_id,previous_candidate_sha256=candidate_signature(previous),
                  resolved=list(old['resolved']),repairs=list(old.get('repairs',[])),sources=old['sources'],
                  source_identities=old['source_identities'])
    runtime.atomic_json(directory/'record.json',record)
    return status(task_id,record['id'])


def start_merge(task_id,merge_id,*,max_iters=0,model=''):
    with _review_lock(task_id):
        with _preflight():
            directory,record=_record(task_id,merge_id)
            _require_kind(record,'merge')
            if record['merge_task_id']:return status(task_id,merge_id)
        with _admission_preflight(task_id,'task control forbids merger start'):
            validate_merge(directory,record['input_sha256'],current=True)
        tid='code-'+uuid.uuid4().hex[:8]
        script=str(Path(__file__).with_name('forge_review_worker.py'))
        bound=forge.source_update_task(tid,str(directory),record['plan_id'],record['input_sha256'],script,max_active_workers=1)
        bound.update(coordinator_task_id=task_id,coordinator_review_id=merge_id)
        forge._save_task(bound)
        record['merge_task_id']=tid;record['unit_id']='agent-'+uuid.uuid4().hex[:8]
        _publish_work(directory, record)
    forge.agent(tid,'spawn',agent_id=record['unit_id'],role='worker',model=model,max_iters=max_iters,
                brief='Resolve isolated A/L/B/M candidate. '+record['criteria'])
    return status(task_id,merge_id)


def command(task_id,action='status',review_id='',criteria='',previous_review_id='',paths=None,
            merge_id='',base='',local='',incoming='',critics=1,max_iters=0,model='',
            expected_subject_sha256='',decision='',reason='',verification_id='',expected_candidate_sha256='',*,_execution=None):
    if action=='prepare':value=prepare(task_id,criteria=criteria,previous_review_id=previous_review_id,paths=paths,merge_id=merge_id)
    elif action=='start':value=start(task_id,review_id,critics=critics,max_iters=max_iters,model=model)
    elif action=='list':
        if review_id:raise PreflightRefusal('list takes no review_id. Use status to check a review.')
        with _preflight():
            value=list_reviews(task_id)
    elif action in ('','status'):
        with _preflight():
            value=status(task_id,review_id) if review_id else reviews(task_id)
        if review_id:
            import forge_activity
            value=forge_activity.for_status(task_id,review_id,value)
    elif action=='decide':value=decide(task_id,review_id,expected_subject_sha256,decision,reason,execution=_execution)
    elif action=='prepare_merge':value=prepare_merge(task_id,base,local,incoming,criteria=criteria)
    elif action=='start_merge':value=start_merge(task_id,review_id,max_iters=max_iters,model=model)
    elif action=='rework_merge':value=rework_merge(task_id,review_id,criteria)
    elif action=='verification_plan':
        import forge_battery
        value=forge_battery.prepare(task_id,review_id)
    elif action=='bind_verification':
        import forge_battery
        value=forge_battery.bind(task_id,review_id,verification_id,expected_candidate_sha256)
    else:raise PreflightRefusal('unsupported review action')
    return json.dumps(value,ensure_ascii=False)


# The dispatcher supplies execution provenance itself; it is not tool input.
_INTERNAL_COMMAND_SIGNATURE=inspect.signature(command)
_COMMAND_SIGNATURE=_INTERNAL_COMMAND_SIGNATURE.replace(parameters=[
    parameter for parameter in _INTERNAL_COMMAND_SIGNATURE.parameters.values()
    if parameter.name != '_execution'
])


def validate_call(arguments):
    """Bind and type-check dispatcher input without consulting Forge state."""
    # Providers may pad known optional fields with null. Required fields and
    # unknown keywords still have to be validated, even if supplied as null.
    supplied={key:value for key,value in arguments.items()
              if value is not None or key not in _COMMAND_SIGNATURE.parameters or key=='task_id'}
    bound=_COMMAND_SIGNATURE.bind(**supplied)
    for key,value in bound.arguments.items():
        if key in ('critics','max_iters'):
            if type(value) is not int:raise ValueError(f'{key} must be an integer')
        elif key=='paths':
            if not isinstance(value,list) or any(not isinstance(path,str) or '\x00' in path for path in value):
                raise ValueError('paths must be an array of path strings')
        elif not isinstance(value,str) or '\x00' in value:
            raise ValueError(f'{key} must be a string without NUL characters')
    if not bound.arguments['task_id'].strip():raise ValueError('task_id must not be blank')
    return supplied


def _input_stamp(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return (path, None)
    if (getattr(st, "st_reparse_tag", 0) or
            not (stat.S_ISDIR(st.st_mode) if path.name == "completion-events" else stat.S_ISREG(st.st_mode))):
        raise _InvalidReviewInput("unsafe review evidence path")
    return (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _event_key(record, outcome_sha):
    return 'forge-review:' + record['task_id'] + ':' + record['id'] + ':' + outcome_sha


def _previous_clear(directory, record, outcome):
    """Dedup only, never evidence for a new clear. Preserve the old marker unchanged."""
    if not outcome['critics'] or not all(c.get('legacy_unconfirmed') is True for c in outcome['critics']):
        return None
    for path in (directory / 'completion-events').glob('*.json'):
        try:
            stamp = _input_stamp(path)
            marker = critic_object(path.read_bytes())
            old = marker['outcome']
            key = digest(encoded(old))
            if (type(marker.get('schema')) is int and marker['schema'] == 1
                    and old['verdict'] == 'clear' and old['review_id'] == record['id']
                    and old['subject_sha256'] == record['subject_sha256']
                    and path.name == key + '.json' and marker['event_key'] == _event_key(record, key)
                    and [(c['unit_id'], c['result_sha256']) for c in old['critics']] ==
                        [(c['unit_id'], c['result_sha256']) for c in outcome['critics']]
                    and _input_stamp(path) == stamp):
                return stamp
        except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
            continue
    return None


def _already_delivered(path, record):
    """Cold deduplication only. A miss must run full status before any emission."""
    markers = path.parent / 'completion-events'
    if not markers.is_dir():
        return False
    directory, saved = _record(record['task_id'], record['id'])
    if directory != path.parent or saved != record:
        raise _InvalidReviewInput('review changed during event scan')
    subject = _subject_manifest(directory, record['subject_sha256'])
    outcome, _ = _critic_outcome(record, subject)
    previous = _previous_clear(directory, record, outcome)
    if previous:
        return previous
    key = digest(encoded(outcome))
    receipt = markers / (key + '.json')
    stamp = _input_stamp(receipt)
    if stamp[1] is None:
        return None
    try:
        marker = critic_object(receipt.read_bytes())
        if (type(marker.get("schema")) is int and marker["schema"] == 1
                and marker.get("event_key") == _event_key(record, key)
                and digest(encoded(marker.get("outcome"))) == key and _input_stamp(receipt) == stamp):
            return stamp
    except (ValueError, RecursionError, OverflowError):
        pass
    return None


def critic_publication_lock(directory):
    """Keep a lost outcome and a new PID for the same critic mutually exclusive."""
    from core import file_state
    return file_state.locked(directory / ".critic-publication.lock")


def tick():
    """Deliver real critic outcomes to the parent coordinator, never invent work."""
    from core import events
    if not _TICK_LOCK.acquire(blocking=False):return 0
    emitted=0
    try:
        for path in forge.TASKS_DIR.glob('*/reviews/review-*/record.json'):
            try:
                record=runtime._read(path)
                if not record.get('units') or not record.get('review_task_id'):continue
                files = [path, path.parent / 'subject.json', path.parent / 'completion-events']
                for unit in record['units']:
                    where = _critic_path(record, unit["id"])
                    files.extend(stamp[0] for stamp in _critic_inputs(where).values())
                fingerprint = tuple(map(_input_stamp, files))
                # Missing results depend on live custody. A directory stamp
                # alone cannot detect in-place truncation of an existing file.
                stable = all(stamp[1] is not None for stamp in fingerprint
                             if stamp[0].name == 'result.json')
                cached = _OBSERVED.get(path)
                if stable and cached and cached[0] == fingerprint and _input_stamp(cached[1][0]) == cached[1]:
                    continue
                _OBSERVED.pop(path, None)
                delivered = _already_delivered(path, record)
                if delivered:
                    if stable:
                        _OBSERVED[path] = (fingerprint, delivered)
                    continue
                value=status(record['task_id'],record['id'])
                outcome={'review_id':record['id'],'subject_sha256':record['subject_sha256'],
                         'verdict':value['verdict'],'critics':value['critics']}
                parent=forge.get(record['task_id']) or {}
                if parent.get('linked_work'):
                    # A provisional aggregate cannot end a named wait. In particular,
                    # _unit_state on a reserved, never admitted directory may say lost.
                    import work_receipts
                    if not work_receipts.publishable_review(forge.BASE, record, outcome):
                        continue
                elif any(c['execution'] not in {'done','error','failed','stalled','stopped','timed_out','lost','unknown'}
                         for c in value['critics']):
                    continue
                outcome_sha=digest(encoded(outcome))
                marker=path.parent/'completion-events'/(outcome_sha+'.json')
                repairing = _input_stamp(marker)[1] is not None
                key = _event_key(record, outcome_sha)
                payload={'schema':'praxis.forge-review-result.v1','task_id':record['task_id'],
                    'review_id':record['id'],'subject_sha256':record['subject_sha256'],
                    'outcome_sha256':outcome_sha,'verdict':value['verdict'],
                    'goal':parent.get('goal',''),'origin_chat':parent.get('origin_chat',''),
                    'run_context':parent.get('run_context'),'priority':parent.get('priority','normal'),
                    'review_task_id':record['review_task_id'],'status':'observed'}
                with critic_publication_lock(path.parent), events.review_publication(key, payload) as published:
                    if tuple(map(_input_stamp, files)) != fingerprint:
                        continue
                    if outcome["verdict"] == "clear":
                        # Payloads are content-addressed, not part of the cheap tick fingerprint.
                        # Reopen the proof before publishing a new positive assertion.
                        fresh = status(record["task_id"], record["id"])
                        if (fresh["verdict"] != "clear" or fresh["critics"] != outcome["critics"]
                                or tuple(map(_input_stamp, files)) != fingerprint):
                            continue
                    if tuple(map(_input_stamp, files)) != fingerprint:
                        continue
                    if not stable:
                        # A critic with no result may already be reported lost. Persist the
                        # fence before emit, even if its acknowledgement or marker is lost.
                        fence = path.parent / "critic-publication.json"
                        if not os.path.lexists(fence):
                            runtime.atomic_json(fence, {"schema": 1, "event_key": key})
                    if not published:
                        result=events.emit('forge_review_result','forge_review',payload=payload,dedup_key=key)
                        if not result or result.get('dedup_key') != key:
                            continue
                    if tuple(map(_input_stamp, files)) != fingerprint:
                        continue
                    runtime.atomic_json(marker,{'schema':1,'outcome':outcome,'event_key':key})
                    # Repairs restore the same outcome even when the original
                    # publication has already been consumed and compacted.
                    if not repairing and not published:
                        emitted+=1
            except (OSError,ValueError,TypeError,KeyError,AttributeError,RecursionError,OverflowError):
                # A damaged result is visible to status/readers, never a clear
                # verdict or a reason to launch a replacement critic.
                continue
        return emitted
    finally:_TICK_LOCK.release()
