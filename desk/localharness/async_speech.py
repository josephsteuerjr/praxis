"""Application-owned speech; the submitting agent never waits for production or delivery."""
from __future__ import annotations
from contextvars import Context, copy_context
import hashlib
import json
import logging
from pathlib import Path
import queue
import threading
import time
import uuid
from . import speech_client, speech_protocol as ipc
from .private_files import write_private
from .owner_stop import pause_generation

log = logging.getLogger(__name__)
TERMINAL = {'delivered', 'cancelled', 'failed', 'unknown'}

def selection(cfg):
    return hashlib.sha256(json.dumps({'voice': cfg.get('voice'), 'epoch': cfg.get('_speech_epoch')}, sort_keys=True).encode()).hexdigest()

def _binding(run_id, chat_id, text, caption):
    return hashlib.sha256(json.dumps([run_id,chat_id,text,caption],ensure_ascii=False).encode()).hexdigest()

def _local(cfg):
    voice = cfg.get('voice') or {}
    # An external voice sample can change in place without a config revision.
    return (voice.get('speak') is True and (voice.get('voice') or 'xtts') == 'xtts'
            and not voice.get('tts_reference'))

def _recoverable(job):
    # Only post-privacy states have a durable approval. 'delivering' is
    # evidence-only: a saved attempt never authorizes a second send.
    # The original ContextVars cannot be reconstructed by an unrelated turn.
    return (job.get('schema') == 2 and job.get('status') in ('generating', 'prepared', 'delivering')
            and 'receipt' not in job and 'error' not in job and 'control' in job
            and ipc.identity(job.get('instance')) and job.get('provider') == 'xtts'
            and all(isinstance(job.get(k), str) and job[k] for k in
                    ('run_id', 'chat_id', 'text', 'selection', 'window_owner'))
            and isinstance(job.get('caption'), str) and len(job['caption']) <= 1024
            and job['text'].strip() and len(job['text']) <= 4000
            and job.get('binding') == _binding(job['run_id'],job['chat_id'],job['text'],job['caption']))

def _audio_receipt(path):
    with path.open('rb') as source:
        return {'file': path.name, 'sha256': hashlib.file_digest(source, 'sha256').hexdigest()}


def _artifact(job, folder):
    receipt = job['audio']
    name = receipt['file']
    if not isinstance(name, str) or not name.endswith('.ogg') or not ipc.identity(name[:-4]):
        raise ValueError('Invalid speech artifact')
    path = folder / name
    if path.is_symlink() or not path.is_file() or _audio_receipt(path) != receipt:
        raise ValueError('Speech artifact changed')
    return path

