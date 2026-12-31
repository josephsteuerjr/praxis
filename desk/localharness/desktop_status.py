"""Short-lived native preparation status, before either desktop owns a session.

The moving indicator is deliberately indeterminate. Neither the window nor its
lifetime is a readiness signal for the updater or the launcher.
"""
import atexit
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time

TITLE = 'Hélène — Update'


def _captions(phase):
    from . import ui_language
    # The configuration itself may be in transit. Never open a profile here.
    language = ui_language.interface_language({}, ui_language.system_tags())
    return (ui_language.text('native.desktop.' + phase, language),
            ui_language.text('native.desktop.automatic', language))


def _win32(heading, detail, ready, stop, updates=None):
    import ctypes as c
    from ctypes import wintypes as w
    user = c.WinDLL('user32', use_last_error=True)
    gdi = c.WinDLL('gdi32', use_last_error=True)
    # InitCommonControls() alone does nothing under a v6 activation context.
    controls = (w.DWORD * 2)(2 * c.sizeof(w.DWORD), 0x20)  # ICC_PROGRESS_CLASS
    c.WinDLL('comctl32').InitCommonControlsEx(c.byref(controls))
    user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
        c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
    user.CreateWindowExW.restype = w.HWND
    user.ShowWindow.argtypes = [w.HWND, c.c_int]
    user.IsWindowVisible.argtypes = user.UpdateWindow.argtypes = user.DestroyWindow.argtypes = [w.HWND]
    user.GetClientRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
    user.SetWindowTextW.argtypes = [w.HWND, w.LPCWSTR]
    user.SendMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    user.SendMessageW.restype = user.DispatchMessageW.restype = c.c_ssize_t
    gdi.CreateFontW.argtypes = [c.c_int] * 5 + [w.DWORD] * 8 + [w.LPCWSTR]
    gdi.CreateFontW.restype = w.HFONT
    gdi.DeleteObject.argtypes = [w.HANDLE]

    def create(kind, text, style, x, y, width, height, parent=None):
        handle = user.CreateWindowExW(0, kind, text, style, x, y, width, height,
                                      parent, None, None, None)
        if not handle:
            raise c.WinError(c.get_last_error())
        return handle

    # Use this thread's logical pixels; do not change the app's DPI awareness.
    scale = user.GetDpiForSystem() / 96 if hasattr(user, 'GetDpiForSystem') else 1
    startup = updates is not None
    width, height = round(520 * scale), round((196 if startup else 172) * scale)
    x, y = ((user.GetSystemMetrics(i) - size) // 2 for i, size in enumerate((width, height)))
    # WS_POPUP | WS_CAPTION | WS_CLIPCHILDREN. No close button: this is
    # information only, not a way to interrupt a file transaction.
    window = create('STATIC', 'Hélène' if startup else TITLE, 0x82C00000, x, y, width, height)
    fonts = []
    try:
        rect = w.RECT()
        if not user.GetClientRect(window, c.byref(rect)):
            raise c.WinError(c.get_last_error())
        middle, bar = round(62 * scale) if startup else rect.bottom // 2, round(5 * scale)
        child = 0x50000000  # WS_CHILD | WS_VISIBLE
        labels = []
        for text, top, bottom, size, weight in ((heading, 0, middle, 19, 600),
                (detail, middle + bar, rect.bottom, 15, 400)):
            multiline = startup and top > 0
            if multiline:top += round(12 * scale)
            label = create('STATIC', text, child | (1 if multiline else 0x201), 0, top, rect.right, bottom - top, window)
            labels.append(label)
            font = gdi.CreateFontW(-round(size * scale), 0, 0, 0, weight,
                                   0, 0, 0, 1, 0, 0, 0, 0, 'Segoe UI')
            if font:
                fonts.append(font)
                user.SendMessageW(label, 0x30, font, 0)  # WM_SETFONT
        progress = create('msctls_progress32', '', child | 8, 0, middle, rect.right, bar, window)
        marquee = user.SendMessageW(progress, 0x40A, 1, 35)  # PBM_SETMARQUEE
        if stop.is_set():
            return
        user.ShowWindow(window, 4)  # SW_SHOWNOACTIVATE; first call may inherit SW_HIDE
        if not user.IsWindowVisible(window):
            user.ShowWindow(window, 4)
            if not user.IsWindowVisible(window):
                raise OSError('Desktop status window remained hidden')
        user.UpdateWindow(window)
        ready.set()
        message = w.MSG()
        displayed = (heading, detail)
        while not stop.is_set():
            if startup and updates[0] != displayed:
                displayed = updates[0]
                for label, text in zip(labels, displayed):
                    user.SetWindowTextW(label, text.replace('\n', '\r\n'))
            if user.PeekMessageW(c.byref(message), None, 0, 0, 1):
                user.TranslateMessage(c.byref(message))
                user.DispatchMessageW(c.byref(message))
            else:
                if not marquee:
                    # Pre-v6 common controls ignore PBS_MARQUEE. Sweep the
                    # unnumbered bar back and forth without suggesting completion.
                    position = 10 + abs(int(time.monotonic() * 50) % 160 - 80)
                    user.SendMessageW(progress, 0x402, position, 0)  # PBM_SETPOS
                stop.wait(.025)
    finally:
        user.DestroyWindow(window)
        for font in fonts:
            gdi.DeleteObject(font)


@contextmanager
def _windows(heading, detail, *, startup=False):
    ready, stop = threading.Event(), threading.Event()
    updates = [(heading, detail)] if startup else None

    def update(title, body):
        if thread.is_alive():updates[0] = (title, body)
        else:_console(title, body)

    def run():
        try:
            _win32(heading, detail, ready, stop, updates)
        except OSError:
            _console(heading, detail)
        finally:
            ready.set()

    thread = threading.Thread(target=run, daemon=True, name='desktop-preparation')
    thread.start()
    try:
        ready.wait(1)
        yield update if startup else None
    finally:
        stop.set()
        thread.join(.5)


def _next(startup, timeout):
    if not select.select([0], [], [], timeout)[0]:return ()
    if not startup:return None
    # One small, atomic JSON line per phase. Unbuffered reads keep select
    # meaningful when several transitions arrive in a single paint interval.
    line = sys.stdin.buffer.raw.readline()
    return json.loads(line) if line else None


def _qt(heading, detail, startup=False):
    os.environ.setdefault('QT_NO_GLIB', '1')
    if os.environ.get('DISPLAY'):
        os.environ.setdefault('QT_QPA_PLATFORM', 'xcb')
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QVBoxLayout, QWidget
    app = QApplication([])
    window = QWidget()
    window.setWindowTitle('Hélène' if startup else TITLE)
    window.setWindowFlags(Qt.Window | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(26, 22, 26, 22)
    layout.setSpacing(16)
    title = QLabel(heading)
    font = title.font()
    font.setBold(True)
    font.setPointSizeF(14)
    title.setFont(font)
    bar = QProgressBar()
    bar.setRange(0, 0)
    bar.setTextVisible(False)
    bar.setFixedHeight(6)
    note = QLabel(detail)
    if startup:note.setMinimumHeight(3 * note.fontMetrics().lineSpacing())
    for item in (title, bar, note):
        layout.addWidget(item)
    window.setMinimumWidth(460)
    window.show()
    app.processEvents()
    os.write(1, b'1')
    while (change := _next(startup, .04)) is not None:
        if change:
            title.setText(change[0]);note.setText(change[1]);window.adjustSize()
        app.processEvents()
    window.close()


def _cocoa(heading, detail, startup=False):
    import Cocoa as ns
    import objc
    app = ns.NSApplication.sharedApplication()
    app.setActivationPolicy_(ns.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    extra = 40 if startup else 0
    window = ns.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ns.NSMakeRect(0, 0, 480, 132 + extra), ns.NSWindowStyleMaskTitled, ns.NSBackingStoreBuffered, False)
    window.setTitle_('Hélène' if startup else TITLE)
    labels = []
    for text, y, font in ((heading, 82 + extra, ns.NSFont.boldSystemFontOfSize_(17)),
                           (detail, 20, ns.NSFont.systemFontOfSize_(14))):
        label = (ns.NSTextField.wrappingLabelWithString_(text) if startup and y == 20
                 else ns.NSTextField.labelWithString_(text))
        label.setFrame_(ns.NSMakeRect(24, y, 432, 26 + (extra if y == 20 else 0)))
        labels.append(label)
        label.setFont_(font)
        window.contentView().addSubview_(label)
    bar = ns.NSProgressIndicator.alloc().initWithFrame_(ns.NSMakeRect(24, 55 + extra, 432, 16))
    bar.setIndeterminate_(True)
    window.contentView().addSubview_(bar)
    bar.startAnimation_(None)
    window.center()
    window.orderFrontRegardless()
    window.display()
    first = True
    while (change := _next(startup, 0)) is not None:
        with objc.autorelease_pool():
            if change:
                for label, text in zip(labels, change):label.setStringValue_(text)
            event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
                ns.NSEventMaskAny, ns.NSDate.dateWithTimeIntervalSinceNow_(.04), ns.NSDefaultRunLoopMode, True)
            if event is not None:
                app.sendEvent_(event)
            app.updateWindows()
            if first:
                os.write(1, b'1')
                first = False
    window.orderOut_(None)


def _console(heading, detail):
    if sys.stderr is not None:
        try:
            print(TITLE, heading, detail, sep='\n', file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # The updater may have no console either.


@contextmanager
def _posix(heading, detail, *, startup=False):
    # Qt and Cocoa require a main thread and must not initialize their event
    # loops in the future application process. EOF also stops us on parent loss.
    script = Path(__file__).resolve()
    python = script.parents[2] / 'runtime/bin/python3'  # never re-enter the macOS .app
    process = None
    if sys.platform == 'darwin' or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        try:
            args = [str(python), '-I', '-B', str(script), heading, detail]
            if startup:args.append('startup')
            process = subprocess.Popen(args,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            process = None
    if process is None:
        _console(heading, detail)
        yield _console
        return
    def update(title, body):
        try:
            os.write(process.stdin.fileno(), (json.dumps([title, body], ensure_ascii=False) + '\n').encode())
        except OSError:
            _console(title, body)
    try:
        if not select.select([process.stdout], [], [], 2)[0] or process.stdout.read(1) != b'1':
            _console(heading, detail)
        if startup:os.set_blocking(process.stdin.fileno(), False)
        yield update if startup else None
    finally:
        process.stdin.close()
        process.stdout.close()
        try:
            process.wait(.5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(1)
            except subprocess.TimeoutExpired as error:
                # Never replace the actual migration failure with an observer timeout.
                _console('Status process exit unconfirmed', str(error))


class _Launch:
    """One presenter across windows_start and its runpy entry in this process."""
    def __init__(self):
        from . import ui_language
        self.tags = ui_language.system_tags()
        self.language = ui_language.interface_language({}, self.tags)
        self.steps = []
        self.stack = ExitStack()
        backend = _windows if sys.platform == 'win32' else _posix
        self.update = self.stack.enter_context(backend(ui_language.text('native.desktop.checking', self.language),
            ui_language.text('native.desktop.automatic', self.language), startup=True))

    def paint(self, key, completed=None):
        from . import ui_language
        if completed and completed not in self.steps:
            self.steps.append(completed)
        detail = self.steps or ['native.desktop.automatic']
        try:
            self.update(ui_language.text(key, self.language),
                        '\n'.join(ui_language.text(step, self.language) for step in detail))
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
    backend = _windows if sys.platform == 'win32' else _posix
    with backend(*_captions(phase)):
        yield


if __name__ == '__main__':
    (_cocoa if sys.platform == 'darwin' else _qt)(*sys.argv[1:])
