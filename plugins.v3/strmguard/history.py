"""Bounded playback history. Never store raw requests, session IDs or full paths."""

import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime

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


@dataclass
class Record:
    platform: str
    user: str
    media: str
    start: int
    last: int
    stopped: bool = False


class History:
    def __init__(self, directory, shared=False, root=None):
        self.path = directory / "playback.json"
        self.lock = threading.Lock()
        self.rows = []
        self.dirty = False
        self.error = ""
        self.log_error = False
        self.since = int(time.time())
        self.pending = {}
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
        if not self.since <= stamp <= time.time() + 3:
            return
        role = body.get("Role") or {}
        uid = str(role.get("uid", "")) if isinstance(role, dict) else ""
        user = f"UID {uid}" if uid.isdecimal() and len(uid) <= 20 else "未知用户"
        key = user, path
        row = self.pending.get(key)
        if not row or stamp - row.last > 120:
            row = Record("绿联云", user, title(path), stamp, stamp)
            self.pending[key] = row
        self.update(row, stamp)

    def flush(self):
        with self.lock:
            self.prune()
            if not self.dirty:
                return
            data = [asdict(row) for row in self.rows]
            self.dirty = False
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
                self.feed.update_video()
                self.log_error = False
            except (OSError, ValueError):
                self.log_error = True
            self.pending = {
                k: v for k, v in self.pending.items() if time.time() - v.last <= 120
            }
        self.flush()

    def close(self):
        if self.feed:
            self.feed.close()
        self.flush()

    def page(self, aliases):
        with self.lock:
            rows = [asdict(r) for r in self.rows if r.last >= time.time() - RETENTION]
        page = [
            {
                "component": "h3",
                "props": {"class": "mt-5 mb-2"},
                "text": "STRM 播放记录",
            }
        ]
        for warning in (
            self.error,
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
                "text": "按最近上报排序，显示首次上报时间。末次上报不代表实际停播。",
            }
        )
        for r in sorted(rows, key=lambda r: r["last"], reverse=True):
            user = r["user"]
            if r["platform"] == "绿联云":
                user = aliases.get(user.removeprefix("UID "), user)
            start = datetime.fromtimestamp(r["start"])
            last = datetime.fromtimestamp(r["last"])
            end = "停止" if r["stopped"] else "末次上报"
            clock = last.strftime(
                "%H:%M:%S" if last.date() == start.date() else "%m-%d %H:%M:%S"
            )
            page.append(
                {
                    "component": "VCard",
                    "props": {"class": "my-2 pa-3", "variant": "tonal"},
                    "content": [
                        {"component": "strong", "text": r["media"]},
                        {
                            "component": "div",
                            "text": f"{r['platform']} · {user} · {start:%Y-%m-%d %H:%M:%S} · {end} {clock}",
                        },
                    ],
                }
            )
        return page
