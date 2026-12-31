"""Runner-only maintenance of the optional private activity catalogue.

The queue is a latency hint, never a ledger. Reconcile all names on entry,
then stat them periodically; only a successful batch earns a RAM stamp. No
Store lock or connection is shared with this thread. Readers still reprove
hits: file metadata is neither evidence nor authority.
"""
from __future__ import annotations

import logging
import os
import queue
import re
import threading
import time

import forks_activity as activity
import run_manager
from run_retention import _discovery_directory
import social

_BATCH = 4
_SWEEP = 60
_RETRY = 10
_POLL = 2
_UNKNOWN = object()
_MEMBERS = ('manifest.json', 'events.jsonl', 'context.md', 'results')
_LOG = logging.getLogger('praxis-life')


class _Stopped(Exception):
    pass


def _directories(path):
    with _discovery_directory(path) as fd, os.scandir(fd) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield entry.name


def _inventory(root, tick):
    # A duplicate becoming unique again matters even if the surviving
    # manifest hasn't changed. Never assume an ID encodes its bucket.
    found = {}
    try:
        buckets = list(_directories(root))
    except FileNotFoundError:
        return found, True
    except OSError:
        return found, False
    complete = True
    for bucket in buckets:
        try:
            for i, rid in enumerate(_directories(root / bucket)):
                if i % 128 == 0:
                    tick()
                if run_manager._SAFE_ID.fullmatch(rid):
                    found.setdefault(rid, []).append(bucket)
        except OSError:
            complete = False  # keep going, but don't infer deletions
    return found, complete


def _stamp(root, bucket, rid):
    parts = [bucket]
    with _discovery_directory(root / bucket / rid) as fd:
        for name in _MEMBERS:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                parts.append(None)
            else:
                parts.append((st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size))
    return tuple(parts)


