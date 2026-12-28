"""Exact-run reset: durable request, bounded wait for actual resource-owner proof."""
import asyncio
import json
import os
from pathlib import Path
import re
import secrets
import time

RUN_ID = re.compile(r'run-[A-Za-z0-9_-]{1,100}\Z')


def _display_note(kind):
    return {'schema':'helene.run-control.v1','kind':kind}


class RunControlRefusal(ValueError):
    def __init__(self,kind,note):
        super().__init__(note)
        self.display_note=_display_note(kind)


class ResetPublished(OSError):
    """The request is already visible. A sync failure cannot undo it."""


def read(path):
    try:
        value=json.loads(Path(path).read_text(encoding='utf-8'))
        return value if isinstance(value,dict) else {}
    except (OSError,ValueError):return {}


def request(tree, run_id, reason='immediate owner reset', *, known=False, source=None):
    if not RUN_ID.fullmatch(str(run_id)):raise RunControlRefusal('invalid_id','Некорректный идентификатор хода.')
    tree=Path(tree)
    if not known:
        manifests=list((tree/'memory/runs').glob('*/'+run_id+'/manifest.json'))
        if len(manifests)!=1 or manifests[0].is_symlink() or not read(manifests[0]):
            raise RunControlRefusal('ambiguous_id','Ход не найден однозначно.')
    path=tree/'memory/.control/run-cancel'/(run_id+'.json')
    from localharness.phone_tunnel.platform_support import acquire_file_lock, release_file_lock, fsync_directory
    path.parent.mkdir(parents=True,exist_ok=True)
    lock=acquire_file_lock(path.with_suffix('.lock'),timeout_sec=2)
    try:
        published = _publish(path,run_id,reason,source=source)
    finally:
        release_file_lock(lock)
    # Never delay the local resource owner's cancellation path behind fsync.
    # A direct desk request, including a retry of the same visible marker,
    # confirms durability before reporting success. Windows _commit needs write access.
    if not known:
        try:
            with path.open('r+b') as stream:
                os.fsync(stream.fileno())
            fsync_directory(path.parent)
        except OSError as exc:
            raise ResetPublished(str(exc)) from exc
    return published


def _publish(path, run_id, reason, *, source=None):
    current=read(path)
    if current.get('run_id')==run_id and current.get('action')=='cancel':return path,current
    value=dict(id=secrets.token_hex(12),run_id=run_id,action='cancel',by='desk:owner',at=time.time(),
               reason=str(reason or 'immediate reset from MiniApp'))
    if source is not None:
        value['source'] = dict(source)
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+'.tmp-'+secrets.token_hex(6))
    temporary.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8')
    temporary.replace(path)
    return path,value


def known_run(tree, run_id, reason, *, source=None):
    # Legacy/custom harness identifiers keep their existing cancellation path;
    # only canonical runs participate in the new resource-owner protocol.
    if RUN_ID.fullmatch(str(run_id)):
        return request(tree,run_id,reason,known=True,source=source)


async def cancel(tree,run_id):
    try:path,asked=await asyncio.to_thread(request,tree,run_id)
    except ResetPublished as exc:
        return dict(ok=False,accepted=True,confirmed=False,note=str(exc))
    except RunControlRefusal as exc:
        return dict(ok=False,accepted=False,confirmed=False,note=str(exc),display_note=dict(exc.display_note))
    except (ValueError,OSError) as exc:return dict(ok=False,accepted=False,confirmed=False,note=str(exc))
    deadline=time.monotonic()+2
    result={}
    while time.monotonic()<deadline:
        result=await asyncio.to_thread(read,path.with_suffix('.receipt'))
        if result.get('request_id')==asked['id'] and result.get('ok') is True:
            return dict(ok=True,accepted=True,confirmed=True,receipt=result,display_note=_display_note('confirmed'),
                        note='Исполнение хода прервано. Совершённые действия и история сохранены; неизвестные исходы ждут сверки.')
        await asyncio.sleep(.05)
    return dict(ok=True,accepted=True,confirmed=False,display_note=_display_note('pending'),
                receipt=result if result.get('request_id')==asked['id'] else {},
                note='Сброс запрошен. Завершение текущего действия пока не подтверждено.')
