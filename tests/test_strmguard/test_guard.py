import asyncio
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

if __package__:
    from .host import MANIFEST
else:
    from host import MANIFEST

from strmguard import Guard, STRMGuard
from strmguard.history import History


class ProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.sessions = []

        async def handle(req):
            if req.path == "/emby/Sessions":
                if req.headers.get("X-Emby-Token") != "lookup":
                    raise web.HTTPForbidden()
                return web.json_response(self.sessions)
            if req.path == "/emby/Users/Me":
                if req.headers.get("X-Emby-Token") == "secret-token":
                    return web.json_response({"Name": "小明"})
                raise web.HTTPForbidden()
            if req.path == "/emby/Items":
                if req.headers.get("X-Emby-Token") != "lookup":
                    raise web.HTTPForbidden()
                item = req.query["Ids"]
                if item == "9":
                    return web.json_response({"Items": []})
                return web.json_response(
                    {
                        "Items": [
                            {
                                "Id": item,
                                "SeriesName": "剧名",
                                "ParentIndexNumber": 1,
                                "IndexNumber": 2,
                                "Path": "film.mkv" if item == "3" else "film.STRM",
                            }
                        ]
                    }
                )
            self.calls.append(req.path)
            if req.path == "/embywebsocket":
                ws = web.WebSocketResponse()
                await ws.prepare(req)
                await ws.send_str((await ws.receive()).data)
                await ws.close()
                return ws
            if req.path.startswith("/Sessions"):
                await req.read()
                return web.Response(status=204)
            if "/3/" in req.path:
                return web.Response(
                    status=206,
                    body=b"video",
                    headers={"Content-Range": "bytes 0-4/100"},
                )
            if "/4/" in req.path:
                return web.Response(status=403)
            return web.Response(
                status=302, headers={"Location": "https://example.invalid/stream"}
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handle)
        self.up = TestServer(app)
        await self.up.start_server()
        self.guard = Guard(str(self.up.make_url("/")), "lookup")
        self.client = TestClient(TestServer(self.guard.app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.up.close()

    async def play(self, who, item=1):
        return await self.client.get(
            f"/emby/Videos/{item}/stream.mp4?MediaSourceId=mediasource_{item}&api_key={who}",
            allow_redirects=False,
        )

    async def event(self, who, action="Stopped", item=1, **kwargs):
        r = await self.client.post(
            "/Sessions/Playing/" + action,
            headers={"X-Emby-Authorization": f'MediaBrowser Token="{who}"'},
            json=dict(ItemId=item, **kwargs),
        )
        self.assertEqual(r.status, 204)

    async def test_history_shutdown_flush(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = STRMGuard()
            plugin.get_data_path = lambda: Path(tmp)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            config = {
                "enabled": True,
                "port": port,
                "key": "lookup",
                "upstream": str(self.up.make_url("/")),
            }
            plugin.init_plugin(config)
            try:
                self.assertTrue(plugin.get_state())
                async with self.client.session.get(
                    f"http://127.0.0.1:{port}/Videos/1/stream.mp4?api_key=secret-token",
                    allow_redirects=False,
                ) as resp:
                    self.assertEqual(resp.status, 302)
                async with self.client.session.post(
                    f"http://127.0.0.1:{port}/Sessions/Playing",
                    json={"ItemId": "1"},
                    headers={"X-Emby-Token": "secret-token"},
                ) as resp:
                    self.assertEqual(resp.status, 204)
            finally:
                await asyncio.to_thread(plugin.stop_service)
            rows = History(Path(tmp)).rows
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].user, "小明")

    async def test_playback_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = self.guard.history = History(Path(tmp))
            who = "secret-token"
            await self.play(who, 3)
            await self.event(who, "Progress", 3)
            await self.play(who)
            await self.event("wrong", "Progress")
            await self.event(who, "Progress", MediaSourceId="3")
            self.assertFalse(history.rows)
            await self.event(who, "Progress")
            await self.play(who)
            await self.event(who, "Progress")
            await self.event(who)
            await asyncio.gather(*self.guard.names)
            self.assertEqual(len(history.rows), 1)
            row = history.rows[0]
            self.assertEqual(
                (row.media, row.user, row.stopped), ("剧名 S01E02", "小明", True)
            )
            await self.play("unknown")
            await self.event("unknown", "Progress")
            await asyncio.gather(*self.guard.names)
            history.flush()
            self.assertEqual(History(Path(tmp)).rows[0].user, "未知用户")
            self.assertNotIn(who, history.path.read_text())

    async def test_session_user_from_stream_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = self.guard.history = History(Path(tmp))
            self.sessions = [
                {"NowPlayingItem": {"Id": "1"}, "DeviceId": "other", "UserName": "甲"},
                {
                    "NowPlayingItem": {"Id": "1"},
                    "DeviceId": "device-2",
                    "UserName": "乙",
                },
            ]
            await self.client.get(
                "/emby/Videos/1/stream.mp4?DeviceId=device-2&api_key=user-token",
                allow_redirects=False,
            )
            await self.event("user-token", "Progress")
            await self.event("user-token")
            await asyncio.gather(*self.guard.names)
            self.assertEqual(history.rows[0].user, "乙")
            self.assertTrue(history.rows[0].stopped)
            history.flush()
            self.assertNotIn("device-2", history.path.read_text())

    async def test_session_retry_and_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = self.guard.history = History(Path(tmp))
            await self.play("user-token")

            async def progress():
                await self.client.post(
                    "/Sessions/Playing/Progress",
                    headers={
                        "X-Emby-Authorization": 'MediaBrowser DeviceId="pad", Token="user-token"'
                    },
                    json={"ItemId": 1, "PlaySessionId": "play"},
                )
                await asyncio.gather(*self.guard.names)
                self.guard.lease.retry_at = 0

            row = {"NowPlayingItem": {"Id": 1}, "DeviceId": "pad", "UserName": "甲"}
            self.sessions = [row, dict(row, UserName="乙")]
            await progress()
            self.assertEqual(history.rows[0].user, "未知用户")
            self.assertIn("403", self.guard.name_status)
            self.sessions = [dict(row, PlayState={"PlaySessionId": "conflict"})]
            await progress()
            self.assertEqual(history.rows[0].user, "未知用户")
            self.sessions = [row]
            await progress()
            self.assertEqual(history.rows[0].user, "甲")
            self.assertEqual(len(history.rows), 1)

    async def test_play_session_without_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = self.guard.history = History(Path(tmp))
            await self.play("user-token")
            self.sessions = [
                {"NowPlayingItem": {"Id": 1}, "UserName": "甲"},
                {
                    "NowPlayingItem": {"Id": 1},
                    "UserName": "乙",
                    "PlayState": {"PlaySessionId": "play"},
                },
            ]
            await self.event("user-token", "Progress", PlaySessionId="play")
            await asyncio.gather(*self.guard.names)
            self.assertEqual(history.rows[0].user, "乙")

    async def test_atomic(self):
        rs = await asyncio.gather(self.play("a"), self.play("b", 2))
        self.assertEqual(sorted(r.status for r in rs), [302, 429])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(
            next(r for r in rs if r.status == 302).headers["Location"],
            "https://example.invalid/stream",
        )

    async def test_local_and_stop(self):
        await self.play("a")
        local = await self.play("b", 3)
        self.assertEqual((local.status, await local.read()), (206, b"video"))
        await self.event("b")
        self.assertEqual((await self.play("b", 2)).status, 429)
        await self.event("a")
        self.assertEqual((await self.play("b", 2)).status, 302)

    async def test_switch(self):
        await self.play("a")
        self.assertEqual((await self.play("a", 2)).status, 429)
        await self.event("a", item=2)
        self.assertEqual((await self.play("b")).status, 429)
        await self.event("a")
        self.assertEqual((await self.play("a", 2)).status, 302)

    async def test_two_tabs_race(self):
        replies = await asyncio.gather(self.play("a"), self.play("a", 2))
        self.assertEqual(sorted(r.status for r in replies), [302, 429])

    async def test_timeouts(self):
        await self.play("a")
        self.guard.lease.expires = time.monotonic() + 1
        await self.event("a", "Progress", IsPaused=False)
        self.assertGreater(self.guard.lease.expires, time.monotonic() + 110)
        await self.event("a", "Progress", IsPaused=True)
        expiry = self.guard.lease.expires
        await self.event("a", "Progress", IsPaused=True)
        self.assertEqual(expiry, self.guard.lease.expires)
        self.guard.lease.expires = 0
        self.assertEqual((await self.play("b")).status, 302)

    async def test_failure(self):
        self.assertEqual((await self.play("a", 4)).status, 403)
        self.assertEqual((await self.play("a", 9)).status, 302)
        self.assertEqual(self.guard.lookup_errors, 1)
        self.assertIsNone(self.guard.active())
        self.assertEqual((await self.play("b")).status, 302)

    async def test_routes(self):
        await self.client.head("/Videos/1/stream", allow_redirects=False)
        self.assertIsNone(self.guard.active())
        await self.play("a")
        for url in [
            "/Videos/1/original.strm",
            "/videos/2/master.m3u8",
            "/Items/1/Download",
        ]:
            r = await self.client.get(
                url, headers={"X-Emby-Token": "b"}, allow_redirects=False
            )
            self.assertEqual(r.status, 429)
        async with self.client.ws_connect("/embywebsocket") as ws:
            await ws.send_str("hello")
            self.assertEqual((await ws.receive()).data, "hello")


class InstallTest(unittest.TestCase):
    def test_market_manifest(self):
        meta = json.loads(MANIFEST.read_text())["STRMGuard"]
        self.assertEqual(meta["system_version"], ">=3.0.0,<4")
        self.assertEqual(next(iter(meta["history"])), "v" + meta["version"])

    def test_plugin(self):
        meta = json.loads(MANIFEST.read_text())[STRMGuard.__name__]
        self.assertEqual(meta["version"], STRMGuard.plugin_version)
        plugin = STRMGuard()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cfg = dict(
            plugin.get_form()[1],
            enabled=True,
            port=port,
            key="lookup",
            upstream="http://127.0.0.1:9000",
        )
        try:
            for _ in range(2):
                plugin.init_plugin(cfg)
                self.assertTrue(plugin.get_state())
                self.assertTrue(plugin.get_page())
        finally:
            plugin.stop_service()
        self.assertFalse(plugin.get_state())
