import asyncio
import json
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins.v2"))

sys.modules.setdefault("app.plugins", Mock(_PluginBase=object))
sys.modules.setdefault("app.log", Mock())
from strmguard import Guard, STRMGuard
from strmguard.shared import last_ugos_play

DIRECT = "/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=test"
VIDEO = "/Videos/1/stream?api_key=one"


def events(stamp):
    task = "a" * 32
    return (
        f"warpGetInfoV2 call warpGetInfo start for </test.strm>, timestamp:{stamp - 6}100, taskID:{task}, srcType:2\n"
        f"warpCloseV2 timestamp:{stamp}123, taskId:{task}, srcType:2\n"
        f"TranscodeDestroy end taskId:{task}, cost:4(ms)\n"
    ).encode()


class EventTest(unittest.TestCase):
    def test_match_only_completed_task(self):
        from strmguard.close_event import matches

        stamp = 1797944992
        log = events(stamp)
        start, close, done = log.splitlines(keepends=True)
        for content, valid in [
            (log, True),
            (start + close, False),
            (start + done, False),
            (log + start, False),
            (start + close.replace(b"a" * 32, b"b" * 32) + done, False),
            (start + done + close, False),
            (log.replace(b"/test", b"/other"), False),
        ]:
            self.assertEqual(
                matches(content, b"/test.strm", stamp, stamp - 4, stamp + 1), valid
            )
        self.assertFalse(matches(log, b"/test.strm", stamp + 1, None, stamp + 2))
        self.assertFalse(matches(log, b"/test.strm", stamp, stamp + 1, stamp + 2))


class SharedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directs = 0
        self.lookups = 0
        self.probe = None
        self.sessions = []
        self.checks = 0
        self.db = AsyncMock(return_value=0)
        reader = patch("strmguard.guard.last_ugos_play", self.db)
        reader.start()
        self.addCleanup(reader.stop)

        async def upstream(req):
            if req.path.endswith("/PlaybackInfo"):
                if self.probe:
                    await self.probe()
                return web.json_response({})
            if req.path == "/emby/Sessions":
                self.checks += 1
                if self.sessions is None:
                    return web.Response(status=503)
                return web.json_response(self.sessions)
            if req.path == "/emby/Items":
                self.lookups += 1
                id = req.query["Ids"]
                return web.json_response(
                    {
                        "Items": [
                            {
                                "Id": id,
                                "Path": "file.mkv" if id == "2" else "file.strm",
                                "MediaSources": [
                                    {"Id": "mediasource_" + id, "Path": DIRECT}
                                ],
                            }
                        ]
                    }
                )
            if req.path == "/":
                return web.Response(text="MoviePilot")
            if req.path.endswith("redirect_url"):
                self.directs += 1
                if req.query.get("fail"):
                    return web.Response(status=404)
            if (
                req.path.startswith("/Videos/2")
                or req.query.get("MediaSourceId") == "mediasource_2"
            ):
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
        self.now = int(time.time())

    async def asyncTearDown(self):
        await self.mp.close()
        await self.emby.close()
        await self.up.close()

    async def play(self, client, url, method="GET"):
        r = await client.request(
            method, url, allow_redirects=False, headers={"User-Agent": "Test"}
        )
        await r.read()
        return r.status

    async def probe_request(self, url=DIRECT):
        return (
            await self.mp.get(
                url, headers={"User-Agent": "Lavf/61.1.100"}, allow_redirects=False
            )
        ).status

    async def playback_info(self):
        response = await self.emby.post(
            "/emby/Items/1/PlaybackInfo?isplayback=true&mediasourceid=mediasource_1&x-emby-token=one&x-emby-device-id=web",
            json={},
        )
        self.assertEqual(response.status, 200)

    async def test_builtin_log_mode(self):
        from strmguard.logfeed import Feed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "video_serv.slog").touch()
            (root / "transcode_serv.slog").touch()
            with patch("strmguard.guard.logfeed.ROOT", root):
                cfg = Guard(self.guard.base, "key", mp=self.guard.base, log_mode=True)
            self.assertIsInstance(cfg.logs, Feed)
            self.guard.log_mode = self.guard.fast_close = True
            self.guard.logs = Feed(root)
            with patch("strmguard.guard.LOG_STATUS", "invalid"):
                self.assertEqual(await self.play(self.mp, DIRECT), 302)
                self.assertEqual(self.guard.feed.errors, 0)
                self.assertEqual(self.guard.close_status, "内置日志读取正常")
                self.db.assert_not_awaited()
            self.guard.logs.close()

    async def test_log_mode(self):
        from threading import Thread

        from ugos.logfeed import Handler, Server

        self.guard.log_mode = self.guard.fast_close = True
        server = Server(("127.0.0.1", 0), Handler)
        server.feed = Mock()
        state = {
            "version": 1,
            "at": time.time(),
            "busy": self.now,
            "opened": 0,
            "closed": 0,
        }
        server.feed.snapshot.return_value = state
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        with patch(
            "strmguard.guard.LOG_STATUS",
            f"http://127.0.0.1:{server.server_port}/v1/status",
        ):
            self.assertEqual(await self.play(self.emby, VIDEO), 429)
            self.assertEqual(
                await self.play(self.emby, "/Videos/2/stream?api_key=one"), 206
            )
            state["busy"] -= 25
            self.guard.denied.clear()
            self.assertEqual(await self.play(self.mp, DIRECT), 302)
            self.assertGreater(self.guard.active().expires - time.monotonic(), 29)
            state.update(opened=time.time() - 9, closed=time.time() - 2, at=time.time())
            self.assertEqual(await self.play(self.emby, VIDEO), 429)
            self.guard.denied.clear()
            state.update(opened=time.time() - 2, closed=time.time(), at=time.time())
            self.assertEqual(await self.play(self.emby, VIDEO), 302)
            self.assertEqual(self.guard.close_hits, 1)
            self.db.assert_not_awaited()

    async def test_log_failure_no_db_fallback(self):
        self.guard.log_mode = self.guard.fast_close = True
        with patch("strmguard.guard.LOG_STATUS", str(self.up.make_url("/"))):
            self.assertEqual(await self.play(self.emby, VIDEO), 302)
            self.assertEqual(self.guard.feed.errors, 1)
            self.db.assert_not_awaited()

    async def test_probe_then_web_retries(self):
        results = []

        async def probe():
            results.append(await self.probe_request())

        self.probe = probe
        await self.playback_info()
        self.assertEqual(results, [302])
        self.assertIsNone(self.guard.active())
        self.sessions = [
            {"DeviceId": "web", "NowPlayingItem": {"Path": "film.strm", "Id": "1"}}
        ]
        for i in range(220):
            self.assertEqual(
                await self.play(
                    self.emby,
                    VIDEO
                    + f"&X-Emby-Device-Id=web&PlaySessionId=first&StartTimeTicks={i}",
                ),
                302,
            )
        await self.playback_info()
        self.assertEqual(results, [302, 302])
        self.assertEqual(self.guard.feed.probes, 2)
        self.assertEqual(self.guard.blocked, 0)
        self.assertEqual(
            await self.play(self.emby, "/Videos/1/stream?api_key=two"), 429
        )
        self.assertEqual(await self.probe_request(), 429)

    async def test_regular_direct_during_playback_info(self):
        async def regular():
            await self.play(self.mp, DIRECT)

        self.probe = regular
        await self.playback_info()
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.assertEqual(self.guard.last_reason, "直链名额")
        self.assertEqual(self.guard.feed.probes, 0)

    async def test_probe_scope(self):
        await self.playback_info()
        self.assertEqual(await self.probe_request(), 302)
        self.assertIsNotNone(self.guard.active())
        self.guard.lease = None

        async def unrelated():
            await self.probe_request(DIRECT + "other")

        self.probe = unrelated
        await self.playback_info()
        self.assertEqual(await self.play(self.emby, VIDEO), 429)

    async def test_probe_respects_green(self):
        self.db.return_value = self.now
        results = []

        async def probe():
            results.append(await self.probe_request())

        self.probe = probe
        await self.playback_info()
        self.assertEqual(results, [429])
        self.assertEqual(self.guard.reasons["绿联近期记录"], 1)
        self.assertEqual(self.directs, 0)

    async def test_two_browser_tabs(self):
        first = VIDEO + "&PlaySessionId=first"
        self.assertEqual(await self.play(self.emby, first), 302)
        info = "/emby/Items/3/PlaybackInfo?isplayback=true&x-emby-token=one"
        self.assertEqual((await self.emby.post(info, json={})).status, 429)
        self.assertEqual(
            (await self.emby.post(info.replace("/3/", "/2/"), json={})).status, 200
        )
        self.assertEqual(
            await self.play(self.emby, VIDEO + "&PlaySessionId=second"), 429
        )
        await self.emby.post(
            "/Sessions/Playing/Stopped?api_key=one",
            json={"ItemId": 1, "PlaySessionId": "second"},
        )
        self.assertEqual(await self.play(self.emby, first), 302)
        for i in range(25):
            self.assertEqual(
                await self.play(
                    self.emby, f"/Videos/3/stream?api_key=one&PlaySessionId={i}"
                ),
                429,
            )
        self.assertLess(self.lookups, 8)
        self.assertEqual(self.db.await_count, 1)
        self.assertEqual(self.guard.active().session, "first")
        self.assertEqual(
            await self.play(self.emby, first + "&MediaSourceId=mediasource_3"), 429
        )
        self.assertEqual(
            await self.play(self.emby, first + "&MediaSourceId=mediasource_2"), 206
        )
        await self.emby.post(
            "/Sessions/Playing/Stopped?api_key=one",
            json={"ItemId": 1, "PlaySessionId": "first"},
        )
        self.assertEqual(
            await self.play(self.emby, "/Videos/3/stream?api_key=one"), 302
        )

    async def test_external_cooldown(self):
        self.sessions = [
            {"DeviceId": "web", "NowPlayingItem": {"Id": "3", "Path": "x.strm"}}
        ]
        with patch("strmguard.guard.time.time", return_value=self.now) as clock:
            for i in range(25):
                self.assertEqual(
                    await self.play(
                        self.emby, VIDEO + f"&DeviceId=web&PlaySessionId={i}"
                    ),
                    429,
                )
            self.assertEqual(
                (self.lookups, self.checks, self.db.await_count), (1, 1, 1)
            )
            self.assertEqual(self.guard.cooldown_hits, 24)
            self.sessions = []
            clock.return_value += 3.1
            self.assertEqual(await self.play(self.emby, VIDEO + "&DeviceId=web"), 302)

    async def test_same_device_other_session(self):
        self.sessions = [
            {
                "DeviceId": "web",
                "NowPlayingItem": {"Id": "1", "Path": "x.strm"},
                "PlayState": {"PlaySessionId": "old"},
            }
        ]
        self.assertEqual(
            await self.play(self.emby, VIDEO + "&DeviceId=web&PlaySessionId=new"), 429
        )
        self.assertEqual(
            await self.play(self.emby, VIDEO + "&DeviceId=web&PlaySessionId=old"), 302
        )

    async def test_confirmed_close(self):
        self.guard.fast_close = True
        self.db.return_value = (0, None)
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.guard.direct_start = self.now - 4
        self.db.return_value = (self.now - 1, "/test.strm")
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "test.log"
            with patch("strmguard.close_event.LOG", str(log)):
                log.write_bytes(events(self.now - 1))
                self.assertEqual(await self.play(self.emby, VIDEO), 302)
                self.assertEqual(self.guard.close_hits, 1)
                self.assertEqual(await self.play(self.mp, DIRECT), 429)

    async def test_close_fallback(self):
        self.guard.fast_close = True
        self.db.return_value = (self.now - 1, "/test.strm")
        with patch("strmguard.close_event.confirmed", side_effect=PermissionError):
            self.assertEqual(await self.play(self.emby, VIDEO), 429)
            self.assertIn("日志不可用", self.guard.close_status)
        self.db.return_value = (self.now - 1, None)
        self.assertEqual(await self.play(self.emby, VIDEO + "other"), 429)
        self.assertEqual(self.guard.close_hits, 0)

    async def test_close_after_local_expiry(self):
        self.guard.fast_close = True
        self.db.return_value = (self.now - 1, "/test.strm")
        with patch("strmguard.close_event.confirmed", return_value=True):
            self.assertEqual(await self.play(self.mp, DIRECT), 302)
            self.assertEqual(self.guard.close_hits, 1)

    async def test_close_rechecks_before_playback_info(self):
        self.guard.fast_close = True
        self.db.return_value = (0, None)
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.db.return_value = (self.now - 1, "/test.strm")
        with patch("strmguard.close_event.confirmed", return_value=True):
            await self.playback_info()
            self.assertIsNone(self.guard.active())
            self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_close_db_error_keeps_direct(self):
        self.guard.fast_close = True
        self.db.return_value = (0, None)
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.db.side_effect = TimeoutError
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.assertIsNotNone(self.guard.active())
        self.assertEqual(self.guard.feed.errors, 1)

    async def test_close_disabled(self):
        self.db.return_value = self.now - 1
        with patch("strmguard.close_event.confirmed") as reader:
            self.assertEqual(await self.play(self.emby, VIDEO), 429)
            reader.assert_not_called()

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
        self.db.return_value = self.now - 5
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        with patch("time.time", return_value=self.now + 121):
            self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_short_green_handoff(self):
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertAlmostEqual(
            self.guard.active().expires - time.monotonic(), 20, delta=1
        )
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.guard.lease.expires = 0
        self.db.return_value = self.now
        with patch("time.time", return_value=self.now + 19) as clock:
            self.assertEqual(await self.play(self.emby, VIDEO), 429)
            self.assertEqual(self.guard.last_reason, "绿联近期记录")
            clock.return_value += 1
            self.assertEqual(await self.play(self.emby, VIDEO), 302)
        self.assertAlmostEqual(
            self.guard.active().expires - time.monotonic(), 120, delta=1
        )

    async def test_green_still_playing(self):
        with patch("time.time", return_value=self.now) as clock:
            for elapsed in (0, 25, 55, 130):
                clock.return_value = self.now + elapsed
                self.db.return_value = clock.return_value - 5
                self.assertEqual(await self.play(self.emby, VIDEO), 429)
            clock.return_value += 30
            self.assertEqual(await self.play(self.emby, VIDEO), 302)

    async def test_custom_green_timeout(self):
        self.guard.ugos_timeout = 45
        self.db.return_value = self.now - 30
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        with patch("time.time", return_value=self.now + 16):
            self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertAlmostEqual(
            self.guard.active().expires - time.monotonic(), 45, delta=1
        )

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

    async def test_no_idle_or_local_checks(self):
        self.assertEqual(await self.play(self.emby, "/Videos/2/stream"), 206)
        self.assertEqual(await self.play(self.mp, "/"), 200)
        self.assertEqual(self.checks, 0)
        self.db.assert_not_awaited()
        self.assertEqual(await self.play(self.emby, VIDEO), 302)
        self.assertEqual(await self.play(self.emby, VIDEO), 302)
        self.assertEqual(self.checks, 1)
        self.db.assert_awaited_once()
        self.assertEqual(await self.play(self.mp, DIRECT), 429)
        self.assertEqual(self.checks, 1)
        self.assertEqual(self.db.await_count, 1)

    async def test_both_unavailable(self):
        self.sessions = None
        self.db.side_effect = TimeoutError
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertEqual(self.guard.feed.errors, 1)
        self.assertEqual(await self.play(self.emby, VIDEO), 429)

    async def test_emby_fault_allows(self):
        self.sessions = None
        self.assertEqual(await self.play(self.emby, VIDEO), 302)
        self.assertIn("Emby", self.guard.feed.status)

    async def test_db_fault_allows(self):
        self.db.side_effect = ConnectionRefusedError
        self.assertEqual(await self.play(self.mp, DIRECT), 302)
        self.assertIn("绿联", self.guard.feed.status)

    async def test_emby_active_despite_db_error(self):
        self.db.side_effect = OSError
        self.sessions = [
            {},
            {"NowPlayingItem": {"Path": "film.mkv", "Id": "2"}},
            {"NowPlayingItem": {"Id": "1"}},
        ]
        self.assertEqual(await self.play(self.mp, DIRECT), 429)

    async def test_green_active_despite_emby_error(self):
        self.db.return_value = self.now - 5
        self.sessions = None
        self.assertEqual(await self.play(self.emby, VIDEO), 429)

    async def test_pause_and_stale(self):
        self.sessions = [
            {
                "NowPlayingItem": {"Path": "a.strm"},
                "LastActivityDate": "2026-01-01T00:00:00Z",
                "PlayState": {"IsPaused": True},
            }
        ]
        with patch("time.time", return_value=1767225600 + 180):
            self.assertEqual(await self.play(self.mp, DIRECT), 429)
        with patch("time.time", return_value=1767225600 + 301):
            self.assertEqual(await self.play(self.mp, DIRECT), 302)

    async def test_same_play_id(self):
        self.sessions = [
            {
                "NowPlayingItem": {"Path": "a.strm"},
                "PlayState": {"PlaySessionId": "same"},
            }
        ]
        self.assertEqual(await self.play(self.emby, VIDEO + "&PlaySessionId=same"), 302)

    async def test_existing_activity_on_restart(self):
        self.db.return_value = self.now
        self.assertEqual(await self.play(self.emby, VIDEO), 429)
        self.assertEqual(await self.play(self.mp, DIRECT), 429)


