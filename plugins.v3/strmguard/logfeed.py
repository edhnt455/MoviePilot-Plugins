"""Local UGOS playback timestamps. No database, persistent state or request logging."""

import datetime
import json
import os
import re
import threading
import time
from pathlib import Path

ROOT = Path("/run/strmguard/logs")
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
    def __init__(self, root=None, on_progress=None):
        self.on_progress = on_progress
        root = root or ROOT
        self.lock = threading.Lock()
        self.requests = {}
        self.paths = {}
        self.beats = {}
        self.tasks = {}
        self.completed = {}
        self.attempts = {}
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
                        if self.on_progress:
                            self.on_progress(stamp, path, body)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return

    def update_transcode(self):
        self.readers[1].update()

    def update_video(self):
        self.readers[0].update()
        self.prune(time.time())

    def confirmed_interval(self, path, first, last):
        # Progress has only second precision. Reject overlapping tasks, including
        # incomplete closes, instead of attributing another session's exit.
        candidates = [
            row
            for row in self.task_rows()
            if row[1] == path
            and int(row[0]) <= last
            and (not row[2] or int(row[2]) >= first)
        ]
        if len(candidates) == 1:
            start, _, end, done = candidates[0]
            if done and int(start) <= first and last <= int(end) and end <= time.time():
                return int(start), int(end)
        return None

    def task_rows(self):
        return list(self.completed.values()) + [
            row for row in self.tasks.values() if not row[3]
        ]

    def transcode(self, line):
        if m := OPEN.search(line):
            start = int(m[2]) / 1000
            attempt = start
            old = self.tasks.get(m[3])
            # Retried info requests can reuse a task ID before the final close.
            if old and not old[2] and old[1] == m[1] and 0 <= start - old[0] < 60:
                start = old[0]
            self.attempts[(m[3], attempt)] = (attempt, start)
            self.tasks[m[3]] = (start, m[1], 0, False)
        elif m := CLOSE.search(line):
            if m[2] in self.tasks:
                start, path, _, _ = self.tasks[m[2]]
                if int(m[1]) / 1000 > start:
                    self.tasks[m[2]] = (start, path, int(m[1]) / 1000, False)
        elif (m := DONE.search(line)) and m[1] in self.tasks:
            start, path, end, _ = self.tasks[m[1]]
            if end:
                self.tasks[m[1]] = (start, path, end, True)
                self.completed[(m[1], start)] = self.tasks[m[1]]

    def close(self):
        with self.lock:
            for reader in self.readers:
                if reader.stream:
                    reader.stream.close()
                    reader.stream = None

    def snapshot(self, admitted=None):
        # Timed-out to_thread calls can still be draining a rotated file.
        with self.lock:
            return self._snapshot(admitted)

    def prune(self, now):
        for mapping, age in [
            (self.requests, 60),
            (self.paths, 86400),
            (self.tasks, 86400),
            (self.completed, 86400),
            (self.attempts, 86400),
            (self.beats, 86400),
        ]:
            for key, row in list(mapping.items()):
                if not now - age <= row[0] <= now + 3:
                    del mapping[key]

    def _snapshot(self, admitted):
        for reader in self.readers:
            reader.update()
        now = time.time()
        self.prune(now)
        busy = opened = closed = 0
        # An open alone may be a probe or a rejected direct request. Only a
        # successful local admission or an actual progress report can hold a slot.
        tasks = self.task_rows()
        for path, (stamp,) in self.beats.items():
            matches = [row for row in tasks if row[1] == path and int(row[0]) <= stamp]
            if matches:
                start, _, end, done = max(matches)
                # A paused client can exit without sending another heartbeat.
                if (
                    done
                    and end <= now
                    and stamp <= int(end)
                    and not any(
                        not other[3] and start - 30 <= other[0] <= end
                        for other in matches
                    )
                ):
                    if end > closed:
                        opened, closed = start, end
                    continue
            busy = max(busy, stamp)
        if admitted:
            candidates = {}
            for (task, attempt), (_, start) in self.attempts.items():
                if not 0 <= admitted - attempt <= 8:
                    continue
                row = self.completed.get((task, start)) or self.tasks.get(task)
                if not row or row[0] != start or not row[1].lower().endswith(".strm"):
                    continue
                if not row[2] or row[2] >= admitted:
                    candidates[task, start] = (attempt, row)
            opened = closed = 0
            if len(candidates) == 1:
                attempt, (_, _, end, done) = next(iter(candidates.values()))
                if done and end <= now:
                    opened, closed = attempt, end
        return {"busy": busy, "opened": opened, "closed": closed}
