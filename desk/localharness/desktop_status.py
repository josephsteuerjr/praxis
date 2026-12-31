"""Short-lived native preparation status, before either desktop owns a session.

The moving indicator is deliberately indeterminate. Neither the window nor its
lifetime is a readiness signal for the updater or the launcher.
"""
from contextlib import contextmanager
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


def _win32(heading, detail, ready, stop):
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
    width, height = round(520 * scale), round(172 * scale)
    x, y = ((user.GetSystemMetrics(i) - size) // 2 for i, size in enumerate((width, height)))
    # WS_POPUP | WS_CAPTION | WS_CLIPCHILDREN. No close button: this is
    # information only, not a way to interrupt a file transaction.
    window = create('STATIC', TITLE, 0x82C00000, x, y, width, height)
    fonts = []
    try:
        rect = w.RECT()
        if not user.GetClientRect(window, c.byref(rect)):
            raise c.WinError(c.get_last_error())
        middle, bar = rect.bottom // 2, round(5 * scale)
        child = 0x50000000  # WS_CHILD | WS_VISIBLE
        for text, top, bottom, size, weight in ((heading, 0, middle, 19, 600),
                (detail, middle + bar, rect.bottom, 15, 400)):
            label = create('STATIC', text, child | 0x201, 0, top, rect.right, bottom - top, window)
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
        while not stop.is_set():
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
def _windows(heading, detail):
    ready, stop = threading.Event(), threading.Event()

    def run():
        try:
            _win32(heading, detail, ready, stop)
        except OSError:
            _console(heading, detail)
        finally:
            ready.set()

    thread = threading.Thread(target=run, daemon=True, name='desktop-preparation')
    thread.start()
    try:
        ready.wait(1)
        yield
    finally:
        stop.set()
        thread.join(.5)


def _qt(heading, detail):
    os.environ.setdefault('QT_NO_GLIB', '1')
    if os.environ.get('DISPLAY'):
        os.environ.setdefault('QT_QPA_PLATFORM', 'xcb')
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QVBoxLayout, QWidget
    app = QApplication([])
    window = QWidget()
    window.setWindowTitle(TITLE)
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
    for item in (title, bar, QLabel(detail)):
        layout.addWidget(item)
    window.setMinimumWidth(460)
    window.show()
    app.processEvents()
    os.write(1, b'1')
    while not select.select([0], [], [], .04)[0]:
        app.processEvents()
    window.close()


def _cocoa(heading, detail):
    import Cocoa as ns
    import objc
    app = ns.NSApplication.sharedApplication()
    app.setActivationPolicy_(ns.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    window = ns.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ns.NSMakeRect(0, 0, 480, 132), ns.NSWindowStyleMaskTitled, ns.NSBackingStoreBuffered, False)
    window.setTitle_(TITLE)
    for text, y, font in ((heading, 82, ns.NSFont.boldSystemFontOfSize_(17)),
                           (detail, 20, ns.NSFont.systemFontOfSize_(14))):
        label = ns.NSTextField.labelWithString_(text)
        label.setFrame_(ns.NSMakeRect(24, y, 432, 26))
        label.setFont_(font)
        window.contentView().addSubview_(label)
    bar = ns.NSProgressIndicator.alloc().initWithFrame_(ns.NSMakeRect(24, 55, 432, 16))
    bar.setIndeterminate_(True)
    window.contentView().addSubview_(bar)
    bar.startAnimation_(None)
    window.center()
    window.orderFrontRegardless()
    window.display()
    first = True
    while not select.select([0], [], [], 0)[0]:
        with objc.autorelease_pool():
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
def _posix(heading, detail):
    # Qt and Cocoa require a main thread and must not initialize their event
    # loops in the future application process. EOF also stops us on parent loss.
    script = Path(__file__).resolve()
    python = script.parents[2] / 'runtime/bin/python3'  # never re-enter the macOS .app
    process = None
    if sys.platform == 'darwin' or os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'):
        try:
            process = subprocess.Popen([str(python), '-I', '-B', str(script), heading, detail],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            process = None
    if process is None:
        _console(heading, detail)
        yield
        return
    try:
        if not select.select([process.stdout], [], [], 2)[0] or process.stdout.read(1) != b'1':
            _console(heading, detail)
        yield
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


@contextmanager
def show(phase):
    if phase not in ('downloads', 'profile'):
        raise ValueError('Unknown desktop preparation phase')
    backend = _windows if sys.platform == 'win32' else _posix
    with backend(*_captions(phase)):
        yield


if __name__ == '__main__':
    (_cocoa if sys.platform == 'darwin' else _qt)(*sys.argv[1:])