class ServiceTest(unittest.TestCase):
    def test_green_configuration(self):
        args = ("http://127.0.0.1:9000", "test")
        mp = "http://127.0.0.1:23000"
        with self.assertRaises(ValueError):
            Guard(*args, mp=mp, ugos_timeout=9)
        guard = Guard(*args, timeout=90, pause=240, mp=mp, ugos_timeout=10)
        self.assertEqual(
            (guard.timeout, guard.pause, guard.ugos_timeout), (90, 240, 10)
        )

    def test_gateway_startup(self):
        plugin = STRMGuard()
        self.assertFalse(plugin.get_form()[1]["shared"])
        self.assertFalse(plugin.get_form()[1]["fast_close"])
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
            self.assertIn("等待首次", plugin.get_page()[0]["text"])
            self.assertIn("绿联与直链释放时间 20 秒", plugin.get_page()[0]["text"])
            self.assertEqual(plugin.get_form()[1]["ugos_timeout"], "20")
            self.assertEqual(
                json.loads((ROOT / "package.v2.json").read_text())["STRMGuard"][
                    "version"
                ],
                plugin.plugin_version,
            )
        finally:
            plugin.stop_service()


class ReaderTest(unittest.IsolatedAsyncioTestCase):
    async def test_reader(self):
        conn = AsyncMock()
        conn.fetchval.return_value = 0
        driver = Mock(connect=AsyncMock(return_value=conn))
        with patch.dict(sys.modules, {"asyncpg": driver}):
            self.assertEqual(await last_ugos_play("reader"), 0)
            args = driver.connect.call_args.kwargs
            self.assertEqual(
                args["server_settings"]["default_transaction_read_only"], "on"
            )
            self.assertEqual(args["user"], "reader")
            self.assertIn("ILIKE '%.strm'", conn.fetchval.call_args.args[0])
            conn.close.assert_awaited_once()
            conn.fetchval.return_value = 9999999999999
            with self.assertRaises(ValueError):
                await last_ugos_play("reader")
            self.assertEqual(conn.close.await_count, 2)
