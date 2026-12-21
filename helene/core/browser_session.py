from __future__ import annotations

import atexit
import json
import os
import queue
import threading
import time
import uuid
from pathlib import Path

import run_context


IDLE_SECONDS = 600
OP_TIMEOUT_SECONDS = 65
_LOCK = threading.RLock()
_SESSIONS: dict[str, "_Session"] = {}


class BrowserUnavailable(RuntimeError):
    pass


def _target(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("url_or_file")
    path = Path(raw)
    if path.is_file():
        return path.resolve().as_uri()
    if raw.lower().startswith(("https://", "http://")):
        return raw
    raise ValueError("url_or_file")


def _screenshot_path(value: str) -> Path:
    raw = str(value or "").strip()
    if raw:
        path = Path(raw).expanduser().resolve()
    else:
        current = run_context.current_run(required=True)
        root = Path(os.environ.get("PRAXIS_BASE") or Path(__file__).resolve().parent)
        path = root / "workspace" / "browser" / current.run_id / f"{uuid.uuid4().hex}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


class _Session:
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.requests: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.start_error = ""
        self.browser = None
        self.page = None
        self.playwright = None
        self.last_used = time.monotonic()
        self.thread = threading.Thread(
            target=self._main, name=f"helene-browser-{run_id[-12:]}", daemon=True)
        self.thread.start()
        self.ready.wait(15)
        if self.start_error:
            raise BrowserUnavailable(self.start_error)

    def _launch(self):
        errors = []
        channels = ("msedge", "chrome") if os.name == "nt" else (None,)
        for channel in channels:
            try:
                kwargs = {"headless": True}
                if channel:
                    kwargs["channel"] = channel
                self.browser = self.playwright.chromium.launch(**kwargs)
                return
            except Exception as exc:
                errors.append(type(exc).__name__)
        raise BrowserUnavailable("browser:" + ",".join(errors))

    def _execute(self, action: str, args: dict) -> dict:
        if action == "open":
            if self.browser is None:
                self._launch()
            if self.page is None:
                self.page = self.browser.new_page()
            target = _target(args.get("url") or "")
            self.page.goto(target, wait_until="load", timeout=int(args.get("timeout_ms") or 30000))
        if self.page is None:
            raise ValueError("page_not_open")
        if action == "read":
            return {
                "url": str(self.page.url), "title": str(self.page.title()),
                "text": self.page.locator("body").inner_text()[:int(args.get("max_chars") or 20000)],
            }
        if action == "click":
            self.page.locator(str(args.get("selector") or "")).click(
                timeout=int(args.get("timeout_ms") or 30000))
        elif action == "input":
            selector = str(args.get("selector") or "")
            self.page.locator(selector).fill(str(args.get("text") or ""),
                timeout=int(args.get("timeout_ms") or 30000))
        elif action == "screenshot":
            path = _screenshot_path(str(args.get("path") or ""))
            self.page.screenshot(path=str(path), full_page=bool(args.get("full_page")))
            return {"path": str(path), "bytes": path.stat().st_size}
        return {"url": str(self.page.url), "title": str(self.page.title())}

    def _main(self):
        try:
            from playwright.sync_api import sync_playwright
            self.playwright = sync_playwright().start()
        except Exception as exc:
            self.start_error = type(exc).__name__
            self.ready.set()
            return
        self.ready.set()
        try:
            while True:
                try:
                    item = self.requests.get(timeout=1)
                except queue.Empty:
                    if time.monotonic() - self.last_used >= IDLE_SECONDS:
                        break
                    continue
                if item is None:
                    break
                args, respond = item
                try:
                    result = self._execute(**args)
                    respond.put((True, result))
                except Exception as exc:
                    respond.put((False, type(exc).__name__))
                self.last_used = time.monotonic()
        finally:
            try:
                if self.browser is not None:
                    self.browser.close()
            finally:
                self.playwright.stop()

    def call(self, action: str, args: dict) -> dict:
        if not self.thread.is_alive():
            raise RuntimeError("browser_session_closed")
        respond: queue.Queue = queue.Queue(maxsize=1)
        self.requests.put(({"action": action, "args": args}, respond))
        ok, value = respond.get(timeout=OP_TIMEOUT_SECONDS)
        if not ok:
            raise RuntimeError(value)
        return value

    def close(self):
        self.requests.put(None)
        self.thread.join(10)


def _current_id() -> str:
    current = run_context.current_run(required=True)
    return str(current.run_id)


def close(run_id: str) -> bool:
    with _LOCK:
        session = _SESSIONS.pop(str(run_id), None)
    if session is not None:
        session.close()
    return session is None or not session.thread.is_alive()


def command(action: str, **args) -> str:
    action = str(action or "").strip().lower()
    if action not in {"open", "read", "click", "input", "screenshot", "status", "close"}:
        return json.dumps({"ok": False, "error": "browser_action"}, ensure_ascii=False)
    try:
        run_id = _current_id()
        if action == "close":
            closed = close(run_id)
            return json.dumps({"ok": closed, "closed": closed, "run_id": run_id}, ensure_ascii=False)
        if action == "status":
            with _LOCK:
                session = _SESSIONS.get(run_id)
                active = bool(session and session.thread.is_alive())
            return json.dumps({"ok": True, "active": active, "run_id": run_id}, ensure_ascii=False)
        with _LOCK:
            session = _SESSIONS.get(run_id)
            if session is None or not session.thread.is_alive():
                session = _Session(run_id)
                _SESSIONS[run_id] = session
        result = session.call(action, args)
        return json.dumps({"ok": True, "action": action, "run_id": run_id, **result},
                          ensure_ascii=False)
    except Exception as exc:
        return json.dumps({"ok": False, "action": action, "error": type(exc).__name__},
                          ensure_ascii=False)


def _cleanup() -> None:
    for run_id in list(_SESSIONS):
        close(run_id)


atexit.register(_cleanup)
