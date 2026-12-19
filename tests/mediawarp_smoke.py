import asyncio
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2"))
sys.modules["app.plugins"] = Mock(_PluginBase=object)
sys.modules["app.log"] = Mock()
from strmguard import Guard


async def run():
    async def emby(req):
        print(req.path)
        if req.path.lower().endswith("/items"):
            id = req.query.get("Ids") or req.query["ids"]
            return web.json_response(
                {
                    "Items": [
                        {
                            "Id": id,
                            "Path": "/cloud/film.strm"
                            if id == "1"
                            else "/local/film.mkv",
                            "MediaSources": [
                                {
                                    "Id": "mediasource_" + id,
                                    "Protocol": "Http",
                                    "Path": "http://127.0.0.1:9876/mock",
                                }
                            ],
                        }
                    ]
                }
            )
        if req.path.endswith("Stopped"):
            return web.Response(status=204)
        return web.Response(body=b"abc", status=206)

    app = web.Application()
    app.router.add_route("*", "/{p:.*}", emby)
    server = TestServer(app)
    await server.start_server()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    temp = tempfile.TemporaryDirectory()
    config = Path(temp.name) / "test.yaml"
    config.write_text(f"""Port: {port}
MediaServer:
  Type: Emby
  ADDR: {str(server.make_url("/")).rstrip("/")}
  AUTH: lookup
HTTPStrm:
  Enable: true
  FinalURL: false
  PrefixList: ['/cloud/']
""")
    proc = await asyncio.create_subprocess_exec(
        str(Path(sys.argv[1]).resolve()),
        "-config",
        str(config),
        cwd=temp.name,
        stdout=asyncio.subprocess.DEVNULL,
    )
    await asyncio.sleep(1)
    client = TestClient(TestServer(Guard(f"http://127.0.0.1:{port}", "lookup").app))
    await client.start_server()
    try:

        async def play(id, user):
            r = await client.get(
                f"/emby/Videos/{id}/stream?MediaSourceId=mediasource_{id}&api_key={user}",
                allow_redirects=False,
            )
            print(r.status, r.headers.get("Location"), (await r.read())[:65])
            return r.status

        assert await play(1, "a") == 302
        assert await play(1, "b") == 429
        assert await play(2, "b") == 206
        r = await client.post(
            "/emby/Sessions/Playing/Stopped?api_key=a", json={"ItemId": "1"}
        )
        assert r.status == 204
        assert await play(1, "b") == 302
    finally:
        await client.close()
        await server.close()
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        temp.cleanup()


asyncio.run(run())
