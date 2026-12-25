"""Bounded playback history. Never store raw requests, session IDs or full paths."""

import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime

from app.sdk.logging import logger

from .logfeed import Feed

LIMIT = 200
RETENTION = 90 * 86400


def label(value):
    if not isinstance(value, str) or "://" in value:
        return ""
    return " ".join(value.split())[:180]


def title(path, item=None):
    item = item or {}
    series = label(item.get("SeriesName"))
    season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
    if series and type(season) is int and type(episode) is int:
        return f"{series} S{season:02}E{episode:02}"
    filename = re.split(r"[/\\]", path)[-1]
    return (
        label(re.sub(r"(?i)\.strm$", "", filename))
        or label(item.get("Name"))
        or "未知影片"
    )


@dataclass(eq=False)
class Record:
    platform: str
    user: str
    media: str
    start: int
    last: int
    stopped: bool = False


class History:
    def __init__(self, directory, shared=False, root=None, *, aliases=None):
        self.aliases = aliases or {}
        self.marker = directory / "playback-log-v1"
        self.log_warning = ""
        self.path = directory / "playback.json"
        self.lock = threading.Lock()
        self.rows = []
        self.dirty = False
        self.error = ""
        self.log_error = False
        self.since = int(time.time())
        self.pending = {}
        self.restore = {}
        self.restore_paths = {}
        self.transcode_error = False
        self.feed = Feed(root, self.green) if shared else None
        if self.path.exists():
            self.rows = [
                Record(**r) for r in json.loads(self.path.read_text(encoding="utf-8"))
            ][:LIMIT]
            for row in self.rows:
                if (
                    row.platform not in ("Emby", "绿联云")
                    or not isinstance(row.user, str)
                    or not isinstance(row.media, str)
                    or type(row.start) is not int
                    or type(row.last) is not int
                    or not 0 <= row.start <= row.last <= 253402214400
                ):
                    raise ValueError("Invalid playback history")
            self.prune()
            for row in self.rows:
                if row.platform == "绿联云" and not row.stopped:
                    self.restore.setdefault((row.user, row.media, row.last), []).append(
                        row
                    )

        self.importing = not self.marker.exists()
        self.logged = {} if self.importing else self.log_states()

    def log_states(self):
        return {row: (row.user, row.stopped) for row in self.rows}

    def prune(self):
        cutoff = time.time() - RETENTION
        kept = [row for row in self.rows if row.last >= cutoff][:LIMIT]
        if len(kept) != len(self.rows):
            self.rows = kept
            self.dirty = True

    def update(self, row, stamp, stopped=False, user=None):
        with self.lock:
            if user:
                row.user = user
            row.last = max(row.last, stamp)
            row.stopped |= stopped
            self.rows = [row] + [r for r in self.rows if r is not row][: LIMIT - 1]
            self.dirty = True

    def green(self, stamp, path, body):
        if not self.since - 86400 <= stamp <= time.time() + 3:
            return
        role = body.get("Role") or {}
        uid = str(role.get("uid", "")) if isinstance(role, dict) else ""
        user = f"UID {uid}" if uid.isdecimal() and len(uid) <= 20 else "未知用户"
        key = user, path
        if stamp <= self.since and self.restore:
            identity = (user, title(path), stamp)
            if identity in self.restore:
                self.restore_paths.setdefault(identity, set()).add(path)
                return
        if stamp < self.since:
            return
        row = self.pending.get(key)
        if row and stamp > row.last:
            self.finish(key, row, before=stamp)
        if not row or row.stopped or stamp - row.last > 120:
            row = Record("绿联云", user, title(path), stamp, stamp)
            self.pending[key] = row
        self.update(row, stamp)

    def finish(self, key, row, before=None):
        if self.transcode_error or row.stopped:
            return
        interval = self.feed.confirmed_interval(key[1], row.start, row.last)
        if not interval:
            return
        start, end = interval
        if before is not None and end >= before:
            return
        if any(
            peer is not row
            and other[1] == key[1]
            and peer.start <= end
            and peer.last >= start
            for other, peer in self.pending.items()
        ):
            return
        with self.lock:
            row.last = end
            row.stopped = True
            self.dirty = True

    def flush(self):
        with self.lock:
            self.prune()
            if not self.dirty and not self.importing:
                return
            states = self.log_states()
            changes = [
                asdict(row) for row in self.rows if self.logged.get(row) != states[row]
            ]
            data = [asdict(row) for row in self.rows] if self.dirty else None
            self.dirty = False
        try:
            for row in sorted(changes, key=lambda r: r["last"]):
                detail = self.detail(row, self.aliases)
                logger.info(f"STRM 播放记录 · {label(row['media'])} · {detail}")
            self.logged = states
            if self.importing:
                self.marker.touch()
                self.importing = False
            self.log_warning = ""
        except (OSError, ValueError, RuntimeError):
            self.dirty = True
            self.log_warning = "播放日志写入失败，请检查日志和数据目录。"
        if data is None:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
            self.error = ""
        except OSError:
            self.dirty = True
            self.error = "播放记录保存失败，请检查插件数据目录权限和空间。"

    def tick(self):
        if self.feed:
            try:
                self.feed.update_transcode()
                self.transcode_error = False
            except (OSError, ValueError):
                self.transcode_error = True
            try:
                self.feed.update_video()
                # Register all restored accounts before matching any exits.
                restored = []
                for identity, paths in self.restore_paths.items():
                    prior = self.restore[identity]
                    if len(paths) == len(prior) == 1:
                        row = prior[0]
                        key = row.user, next(iter(paths))
                        restored.append((key, row))
                for key, row in sorted(restored, key=lambda pair: -pair[1].last):
                    self.pending.setdefault(key, row)
                for key, row in restored:
                    if self.pending[key] is not row:
                        self.finish(key, row)
                self.restore.clear()
                self.restore_paths.clear()
                for key, row in self.pending.items():
                    self.finish(key, row)
                self.log_error = False
            except (OSError, ValueError):
                self.log_error = True
            self.pending = {
                k: v
                for k, v in self.pending.items()
                if not v.stopped and time.time() - v.last <= 86400
            }
        self.flush()

    def close(self):
        if self.feed:
            self.feed.close()
        self.flush()

    @staticmethod
    def detail(r, aliases):
        user = label(r["user"]) or "未知用户"
        if r["platform"] == "绿联云":
            user = aliases.get(user.removeprefix("UID "), user)
        start = datetime.fromtimestamp(r["start"])
        last = datetime.fromtimestamp(r["last"])
        end = "停止" if r["stopped"] else "末次上报"
        if (
            r["platform"] == "绿联云"
            and not r["stopped"]
            and time.time() - r["last"] > 120
        ):
            end = "上报超时 · 最后进度"
        clock = last.strftime(
            "%H:%M:%S" if last.date() == start.date() else "%m-%d %H:%M:%S"
        )
        return f"{r['platform']} · {user} · {start:%Y-%m-%d %H:%M:%S} · {end} {clock}"

    def page(self, aliases):
        with self.lock:
            cutoff = time.time() - RETENTION
            recent = sorted(self.rows, key=lambda r: r.last, reverse=True)[:3]
            rows = [asdict(r) for r in recent if r.last >= cutoff]
        page = [
            {
                "component": "h3",
                "props": {"class": "mt-5 mb-2"},
                "text": "最近播放",
            }
        ]
        for warning in (
            self.error,
            self.log_warning,
            "绿联转码日志读取失败，暂时无法确认停止时间。"
            if self.transcode_error
            else "",
            "绿联播放日志读取失败，请检查目录挂载和权限。" if self.log_error else "",
        ):
            if warning:
                page.append(
                    {
                        "component": "VAlert",
                        "props": {"type": "warning"},
                        "text": warning,
                    }
                )
        if not rows:
            return page + [
                {"component": "p", "text": "暂无记录。收到 STRM 播放上报后，刷新查看。"}
            ]
        page.append(
            {
                "component": "p",
                "text": "仅显示最近 3 条，更多记录请在插件日志中搜索「STRM 播放记录」。",
            }
        )
        for r in rows:
            page.append(
                {
                    "component": "VCard",
                    "props": {"class": "my-2 pa-3", "variant": "tonal"},
                    "content": [
                        {"component": "strong", "text": r["media"]},
                        {
                            "component": "div",
                            "text": self.detail(r, aliases),
                        },
                    ],
                }
            )
        return page
