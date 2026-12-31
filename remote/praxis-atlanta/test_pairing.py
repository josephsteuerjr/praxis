"""Synthetic tests. When present, serverapp must be a standalone test copy."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pairing

ORIGIN = "https://city.invalid"
HEADERS = {"Origin": ORIGIN, "Host": "city.invalid"}
PATH = "/api/install/redeem"


def code(invite):
    return invite["link"].split("#join=")[1]


class Links(unittest.TestCase):
    def test_lifetime_replace_revoke(self):
        now = [3]
        links = pairing.InstallLink(ORIGIN, lambda: now[0])
        old, new = code(links.issue()), code(links.issue())
        self.assertIsNone(links.redeem(old, lambda: "fake"))
        self.assertEqual(links.status(), dict(remaining=2, seconds=900))
        self.assertNotIn(new, repr(vars(links)))
        now[0] += 899
        self.assertEqual(links.redeem(new, lambda: "fake")["remaining"], 1)
        now[0] += 1
        self.assertIsNone(links.redeem(new, lambda: "fake"))
        self.assertEqual(links.status(), dict(remaining=0, seconds=0))
        key = code(links.issue())
        links.revoke()
        self.assertIsNone(links.redeem(key, lambda: "fake"))

    def test_bad_config(self):
        for url in ("http://city.invalid", "https://name@city.invalid", ORIGIN + "/path", ORIGIN + "?key"):
            with self.assertRaises(ValueError):
                pairing.InstallLink(url)


class Redeem(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.links = pairing.InstallLink(ORIGIN)
        self.grant = code(self.links.issue())
        self.app = web.Application()
        self.factory = mock.Mock(return_value="synthetic")
        pairing.install(self.app, self.links, self.factory, socket_path=None)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, body=None, headers=HEADERS, status=200, path=PATH):
        r = await self.client.post(path, headers=headers, json=body if body is not None else {"code": self.grant})
        self.assertEqual(r.status, status)
        self.assertIn("no-store", r.headers["Cache-Control"])
        self.assertNotIn("Set-Cookie", r.headers)
        result = await r.json()
        self.assertNotIn(self.grant, repr(result))
        if status != 200:
            self.assertEqual(set(result), {"error"})
        return result

    async def test_no_public_issue_or_preview(self):
        for method in ("get", "head", "options"):
            self.assertEqual((await getattr(self.client, method)(PATH)).status, 405)
        for path in ("/api/install/issue", "/api/install/status", "/api/install/revoke"):
            self.assertEqual((await self.client.post(path)).status, 404)
        self.assertEqual(self.links.status()["remaining"], 2)

    async def test_bad_inputs_do_not_count(self):
        for h in ({}, {"Origin": "null"}, {"Host": "elsewhere.invalid"},
                  {"Origin": "https://elsewhere.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            await self.post(headers=(HEADERS | h) if h else {}, status=403)
        await self.post(path=PATH + "?param=x", status=403)
        for val in (None, 1, False, {}, [], "wrong", "0" * 43, self.grant + "\n"):
            await self.post({"code": val}, status=410)
        for body in ({}, [], {"code": "X" * 300}, {"code": self.grant, "owner": 1}):
            await self.post(body, status=400)
        for blob, mime in ((b"{", "application/json"), (b"{}", "text/plain")):
            r = await self.client.post(PATH, headers=HEADERS | {"Content-Type": mime}, data=blob)
            self.assertEqual(r.status, 400)
        self.assertEqual(self.links.status()["remaining"], 2)
        self.factory.assert_not_called()

    async def test_failed_creation_does_not_count(self):
        self.factory.side_effect = ValueError("hidden")
        self.assertEqual(await self.post(status=503), {"error": "unavailable"})
        self.assertEqual(self.links.status()["remaining"], 2)

    async def test_race(self):
        async def attempt():
            r = await self.client.post(PATH, json={"code": self.grant}, headers=HEADERS)
            await r.read()
            return r.status
        results = await asyncio.gather(*(attempt() for _ in range(32)))
        self.assertEqual(sorted(results), [200, 200] + [410] * 30)
        self.assertEqual(self.factory.call_count, 2)
        self.assertEqual(self.links.status()["remaining"], 0)

    @unittest.skipUnless(os.name == "posix", "Linux administration socket")
    async def test_socket(self):
        with tempfile.TemporaryDirectory() as d:
            sock = Path(d) / "private" / "admin.sock"
            app = web.Application()
            pairing.install(app, self.links, self.factory, socket_path=sock)
            self.enterContext(mock.patch.object(pairing, "SOCKET", sock))
            async with TestClient(TestServer(app)):
                self.assertEqual(sock.stat().st_mode & 0o777, 0o600)
                self.assertEqual(sock.parent.stat().st_mode & 0o777, 0o700)
                grant = code(await asyncio.to_thread(pairing.local, "issue"))
                self.assertEqual((await self.post({"code": grant}))["remaining"], 1)
                self.assertEqual((await asyncio.to_thread(pairing.local, "status"))["remaining"], 1)
                await asyncio.to_thread(pairing.local, "revoke")
                await self.post({"code": grant}, status=410)
            self.assertFalse(sock.exists())


@unittest.skipUnless(os.environ.get("PRAXIS_TEST") == "1", "isolated serverapp fixture only")
class Original(unittest.IsolatedAsyncioTestCase):
    async def test_owner_compatibility(self):
        import serverapp
        with mock.patch.multiple(serverapp, TOKEN="test", OWNER_ID=123, AGENT_TOKEN="fake-agent",
                                 MENU_SYNC=False):
            existing = serverapp.mint_session(123)
            links = pairing.InstallLink(ORIGIN)
            grant = code(links.issue())
            app = serverapp.build_app()
            pairing.install(app, links, lambda: serverapp.mint_session(serverapp.OWNER_ID), socket_path=None)
            async with TestClient(TestServer(app)) as client:
                self.assertEqual((await client.get("/api/session")).status, 403)
                self.assertEqual((await client.get("/api/overview")).status, 403)
                tokens = [existing]
                for left in (1, 0):
                    response = await client.post(PATH, headers=HEADERS, json={"code": grant})
                    self.assertEqual(response.status, 200)
                    result = await response.json()
                    self.assertEqual(result["remaining"], left)
                    tokens.append(result["token"])
                self.assertEqual(len(set(tokens)), 3)
                for value in tokens:
                    self.assertEqual(serverapp.verify_session(value), 123)
                    headers = {"Authorization": "Bearer " + value}
                    renewed = await client.get("/api/session", headers=headers)
                    self.assertEqual(renewed.status, 200)
                    self.assertEqual(serverapp.verify_session((await renewed.json())["token"]), 123)
                    self.assertEqual((await client.get("/api/agent/status", headers=headers)).status, 403)
                self.assertEqual((await client.post(PATH, headers=HEADERS, json={"code": grant})).status, 410)
