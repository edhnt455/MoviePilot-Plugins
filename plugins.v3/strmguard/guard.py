"""Single-event-loop Emby proxy. No playback URLs or credentials in logs."""

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    DummyCookieJar,
    WSMsgType,
    web,
)
from multidict import CIMultiDict
from yarl import URL

from . import logfeed, variety
from .history import Record, label, title
from .shared import REDIRECT, UGOS, Shared, fingerprint, session_recent

# aiohttp 3.12 used string keys for request-local state.
request_key = getattr(web, "RequestKey", str)
ITEM = request_key("item")
RETRY_KEY = request_key("retry_key")
CACHED = request_key("cached")
GREEN_UNTIL = request_key("green_until")

VIDEO = re.compile(
    r"/videos/(\d+)/(?:stream|original|master|main|index|live|hls1?|universal)(?:[./].*)?$"
)
DOWNLOAD = re.compile(r"/items/(\d+)/(?:download|file)$")
PLAYBACK = re.compile(r"/items/(\d+)/playbackinfo")
EVENT = re.compile(r"/sessions/playing(?:/(progress|stopped))?$")
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
}


def clean(headers):
    drop = HOP | {
        name.strip().lower() for name in headers.get("Connection", "").split(",")
    }
    return CIMultiDict((k, v) for k, v in headers.items() if k.lower() not in drop)


def client_token(req, query):
    token = (
        req.headers.get("X-Emby-Token")
        or req.headers.get("X-MediaBrowser-Token")
        or query.get("api_key")
        or query.get("x-emby-token")
        or query.get("access_token")
    )
    if not token:
        auth = req.headers.get("X-Emby-Authorization") or req.headers.get(
            "Authorization", ""
        )
        match = re.search(r'(?i)(?:\btoken\s*=\s*"?|^bearer\s+)([^",\s]+)', auth)
        token = match[1] if match else None
    return token


def identity(req, query):
    token = client_token(req, query)
    return hashlib.sha256(token.encode()).digest() if token else None


def device_id(req, data):
    device = (
        data.get("deviceid")
        or data.get("x-emby-device-id")
        or req.headers.get("X-Emby-Device-Id")
    )
    if isinstance(device, str) and device:
        return device
    auth = req.headers.get("X-Emby-Authorization") or req.headers.get(
        "Authorization", ""
    )
    match = re.search(r'(?i)(?:^|[,\s])DeviceId\s*=\s*"?([^",\s]+)', auth)
    return match[1] if match else ""


@dataclass
class Lease:
    owner: bytes
    item: str
    session: str
    expires: float
    paused: bool = False
    source: str = ""
    record: Record | None = None
    media: str = ""
    device: str = ""
    lookups: int = 0
    retry_at: float = 0

    def matches(self, owner, item, session, source):
        return (
            self.owner == owner
            and self.item == item
            and self.source == source
            and not (self.session and session and self.session != session)
        )


HOLD = 3600


