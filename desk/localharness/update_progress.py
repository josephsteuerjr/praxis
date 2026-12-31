"""One durable, operation-bound update receipt, shared by old UI and observer."""
from __future__ import annotations

import json
import hashlib
import os
from .windows_paths import Path
import threading
import time
from contextlib import contextmanager, nullcontext

# Serialize this process's observer and transaction. External readers may still
# briefly hold the destination; publication handles that overlap below.
_publication_lock = threading.RLock() if os.name == 'nt' else nullcontext()

LABELS = {
    'probation':'Проверяем пять минут работы нового дерева',
    'checking_programme':'Проверяю распакованную новую программу',
    'preparing_relay':'Подготавливаю актуальное реле для сохранённых настроек',
    'transferring_data':'Переношу данные в выбранную папку · проверяю каждый файл',
    'stopping_old':'Завершаю прежнюю Hélène',
    'uninstalling_old':'Удаляю прежнюю Hélène штатным деинсталлятором · данные сохраняются',
    'removing_old':'Удаляю прежние программные файлы · данные сохраняются',
    'connecting_data':'Подключаю существующие данные к чистому коду',
    'starting_agent':'Запускаю агента · окно доступно, готовность ещё проверяется',
    'choosing_source': 'Как обновить код?',
    'waiting_agent': 'Агент разрешает пересечения кода',
    'verifying':'Выполняю полную применимую проверку кандидата',
    'code_ready':'Точный кандидат разрешён к переключению',
    'paused':'Работа сохранена · приостановлена владельцем',
    'downloading': 'Скачиваю обновление', 'unpacking': 'Распаковываю проверенный архив',
    'extensions': 'Проверяю совместимость расширений', 'code': 'Подготавливаю код',
    'backup': 'Сохраняю настройки для отката', 'preimages': 'Подготавливаю прежние файлы',
    'prepared': 'Подготовка завершена',
    'waiting_owner': 'Закрываю прежнее окно', 'freshness': 'Сверяю изменения после закрытия',
    'switching': 'Заменяю программные файлы', 'starting': 'Открываю новую Hélène',
    'rollback': 'Возвращаю прежнюю версию', 'reopening': 'Открываю прежнюю Hélène',
    'completed': 'Обновление завершено', 'failed': 'Обновление не завершено',
    'needs_resolution': 'Слияние кода ожидает независимой проверки',
    'waiting_review': 'Проверяю слияние кода · обновление продолжится автоматически',
    'cancelled': 'Автопродолжение отменено',
}
TERMINAL = {'completed', 'failed', 'needs_resolution', 'cancelled'}


def pointer(target,*,create=True):
    target = Path(target).resolve()
    from .program_state import operation_private
    return operation_private(target,create=create)/'progress.json'


def legacy_pointer(target):
    target=Path(target).resolve()
    identity = hashlib.sha256(os.path.normcase(str(target)).encode()).hexdigest()[:16]
    return target.parent / ('.helene-update-progress-' + identity + '.json')


@contextmanager
def _open_reader(path):
    """Keep the Windows publisher outside the entire open/read/close interval."""
    with _publication_lock, Path(path).open('r', encoding='utf-8') as stream:
        yield stream


def read_json(path):
    """Read one complete published snapshot and release its handle even on error."""
    with _open_reader(path) as stream:
        return json.load(stream)


def status(target,*,operation_id=None):
    """Read the admitted operation, or the latest one for an unbound overview.

    The latest-operation pointer may still name a previous attempt between
    admission and the worker's first publication. It is not job ownership.
    """
    target = Path(target).resolve()
    if operation_id is not None:
        from .program_state import progress,progress_belongs
        path=progress(target,operation_id,create=False)
        if not path.exists():
            path=target.parent/('.helene-update-'+operation_id+'.progress.json')
        if not progress_belongs(target,path):
            raise ValueError('Update progress receipt leaves installation state')
        if not path.exists():return None
        value=read_json(path)
        if (not isinstance(value,dict) or value.get('target')!=str(target)
                or value.get('id')!=operation_id):
            raise ValueError('Update progress identity differs')
        return value
    index = pointer(target,create=False)
    if not index.is_file():index=legacy_pointer(target)
    if not index.is_file():return None
    ref = read_json(index)
    path = Path(ref['receipt'])
    from .program_state import progress_belongs
    if not progress_belongs(target,path):
        raise ValueError('Update progress receipt leaves installation state')
    value = read_json(path)
    if value.get('target') != str(target) or value.get('id') != ref['id']:
        raise ValueError('Update progress identity differs')
    return value


