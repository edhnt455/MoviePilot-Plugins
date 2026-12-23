import asyncio
import io
import socket
import sys
import tempfile
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins.v2"))
sys.modules["app.plugins"] = Mock(_PluginBase=object)
sys.modules["app.log"] = Mock()
from strmguard import Guard


@patch("strmguard.guard.Guard.green_status", return_value=0)
async def run(logs):
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    gateway_port = free_port()
    endpoint = f"http://127.0.0.1:{gateway_port}/api/v1/plugin/P115StrmHelper/redirect_url?pickcode=abc"
    probes = []

    async def emby(req):
        print(req.path)
        if req.path.lower().endswith("/playbackinfo"):
            child = await asyncio.create_subprocess_exec(
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                endpoint,
                stdout=asyncio.subprocess.DEVNULL,
            )
            assert await asyncio.wait_for(child.wait(), 8) == 0
            return web.json_response({"MediaSources": []})
        if req.path == "/mock-cdn":
            buf = io.BytesIO()
            with wave.open(buf, "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", ""))
                audio.writeframes(bytes(16000))
            return web.Response(body=buf.getvalue(), content_type="audio/wav")
        if req.path.lower().endswith("/sessions"):
            return web.json_response([])
        if req.path.endswith("/redirect_url"):
            probes.append(req.method)
            return web.Response(
                status=302, headers={"Location": str(server.make_url("/mock-cdn"))}
            )
        if req.path.lower().endswith("/items"):
            id = req.query.get("Ids") or req.query["ids"]
            return web.json_response(
                {
                    "Items": [
                        {
                            "Id": id,
                            "Path": "/cloud/film.strm"
                            if id in ("1", "3")
                            else "/local/film.mkv",
                            "MediaSources": [
                                {
                                    "Id": "mediasource_" + id,
                                    "Protocol": "Http",
                                    "Path": endpoint,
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
  FinalURL: true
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
    guard = Guard(
        f"http://127.0.0.1:{port}", "lookup", mp=str(server.make_url("/")).rstrip("/")
    )
    client = TestClient(TestServer(guard.app))
    gateway = TestServer(guard.gateway, port=gateway_port)
    await gateway.start_server()

    await client.start_server()
    try:

        async def play(id, user):
            r = await client.get(
                f"/emby/Videos/{id}/stream?MediaSourceId=mediasource_{id}&api_key={user}",
                allow_redirects=False,
            )
            if r.status == 302:
                assert r.headers["Location"].endswith("/mock-cdn"), (
                    "MediaWarp fell back to unresolved MP link"
                )
            print(r.status, r.headers.get("Location"), (await r.read())[:65])
            return r.status

        info = await client.post(
            "/emby/Items/1/PlaybackInfo?isplayback=true&mediasourceid=mediasource_1&x-emby-token=a",
            json={},
        )
        assert info.status == 200
        assert guard.feed.probes == 1 and guard.active() is None, probes
        assert await play(1, "a") == 302
        assert await play(3, "a") == 429
        assert await play(1, "b") == 429
        assert await play(2, "b") == 206
        r = await client.post(
            "/emby/Sessions/Playing/Stopped?api_key=a", json={"ItemId": "1"}
        )
        assert r.status == 204
        assert await play(1, "b") == 302
        assert guard.feed.errors == 0 and logs.await_count == 3, (
            guard.feed.status,
            logs.await_count,
        )
        assert probes == ["GET", "HEAD", "HEAD"], probes
    finally:
        await gateway.close()
        await client.close()
        await server.close()
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()
        temp.cleanup()


asyncio.run(run())
