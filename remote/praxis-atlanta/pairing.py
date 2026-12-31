"""Atlanta's standalone installation links.

The HTTPS application may redeem an invite. Issuance and revocation are
restricted to the owning container's private administration socket. Nothing
is stored on the host. Restarting this service invalidates outstanding links.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import sys
import time
from urllib.parse import urlsplit

from aiohttp import web

TTL = 15 * 60
USES = 2
CODE = re.compile(r"[a-zA-Z0-9_-]{43}")
SOCKET = Path("/run/atlanta-links/admin.sock")
HEADERS = {"Cache-Control": "private, no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer"}


def origin_for(address):
    parsed = urlsplit(address)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.netloc != parsed.hostname
            or not re.fullmatch(r"[a-z0-9.-]+", parsed.hostname) or parsed.path not in ("", "/")
            or parsed.fragment or parsed.query):
        raise ValueError("invalid Atlanta origin")
    return "https://" + parsed.hostname


class InstallLink:
    """Owned by one event loop, shared by public redemption and the local CLI."""

    def __init__(self, origin, clock=time.monotonic):
        self.origin = origin_for(origin)
        self.clock = clock
        self.revoke()

    def revoke(self):
        self._digest = None
        self._ends = 0
        self._left = 0

    def status(self):
        if self.clock() >= self._ends:
            self.revoke()
        return {"remaining": self._left, "seconds": max(0, int(self._ends - self.clock()))}

    def issue(self):
        code = secrets.token_urlsafe(32)
        self._digest = hashlib.sha256(code.encode("ascii")).digest()
        self._ends = self.clock() + TTL
        self._left = USES
        return {"link": self.origin + "/#join=" + code, "expires": int(time.time()) + TTL,
                "remaining": USES}

    def redeem(self, code, session_factory):
        # There is deliberately no await between checking the grant and decrementing it.
        if (not isinstance(code, str) or not CODE.fullmatch(code)
                or not self.status()["remaining"]
                or not hmac.compare_digest(self._digest, hashlib.sha256(code.encode("ascii")).digest())):
            return None
        session = session_factory()
        if not session:
            raise RuntimeError("not configured")
        self._left -= 1
        if not self._left:
            self.revoke()
        return {"token": session, "remaining": self._left}


def install(app, link, session_factory, *, socket_path=SOCKET):
    def reply(data, status):
        return web.json_response(data, status=status, headers=HEADERS)

    async def redeem(request):
        # An explicit same-origin JSON POST is the only action that can consume a use.
        # Never put the invite in a request URL, file, log or error response.
        if (request.headers.getall("Origin", []) != [link.origin]
                or request.headers.getall("Host", []) != [urlsplit(link.origin).netloc]
                or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                or request.query_string):
            return reply({"error":"forbidden"},403)
        if (request.content_type != "application/json" or request.headers.get("Content-Encoding")
                or request.content_length is None or not 0 < request.content_length <= 256):
            return reply({"error":"invalid"},400)
        try:
            packet = await asyncio.wait_for(request.read(), 4)
            data = json.loads(packet.decode("utf-8"))
            if type(data) is not dict or set(data) != {"code"}:
                return reply({"error":"invalid"},400)
        except (TimeoutError, ValueError, UnicodeError, ConnectionError, RecursionError):
            return reply({"error":"invalid"},400)
        try:
            answer = link.redeem(data["code"],session_factory)
        except Exception:
            return reply({"error":"unavailable"},503)
        if not answer:
            return reply({"error":"expired"},410)
        return reply(answer,200)

    app.router.add_post("/api/install/redeem",redeem)
    if socket_path is None:
        return

    async def handle(reader, writer):
        try:
            action = await asyncio.wait_for(reader.readline(),3)
            if action == b"issue\n":
                answer = link.issue()
            elif action == b"status\n":
                answer = link.status()
            elif action == b"revoke\n":
                link.revoke()
                answer = link.status()
            else:
                answer = {"error":"unknown command"}
            writer.write(json.dumps(answer).encode("ascii") + b"\n")
            await writer.drain()
        except (TimeoutError, ValueError, OSError):
            pass
        finally:
            writer.close()

    async def control(_app):
        folder = socket_path.parent
        folder.mkdir(mode=0o700,exist_ok=True)
        s = folder.lstat()
        if (not stat.S_ISDIR(s.st_mode) or s.st_uid!=os.geteuid() or stat.S_IMODE(s.st_mode)!=0o700
                or folder.resolve()!=folder.absolute()):
            raise RuntimeError("invalid management directory")
        if socket_path.exists():
            if not stat.S_ISSOCK(socket_path.lstat().st_mode):
                raise RuntimeError("unexpected administration file")
            socket_path.unlink()
        server = await asyncio.start_unix_server(handle,path=str(socket_path),limit=32)
        os.chmod(socket_path,0o600)
        try:
            yield
        finally:
            server.close()
            await server.wait_closed()
            link.revoke()
            socket_path.unlink(missing_ok=True)
    app.cleanup_ctx.append(control)


def start():
    sys.path.insert(0,"/app")
    import serverapp
    # Standalone Atlanta. Do not change a Telegram menu during startup.
    serverapp.MENU_SYNC = False
    if not serverapp.OWNER_ID or not serverapp.TOKEN or serverapp.SESSION_TTL <= 0:
        raise SystemExit("Atlanta owner is not configured")
    app = serverapp.build_app()
    link = InstallLink(os.environ["ATLANTA_ORIGIN"])
    install(app,link,lambda:serverapp.mint_session(serverapp.OWNER_ID))
    web.run_app(app,port=serverapp.PORT)


def local(action):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(5)
        conn.connect(str(SOCKET))
        conn.sendall((action+"\n").encode("ascii"))
        with conn.makefile("rb") as f:
            return json.loads(f.readline(1024))


if __name__=="__main__":
    if len(sys.argv)!=2 or sys.argv[1] not in ("serve","issue","status","revoke"):
        raise SystemExit("serve | issue | status | revoke")
    if sys.argv[1]=="serve":
        start()
    else:
        print(json.dumps(local(sys.argv[1])))
