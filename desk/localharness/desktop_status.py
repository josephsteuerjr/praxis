"""Short-lived native preparation status, before either desktop owns a session.

The moving indicator is deliberately indeterminate. Neither the window nor its
lifetime is a readiness signal for the updater or the launcher.
"""
import atexit
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

TITLE = 'Hélène — Update'


def _captions(phase):
    from . import ui_language
    # The configuration itself may be in transit. Never open a profile here.
    language = ui_language.interface_language({}, ui_language.system_tags())
    return (language, ui_language.text('native.desktop.' + phase, language),
            ui_language.text('native.desktop.automatic', language))


def _page(language, heading, detail):
    # Use the actual wizard panel (including its offline fonts). No setup
    # scripts, form, profile, HTTP server or application bridge in this process.
    from html import escape
    from localharness import ui_language
    template = (Path(__file__).resolve().parents[1] / 'resources/first-start.html').read_text('utf-8')
    header, rest = template.split('<!--wizard-controls-->')
    _, rest = rest.split('<!--launcher-panel-->')
    panel, _ = rest.split('<!--wizard-form-->')
    title = ui_language.text('native.first.b38b23d5de', language)
    header = header.replace('<body>', '<body class="launcher">').replace('lang="en"', f'lang="{language}"')
    panel = panel.replace('Preparing Hélène', escape(title)).replace('>Preparing</span>', '>'+escape(heading)+'</span>')
    panel = panel.replace('id="steps" hidden>', 'id="steps">'+escape(detail))
    return header + '</header><main>' + panel + '</main></body></html>'


def _display(startup, frame):
    import tempfile
    from types import SimpleNamespace
    if sys.platform.startswith('linux'):
        from localharness.linux_desktop import configure
        configure()
    import webview
    webview.settings['DRAG_REGION_SELECTOR'] = '.bar, .brand'
    window = webview.create_window('Hélène' if startup else TITLE, html=_page(*frame),
        width=500, height=360, min_size=(360, 320), frameless=True, easy_drag=False,
        resizable=False, background_color='#f8eee0')
    if sys.platform == 'darwin':
        from localharness.cocoa_js_bridge import install
        install(SimpleNamespace(window=window))

    def loaded():
        os.write(1, b'1')

    def follow():
        # Raw reads don't hold a buffered stdin lock at interpreter shutdown
        # if the user dismisses the observer while preparation is still busy.
        try:
            for line in sys.stdin.buffer.raw:
                language, heading, detail = json.loads(line)
                from localharness import ui_language
                title = ui_language.text('native.first.b38b23d5de', language)
                window.run_js('''(([lang, title, stage, steps]) => {
                    document.documentElement.lang = lang;
                    document.querySelector('h1').textContent = title;
                    document.getElementById('progress').setAttribute('aria-label', title);
                    document.getElementById('stage').textContent = stage;
                    document.getElementById('steps').textContent = steps;
                })(''' + json.dumps([language, title, heading, detail]) + ')')
        finally:
            window.destroy()

    window.events.loaded += loaded
    with tempfile.TemporaryDirectory(prefix='helene-launch-', ignore_cleanup_errors=True) as storage:
        webview.start(func=threading.Thread(target=follow, daemon=True).start,
            gui='qt' if sys.platform.startswith('linux') else None,
            private_mode=True, storage_path=storage)