class SpeechJobs:
    def __init__(self, tree, *, configuration, cancelled, delivery, preflight=None, failed=None, resume=None,
                 reconcile=None):
        self.tree=Path(tree); self.home=self.tree/'memory/.state/speech-jobs'
        self.configuration=configuration; self.cancelled=cancelled; self.delivery=delivery
        self.preflight=preflight; self.failed=failed; self.instance=uuid.uuid4().hex
        self.resume=resume
        self.reconcile=reconcile
        self.pending=queue.Queue(); self.closed=threading.Event(); self.thread=None
        self.lock=threading.RLock(); self.admissions=set()

    def _write(self, value):
        write_private(self.home/(value['id']+'.json'), json.dumps(value).encode())

    def _update(self, job, **fields):
        with ipc._queue_lock(self.home):
            value=ipc.read(self.home/(job['id']+'.json'))
            # A second startup can take custody while XTTS is producing. Only
            # the current owner may commit the marker that permits delivery.
            if (value.get('id') != job['id'] or value.get('instance') != self.instance
                    or value.get('binding') != job['binding'] or value.get('status') in TERMINAL):
                raise RuntimeError('Speech job ownership changed')
            value.update(fields, updated_at=time.time()); self._write(value)
            return value

    def start(self):
        with self.lock:
            if self.thread is not None:return
            self.home.mkdir(parents=True, exist_ok=True)
            recovered=[]
            with ipc._queue_lock(self.home):
                for path in self.home.glob('*.json'):
                    if not ipc.identity(path.stem):continue
                    value=ipc.read(path)
                    if value.get('id') != path.stem:
                        log.error('Unreadable speech job: %s',path.stem)
                        continue
                    phase=value.get('status')
                    if isinstance(phase, str) and phase in TERMINAL:continue
                    if (self.resume is not None and _recoverable(value)
                            and (phase != 'delivering' or self.reconcile is not None)):
                        value.update(instance=self.instance, recovered_at=time.time())
                        recovered.append(value)
                    else:
                        # Never replay Fish, delivery-in-progress, unknown, or
                        # a pending guard that might itself invoke a model.
                        value.update(status='unknown', error='application_restarted', error_phase=phase,
                                     updated_at=time.time())
                    self._write(value)
            for job in recovered:
                self.pending.put((job,Context()))
            self.thread=threading.Thread(target=self._loop,name='application-speech',daemon=True)
            self.thread.start()

    def submit(self, text, caption, *, identity, run_id, chat_id, author=None):
        if not ipc.identity(identity) or not run_id or not chat_id:raise ValueError('Stable speech request and recipient required')
        if not isinstance(text,str) or not text.strip() or len(text)>4000:raise ValueError('Speech expects 1..4000 characters')
        if not isinstance(caption,str) or len(caption)>1024:raise ValueError('Speech caption exceeds 1024 characters')
        control = pause_generation(self.tree)
        cfg=self.configuration()
        if self.closed.is_set() or ipc.blocked(self.tree) or (cfg.get('voice') or {}).get('speak') is not True:
            raise InterruptedError('Speech disabled or stopped')
        if cfg['voice'].get('voice') == 'codex':
            from .codex_speech import name, route
            name(cfg['voice'].get('codex_voice'))
            if author != route(cfg):
                raise ValueError('Speech author not confirmed on this Relay')
        self.start()
        binding=_binding(run_id,chat_id,text,caption)
        with ipc._queue_lock(self.home):
            path=self.home/(identity+'.json')
            if path.exists():
                previous=ipc.read(path)
                if previous.get('binding')!=binding:raise ValueError('Speech identity belongs to another request')
                self.admissions.add(run_id); return previous
            if self.pending.qsize() >= 16:
                raise RuntimeError('Speech queue is full')
            value={'schema':2,'id':identity,'run_id':run_id,'chat_id':chat_id,'text':text,'caption':caption,
                'binding':binding,'selection':selection(cfg),'control':(control or {}).get('id'),
                'status':'queued','accepted_at':time.time(),'instance':self.instance}
            self._write(value)
        self.admissions.add(run_id); self.pending.put((value,copy_context())); return value

    def accepted_for_run(self, run_id):return bool(run_id and run_id in self.admissions)

    def _configuration(self,job):
        cfg=self.configuration()
        if (selection(cfg) != job['selection'] or (cfg.get('voice') or {}).get('speak') is not True
                or ('recovered_at' in job and not _local(cfg))):
            raise InterruptedError('Speech selection changed')
        return cfg

    def _check(self, job):
        cfg=self._configuration(job)
        control = pause_generation(self.tree)
        if (self.closed.is_set() or ipc.blocked(self.tree) or self.cancelled(job['run_id'])
                or (control or {}).get('paused') or (control or {}).get('id') != job.get('control')
                or ('recovered_at' in job and not self.resume(job))):
            raise InterruptedError('Speech cancelled')
        return cfg

    def _loop(self):
        while not self.closed.is_set():
            try:job,context=self.pending.get(timeout=.2)
            except queue.Empty:continue
            try:context.run(self._perform,job)
            except Exception:log.error('Speech job receipt unavailable: %s',job['id'])
            finally:self.pending.task_done()

    def _failure(self,job,state,reason):
        self._update(job,status=state,error=reason,error_phase=job['status'])
        # Never reopen a deleted room or borrow another turn to post a notice.
        # Recovery diagnostics contain no text, caption, paths or recipient.
        if 'recovered_at' in job:
            log.warning('Speech recovery %s: %s -> %s (%s)',job['id'],job['status'],state,reason)
        elif self.failed is not None and state != 'cancelled' and reason != 'cancelled':
            self.failed(job,state)

    def _perform(self, job):
        audio=None
        resumed='recovered_at' in job
        delivering=job['status']=='delivering'
        try:
            cfg=self._check(job)
            if delivering:
                receipt=self.reconcile(job)
                if not receipt:raise RuntimeError('Speech receipt unavailable')
                self._update(job,status='delivered',receipt=receipt,reconciled_at=time.time())
                return
            if not resumed:
                job=self._update(job,status='preparing')
                owner=self.preflight(job) if self.preflight is not None else None
                cfg=self._check(job)
                job=self._update(job,status='generating',window_owner=owner,
                                 provider='xtts' if _local(cfg) else ('codex' if cfg['voice'].get('voice') == 'codex' else None))
            if job['status']=='prepared':
                # A finished copy is independent of the old worker's lease.
                from types import SimpleNamespace
                audio=SimpleNamespace(path=_artifact(job,self.tree/'media/tts'))
            else:
                audio=speech_client.synthesize(job['text'],self.tree,self.tree/'media/tts',
                    configuration=lambda:self._configuration(job),stopped=lambda:self._stopped(job),request_id=job['id'])
                if job.get('window_owner') and job.get('provider')=='xtts':
                    job=self._update(job,status='prepared',audio=_audio_receipt(audio.path))
            self._check(job); job=self._update(job,status='delivering'); delivering=True
            receipt=self.delivery(job,audio,lambda:self._check(job))
            if not receipt:raise RuntimeError('Speech delivery acceptance unavailable')
            self._update(job,status='delivered',receipt=str(receipt)[:1000])
        except InterruptedError:self._failure(job,'unknown' if delivering else 'cancelled','cancelled')
        except Exception as exc:
            state='unknown' if delivering else 'failed'
            self._failure(job,state,type(exc).__name__)
        finally:
            if audio is not None:
                # Another startup can inherit a prepared copy before this
                # worker commits its delivery marker. Do not unlink its input.
                if job['status'] != 'prepared':
                    audio.path.unlink(missing_ok=True)
                else:
                    with ipc._queue_lock(self.home):
                        saved=ipc.read(self.home/(job['id']+'.json'))
                        if saved.get('instance') == self.instance and saved.get('status') in TERMINAL:
                            audio.path.unlink(missing_ok=True)

    def _stopped(self, job):
        try:self._check(job); return False
        except InterruptedError:return True

    def close(self):
        self.closed.set()
        if self.thread is not None:self.thread.join(2)
