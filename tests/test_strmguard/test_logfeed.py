import datetime
import json
import tempfile
import time
import unittest
from pathlib import Path

if __package__:
    from .host import MANIFEST as _manifest
else:
    from host import MANIFEST as _manifest

from strmguard.logfeed import Feed


class FeedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.v = self.root / "video_serv.slog"
        self.t = self.root / "transcode_serv.slog"
        self.v.touch()
        self.t.touch()
        self.now = int(time.time()) - 2
        self.feed = Feed(self.root)
        self.addCleanup(self.close)

    def close(self):
        for r in self.feed.readers:
            if r.stream:
                r.stream.close()

    def video(self, body, offset=0):
        date = datetime.datetime.fromtimestamp(self.now + offset)
        with self.v.open("a") as f:
            print(
                "video_serv INFO",
                date,
                json.dumps({"body": body, "request_id": "r"}),
                file=f,
            )

    def path(self, path, key):
        self.video({"paths": [path]}, -50)
        self.video(
            {"PathPermissionResult": {"first": {"path": {"path_hash": key}}}}, -50
        )

    def beat(self, key, offset=0):
        self.video(
            {
                "recently_played": {
                    "current_play_time": 42,
                    "recently_played_file_path": {"path_hash": key},
                }
            },
            offset,
        )

    def test_rotation_partial_restart(self):
        self.path("/private.strm", "x")
        self.path("/movie.mkv", "y")
        self.beat("y")
        self.beat("unknown")
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        self.v.rename(str(self.v) + ".1")
        self.beat("x")
        self.v.write_bytes(self.v.read_bytes().rstrip())
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        with self.v.open("a") as f:
            f.write("\n")
        self.assertEqual(self.feed.snapshot()["busy"], self.now)
        self.close()
        self.feed = Feed(self.root)
        self.assertEqual(self.feed.snapshot()["busy"], self.now)

    def test_cross_second(self):
        self.path("/sample.strm", "x")
        self.beat("x", -1)
        task = "a" * 32

        def event(start, end):
            return f"warpGetInfoV2 call warpGetInfo start for </sample.strm>, timestamp:{start}789, taskID:{task}, srcType:2\nwarpCloseV2 timestamp:{end}013, taskId:{task}, srcType:2\nTranscodeDestroy end taskId:{task}, cost:1(ms)\n"

        self.t.write_text(event(self.now - 20, self.now))
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        self.beat("x", -2)
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        self.beat("x", -3)
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        self.beat("x", 1)
        self.assertEqual(self.feed.snapshot()["busy"], self.now + 1)
        self.feed.close()

    def test_long_pause_exit_and_reopen(self):
        self.path("/sample.strm", "x")
        self.beat("x", -900)
        task = "x" * 32
        start = f"warpGetInfoV2 call warpGetInfo start for </sample.strm>, timestamp:{self.now - 1000}000, taskID:{task}, srcType:2\n"
        end = f"warpCloseV2 timestamp:{self.now}100, taskId:{task}, srcType:2\nTranscodeDestroy end taskId:{task}, cost:4(ms)\n"
        self.t.write_text(start)
        self.assertEqual(self.feed.snapshot()["busy"], self.now - 900)
        with self.t.open("a") as f:
            f.write(end)
        data = self.feed.snapshot(self.now - 999)
        self.assertEqual(data["busy"], 0)
        self.assertEqual(int(data["closed"]), self.now)
        with self.t.open("a") as f:
            f.write(start.replace(str(self.now - 1000), str(self.now + 1)))
        self.assertEqual(self.feed.snapshot(self.now + 1)["closed"], 0)
        self.assertEqual(self.feed.snapshot()["busy"], 0)

    def test_repeated_info_same_task_and_no_heartbeat(self):
        task = "c" * 32
        lines = [
            f"warpGetInfoV2 call warpGetInfo start for </sample.strm>, timestamp:{self.now - d}000, taskID:{task}, srcType:2\n"
            for d in (40, 25, 10)
        ]
        self.t.write_text("".join(lines))
        self.assertEqual(self.feed.snapshot()["busy"], 0)
        self.assertEqual(self.feed.snapshot(self.now - 9)["closed"], 0)
        with self.t.open("a") as f:
            f.write(
                f"warpCloseV2 timestamp:{self.now}100, taskId:{task}, srcType:2\nTranscodeDestroy end taskId:{task}, cost:4(ms)\n"
            )
        for delay in (39, 24, 9):
            self.assertEqual(
                int(self.feed.snapshot(self.now - delay)["closed"]), self.now
            )
        self.assertEqual(self.feed.snapshot(self.now + 1)["closed"], 0)

    def test_confirm_and_other_stream(self):
        self.path("/private.strm", "x")
        self.beat("x")
        task = "a" * 32
        self.t.write_text(
            f"warpGetInfoV2 call warpGetInfo start for </private.strm>, timestamp:{self.now - 40}123, taskID:{task}, srcType:2\nwarpCloseV2 timestamp:{self.now}123, taskId:{task}, srcType:2\n"
        )
        self.assertEqual(self.feed.snapshot()["busy"], self.now)
        self.t.rename(str(self.t) + ".1")
        self.t.write_text(f"TranscodeDestroy end taskId:{task}, cost:1(ms)\n")
        status = self.feed.snapshot()
        self.assertEqual(status["busy"], 0)
        self.assertEqual(int(status["closed"]), self.now)
        self.assertNotIn("private", json.dumps(status))
        self.path("/second.STRM", "y")
        self.beat("y", -4)
        self.assertEqual(self.feed.snapshot()["busy"], self.now - 4)
        self.beat("x", 1)
        self.assertEqual(self.feed.snapshot()["busy"], self.now + 1)