def _console(heading, detail):
    if sys.stderr is not None:
        try:
            print(TITLE, heading, detail, sep='\n', file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # The updater may have no console either.


@contextmanager
def _present(heading, detail, *, language, startup=False):
    from .update_process import background_flags, python_launch
    script = Path(__file__).resolve()
    root = script.parents[2]
    # python.exe with CREATE_NO_WINDOW keeps the pipe even on Windows. Do
    # not re-enter the macOS launcher or acknowledge the real UI's boot event.
    python = root / ('runtime/python.exe' if os.name == 'nt' else 'runtime/bin/python3')
    process = None
    if sys.platform in ('win32', 'darwin') or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        env = os.environ.copy()
        env.pop('HELENE_BOOTSTRAP_EVENT', None)
        try:
            args, cwd = python_launch([str(python), '-I', '-B', str(script),
                json.dumps([startup, [language, heading, detail]])], root)
            process = subprocess.Popen(args, executable=args[0], cwd=cwd, env=env,
                creationflags=background_flags(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as error:
            _console('Status process unavailable', str(error))
    if process is None:
        _console(heading, detail)
        yield lambda title, body, **_: _console(title, body)
        return

    def update(title, body, *, language):
        try:
            data = (json.dumps([language, title, body], ensure_ascii=False) + '\n').encode()
            if process.stdin.write(data) != len(data):
                _console(title, body)
        except (OSError, ValueError):
            _console(title, body)

    loaded = threading.Event()
    def observe():
        try:
            if process.stdout.read(1) != b'1':
                _console(heading, detail)
        except (OSError, ValueError) as error:
            _console('Status window unavailable', str(error))
        finally:
            loaded.set()
    try:
        threading.Thread(target=observe, daemon=True).start()
        # Bound the first paint wait. Preparation must also work headless or
        # with a broken renderer. Never wait for an acknowledgement per step.
        if not loaded.wait(3):
            _console(heading, detail)
        if startup:
            try:
                os.set_blocking(process.stdin.fileno(), False)
            except OSError as error:
                _console('Status updates unavailable', str(error))
                yield lambda title, body, **_: _console(title, body)
                return
        yield update
    finally:
        process.stdin.close()
        try:
            # The panel closes first; pythonnet on Windows still has to unload
            # the CLR. Let that finish before the old package is retired.
            process.wait(4)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
                process.wait(1)
            except (OSError, subprocess.TimeoutExpired) as error:
                _console('Status process exit unconfirmed', str(error))
        finally:
            process.stdout.close()


class _Launch:
    """One presenter across windows_start and its runpy entry in this process."""
    def __init__(self):
        from . import ui_language
        self.tags = ui_language.system_tags()
        self.language = ui_language.interface_language({}, self.tags)
        self.steps = []
        self.stack = ExitStack()
        self.update = self.stack.enter_context(_present(ui_language.text('native.desktop.checking', self.language),
            ui_language.text('native.desktop.automatic', self.language), language=self.language, startup=True))

    def paint(self, key, completed=None):
        from . import ui_language
        if completed and completed not in self.steps:
            self.steps.append(completed)
        detail = self.steps or ['native.desktop.automatic']
        try:
            self.update(ui_language.text(key, self.language),
                        '\n'.join(ui_language.text(step, self.language) for step in detail), language=self.language)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            # A damaged translation must not interrupt an import or retirement.
            _console(key, str(error))


_startup = None
_wizard_owns = False


def begin(arguments):
    global _startup, _wizard_owns
    # A Windows wizard stays on screen until its child confirms the real UI.
    # Consume its hint here, not in admission or readiness logic.
    if os.environ.pop('HELENE_FIRST_WINDOW_VISIBLE', '') == '1':
        _wizard_owns = True
    if _startup or _wizard_owns:
        return
    for i, arg in enumerate(arguments):
        option, _, value = arg.partition('=')
        if option in ('--panic', '--session-job', '--prepare-only', '--browser', '--migration', '--migration-wizard'):
            return
        if option == '--launch-intent' and (value or next(iter(arguments[i+1:]), '')) == 'automatic':
            return
    try:
        _startup = _Launch()
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        _console('Startup status unavailable', str(error))
    else:
        atexit.register(close)


def cleanup():
    if _startup:
        _startup.paint('native.desktop.cleanup', 'native.desktop.checked')


def cleaned():
    if _startup:
        _startup.paint('native.desktop.profile', 'native.desktop.cleaned')


def checked(program, has_settings):
    if _startup:
        from . import ui_language
        settings = ui_language._settings(program) if has_settings else {}
        _startup.language = ui_language.interface_language(settings, _startup.tags)
        _startup.paint('native.desktop.profile', 'native.desktop.checked')


def local_memory(settings):
    return bool(settings and settings.get('mode', 'local') == 'local'
                and not settings.get('return_pending') and settings.get('setup_complete') is not False)


def connecting(host):
    # Only the attached observer knows the effective --agent/default peer.
    # Never infer the selection from the primary profile's UI preferences.
    if _startup:
        from . import agents, ui_language
        try:
            settings = agents.read_config(host.current().config)
        except (OSError, ValueError):
            return  # the session owns any actual selection or admission error
        _startup.language = ui_language.interface_language(settings, _startup.tags)
        if local_memory(settings):
            _startup.paint('native.desktop.memory')


def opening(channel, ready):
    # Only a configured local channel provides needs_local_setup=False.
    # A deferred remote, Stop or control-only return is not a memory proof.
    if _startup:
        connected = (ready and channel.get('needs_local_setup') is False
                     and not channel.get('control_only') and channel.get('local_agent') is not False)
        _startup.paint('native.progress.9f67948724',
                       'native.desktop.connected' if connected else 'native.desktop.configured')


def steps():
    return list(_startup.steps) if _startup else []


def close():
    global _startup
    current, _startup = _startup, None
    if current:
        current.stack.close()


@contextmanager
def show(phase, *, startup=False):
    if phase not in ('downloads', 'profile'):
        raise ValueError('Unknown desktop preparation phase')
    if _startup:
        _startup.paint('native.desktop.' + phase)
        yield
        return
    if startup:
        # The Downloads bridge imports the profile in a dedicated helper.
        # Its presenter must end before handing over to the next process.
        begin([])
        try:
            yield
        finally:
            close()
        return
    language, heading, detail = _captions(phase)
    with _present(heading, detail, language=language):
        yield


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    _display(*json.loads(sys.argv[1]))
