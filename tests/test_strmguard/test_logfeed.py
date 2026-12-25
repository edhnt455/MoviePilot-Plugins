import datetime
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .host import MANIFEST as _manifest
else:
    from host import MANIFEST as _manifest  # noqa: F401

from strmguard import STRMGuard
from strmguard.history import LIMIT, History, Record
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

    def test_history_uid_and_retention(self):
        history = History(self.root, True, self.root)
        self.addCleanup(history.close)
        history.since = self.now
        self.path("/private/片名 S01E02.strm", "a")
        self.path("/private/local.mp4", "b")
        self.beat("b")
        self.beat("a", -1)
        history.tick()
        self.assertFalse(history.rows)
        for index, uid in enumerate([1000, 1000, 1006]):
            self.video(
                {
                    "Role": {"uid": uid, "username": "hidden"},
                    "recently_played": {
                        "current_play_time": index,
                        "recently_played_file_path": {"path_hash": "a"},
                    },
                },
                index,
            )
        history.tick()
        self.assertEqual(len(history.rows), 2)
        self.assertEqual(history.rows[1].last, self.now + 1)
        self.assertNotIn("private", history.path.read_text())
        self.assertNotIn("hidden", history.path.read_text())
        plugin = STRMGuard()
        plugin.get_data_path = lambda: self.root
        plugin.init_plugin({"aliases": "1000=小明"})
        page = str(plugin.get_page())
        for part in ("绿联云", "小明", "片名 S01E02", "UID 1006"):
            self.assertIn(part, page)
        plugin.init_plugin({"history": False})
        self.assertNotIn("片名", str(plugin.get_page()))
        for i in range(LIMIT + 1):
            history.update(
                Record("Emby", "viewer", str(i), self.now, self.now), self.now
            )
        history.update(Record("Emby", "viewer", "expired", 1, 1), 1)
        history.flush()
        self.assertLessEqual(len(history.rows), LIMIT)
        self.assertNotIn("expired", history.path.read_text())

    def playback_history(self):
        history = History(self.root, True, self.root)
        self.addCleanup(history.close)
        history.since = self.now - 1000
        self.path("/sample.strm", "x")
        return history

    def task_log(self, start, end, task="a"):
        code = task * 32
        return (
            f"warpGetInfoV2 call warpGetInfo start for </sample.strm>, timestamp:{self.now + start}789, taskID:{code}, srcType:2\n"
            f"warpCloseV2 timestamp:{self.now + end}013, taskId:{code}, srcType:2\n"
            f"TranscodeDestroy end taskId:{code}, cost:1(ms)\n"
        )

    def test_history_waits_for_destroy_after_pause(self):
        history = self.playback_history()
        self.beat("x", -900)
        lines = self.task_log(-910, 0).splitlines(True)
        self.t.write_text("".join(lines[:2]))
        history.tick()
        self.assertIn("上报超时", str(history.page({})))
        self.assertFalse(history.rows[0].stopped)
        with self.t.open("a") as f:
            f.write(lines[2])
        history.tick()
        self.assertIn("停止", str(history.page({})))
        row = History(self.root).rows[0]
        self.assertTrue(row.stopped)
        self.assertEqual(row.last, self.now)
        self.assertEqual(row.start, self.now - 900)

    def test_history_replay_in_same_scan(self):
        history = self.playback_history()
        self.beat("x", -12)
        self.beat("x", -2)
        self.t.write_text(self.task_log(-15, -10) + self.task_log(-5, 0, "b"))
        history.tick()
        self.assertEqual(
            [(r.stopped, r.last) for r in history.rows],
            [(True, self.now), (True, self.now - 10)],
        )

    def test_history_ambiguous_exit(self):
        history = self.playback_history()
        self.beat("x", -2)
        self.t.write_text(self.task_log(-10, -1) + self.task_log(-5, 0, "b"))
        history.tick()
        self.assertFalse(history.rows[0].stopped)

    def test_history_conflicting_accounts_after_restart(self):
        history = self.playback_history()
        for uid in (1000, 1006):
            self.video(
                {
                    "Role": {"uid": uid},
                    "recently_played": {
                        "current_play_time": 42,
                        "recently_played_file_path": {"path_hash": "x"},
                    },
                },
                -5,
            )
        history.tick()
        history.close()
        self.t.write_text(self.task_log(-10, 0))
        recovered = History(self.root, True, self.root)
        self.addCleanup(recovered.close)
        recovered.tick()
        self.assertEqual(len(recovered.rows), 2)
        self.assertFalse(any(row.stopped for row in recovered.rows))

    def test_history_recover_existing_exit(self):
        history = self.playback_history()
        self.beat("x", -11)
        self.t.unlink()
        history.tick()
        self.assertTrue(history.transcode_error)
        self.assertEqual(len(history.rows), 1)
        history.close()
        self.t.write_text(self.task_log(-15, 0))
        recovered = History(self.root, True, self.root)
        self.addCleanup(recovered.close)
        recovered.tick()
        self.assertEqual(len(recovered.rows), 1)
        self.assertTrue(recovered.rows[0].stopped)
        self.assertEqual(recovered.rows[0].last, self.now)

    @patch("strmguard.history.logger")
    def test_recent_three_and_playback_log(self, log):
        history = History(self.root, aliases={"1000": "kk"})
        for index in (1, 4, 3, 2):
            row = Record(
                "绿联云" if index == 4 else "Emby",
                "UID 1000" if index == 4 else "小明",
                f"影片{index}",
                self.now - 10,
                self.now - index,
            )
            history.update(row, row.last)
        history.tick()
        self.assertEqual(log.info.call_count, 4)
        self.assertIn("绿联云 · kk", log.info.call_args_list[0].args[0])
        self.assertIn("STRM 播放记录", log.info.call_args.args[0])
        cards = [entry for entry in history.page({}) if entry["component"] == "VCard"]
        self.assertEqual(
            [card["content"][0]["text"] for card in cards], ["影片1", "影片2", "影片3"]
        )
        history.update(row, self.now)
        history.flush()
        self.assertEqual(log.info.call_count, 4)
        history.update(row, self.now, stopped=True)
        history.flush()
        self.assertEqual(log.info.call_count, 5)
        self.assertIn("停止", log.info.call_args.args[0])
        History(self.root).tick()
        self.assertEqual(log.info.call_count, 5)

    @patch("strmguard.history.logger")
    def test_log_existing_once(self, log):
        path = self.root / "playback.json"
        path.write_text(
            json.dumps(
                [
                    {
                        "platform": "Emby",
                        "user": "未知用户",
                        "media": "旧片",
                        "start": self.now,
                        "last": self.now,
                    }
                ]
            )
        )
        History(self.root).tick()
        history = History(self.root)
        history.tick()
        log.info.assert_called_once()
        self.assertIn("旧片", log.info.call_args.args[0])
        history.update(history.rows[0], self.now, user="小明")
        history.flush()
        self.assertIn("小明", log.info.call_args.args[0])
        self.assertEqual(log.info.call_count, 2)

    def test_history_failure_isolation(self):
        history = History(self.root, True, self.root)
        self.addCleanup(history.close)
        self.v.unlink()
        history.update(Record("Emby", "viewer", "movie", self.now, self.now), self.now)
        history.tick()
        self.assertTrue(history.log_error)
        self.assertEqual(History(self.root).rows[0].media, "movie")
        history.path.write_text("invalid")
        plugin = STRMGuard()
        plugin.get_data_path = lambda: self.root
        plugin.init_plugin({})
        self.assertIn("初始化失败", str(plugin.get_page()))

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
