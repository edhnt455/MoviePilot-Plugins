import asyncio
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

if __package__:
    from . import host
else:
    import host

from strmguard import Guard, variety

PAIR = ("41936", "41922", 5, 19)
PAIRS = {key: PAIR for key in PAIR[:2]}


def source(item):
    return {
        "Id": f"mediasource_{item}",
        "Protocol": "File" if item == "41922" else "Http",
        "Name": "第 19 集",
        "Path": f"unchanged-{item}",
    }


def episode(item):
    return {
        "Id": item,
        "ServerId": "server",
        "Type": "Episode",
        "ParentIndexNumber": 5,
        "IndexNumber": 19,
        "MediaSources": [source(item)],
    }


class PresentationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertTrue(host.MANIFEST.is_file())
        self.checks = 0
        self.body = None

        async def handler(request):
            if request.path.endswith("/Public"):
                self.checks += 1
                await asyncio.sleep(0.01)
                return web.json_response({"Id": "server"})
            if request.path.endswith("/PlaybackInfo"):
                if request.method == "POST":
                    self.body = await request.json()
                return web.json_response(
                    {
                        "PlaySessionId": "unchanged",
                        "MediaSources": [source("41922"), source("41936")],
                    },
                    headers={"ETag": "old"},
                )
            if request.path.endswith("/Latest"):
                return web.Response(body=b"invalid", content_type="application/json")
            return web.json_response(
                {"Items": [episode("41922"), episode("41936")], "TotalRecordCount": 2}
            )

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        self.up = TestServer(app)
        await self.up.start_server()
        self.addAsyncCleanup(self.up.close)
        self.guard = Guard(str(self.up.make_url("/")), "lookup")
        self.client = TestClient(TestServer(self.guard.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.peer = self.enterContext(
            patch.object(variety, "snapshot", return_value=("server", PAIRS))
        )

    async def test_list_and_playback_concurrently(self):
        listing, playback = await asyncio.gather(
            self.client.get("/emby/Shows/41920/Episodes?Season=5"),
            self.client.get("/Items/41922/PlaybackInfo"),
        )
        self.assertEqual(self.checks, 1)
        data = await listing.json()
        self.assertEqual(data["TotalRecordCount"], 1)
        self.assertEqual([x["Id"] for x in data["Items"]], ["41936"])
        result = await playback.json()
        self.assertNotIn("ETag", playback.headers)
        self.assertEqual(result["PlaySessionId"], "unchanged")
        for item in (data["Items"][0], result):
            sources = item["MediaSources"]
            self.assertEqual([s["Name"] for s in sources], ["☁️ 115云端", "💾 本地"])
            self.assertEqual(
                [s["Path"] for s in sources], ["unchanged-41936", "unchanged-41922"]
            )
        self.assertEqual(self.guard.presentation.modified, 2)
        self.assertIsNone(self.guard.active())

    async def test_explicit_local(self):
        path = "/emby/Items/41936/PlaybackInfo"
        payload = {"MediaSourceId": "mediasource_41922", "DeviceProfile": {}}
        for reply in (
            await self.client.get(path + "?MediaSourceId=41922"),
            await self.client.post(path, json=payload),
        ):
            data = await reply.json()
            self.assertEqual(data["MediaSources"][0]["Name"], "💾 本地")
        self.assertEqual(self.body, payload)

    async def test_wrong_server_and_disabled(self):
        for settings in (None, ("another", PAIRS)):
            self.peer.return_value = settings
            response = await self.client.get("/emby/Users/user/Items")
            self.assertEqual(len((await response.json())["Items"]), 2)
        self.assertEqual(self.guard.presentation.modified, 0)

    async def test_malformed_and_oversized(self):
        response = await self.client.get("/Users/user/Items/Latest")
        self.assertEqual(await response.read(), b"invalid")
        with patch.object(variety, "MAX_JSON", 4):
            response = await self.client.get("/Items/41936/PlaybackInfo")
            self.assertEqual(
                (await response.json())["MediaSources"][0]["Name"], "第 19 集"
            )

    def test_only_returned_sources_and_exact_episodes(self):
        for wrong in (
            {"IndexNumber": 18},
            {"ServerId": "other"},
            {"Type": "Movie"},
            {"Id": "99"},
        ):
            items = [episode("41922"), {**episode("41936"), **wrong}]
            variety.transform(items, "server", PAIRS)
            self.assertEqual(len(items), 2)
        data = {"MediaSources": [source("41922")]}
        variety.transform(data, "server", PAIRS, "41922")
        self.assertEqual([s["Name"] for s in data["MediaSources"]], ["💾 本地"])
        data = {"MediaSources": [source("41922"), source("999")]}
        self.assertFalse(variety.transform(data, "server", PAIRS, "41922"))
        self.assertEqual(data["MediaSources"][0]["Name"], "第 19 集")
