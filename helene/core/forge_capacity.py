"""Best-effort memory admission for new ordinary Forge processes, not a quota.

The task mutex serializes sibling launches, not unrelated tasks on the machine.
The OS/container enforces the real limit. Never use memory as proof of exit.
"""
from pathlib import Path
import os
import sys

MIB = 1024 ** 2
START_BYTES = 192 * MIB  # planning allowance, not a bound on a worker's lifetime RSS
PRESSURE = 'Forge memory: '


def _remaining(total, available):
    if total <= 0 or available < 0:
        raise ValueError('invalid memory sample')
    return max(0, available - max(total // 10, 128 * MIB))


def _linux_room(proc=Path('/proc'), root=Path('/sys/fs/cgroup')):
    fields = {k: int(v.split()[0]) * 1024 for line in (proc / 'meminfo').read_text().splitlines()
              for k, _, v in [line.partition(':')] if k in ('MemTotal', 'MemAvailable')}
    room = _remaining(fields['MemTotal'], fields['MemAvailable'])
    # Standard unified and legacy mounts, including a private cgroup namespace.
    for line in (proc / 'self/cgroup').read_text().splitlines():
        _, controllers, path = line.split(':', 2)
        if not controllers:
            base, cap, usage = root, 'memory.max', 'memory.current'
        elif 'memory' in controllers.split(','):
            base, cap, usage = root / 'memory', 'memory.limit_in_bytes', 'memory.usage_in_bytes'
        else:
            continue
        parts = Path(path).parts[1:]
        if '..' in parts:
            parts = ()  # cgroup namespace exposes only its mounted root
        for i in range(len(parts) + 1):
            directory = base.joinpath(*parts[:i])
            try:
                value = (directory / cap).read_text().strip()
            except FileNotFoundError:
                continue
            if value != 'max':
                limit = int(value)
                used = int((directory / usage).read_text())
                if used < 0:
                    raise ValueError('invalid cgroup usage')
                room = min(room, _remaining(limit, max(0, limit - used)))
    return room


def room_bytes():
    if sys.platform.startswith('linux'):
        return _linux_room()
    if os.name == 'nt':
        import ctypes as c
        class Memory(c.Structure):
            _fields_ = [('size', c.c_uint32), ('load', c.c_uint32), ('data', c.c_uint64 * 7)]
        sample = Memory()
        sample.size = c.sizeof(sample)
        if not c.windll.kernel32.GlobalMemoryStatusEx(c.byref(sample)):
            raise OSError('GlobalMemoryStatusEx failed')
        return _remaining(sample.data[0], sample.data[1])
    # Darwin has no portable SC_AVPHYS_PAGES; use the same adapter shipped
    # for supervisor observations on both macOS architectures.
    try:
        import psutil
    except ImportError as exc:
        raise OSError('memory adapter unavailable') from exc
    sample = psutil.virtual_memory()
    return _remaining(sample.total, sample.available)


def _rss(row):
    pid = row.get('supervisor_pid')
    if sys.platform.startswith('linux') and type(pid) is int and pid > 0:
        try:
            return int(Path(f'/proc/{pid}/statm').read_text().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError, IndexError):
            return 0
    identity = row.get('process_identity') or {}
    if (type(pid) is int and pid > 0 and identity.get('adapter') == 'psutil-v1'
            and identity.get('pid') == pid and identity.get('birth')):
        try:
            import psutil
        except ImportError:
            return 0
        try:
            process = psutil.Process(pid)
            if process.create_time() == identity['birth']:
                return process.memory_info().rss
        except (OSError, psutil.Error):
            return 0
    return 0  # no RSS credit without a sample


def launch_reason(residents):
    try:
        room = room_bytes()
    except (OSError, KeyError, ValueError, AttributeError) as exc:
        return PRESSURE + 'measurement unavailable: ' + type(exc).__name__
    # MemAvailable already reflects parked processes and resident pages. Also
    # budget for the rest of each sibling's startup before the next fork.
    need = START_BYTES + sum(max(0, START_BYTES - _rss(row)) for row in residents)
    if room < need:
        return PRESSURE + 'waiting for startup headroom after reserve'
    return ''
