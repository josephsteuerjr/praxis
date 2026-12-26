"""Local client and executable adapter for the owner's Telegram service."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import threading
import uuid


DEFAULT_SOCKET = "/run/praxis-owner-telegram/telegram.sock"
MAX_FRAME = 8 * 1024 * 1024
HEADER = struct.Struct("!I")
READ_ONLY = frozenset({"status", "next_event", "yegor_read", "yegor_search"})


def mutates(method: str, arguments: dict) -> bool:
    if method == "yegor_mtproto":
        return arguments.get("action") == "call"
    if method == "yegor_wake_rules":
        return arguments.get("action") == "set"
    if method == "yegor_media":
        return arguments.get("action") == "send"
    return method not in READ_ONLY


class Refused(ValueError):
    """No current, matching invocation. Never include request data in a refusal."""


class AlreadyAdmitted(Refused):
    """The original invocation may have reached its transport."""


def _require(condition):
    if not condition:
        raise Refused("inactive or mismatched owner Telegram invocation")


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode()


def _absent(path):
    # Missing is the only negative proof, including on Python versions where
    # Path.exists() masks permission and I/O errors.
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _active_locked(manager, directory, run, call, method, *, readonly=False):
    manifest = (json.loads((directory / "manifest.json").read_bytes()) if readonly
                else manager._manifest_locked(directory))
    ledger = manager._tool_ledger_locked(directory)
    start = ledger["outstanding"].get(call)
    state = manager._status_locked(manifest, ledger)
    _require(start and start.get("tool") == method and start.get("side_effect") is True
             and state["run_id"] == run and state["status"] == "running"
             and not state["requested_control"].get("action")
             and _absent(_cancel_path(manager, run))
             and _absent(manager.base / "memory/.panic")
             and call in state["outstanding_call_ids"]
             and call not in state["conflicting_start_call_ids"]
             and call not in state["unknown_result_call_ids"])
    return start


def _cancel_path(manager, run):
    return manager.base / "memory/.control/run-cancel" / (run + ".json")


def _active(manager, run, call, method):
    directory = manager.path(run)
    with manager._locked(directory):
        return _active_locked(manager, directory, run, call, method)


def _proof(manager, identity, method, arguments, start):
    key = bytes.fromhex(identity["ticket"])
    _require(len(key) == 32 and identity["actor"] == "praxis:self")
    # The socket name is not a capability. No ticket, raw arguments or
    # guessable digest is stored. Both peers compute the same binding.
    token = base64.urlsafe_b64encode(hashlib.sha256(key).digest()[:16]).decode().rstrip("=")
    path = manager.base / "memory" / (".owner-rpc-" + token)
    data = _encoded([identity["actor"], identity["run_id"], identity["call_id"],
                     method, arguments, start])
    return path, hmac.digest(key, data, "sha256")


def _claim_path(directory, call):
    key = hashlib.sha256(_encoded([directory.name, call])).hexdigest()
    return directory / ("owner-admitted-" + key + ".json")


def _claim_call(directory, call, start):
    """Once per durable call, across tickets, writers and process restarts."""
    # No ticket, address, arguments or content in the record. A torn record
    # still excludes another dispatch. Only the writer touches the run.
    path = _claim_path(directory, call)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(_encoded(dict(schema=1, start=start["id"], seq=start["seq"])))
        stream.flush()
        os.fsync(stream.fileno())
    if os.name == "posix":
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _control_admission(manager, identity, method, start, path, closed, phase):
    import step_control
    run, call = identity["run_id"], identity["call_id"]
    ctx = manager.context(run)
    directory = manager.path(run)

    def decide(control=None):
        # The Forge publication lock is innermost. Never acquire a workspace
        # transaction or perform socket I/O while holding any of these locks.
        with manager._locked(directory):
            with step_control.request_lock(_cancel_path(manager, run)):
                current = _active_locked(manager, directory, run, call, method)
                _require(current == start and not closed.is_set())
                with step_control.request_lock(control) if control else nullcontext():
                    if control:
                        _require(work_return._switches_open(manager.base, control))
                    if phase in ("send", "upload"):
                        _claim_call(directory, call, start)
                    if phase in ("send", "finish"):
                        path.unlink()
                    if control:
                        _require(work_return._switches_open(manager.base, control))
                    # Panic does not wait on any lock. A lost reply or a late
                    # refusal never undoes a claim after possible external I/O.
                    _require(not closed.is_set() and _absent(manager.base / "memory/.panic"))
                    return True

    if ctx.kind == "task_window" and (ctx.goal or "").startswith("forge-event: code-"):
        import work_return
        return work_return.before_tool(manager.base, ctx, manager, commit=decide)
    return decide()


def _after_upload(binding, challenge):
    return hmac.digest(binding, b"finish" + challenge, "sha256")


def _respond(listener, closed, binding, decide, media):
    """One admitted effect. Only its uploader can ask to finish a media send."""
    uploaded = False
    while not closed.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            return
        try:
            with conn:
                conn.settimeout(2)
                challenge = _receive(conn, 33)
                op = challenge[:1]
                _require(op in ((b"!",) if uploaded else (b"?", b"U" if media else b"!")))
                _require(hmac.compare_digest(_receive(conn, 32), hmac.digest(binding, challenge, "sha256")))
                phase = "finish" if uploaded else {b"?": "probe", b"U": "upload", b"!": "send"}[op]
                _require(decide(phase))
                reply = hmac.digest(binding, b"ok" + challenge, "sha256")
                if phase == "upload":
                    binding = _after_upload(binding, challenge)
                    uploaded = True
                if op == b"!":
                    # A connection already queued on the old pathname must
                    # never receive another final grant after a lost reply.
                    try:
                        conn.sendall(reply)
                    except OSError:
                        pass
                    return
                conn.sendall(reply)
        except Exception:
            # An interrupted client cannot free the durable claim or convert
            # the first phase of a file send into a second upload.
            continue


@contextmanager
def authorize(manager, execution, method, arguments, durable):
    """Keep the authority with the writer for the lifetime of this exact tool."""
    if not mutates(method, arguments):
        yield {k: execution[k] for k in ("run_id", "call_id") if k in execution}
        return
    closed = threading.Event()
    try:
        run, call = execution["run_id"], execution["call_id"]
        start = _active(manager, run, call, method)
        _require(_encoded(start["args"]) == _encoded(durable))
        identity = dict(run_id=run, call_id=call, actor="praxis:self", ticket=os.urandom(32).hex())
        path, binding = _proof(manager, identity, method, arguments, start)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except Exception as exc:
        raise Refused("owner Telegram invocation unavailable") from exc
    with listener:
        try:
            listener.bind(os.fspath(path))
        except OSError as exc:
            raise Refused("owner Telegram admission unavailable") from exc
        def decide(phase):
            return _control_admission(manager, identity, method, start, path, closed, phase)
        media = method in {"yegor_send", "yegor_media"} and arguments.get("path") is not None
        worker = threading.Thread(target=_respond, args=(listener, closed, binding, decide, media),
                                  name="owner-tool-admission", daemon=True)
        try:
            path.chmod(0o600)
            listener.listen(1)
            listener.settimeout(.1)
            worker.start()
            yield dict(identity)
        finally:
            closed.set()
            path.unlink(missing_ok=True)
            if worker.is_alive():
                worker.join(timeout=.3)


class Invocation:
    """Read-only side of the shared mount. Never create a lock, WAL or ticket."""
    def __init__(self, execution, method, arguments):
        from run_manager import RunManager
        self.manager = RunManager()
        self.execution = dict(execution)
        self.method = method
        self.arguments = json.loads(_encoded(arguments))
        self._upload = None
        self._consumed = False
        self.check()

    def _binding(self):
        run, call = self.execution["run_id"], self.execution["call_id"]
        directory = self.manager.path(run)
        # Open an existing lock for reading only. Never run manifest recovery
        # here. The authoritative check and any WAL repair belong to the writer.
        with (directory / ".run.lock").open("rb") as stream:
            if os.name == "posix":
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            start = _active_locked(self.manager, directory, run, call, self.method, readonly=True)
        return _proof(self.manager, self.execution, self.method, self.arguments, start)

    @property
    def effect_started(self):
        """A granted upload or direct dispatch can already have external effects."""
        return self._upload is not None or self._consumed

    def begin_upload(self):
        self._upload = self._ask(b"U")

    def check(self, *, consume=False):
        self._ask(b"!" if consume else b"?")
        if consume:
            self._consumed = True
        return self.execution["actor"]

    def _ask(self, op):
        try:
            path, binding = self._binding()
            _require(stat.S_ISSOCK(path.lstat().st_mode))
            if self._upload is not None:
                binding = _after_upload(binding, self._upload)
            elif op != b"?":
                # A previously accepted outbox receipt may still be read.
                # A fresh dispatch after loss of the original reply is unsafe.
                directory = self.manager.path(self.execution["run_id"])
                if not _absent(_claim_path(directory, self.execution["call_id"])):
                    raise AlreadyAdmitted("an earlier dispatch may have reached Telegram")
            challenge = op + os.urandom(32)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(4)
                conn.connect(os.fspath(path))
                conn.sendall(challenge + hmac.digest(binding, challenge, "sha256"))
                _require(hmac.compare_digest(_receive(conn, 32),
                                             hmac.digest(binding, b"ok" + challenge, "sha256")))
            return challenge
        except AlreadyAdmitted:
            raise
        except Exception as exc:
            raise Refused("owner Telegram invocation no longer active") from exc


def encode_frame(value: dict) -> bytes:
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if not 0 < len(payload) <= MAX_FRAME:
        raise ValueError("Telegram RPC frame is too large")
    return HEADER.pack(len(payload)) + payload


def frame_size(header: bytes) -> int:
    size, = HEADER.unpack(header)
    if not 0 < size <= MAX_FRAME:
        raise ValueError("invalid Telegram RPC frame size")
    return size


def decode_payload(payload: bytes) -> dict:
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError("Telegram RPC expects a JSON object")
    return value


def _receive(sock: socket.socket, size: int) -> bytes:
    data = bytearray(size)
    view = memoryview(data)
    while view:
        read = sock.recv_into(view)
        if read == 0:
            raise EOFError("Telegram RPC disconnected")
        view = view[read:]
    return bytes(data)


def request(method: str, arguments: dict | None = None, *, execution: dict | None = None,
            path: str | os.PathLike | None = None, timeout: float = 90) -> dict:
    arguments = arguments or {}
    address = os.fspath(path or os.getenv("PRAXIS_OWNER_TELEGRAM_SOCKET") or DEFAULT_SOCKET)
    request_id = uuid.uuid4().hex
    # A pre-protocol service must see an unknown method, never a plain send.
    wire_method = ("admit_v3/" + method if method.startswith("yegor_") and mutates(method, arguments)
                   else method)
    payload = encode_frame({"id": request_id, "method": wire_method, "arguments": arguments,
                            "execution": execution or {}})
    submitted = False
    try:
        # On Windows this can also address a Unix socket in an isolated local test.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(address)
            submitted = True
            sock.sendall(payload)
            reply = decode_payload(_receive(sock, frame_size(_receive(sock, HEADER.size))))
            if reply.get("id") != request_id or not isinstance(reply.get("result"), dict):
                raise ValueError("unexpected Telegram RPC response")
            return reply["result"]
    except (OSError, EOFError, ValueError) as exc:
        return {"status": "in_doubt" if submitted and mutates(method, arguments) else "unavailable",
                "reason": type(exc).__name__}


def run_tool_script(method: str, arguments: dict, execution: dict) -> dict:
    """Execute a fixed, short-lived adapter and retain the service's structured result."""
    try:
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), method],
            input=json.dumps({"arguments": arguments, "execution": execution}, ensure_ascii=False),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", timeout=100,
            check=True,
        )
        return decode_payload(completed.stdout)
    except OSError as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}
    except (subprocess.SubprocessError, ValueError) as exc:
        return {"status": "in_doubt" if mutates(method, arguments) else "unavailable",
                "reason": type(exc).__name__}


def main() -> None:
    method, = sys.argv[1:]
    data = sys.stdin.buffer.read(MAX_FRAME + 1)
    if len(data) > MAX_FRAME:
        raise ValueError("Telegram RPC input is too large")
    payload = decode_payload(data)
    result = request(method, payload["arguments"], execution=payload["execution"])
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
