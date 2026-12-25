"""Emby presentation for verified VarietyLink pairs. Never synthesize a stream."""

import asyncio
import json
import re
import time

from aiohttp import ClientError, ClientTimeout

ROUTES = re.compile(
    r"/(?:(?:users/[^/]+/)?items(?:/(?:\d+|latest|resume))?|shows/(?:\d+/episodes|nextup|upcoming)|items/\d+/playbackinfo)"
)
MAX_JSON = 8 * 1024 * 1024
CLOUD = "☁️ 115云端"
LOCAL = "💾 本地"


def snapshot():
    try:
        from app.sdk.plugin import PluginManager

        result = PluginManager().run_plugin_method(
            "VarietyLink", "variety_presentation"
        )
        if (
            isinstance(result, tuple)
            and len(result) == 2
            and isinstance(result[1], dict)
        ):
            return result
    except Exception:  # noqa: BLE001 - 可选插件卸载或重载时保持透传
        return None
    return None


def source_id(value):
    return str(value).lower().removeprefix("mediasource_")


def order(sources, pair, selected=""):
    cloud, local = pair[:2]
    by_id = {source_id(s.get("Id")): s for s in sources}
    if len(by_id) != len(sources) or not by_id or not by_id.keys() <= {cloud, local}:
        return None
    for key, s in by_id.items():
        if s.get("Protocol") != ("Http" if key == cloud else "File"):
            return None
    keys = (local, cloud) if source_id(selected) == local else (cloud, local)
    return [
        {**by_id[key], "Name": CLOUD if key == cloud else LOCAL}
        for key in keys
        if key in by_id
    ]


def episode_pair(item, server, pairs):
    pair = pairs.get(str(item.get("Id")))
    if (
        not pair
        or item.get("Type") != "Episode"
        or item.get("ServerId", server) != server
    ):
        return None
    if (item.get("ParentIndexNumber"), item.get("IndexNumber")) != pair[2:]:
        return None
    return pair


def transform(data, server, pairs, playback="", selected=""):
    if playback:
        pair = pairs.get(playback)
        if not pair or not isinstance(data, dict):
            return False
        sources = order(data.get("MediaSources") or [], pair, selected)
        if not sources:
            return False
        data["MediaSources"] = sources
        return True

    items = data if isinstance(data, list) else data.get("Items", [data])
    groups = {}
    changed = False
    for pos, item in enumerate(items):
        pair = episode_pair(item, server, pairs)
        if not pair:
            continue
        groups.setdefault(pair, []).append(pos)
        if item.get("MediaSources"):
            labeled = order(item["MediaSources"], pair)
            if labeled:
                item["MediaSources"] = labeled
                changed = True

    remove = set()
    for pair, positions in groups.items():
        if len(positions) != 2:
            continue
        cloud, local = pair[:2]
        first, last = positions
        rows = {str(items[i]["Id"]): items[i] for i in positions}
        if set(rows) != {cloud, local}:
            continue
        # 只合并当前用户同一响应中已经可见的内容，不补取另一账号的播放数据。
        primary = rows[cloud]
        sources = primary.get("MediaSources") or []
        other = rows[local].get("MediaSources") or []
        if sources or other:
            if any(group and not order(group, pair) for group in (sources, other)):
                continue
            full = next((group for group in (sources, other) if len(group) == 2), None)
            merged = order(full or sources + other, pair)
            if not merged or len(merged) != 2:
                continue
            primary["MediaSources"] = merged
        items[first] = primary
        remove.add(last)
    if remove:
        # 分页总数由上游负责，避免改变下一页的起始偏移。
        if isinstance(data, dict) and data.get("TotalRecordCount") == len(items):
            data["TotalRecordCount"] -= len(remove)
        items[:] = [item for i, item in enumerate(items) if i not in remove]
    return changed or bool(remove)


class Presentation:
    def __init__(self):
        self.server = None
        self.expires = 0
        self.verification = asyncio.Lock()
        self.modified = 0

    async def matches(self, http, base, expected):
        if time.monotonic() >= self.expires:
            self.server = None
            self.expires = time.monotonic() + 10
            try:
                async with http.get(
                    base + "/emby/System/Info/Public",
                    headers={"Accept-Encoding": "identity"},
                    allow_redirects=False,
                    timeout=ClientTimeout(total=3),
                ) as response:
                    if response.status == 200:
                        self.server = (await response.json()).get("Id")
                        self.expires = time.monotonic() + 300
            except (ClientError, TimeoutError, ValueError, AttributeError):
                return False
        return self.server == expected

    async def candidate(self, req, path, http, base, playback):
        if req.method != "GET" and not (playback and req.method == "POST"):
            return None
        if not ROUTES.fullmatch(path) or "Range" in req.headers:
            return None
        result = snapshot()
        if not result or (playback and playback[1] not in result[1]):
            return None
        async with self.verification:
            if not await self.matches(http, base, result[0]):
                return None
        return result


async def response_body(upstream, headers, settings, playback, selected):
    """Return a bounded prefix and stream any remainder unchanged."""
    if (
        upstream.status != 200
        or upstream.content_type != "application/json"
        or headers.get("Content-Encoding", "identity").lower() != "identity"
        or (upstream.content_length or 0) > MAX_JSON
    ):
        return b"", False
    try:
        return await upstream.content.readexactly(MAX_JSON + 1), False
    except asyncio.IncompleteReadError as exc:
        raw = exc.partial
    try:
        data = json.loads(raw)
        if not transform(data, *settings, playback, selected):
            return raw, False
        body = json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
    except (ValueError, TypeError, AttributeError, RecursionError, KeyError):
        return raw, False
    for key in ("Content-Length", "Content-MD5", "ETag", "Last-Modified", "Digest"):
        headers.popall(key, None)
    headers["Cache-Control"] = "private, no-store"
    return body, True
