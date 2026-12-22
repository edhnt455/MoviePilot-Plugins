import asyncio
import json
import socket
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins.v2"))
sys.path.insert(0, str(ROOT / "ugos"))
sys.modules.setdefault("app.plugins", Mock(_PluginBase=object))
sys.modules.setdefault("app.log", Mock())
import heartbeat
from strmguard import Guard, STRMGuard

DIRECT = "/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=test"
VIDEO = "/Videos/1/stream?api_key=one"


class SharedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directs = 0

        async def upstream(req):
            if req.path == "/emby/Items":
                id = req.query["Ids"]
                return web.json_response(
                    {
                        "Items": [
                            {"Id": id, "Path": "file.mkv" if id == "2" else "file.strm"}
                        ]
                    }
                )
            if req.path == "/":
                return web.Response(text="MoviePilot")
            if req.path.endswith("redirect_url"):
                self.directs += 1
                if req.query.get("fail"):
                    return web.Response(status=404)
            if req.path.startswith("/Videos/2"):
                return web.Response(status=206)
            if req.path.startswith("/Sessions"):
                return web.Response(status=204)
            return web.Response(
                status=302, headers={"Location": "https://example.invalid/play"}
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", upstream)
        self.up = TestServer(app)
        await self.up.start_server()
        base = str(self.up.make_url("/")).rstrip("/")
        self.guard = Guard(base, "test", mp=base)
        self.emby = TestClient(TestServer(self.guard.app))
        self.mp = TestClient(TestServer(self.guard.gateway))
        await self.emby.start_server()
        await self.mp.start_server()
        self.feed = self.guard.feed
        self.now = int(time.time())
        self.beat(0)

    async def asyncTearDown(self):
        await self.mp.close()
        await self.emby.close()
        await self.up.close()

    def beat(self, stamp):
        self.feed.datagram_received(
            f"sg1 {self.now} {stamp}".encode(), ("127.0.0.1", 5555)
        )

    async def play(self, client, url, method="GET"):
        r = await client.request(
            method, url, allow_redirects=False, headers={"User-Agent": "Test"}
        )
        await r.read()
        return r.status

    async def test_race(self):
        result = await asyncio.gather(
            self.play(self.mp, DIRECT), self.play(self.emby, VIDEO)
        )
        self.assertEqual(sorted(result), [302, 429])

    async def test_green_first(self):
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.assertEqual(await self.play(self.emby, "/Videos/2/stream"), 206)
        self.assertEqual(await self.play(self.mp, DIRECT + "2"), 429)
        self.assertEqual(await self.play(self.mp, DIRECT), 429)
        self.assertEqual(self.directs, 1)
        self.guard.lease.expires = 0
        self.beat(self.now - 5)
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        with patch("time.time", return_value=self.now + 121):
            self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_emby_first(self):
        self.assertEqual(await self.play(self.emby, VIDEO), 302)
        self.assertEqual(await self.play(self.mp, DIRECT, "HEAD"), 429)
        self.assertEqual(await self.play(self.mp, DIRECT), 429)
        self.assertEqual(self.directs, 0)
        await self.emby.post(
            "/Sessions/Playing/Stopped?api_key=one", json={"ItemId": "1"}
        )
        self.assertEqual(await self.play(self.mp, DIRECT), 302)

    async def test_head_pair(self):
        self.assertEqual(await self.play(self.mp, DIRECT, "HEAD"), 302)
        self.assertEqual(await self.play(self.mp, DIRECT + "2"), 429)
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertEqual(await self.play(self.mp, DIRECT), 429)

    async def test_different_source_cannot_consume_head(self):
        self.assertEqual(await self.play(self.mp, DIRECT, "HEAD"), 302)
        response = await self.mp.get(
            DIRECT,
            headers={"User-Agent": "Test", "X-Forwarded-For": "192.0.2.1"},
            allow_redirects=False,
        )
        self.assertEqual(response.status, 429)

    async def test_failed_lookup_does_not_lock(self):
        self.assertEqual(await self.play(self.mp, DIRECT + "&fail=1"), 404)
        self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_feed_offline(self):
        self.feed.seen -= 25
        for packet in [
            b"malformed",
            b"sg1 1 0",
            f"sg1 {self.now} {self.now + 300}".encode(),
        ]:
            self.feed.datagram_received(packet, ("127.0.0.1", 1111))
        self.assertEqual(await self.play(self.mp, DIRECT), 503)
        self.assertEqual(await self.play(self.emby, VIDEO), 503)
        self.assertEqual(await self.play(self.emby, "/Videos/2/stream"), 206)
        self.assertEqual(await self.play(self.mp, "/"), 200)
        self.beat(0)
        self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_existing_activity_on_restart(self):
        self.beat(self.now)
        self.beat(0)
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.assertEqual(await self.play(self.mp, DIRECT), 429)


class ServiceTest(unittest.TestCase):
    def test_gateway_startup(self):
        plugin = STRMGuard()
        self.assertFalse(plugin.get_form()[1]["shared"])
        with socket.socket() as a, socket.socket() as b:
            a.bind(("127.0.0.1", 0))
            b.bind(("127.0.0.1", 0))
            p, q = a.getsockname()[1], b.getsockname()[1]
        try:
            plugin.init_plugin(
                {
                    "enabled": True,
                    "shared": True,
                    "port": p,
                    "gateway_port": q,
                    "upstream": "http://127.0.0.1:9000",
                    "key": "test",
                }
            )
            self.assertTrue(plugin.get_state())
            self.assertIn("离线", plugin.get_page()[0]["text"])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.sendto(f"sg1 {int(time.time())} 0".encode(), ("127.0.0.1", 19092))
            for _ in range(30):
                if plugin._guard.feed.healthy():
                    break
                time.sleep(0.02)
            self.assertIn("在线", plugin.get_page()[0]["text"])
            self.assertEqual(
                json.loads((ROOT / "package.v2.json").read_text())["STRMGuard"][
                    "version"
                ],
                plugin.plugin_version,
            )
        finally:
            plugin.stop_service()

    def test_reader(self):
        with patch.object(heartbeat.subprocess, "run") as call:
            call.return_value.stdout = "0\n"
            self.assertEqual(heartbeat.sample(), 0)
            self.assertIn(
                "default_transaction_read_only=on",
                call.call_args.kwargs["env"]["PGOPTIONS"],
            )
            call.return_value.stdout = "9999999999999"
            with self.assertRaises(ValueError):
                heartbeat.sample()
