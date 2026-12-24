"""Run directly with httpx and watchdog installed."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from test_plugin import plugin


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        assert self.headers["X-Emby-Token"] == "test"
        if url.path == "/emby/Items":
            params = parse_qs(url.query)
            assert params["ParentId"] == ["33"]
            kind = params["IncludeItemTypes"][0]
            if kind == "Series":
                items = [{"Type": kind, "Id": "3", "ProviderIds": {"Tmdb": "42"}}]
            else:
                items = [
                    {
                        "Type": kind,
                        "Id": str(i),
                        "Path": str(p),
                        "SeriesId": "3",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 2,
                    }
                    for i, p in enumerate(paths, 1)
                ]
            data = {"Items": items, "TotalRecordCount": len(items)}
        else:
            assert url.path.endswith("/PlaybackInfo")
            key = url.path.split("/")[3]
            data = {"MediaSources": sources[key]}
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        assert self.path == "/emby/Videos/MergeVersions?Ids=2%2C1"
        sources["2"].extend(sources["1"])
        self.send_response(204)
        self.end_headers()


if __name__ == "__main__":
    sources = {
        "1": [{"Id": "1", "Protocol": "File"}],
        "2": [{"Id": "2", "Protocol": "Http"}],
    }
    with (
        TemporaryDirectory() as temp,
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
    ):
        root = Path(temp).resolve()
        paths = [root / "show.mkv", root / "show.strm"]
        Thread(target=server.serve_forever, daemon=True).start()
        api = plugin.Emby(
            SimpleNamespace(
                _host=f"http://127.0.0.1:{server.server_port}/", _apikey="test"
            )
        )
        found = Event()
        observer = plugin.watch(
            root, lambda p: found.set() if Path(p) == paths[1] else None
        )
        try:
            paths[0].touch()
            paths[1].write_text("test")
            assert found.wait(5), "missing STRM event"
            index, shows = api.index("33", lambda: False)
            status = plugin.inspect_pair(
                api, [[p] for p in paths], index, shows, True, {}, lambda: False
            )
            assert "双源已关联" in status, status
            print(status)
        finally:
            api.client.close()
            observer.stop()
            observer.join()
            server.shutdown()