class Guard:
    def __init__(
        self,
        upstream,
        api_key,
        timeout=120,
        pause=300,
        *,
        mp=None,
        released_at=0,
    ):
        self.history = None
        self.names = set()
        self.name_status = ""
        self.titles = {}
        self.presentation = variety.Presentation()
        self.base = upstream.rstrip("/")
        parsed = urlsplit(self.base)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("MediaWarp 地址无效")
        if not api_key or timeout < 10 or pause < 10:
            raise ValueError("请填写 Emby API Key，超时至少 10 秒")
        self.released_at = released_at
        self.logs = logfeed.Feed() if mp else None
        self.close_hits = 0
        self.close_status = "等待绿联播放记录"
        self.direct_start = None
        self.mp = mp
        self.feed = Shared() if mp else None
        self.gateway = None
        if mp:
            self.gateway = web.Application(client_max_size=32 * 1024**2)
            self.gateway.router.add_route("*", "/{path:.*}", self.handle_mp)
        self.key = api_key
        self.timeout, self.pause = timeout, pause
        self.lease = None
        self.blocked = 0
        self.cooldown_hits = 0
        self.denied = {}
        self.reasons = {
            "Emby 会话": 0,
            "绿联近期记录": 0,
            "Emby 名额": 0,
            "直链名额": 0,
        }
        self.last_reason = ""
        self.lookup_errors = 0
        self.app = web.Application(client_max_size=32 * 1024**2)
        self.app.cleanup_ctx.append(self.client)
        self.app.router.add_route("*", "/{path:.*}", self.handle)

    async def client(self, app):
        async with ClientSession(
            cookie_jar=DummyCookieJar(),
            auto_decompress=False,
            timeout=ClientTimeout(total=None, sock_connect=8, sock_read=120),
            skip_auto_headers={"Accept-Encoding", "User-Agent", "Content-Type"},
        ) as session:
            self.http = session
            done = asyncio.Event()
            worker = asyncio.create_task(self.collect(done)) if self.history else None
            try:
                yield
            finally:
                if self.names:
                    await asyncio.gather(*self.names, return_exceptions=True)
                if worker:
                    done.set()
                    await asyncio.gather(worker, return_exceptions=True)
                    await asyncio.to_thread(self.history.close)
                if self.logs:
                    await asyncio.to_thread(self.logs.close)

    async def collect(self, done):
        while not done.is_set():
            try:
                await asyncio.to_thread(self.history.tick)
            except (OSError, ValueError, TypeError, OverflowError):
                self.history.error = "播放记录采集异常，将自动重试。"
            try:
                await asyncio.wait_for(done.wait(), 5)
            except TimeoutError:
                pass

    def session_user(self, rows, item, session, device):
        # A title or even an item ID alone cannot identify a viewer.
        matches = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            playing = row.get("NowPlayingItem") or {}
            state = row.get("PlayState") or {}
            if not isinstance(playing, dict) or not isinstance(state, dict):
                continue
            if str(playing.get("Id", "")) != item:
                continue
            current = state.get("PlaySessionId") or row.get("PlaySessionId")
            if session and current and session != current:
                continue
            if device and row.get("DeviceId") and device != row["DeviceId"]:
                continue
            if not (
                (session and session == current)
                or (device and device == row.get("DeviceId"))
            ):
                continue
            try:
                if session_recent(row, self.timeout, self.pause):
                    matches.append(label(row.get("UserName")))
            except (TypeError, ValueError, OverflowError):
                continue
        return matches[0] if len(matches) == 1 else ""

    async def resolve_user(self, record, token, item, session, device):
        detail = "缺少设备或播放 ID"
        if session or device:
            try:
                name = self.session_user(await self.sessions(), item, session, device)
                if name:
                    self.history.update(record, record.last, user=name)
                    self.name_status = "会话匹配成功"
                    return
                detail = "无唯一匹配会话"
            except (ClientError, TimeoutError, OSError, ValueError, TypeError):
                detail = "会话查询失败"
        try:
            async with self.http.get(
                self.base + "/emby/Users/Me",
                headers={
                    "X-Emby-Token": token,
                    "Accept-Encoding": "identity",
                    "Accept": "application/json",
                },
                allow_redirects=False,
                timeout=ClientTimeout(total=1.5),
            ) as resp:
                if resp.status == 200:
                    name = label((await resp.json(content_type=None)).get("Name"))
                    if name:
                        self.history.update(record, record.last, user=name)
                        self.name_status = "用户查询成功"
                        return
                self.name_status = (
                    f"{detail}，Users/Me 未返回用户名（HTTP {resp.status}）"
                )
        except (
            ClientError,
            TimeoutError,
            OSError,
            ValueError,
            AttributeError,
            TypeError,
        ):
            self.name_status = f"{detail}，Users/Me 查询异常"

    def active(self):
        lease = self.lease
        if lease and lease.expires > time.monotonic():
            return lease
        return None

    def retry(self, req, key):
        if self.lease and not self.active():
            self.lease = None
            self.denied.clear()
        req[RETRY_KEY] = key
        cached = self.denied.get(key)
        if cached:
            until, reason = cached
            if 0 < until - time.time() <= 3:
                self.cooldown_hits += 1
                req[CACHED] = True
                self.reject(reason)
            self.denied.pop(key, None)

    def remember(self, req):
        key = req.get(RETRY_KEY)
        if key and not req.get(CACHED):
            if len(self.denied) >= 256:
                self.denied.pop(next(iter(self.denied)))
            fast = self.last_reason in ("直链名额", "绿联近期记录")
            until = time.time() + (1 if fast else 3)
            self.denied[key] = (
                min(until, req.get(GREEN_UNTIL, until)),
                self.last_reason,
            )

    def reject(self, reason=None):
        if reason is None:
            reason = (
                "直链名额" if self.lease and self.lease.owner == UGOS else "Emby 名额"
            )
        self.reasons[reason] += 1
        self.last_reason = reason
        self.blocked += 1
        raise web.HTTPTooManyRequests(
            text="STRM in use",
            headers={"Cache-Control": "no-store", "Retry-After": "3"},
        )

    def reserve(self, owner, item, session, source="", device=""):
        # No await between checking and replacing a lease on this event loop.
        old = self.active()
        if not owner:
            raise web.HTTPUnauthorized(text="Missing Emby token")
        if old and not old.matches(owner, item, session, source):
            self.reject()
        if old and old.item == item and not session:
            session = old.session
        if not old:
            self.denied.clear()
        duration = HOLD if owner == UGOS else self.timeout
        if owner == UGOS:
            self.direct_start = time.time()
        self.lease = Lease(
            owner,
            item,
            session,
            time.monotonic() + duration,
            source=source,
            record=old.record if old else None,
            device=device or (old.device if old else ""),
            lookups=old.lookups if old else 0,
            retry_at=old.retry_at if old else 0,
            media=self.titles.get(source, "") or (old.media if old else ""),
        )
        return self.lease, old

    def report(self, owner, event, data, token=None, device=""):
        lease = self.active()
        if (
            not lease
            or lease.owner != owner
            or lease.item != str(data.get("itemid", ""))
        ):
            return
        session = str(data.get("playsessionid") or "")
        if session and lease.session and lease.session != session:
            return
        source = variety.source_id(data.get("mediasourceid") or "")
        if self.history and (not source.isdecimal() or source == lease.source):
            now = int(time.time())
            if not lease.record and event != "stopped":
                lease.record = Record(
                    "Emby", "未知用户", lease.media or f"条目 {lease.item}", now, now
                )
            if lease.record:
                lease.device = device or lease.device
                if (
                    token
                    and lease.record.user == "未知用户"
                    and lease.lookups < 3
                    and time.monotonic() >= lease.retry_at
                    and event != "stopped"
                ):
                    lease.lookups += 1
                    lease.retry_at = time.monotonic() + 3
                    task = asyncio.create_task(
                        self.resolve_user(
                            lease.record,
                            token,
                            lease.item,
                            session or lease.session,
                            lease.device,
                        )
                    )
                    self.names.add(task)
                    task.add_done_callback(self.names.discard)
                self.history.update(lease.record, now, stopped=event == "stopped")
        if event == "stopped":
            self.denied.clear()
            self.lease = None
            return
        paused = str(data.get("ispaused", "false")).lower() == "true"
        if paused and lease.paused:
            return
        self.lease = replace(
            lease,
            session=session or lease.session,
            expires=time.monotonic() + (self.pause if paused else self.timeout),
            paused=paused,
        )

    async def lookup_media(self, source):
        try:
            return await self.media(source)
        except (
            ClientError,
            TimeoutError,
            OSError,
            web.HTTPServiceUnavailable,
            AttributeError,
            TypeError,
            ValueError,
        ):
            # A path lookup failure must not take down local playback.
            self.lookup_errors += 1
            return False, ""

    async def media(self, source):
        # Query server-side paths. A client-facing stream.mp4 can be a STRM.
        async with self.http.get(
            self.base + "/emby/Items",
            params={
                "Ids": source,
                "Fields": "Path,MediaSources" if self.feed else "Path",
                "Limit": "1",
                "Recursive": "true",
            },
            headers={
                "X-Emby-Token": self.key,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            allow_redirects=False,
            timeout=ClientTimeout(total=1.5),
        ) as resp:
            if resp.status != 200:
                raise web.HTTPServiceUnavailable(text="Emby item lookup failed")
            try:
                item = (await resp.json(content_type=None))["Items"][0]
                path = item["Path"]
                if str(item["Id"]) != source or not isinstance(path, str) or not path:
                    raise ValueError
            except (KeyError, IndexError, TypeError, ValueError):
                raise web.HTTPServiceUnavailable(
                    text="Missing Emby media path"
                ) from None
            if not path.lower().endswith(".strm"):
                return False, ""
            if self.history:
                if len(self.titles) >= 128:
                    self.titles.clear()
                self.titles[source] = title(path, item)
            for media in item.get("MediaSources") or []:
                if (
                    str(media.get("Id", "")).lower().removeprefix("mediasource_")
                    == source
                ):
                    return True, media.get("Path") or ""
            return True, ""

    async def sessions(self):
        async with self.http.get(
            self.base + "/emby/Sessions",
            headers={
                "X-Emby-Token": self.key,
                "Accept-Encoding": "identity",
                "Accept": "application/json",
            },
            allow_redirects=False,
            timeout=ClientTimeout(total=1.3),
        ) as resp:
            if resp.status != 200:
                raise ValueError("Sessions unavailable")
            rows = await resp.json(content_type=None)
        if not isinstance(rows, list):
            raise TypeError("Invalid session list")
        return rows

    async def emby_busy(self, req, owner):
        rows = await self.sessions()
        args = {k.lower(): v for k, v in req.query.items()}
        play_id = args.get("playsessionid")
        device = (
            args.get("deviceid")
            or args.get("x-emby-device-id")
            or req.headers.get("X-Emby-Device-Id")
        )
        missing = set()
        invalid = False
        for row in rows:
            try:
                item = row.get("NowPlayingItem")
                if not item or not session_recent(row, self.timeout, self.pause):
                    continue
                state = row.get("PlayState") or {}
                if owner != UGOS:
                    current = state.get("PlaySessionId") or row.get("PlaySessionId")
                    same_item = not item.get("Id") or str(item["Id"]) == req.get(ITEM)
                    if same_item and play_id and current:
                        if play_id == current:
                            continue
                        # Do not cache a denial for a different session over the holder.
                        req.pop(RETRY_KEY, None)
                    elif (
                        same_item
                        and item.get("Id")
                        and device
                        and device == row.get("DeviceId")
                    ):
                        continue
                source = str(
                    state.get("MediaSourceId") or item.get("Id") or ""
                ).removeprefix("mediasource_")
                path = item.get("Path")
                if path and str(path).lower().endswith(".strm"):
                    return True
                if not path or "://" in str(path) or source != str(item.get("Id")):
                    if source.isdecimal():
                        missing.add(source)
                    else:
                        invalid = True
            except (AttributeError, ValueError, TypeError, OverflowError):
                invalid = True
        if missing:
            results = await asyncio.gather(
                *(self.media(i) for i in missing), return_exceptions=True
            )
            if any(isinstance(r, tuple) and r[0] for r in results):
                return True
            invalid |= any(isinstance(r, Exception) for r in results)
        if invalid:
            raise ValueError("Incomplete session")
        return False

    async def green_status(self):
        direct = self.active()
        admitted = self.direct_start if direct and direct.owner == UGOS else None
        self.close_status = "日志读取未确认"
        data = await asyncio.to_thread(self.logs.snapshot, admitted)
        self.close_status = "内置日志读取正常"
        busy = data["busy"]
        if busy <= self.released_at:
            busy = 0
        if (
            admitted
            and direct is self.lease
            and data["opened"] <= admitted <= data["closed"]
            and admitted - data["opened"] <= 8
            and time.time() - busy >= HOLD
        ):
            self.lease = None
            self.feed.pair = None
            self.denied.clear()
            self.close_hits += 1
            self.close_status = "已匹配日志关闭事件"
        elif busy and time.time() - busy < HOLD:
            self.close_status = (
                f"绿联最近上报 {max(0, int(time.time() - busy))} 秒前（核验时）"
            )
        return busy

    @staticmethod
    def can_recheck(lease):
        return lease and lease.owner == UGOS

    async def check_platforms(self, req, owner):
        # Keep independent results: a failed lookup never erases a positive one.
        emby, green = await asyncio.gather(
            asyncio.wait_for(self.emby_busy(req, owner), timeout=2),
            asyncio.wait_for(self.green_status(), timeout=2),
            return_exceptions=True,
        )
        failed = [
            name
            for name, value in (("Emby", emby), ("绿联", green))
            if isinstance(value, Exception)
        ]
        if failed:
            self.feed.errors += 1
            self.feed.status = "/".join(failed) + " 查询异常，已跳过异常项"
        else:
            self.feed.status = "最近一次双端查询成功"
        if emby is True:
            self.reject("Emby 会话")
        if isinstance(green, int) and green > 0:
            until = green + HOLD
            if time.time() < until:
                req[GREEN_UNTIL] = until
                self.reject("绿联近期记录")

    async def handle_mp(self, req):
        try:
            return await self.proxy(req, mp=True)
        except web.HTTPTooManyRequests:
            self.remember(req)
            raise
        except (TimeoutError, ClientError, OSError):
            raise web.HTTPBadGateway(text="MoviePilot unreachable") from None

    async def emby_probe(self, req, key):
        # ffprobe runs inside Emby's PlaybackInfo handler. Never trust UA alone.
        ua = req.headers.get("User-Agent", "")
        if not key or req.method != "GET" or not re.match(r"(?i)^(lavf|ffprobe)/", ua):
            return None
        pending = self.feed.playbacks
        candidates = [
            (ticket, data)
            for ticket, data in pending.items()
            if data[2] > time.monotonic()
        ]
        if len(candidates) != 1:
            return None
        ticket, (source, owner, until, request) = candidates[0]
        try:
            _, target = await self.media(source)
            matched = fingerprint(target, ua) == key
        except (
            ClientError,
            TimeoutError,
            OSError,
            web.HTTPServiceUnavailable,
            AttributeError,
            TypeError,
            ValueError,
        ):
            return None
        if matched and ticket in pending and time.monotonic() < until:
            return ticket, owner, until, request, source
        return None

    async def admit_direct(self, req):
        key = fingerprint(req.raw_path, req.headers.get("User-Agent", ""))
        active = self.active()
        peer = (
            req.remote,
            req.headers.get("X-Forwarded-For"),
            req.headers.get("X-Real-IP"),
        )
        if active:
            if (
                active.owner != UGOS
                and req.method == "HEAD"
                and key
                and self.feed.consume_head(key, active.owner)
            ):
                return None
            # A single, short HEAD -> GET pair is allowed for native players.
            pair = self.feed.pair
            if (
                active.owner == UGOS
                and req.method == "GET"
                and key
                and pair
                and pair[0] == key
                and pair[1] > time.monotonic()
                and pair[2] == peer
            ):
                self.feed.pair = None
                return None
        probe = await self.emby_probe(req, key)
        if probe:
            ticket, owner, until, playback_req, source = probe
            if (
                active
                and not self.can_recheck(active)
                and not active.matches(owner, playback_req[ITEM], "", source)
            ):
                self.reject()
            await self.check_platforms(playback_req, owner)
            active = self.active()
            if (
                ticket in self.feed.playbacks
                and time.monotonic() < until
                and (
                    not active or active.matches(owner, playback_req[ITEM], "", source)
                )
            ):
                self.feed.probes += 1
                return None
        else:
            active = self.active()
            if active and not self.can_recheck(active):
                self.reject()
            if key:
                self.retry(req, (UGOS, key, peer))
            await self.check_platforms(req, UGOS)
        # Another request can claim this slot while the two checks are running.
        if self.active():
            self.reject()
        self.feed.pair = None
        held = self.reserve(UGOS, "", "")
        if req.method == "HEAD" and key:
            self.feed.pair = (key, time.monotonic() + 8, peer)
        return held

    async def handle(self, req):
        try:
            return await self.proxy(req)
        except web.HTTPTooManyRequests:
            self.remember(req)
            raise
        except (TimeoutError, ClientError, OSError):
            raise web.HTTPBadGateway(text="MediaWarp unreachable") from None

    async def proxy(self, req, mp=False):
        path = re.sub(r"^/emby/", "/", req.path.lower()).rstrip("/")
        query = {k.lower(): v for k, v in req.query.items()}
        owner = identity(req, query)
        if not req.raw_path.startswith("/"):
            raise web.HTTPBadRequest()
        url = URL((self.mp if mp else self.base) + req.raw_path, encoded=True)
        direct = mp and REDIRECT in re.sub(r"/+", "/", path)
        if direct and (
            req.method not in ("GET", "HEAD", "POST") or req.headers.get("Upgrade")
        ):
            raise web.HTTPForbidden()
        headers = clean(req.headers)
        headers.popall("Host", None)
        if req.headers.get("Upgrade", "").lower() == "websocket":
            return await self.socket(req, url, headers)
        match = VIDEO.fullmatch(path) or DOWNLOAD.fullmatch(path)
        event = EVENT.fullmatch(path)
        data = None
        held = None
        body = req.content if req.can_read_body else None
        ticket = None
        playback_ticket = None
        playback = PLAYBACK.fullmatch(path)
        settings = (
            None
            if mp
            else await self.presentation.candidate(
                req, path, self.http, self.base, playback
            )
        )
        selected = query.get("mediasourceid", "")
        if settings:
            headers["Accept-Encoding"] = "identity"
            for key in ("If-None-Match", "If-Modified-Since"):
                headers.popall(key, None)
            if (
                playback
                and req.can_read_body
                and req.content_type == "application/json"
                and 0 < (req.content_length or 0) <= 1024 * 1024
            ):
                body = await req.read()
                try:
                    payload = await req.json()
                    if isinstance(payload, dict) and not selected:
                        selected = next(
                            (
                                v
                                for k, v in payload.items()
                                if k.lower() == "mediasourceid"
                            ),
                            "",
                        )
                except (ValueError, TypeError, web.HTTPException):
                    pass
        if mp:
            if direct:
                held = await self.admit_direct(req)
        elif (
            (playback or match)
            and req.method in ("GET", "POST")
            and (
                match
                or (owner and query.get("isplayback", "").lower() in ("true", "1"))
            )
        ):
            item = (playback or match)[1]
            req[ITEM] = item
            source = variety.source_id(selected)
            if not source.isdecimal():
                source = item
            session = query.get("playsessionid", "")
            active = self.active()
            conflict = active and not active.matches(owner, item, session, source)
            if not active or conflict:
                self.retry(req, (owner, item, source))
            strm, target = False, ""
            if match or conflict:
                strm, target = await self.lookup_media(source)
            if playback:
                if strm and self.can_recheck(self.active()):
                    await self.check_platforms(req, owner)
                current = self.active()
                if (
                    strm
                    and current
                    and not current.matches(owner, item, session, source)
                ):
                    self.reject()
                if self.feed:
                    playback_ticket = object()
                    self.feed.playbacks[playback_ticket] = (
                        source,
                        owner,
                        time.monotonic() + 10,
                        req,
                    )
            elif strm:
                old = self.active()
                if self.feed and (not old or self.can_recheck(old)):
                    await self.check_platforms(req, owner)
                held = self.reserve(owner, item, session, source, device_id(req, query))
                if self.feed:
                    key = fingerprint(target, req.headers.get("User-Agent", ""))
                    if key:
                        ticket = object()
                        self.feed.pending[ticket] = (key, owner, time.monotonic() + 10)
        elif event and req.method in ("POST", "DELETE"):
            body = await req.read()
            data = dict(query)
            if body:
                try:
                    payload = await req.json()
                    if isinstance(payload, dict):
                        data.update({k.lower(): v for k, v in payload.items()})
                except (ValueError, TypeError, web.HTTPException):
                    pass
        try:
            upstream = await self.http.request(
                req.method, url, headers=headers, data=body, allow_redirects=False
            )
        except BaseException:
            if held and self.lease is held[0]:
                self.lease = held[1]
                if direct:
                    self.feed.pair = None
            raise
        finally:
            if playback_ticket:
                self.feed.playbacks.pop(playback_ticket, None)
            if ticket:
                self.feed.pending.pop(ticket, None)
        async with upstream:
            redirected = 300 <= upstream.status < 400 and upstream.headers.get(
                "Location"
            )
            failed = upstream.status >= 400 or (direct and not redirected)
            if held and failed and self.lease is held[0]:
                self.lease = held[1]
                if direct:
                    self.feed.pair = None
            if data and 200 <= upstream.status < 300:
                self.report(
                    owner,
                    "stopped" if req.method == "DELETE" else event[1],
                    data,
                    client_token(req, query),
                    device_id(req, data),
                )
            response_headers = clean(upstream.headers)
            prefix = b""
            if settings:
                prefix, modified = await variety.response_body(
                    upstream,
                    response_headers,
                    settings,
                    playback[1] if playback else "",
                    selected,
                )
                if modified:
                    self.presentation.modified += 1
            reply = web.StreamResponse(status=upstream.status, headers=response_headers)
            if held or direct:
                reply.headers["Cache-Control"] = "private, no-store"
            await reply.prepare(req)
            if prefix:
                await reply.write(prefix)
            async for chunk in upstream.content.iter_chunked(128 * 1024):
                await reply.write(chunk)
            await reply.write_eof()
            return reply

    async def socket(self, req, url, headers):
        for key in list(headers):
            if key.lower().startswith("sec-websocket-"):
                headers.popall(key, None)
        async with self.http.ws_connect(url, headers=headers) as upstream:
            client = web.WebSocketResponse()
            await client.prepare(req)

            async def relay(src, dst):
                async for msg in src:
                    if msg.type == WSMsgType.TEXT:
                        await dst.send_str(msg.data)
                    elif msg.type == WSMsgType.BINARY:
                        await dst.send_bytes(msg.data)

            tasks = [
                asyncio.create_task(relay(a, b))
                for a, b in ((upstream, client), (client, upstream))
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await client.close()
            return client
