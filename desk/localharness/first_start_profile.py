"""First setup of the shared desktop profile, never of an extraction.

The bootstrap already imported and rebound an existing roster. A first-start
receipt records setup, not an instruction to select a former data location.
Only explicit POSIX Connect can replace the blank wizard's data selection.
"""
from contextlib import contextmanager
import datetime as dt

from . import desktop_layout, first_start as setup, portable_profile
from .config_transaction import transaction
from .ui_language import NativeValueError, NativeRuntimeError


def selected(program, *, posix=False):
    folder = setup.plain(desktop_layout.state(program))
    path = setup.plain(folder/'helene.json')
    if path.exists():
        return portable_profile.desktop_tree(folder, setup.load(path).get('tree'))
    home = folder.parent
    if posix and (setup.agent_exists(home) or (home/'memory').is_dir() or (home/'.git').exists()):
        # Legacy POSIX stored the primary directly under ~/Helene. A Stop
        # file under data/ alone is not evidence of another agent.
        if setup.agent_exists(setup.plain(home/'data')):
            raise NativeValueError('first_previous_owner', 'Previous data ownership is unconfirmed')
        return home
    return setup.plain(home/'data')


def configuration(program, data):
    folder = setup.plain(desktop_layout.state(program))
    value = setup.load(setup.plain(folder/'helene.json'))
    if portable_profile.desktop_tree(folder, value.get('tree')) != setup.plain(data):
        raise NativeValueError('first_config_data', 'Previous-version settings point to different data')
    return value


def _complete(receipt, tree):
    setup._write(receipt,{'format':setup.FORMAT,'state':'completed','data':str(tree),
        'completed_at':dt.datetime.now(dt.timezone.utc).isoformat()},private=True)


def prepared(program, places):
    """An imported roster may predate the first-start wizard entirely."""
    if not desktop_layout.portable(program):return setup.ready(program,places)
    receipt = setup.plain(setup.receipt(program))
    if not receipt.exists():
        with setup_lock(program) as folder:
            if (not receipt.exists() and setup.plain(folder/'portable-program.json').is_file()
                    and setup.configured(program,places)):
                _complete(receipt,places.data)
    return setup.ready(program,places)


@contextmanager
def setup_lock(program):
    folder = setup.plain(desktop_layout.state(program))
    with transaction(folder.parent/'desktop-first-open', timeout_sec=240), transaction(folder/'helene.json'):
        yield folder


def _recover(program, folder, tree):
    from . import profile_move, session_host
    from .life_storage import check_transition
    control = setup.plain(tree/'memory/.control/desktop-session.json')
    if ((control.is_file() and session_host.process_state(setup.load(control)) not in ('absent','changed'))
            or not profile_move._idle(tree, relocating=False)):
        raise NativeRuntimeError('first_previous_owner', 'Previous data ownership is unconfirmed')
    check_transition(tree, tree, program, program/'tree')
    tree.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Resolve relative owner assets against the settings home, never the ZIP.
    value = setup._bind(setup._from_brain(tree,program),folder,program,tree)
    value = portable_profile.rebase_program(value,program)
    if isinstance(value.get('relay'),dict):
        value['relay'].pop('executable',None)  # a former package is not executable authority
    setup._adopt_brain(program,tree,value)
    setup._write(folder/'helene.json',value,private=True)


def prepare(program, places, progress, *, windows=False, connect=False):
    program = setup.plain(program)
    required = ('app/python_app.py','app/deskapp.py','app/resources/first-start.html',
                'tree/agent.py','tree/llm.py','python-app.json',
                'runtime/python.exe' if windows else 'runtime/bin/python3',
                'app/windows_start.py' if windows else 'app/first_start_window.py')
    if any(not (program/name).is_file() for name in required):
        raise NativeValueError('first_archive_incomplete', 'Extract the complete archive into a new folder')
    if progress:progress({'stage':'preparing','label':'Подключаем данные профиля'})
    with setup_lock(program) as folder:
        tree = portable_profile.desktop_tree(folder,places.data)
        if program.is_relative_to(folder.parent) or folder.parent.is_relative_to(program):
            raise NativeValueError('first_separate_program','Extract the application outside agent data')
        path = setup.plain(folder/'helene.json')
        receipt = setup.plain(setup.receipt(program))
        if connect:
            old = selected(program,posix=True)
            if (not path.exists() or setup.load(path).get('setup_complete') is not False
                    or setup.agent_exists(old) or (folder/'kit-birth.json').exists()
                    or (folder/'agents').exists() or not setup.agent_exists(tree)):
                raise NativeValueError('first_owner_changed','Data ownership changed during startup')
        elif tree != selected(program,posix=not windows):
            raise NativeValueError('first_config_data','Previous-version settings point to different data')
        if not path.exists() and any(p.exists() for p in (receipt,folder/'portable-program.json',folder/'kit-birth.json')):
            raise NativeValueError('first_settings_changed','Settings changed during preparation')
        if connect or not path.exists():
            if setup.programme_marker(tree):
                raise NativeValueError('first_mixed_programs','The data folder contains other applications',path=str(tree))
            if progress and (tree/'memory').is_dir():
                progress({'stage':'preparing','label':'Подключаем память агента','label_key':'native.desktop.memory'})
            _recover(program,folder,tree)
        if not receipt.exists() or connect:
            _complete(receipt,tree)
        if not setup.ready(program,places):
            raise NativeValueError('first_unknown_receipt','Unknown first-start receipt')
        result = {'state':'completed','data':str(tree),'agent':setup.configured(program,places)}
    if progress:progress({'stage':'completed','label':'Готово'})
    return result