class _Worker:
    def __init__(self, root, owner, generation):
        self.root, self.owner, self.generation = root, owner, generation
        self.runs = root / 'runs'
        self.pid = os.getpid()
        self.stop = threading.Event()
        self.pending = queue.Queue(maxsize=256)
        self.known = None
        self.published = set()
        self.retry = False

    def notice(self, path):
        if os.getpid() == self.pid and path.parent.parent.parent == self.runs:
            try:
                self.pending.put_nowait(path.parent.name)
            except queue.Full:
                pass  # The next sweep checks dropped publications too.

    def check(self):
        if self.stop.is_set() or activity.permission(self.root, self.owner) != self.generation:
            raise _Stopped

    def mark(self, phase):
        activity.mark(self.root, self.owner, self.generation, phase)

    def refresh(self, batch):
        self.check()
        try:
            result = activity.refresh(self.root.parent, self.owner, list(batch), generation=self.generation)
            retry = set(result['retry_ids'])
            self.published.difference_update(batch)
            self.published.update(result.get('published_ids', ()))
            # A second manifest may appear after enumeration and be gone again
            # before the next sweep. Only cache a negative result if the stamp
            # itself witnessed at least two manifests. Hot notices have no stamp.
            for rid in result.get('duplicate_ids', ()):
                stamp = batch[rid]
                if stamp is _UNKNOWN or not stamp or sum(s[1] is not None for s in stamp) < 2:
                    retry.add(rid)
            # A folder can leave and return with the same child stamps.
            # An absence contradicting the single manifest's own stamp is
            # not a durable exclusion. Orphan files in other buckets don't count.
            for rid, member in result.get('missing', {}).items():
                stamp = batch[rid]
                if stamp is _UNKNOWN:
                    retry.add(rid)
                elif stamp:
                    copies = [s for s in stamp if s[1] is not None]
                    if len(copies) == 1 and copies[0][1 + _MEMBERS.index(member)] is not None:
                        retry.add(rid)
        except Exception as exc:
            # Keep making headway past a failing batch, but don't spin on a
            # locked/broken database. Never log evidence or exception text.
            self.check()  # a generation fence can also abort the write
            _LOG.warning('Activity batch failed (%s); retrying', type(exc).__name__)
            retry = set(batch)
            self.stop.wait(_RETRY)
        self.retry |= bool(retry)
        for rid, stamp in batch.items():
            if rid in retry:
                self.known[rid] = _UNKNOWN
            elif stamp is None:
                self.known.pop(rid, None)
            else:
                self.known[rid] = stamp

    def tick(self, timeout=0):
        # At most one hot batch before resuming the cold walk. Pop before
        # refresh, so a late append during that refresh queues another pass.
        self.check()
        batch = {}
        for i in range(self.pending.maxsize):
            try:
                rid = self.pending.get(timeout=0 if i else timeout)
            except queue.Empty:
                break
            if rid is None:
                raise _Stopped
            batch[rid] = _UNKNOWN  # also reconcile at the next stat pass
            if len(batch) == _BATCH:
                break
        if batch:
            self.refresh(batch)

    def sweep(self):
        self.retry = False
        self.mark('scanning')
        # Manual refresh may have dropped an indexed run after seeing a
        # transient duplicate. Check membership once per directory sweep,
        # not on the hot path, and re-read only affected journals.
        indexed = activity.indexed_ids(self.root, self.owner, generation=self.generation)
        if self.known is None:
            self.known = dict.fromkeys(indexed, _UNKNOWN)
        for rid in self.published - indexed:
            self.known[rid] = _UNKNOWN
        found, complete = _inventory(self.runs, self.tick)
        if complete:
            found.update(dict.fromkeys(self.known.keys() - found.keys()))
        else:
            self.retry = True
        batch = {}
        for i, (rid, buckets) in enumerate(found.items()):
            if i % 64 == 0 or len(batch) == _BATCH:
                if batch:
                    self.refresh(batch)
                    batch.clear()
                self.tick()
            try:
                stamp = tuple(_stamp(self.runs, b, rid) for b in sorted(buckets)) if buckets else None
            except OSError:
                self.retry = True
                continue  # e.g. directory removed during enumeration
            if self.known.get(rid, _UNKNOWN) != stamp:
                batch[rid] = stamp
        if batch:
            self.refresh(batch)
        self.check()
        self.mark('retrying' if self.retry else 'caught_up')

    def work(self):
        notice = self.notice
        try:
            while not self.stop.is_set():
                try:
                    if self.generation is None:
                        self.generation = activity.permission(self.root, self.owner)
                        if not self.generation:
                            break
                    self.check()
                    # Enrollment may have failed with transient I/O at startup.
                    # Only subscribe after a grant; the first sweep covers the gap.
                    run_manager._activity_notice = notice
                    self.sweep()
                    end = time.monotonic() + (_RETRY if self.retry else _SWEEP)
                    while (left := end - time.monotonic()) > 0:
                        self.tick(min(left, _POLL))
                        if self.retry:
                            end = min(end, time.monotonic() + _RETRY)
                except _Stopped:
                    break
                except Exception as exc:
                    _LOG.warning('Activity reconciliation failed (%s); retrying', type(exc).__name__)
                    self.stop.wait(_RETRY)
        finally:
            if run_manager._activity_notice is notice:
                run_manager._activity_notice = None
            try:
                if self.generation and activity.permission(self.root, self.owner) == self.generation:
                    self.mark('stopped')
            except Exception as exc:
                _LOG.warning('Activity stop unconfirmed (%s)', type(exc).__name__)

    def close(self):
        self.stop.set()
        try:
            self.pending.put_nowait(None)
        except queue.Full:
            pass  # not idle; check() interrupts between batches
        self.thread.join()


def start(store):
    """Only an active runner enters here. A new grant takes effect on restart."""
    if getattr(store, '_activity_worker', None) is not None:
        return
    owner = str(social.owner_id()).strip()
    if not re.fullmatch('[1-9][0-9]{0,31}', owner):
        return
    try:
        generation = activity.permission(store.root, owner)
    except (OSError, ValueError):
        generation = None  # retry the initial read off the runner thread
    if generation == '':
        return
    worker = _Worker(store.root, owner, generation)
    worker.thread = threading.Thread(target=worker.work, name='life-activity', daemon=True)
    worker.thread.start()
    store._activity_worker = worker
    store._stack.callback(worker.close)
