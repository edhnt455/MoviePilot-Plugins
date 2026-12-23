"""Local UGOS playback timestamps. No database, persistent state or request logging."""

import datetime
import json
import os
import re
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path("/var/ugreen/log")
OPEN = re.compile(
    r"warpGetInfoV2 call warpGetInfo start for <(.+?)>, timestamp:(\d{13}), taskID:([\w-]{32}), srcType:2\b"
)
CLOSE = re.compile(r"warpCloseV2 timestamp:(\d{13}), taskId:([\w-]{32}), srcType:2\b")
DONE = re.compile(r"TranscodeDestroy end taskId:([\w-]{32}), cost:")
DATE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")


class Reader:
    def __init__(self, path, consume):
        self.path, self.consume = path, consume
        self.stream = None

    def drain(self, f):
        if os.fstat(f.fileno()).st_size < f.tell():
            f.seek(0)
        while True:
            line = f.readline(1024 * 1024)
            if not line.endswith(b"\n"):
                if len(line) == 1024 * 1024:
                    raise ValueError("oversize line")
                f.seek(-len(line), 1)
                return
            self.consume(line.decode(errors="replace"))

    def update(self):
        if self.stream is None:
            previous = Path(str(self.path) + ".1")
            if previous.exists():
                with previous.open("rb") as f:
                    self.drain(f)
            self.stream = self.path.open("rb")
        self.drain(self.stream)
        if not os.path.samestat(self.path.stat(), os.fstat(self.stream.fileno())):
            # Drain the old inode before following the replacement.
            self.drain(self.stream)
            previous = Path(str(self.path) + ".1")
            if previous.exists() and not os.path.samestat(
                previous.stat(), os.fstat(self.stream.fileno())
            ):
                with previous.open("rb") as f:
                    self.drain(f)
            new = self.path.open("rb")
            self.stream.close()
            self.stream = new
            self.drain(new)


class Feed:
    def __init__(self, root=ROOT):
        self.requests = {}
        self.paths = {}
        self.beats = {}
        self.tasks = {}
        self.readers = [
            Reader(root / "video_serv.slog", self.video),
            Reader(root / "transcode_serv.slog", self.transcode),
        ]

    def video(self, line):
        if not any(
            k in line
            for k in (
                '"paths"',
                '"PathPermissionResult"',
                '"recently_played_file_path"',
            )
        ):
            return
        try:
            obj = json.loads(line[line.index("{") :])
            body, rid = obj["body"], obj["request_id"]
            stamp = int(
                datetime.datetime.fromisoformat(DATE.search(line)[0]).timestamp()
            )
            if "paths" in body and rid:
                self.requests[rid] = (stamp, body["paths"][0])
            elif "PathPermissionResult" in body and rid in self.requests:
                start, path = self.requests.pop(rid)
                key = body["PathPermissionResult"]["first"]["path"]["path_hash"]
                if key and 0 <= stamp - start <= 30 and isinstance(path, str):
                    self.paths[key] = (stamp, path)
            elif "recently_played" in body:
                play = body["recently_played"]
                key = play["recently_played_file_path"]["path_hash"]
                if key in self.paths and "current_play_time" in play:
                    _, path = self.paths[key]
                    if path.lower().endswith(".strm"):
                        self.beats[path] = (stamp,)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return

    def transcode(self, line):
        if m := OPEN.search(line):
            self.tasks[m[3]] = (int(m[2]) / 1000, m[1], 0, False)
        elif m := CLOSE.search(line):
            if m[2] in self.tasks:
                start, path, _, _ = self.tasks[m[2]]
                if int(m[1]) / 1000 > start:
                    self.tasks[m[2]] = (start, path, int(m[1]) / 1000, False)
        elif (m := DONE.search(line)) and m[1] in self.tasks:
            start, path, end, _ = self.tasks[m[1]]
            if end:
                self.tasks[m[1]] = (start, path, end, True)

    def snapshot(self):
        for reader in self.readers:
            reader.update()
        now = time.time()
        for mapping, age in [
            (self.requests, 60),
            (self.paths, 86400),
            (self.tasks, 86400),
            (self.beats, 86400),
        ]:
            for key, row in list(mapping.items()):
                if not now - age <= row[0] <= now + 3:
                    del mapping[key]
        busy = closed = opened = 0
        for path, (stamp,) in self.beats.items():
            matches = [
                row
                for row in self.tasks.values()
                if row[1] == path and row[0] <= min(now, stamp + 0.999)
            ]
            if matches:
                start, _, end, done = max(matches)
                if (
                    done
                    and end <= now
                    and int(end) == stamp
                    and not any(
                        not other[3] and start - 30 <= other[0] <= end
                        for other in matches
                    )
                ):
                    if end > closed:
                        opened, closed = start, end
                    continue
            busy = max(busy, stamp)
        return {
            "version": 1,
            "at": now,
            "busy": busy,
            "opened": opened,
            "closed": closed,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != "/v1/status":
            return self.send_error(404)
        try:
            payload = json.dumps(self.server.feed.snapshot()).encode()
        except (OSError, ValueError):
            return self.send_error(503)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Server(HTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(1)
        return sock, addr


if __name__ == "__main__":
    with Server(("127.0.0.1", 19092), Handler) as server:
        server.feed = Feed()
        server.feed.snapshot()
        server.serve_forever()