def atomic_json(path, value):
    path = Path(path)
    part = path.with_suffix(path.suffix + '.tmp')
    with _publication_lock:
        with part.open('w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        # An external observer or scanner can briefly deny replacement even
        # after our own readers closed. Keep old bytes intact and bound the wait;
        # permanent denial and disk errors still fail the transaction.
        deadline = time.monotonic() + 2
        while True:
            try:
                part.replace(path)
                break
            except PermissionError as exc:
                if os.name != 'nt' or getattr(exc, 'winerror', None) not in (5, 32, 33) or time.monotonic() >= deadline:raise
                time.sleep(.025)
    if os.name != 'nt':
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:os.fsync(fd)
        finally:os.close(fd)


class Progress:
    """Only measured counters; durations refer to observed phases, not estimates."""
    def __init__(self, path, operation_id=None, target=None, event=None, *, cancelled=None):
        self.path = Path(path).absolute()
        if target is not None:
            from .program_state import progress_belongs
            if not progress_belongs(target,self.path):raise ValueError('Invalid update receipt path')
        self.lock = threading.RLock()
        self.event = event
        self.cancelled = cancelled
        self.last_write = 0.0
        if self.path.is_file():
            self.value = read_json(self.path)
            if operation_id and self.value['id'] != operation_id:
                raise ValueError('Update receipt operation differs')
            if target and self.value['target'] != str(Path(target).resolve()):
                raise ValueError('Update receipt target differs')
        else:
            if not operation_id or target is None:
                raise ValueError('New update receipt needs operation and target')
            self.value = {'format': 'helene-update-progress.v1', 'id': operation_id,
                          'target': str(Path(target).resolve()), 'created_at': time.time(),
                          'stage': '', 'stages': [], 'read_bytes': {},
                          'read_scope': 'download/extraction/update transaction streams; not OS or model I/O'}
            self.save()
        self.pin()

    def check_cancelled(self):
        if self.cancelled and self.cancelled():
            raise InterruptedError('Owner stopped update download')

    def pin(self):
        target = Path(self.value['target']).resolve()
        from .program_state import progress_belongs
        if not progress_belongs(target,self.path):
            raise ValueError('Update progress must remain in installation state')
        atomic_json(pointer(target), {'receipt': str(self.path), 'id': self.value['id']})

    def save(self):
        self.value['updated_at'] = time.time()
        atomic_json(self.path, self.value)
        self.last_write = time.monotonic()
        if self.event:
            self.event('package-progress', dict(self.value, receipt=str(self.path)))

    def phase(self, name, **details):
        with self.lock:
            now = time.monotonic()
            if self.value['stage'] != name:
                if self.value['stage'] and self.value['stages']:
                    prior = self.value['stages'][-1]
                    prior['seconds'] = max(0.0, now - prior['monotonic'])
                    prior['finished_at'] = time.time()
                self.value['stages'].append({'stage': name, 'started_at': time.time(), 'monotonic': now})
                self.value.update(stage=name, label=LABELS.get(name, name), bytes=0,
                                  total_bytes=None, files=0, total_files=None)
            self.value.update(details)
            if name in TERMINAL:
                self.value['finished_at'] = time.time()
            self.save()

    def add_read(self, category, size):
        with self.lock:
            totals = self.value['read_bytes']
            totals[category] = totals.get(category, 0) + size
            if time.monotonic() - self.last_write >= .25:self.save()

    def __call__(self, row):
        # Migration callbacks historically send phase names; transaction
        # streams send measured dictionaries. Both use this same receipt.
        if isinstance(row, str):
            if not row.strip():raise ValueError('Progress stage must not be empty')
            return self.phase(row)
        if not isinstance(row, dict):raise TypeError('Progress requires a stage name or dictionary')
        with self.lock:
            name = row.get('stage', self.value['stage'])
            if name != self.value['stage']:
                self.phase(name)
            self.value.update({k: v for k, v in row.items() if k != 'stage'})
            if time.monotonic() - self.last_write >= .2 or row.get('bytes') == row.get('total_bytes'):
                self.save()
