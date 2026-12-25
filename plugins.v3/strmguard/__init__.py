import asyncio
import threading
import time
from urllib.parse import urlsplit

from aiohttp import web
from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .guard import Guard
from .history import History, label
from .shared import UGOS

DEFAULTS = {
    "enabled": False,
    "host": "127.0.0.1",
    "port": "19090",
    "upstream": "",
    "key": "",
    "timeout": "120",
    "pause": "300",
    "shared": False,
    "history": True,
    "aliases": "",
    "unlock_once": False,
    "released_at": 0,
    "mp_port": "23000",
    "gateway_port": "19091",
}


class STRMGuard(_PluginBase):
    plugin_name = "STRM 单人播放"
    plugin_desc = "限制 STRM 同时播放，记录 Emby 和绿联云播放历史，本地视频不限。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/cloud.png"
    plugin_version = "2.2.3"
    plugin_author = "edhnt455"
    author_url = "https://github.com/edhnt455"
    plugin_config_prefix = "strmguard_"
    plugin_order = 30
    _thread = None
    _guard = None
    _error = ""
    _history = None
    _history_error = ""

    def init_plugin(self, config=None):
        self.stop_service()
        self._error = ""
        saved = config or {}
        cfg = {key: saved.get(key, default) for key, default in DEFAULTS.items()}
        stamp = saved.get("released_at", 0)
        released_at = (
            stamp if type(stamp) in (float, int) and 0 <= stamp <= time.time() else 0
        )
        self._history = None
        self._history_error = ""
        self._aliases = {}
        for line in str(cfg["aliases"]).splitlines():
            uid, _, name = line.partition("=")
            if uid.strip().isdecimal() and label(name):
                self._aliases[uid.strip()] = label(name)
        if cfg["history"]:
            try:
                self._history = History(
                    self.get_data_path(),
                    cfg["shared"] and cfg["enabled"],
                    aliases=self._aliases,
                )
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                self._history_error = "播放记录初始化失败，请检查数据目录或 playback.json。播放限制仍可使用。"
        if not cfg["enabled"]:
            return
        try:
            host = cfg["host"].strip()
            port = int(cfg["port"])
            upstream = cfg["upstream"].strip()
            if not host or not 1 <= port <= 65535 or urlsplit(upstream).port == port:
                raise ValueError
            mp = None
            if cfg["shared"]:
                mp_port = int(cfg["mp_port"])
                gateway_port = int(cfg["gateway_port"])
                ports = {port, mp_port, gateway_port, urlsplit(upstream).port}
                if len(ports) != 4 or not all(
                    1 <= i <= 65535 for i in (mp_port, gateway_port)
                ):
                    raise ValueError
                mp = f"http://127.0.0.1:{mp_port}"
            guard = Guard(
                upstream,
                cfg["key"].strip(),
                int(cfg["timeout"]),
                int(cfg["pause"]),
                mp=mp,
                released_at=released_at,
            )
        except (ValueError, TypeError, AttributeError):
            self._error = (
                "请检查监听地址、端口、MediaWarp 地址、Emby API Key 和超时设置。"
            )
            logger.error(self._error)
            return
        guard.history = self._history
        if cfg["unlock_once"] is True:
            cfg["unlock_once"] = False
            released_at = time.time()
            if self.update_config({**cfg, "released_at": released_at}) is False:
                logger.error("手动解锁标记保存失败，请检查插件配置")
                released_at = guard.released_at
            guard.released_at = released_at
        ready = threading.Event()
        self._stop = threading.Event()
        self._guard = guard

        async def serve():
            runner = web.AppRunner(
                guard.app, access_log=None, shutdown_timeout=2, auto_decompress=False
            )
            gateway = None
            try:
                await runner.setup()
                if guard.feed:
                    gateway = web.AppRunner(
                        guard.gateway,
                        access_log=None,
                        shutdown_timeout=2,
                        auto_decompress=False,
                    )
                    await gateway.setup()
                    await web.TCPSite(gateway, host, gateway_port).start()
                await web.TCPSite(runner, host, port).start()
                ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.2)
            finally:
                if gateway:
                    await gateway.cleanup()
                await runner.cleanup()

        def run():
            try:
                asyncio.run(serve())
            except (OSError, RuntimeError, ValueError) as exc:
                self._error = f"STRM 单人播放启动或运行失败（{type(exc).__name__}），请检查端口和地址。"
                logger.error(self._error)
            finally:
                ready.set()

        self._thread = threading.Thread(target=run, name="STRMGuard", daemon=True)
        self._thread.start()
        if not ready.wait(5):
            self._error = "启动超时，请检查监听地址。"
            self.stop_service()

    def stop_service(self):
        if self._thread:
            self._stop.set()
            self._thread.join(6)
            if self._thread.is_alive():
                raise RuntimeError("STRMGuard 尚未停止，请稍后重试")
        self._thread = self._guard = None

    def get_state(self):
        return bool(self._thread and self._thread.is_alive() and not self._error)

    def get_api(self):
        return []

    def get_form(self):
        fields = [
            ("host", "监听地址", "本机使用 127.0.0.1，Docker 映射时填 0.0.0.0"),
            ("port", "监听端口", "与 MediaWarp 端口不同"),
            (
                "upstream",
                "MediaWarp 地址",
                "例如 http://127.0.0.1:9000，填写实际地址，不带 /emby",
            ),
            ("key", "Emby API Key", "用于在服务端查询原始文件路径"),
            ("timeout", "Emby 失联释放时间（秒）", "至少 10 秒，需播放器持续上报进度"),
            ("pause", "Emby 暂停保留时间（秒）", "从首次暂停上报开始计算，至少 10 秒"),
        ]
        children = [
            {
                "component": "VSwitch",
                "props": {
                    "model": "enabled",
                    "label": "启用 STRM 单人播放",
                    "color": "primary",
                },
            },
            {
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal"},
                "text": "Emby 走本插件入口。本地视频不限。保存会清除当前会话，请在空闲时操作。",
            },
        ]
        for key, caption, hint in fields + [
            (
                "mp_port",
                "MoviePilot 原 Web 端口",
                "仅跨平台模式使用，填写宿主机上的 HTTP 端口",
            ),
            (
                "gateway_port",
                "MoviePilot 代理端口",
                "仅跨平台模式使用，供原 MoviePilot 域名反代转发",
            ),
        ]:
            if key == "mp_port":
                children.extend(
                    [
                        {
                            "component": "VSwitch",
                            "props": {
                                "model": "shared",
                                "label": "绿联与 Emby 共用名额",
                                "color": "primary",
                                "class": "mt-5",
                            },
                        },
                        {
                            "component": "VAlert",
                            "props": {"type": "warning", "variant": "tonal"},
                            "text": "仅限 Host 网络，需只读挂载 /var/ugreen/log 到 /run/strmguard/logs。绿联确认退出时释放，暂停或异常断开最多保留 1 小时。查询异常时跳过该项，可能出现并播。停用前先恢复反代。",
                        },
                    ]
                )
            children.append(
                {
                    "component": "VTextField",
                    "props": {
                        "model": key,
                        "class": "mt-5 mb-3",
                        "label": caption,
                        "hint": hint,
                        "persistent-hint": True,
                        "type": "password" if key == "key" else "text",
                    },
                }
            )
        children.extend(
            [
                {
                    "component": "VSwitch",
                    "props": {
                        "model": "history",
                        "label": "记录 STRM 播放历史",
                        "color": "primary",
                    },
                },
                {
                    "component": "VAlert",
                    "props": {"type": "info", "variant": "tonal"},
                    "text": "详情页显示最近 3 条。账号、片名和时间会写入插件日志，关闭后不再写入，已有日志保留。绿联需开启共用名额。",
                },
                {
                    "component": "VTextarea",
                    "props": {
                        "model": "aliases",
                        "label": "绿联 UID 昵称（可选）",
                        "hint": "每行一个，例如 1000=小明。留空显示 UID。",
                        "persistent-hint": True,
                        "rows": 2,
                        "class": "my-4",
                    },
                },
            ]
        )
        children.append(
            {
                "component": "VCheckbox",
                "props": {
                    "model": "unlock_once",
                    "label": "手动解除占用（勾选后保存，仅执行一次）",
                    "color": "warning",
                    "hint": "请先确认双方均已停止。清除本地占位和旧绿联记录的影响，Emby 活跃会话和新上报仍会拦截。",
                    "persistent-hint": True,
                },
            }
        )
        return [{"component": "VForm", "content": children}], DEFAULTS.copy()

    def get_page(self):
        guard = self._guard
        status = self._error or "未启用"
        if guard and self.get_state():
            lease = guard.active()
            status = "本地无占用，开播时核验" if guard.feed else "STRM 名额空闲"
            if lease:
                state = "已暂停" if lease.paused else "占用中"
                source = (
                    "绿联或直链入口"
                    if lease.owner == UGOS
                    else f"Emby 条目 {lease.item}"
                )
                status = f"STRM {state} · {source} · 若无新上报，约 {max(0, int(lease.expires - time.monotonic()))} 秒后释放"
            if guard.feed:
                status += f" · {guard.feed.status} · 查询异常 {guard.feed.errors} 次"
                status += f" · 内置日志读取，绿联失联保留 1 小时 · 已识别 Emby 探测 {guard.feed.probes} 次"
                status += f" · 绿联快速释放核验成功 {guard.close_hits} 次 · {guard.close_status}"
            if guard.released_at:
                status += " · 最近手动解锁 " + time.strftime(
                    "%m-%d %H:%M:%S", time.localtime(guard.released_at)
                )
            if guard.name_status:
                status += f" · 最近 Emby 账号识别：{guard.name_status}"
            if guard.lookup_errors:
                status += f" · 媒体路径查询异常放行 {guard.lookup_errors} 次"
            status += f" · 本次运行已拦截 {guard.blocked} 次请求"
            if guard.presentation.modified:
                status += (
                    f" · 综艺双版本展示已处理 {guard.presentation.modified} 次响应"
                )
            if guard.cooldown_hits:
                status += f" · 冷却命中 {guard.cooldown_hits} 次"
            if guard.blocked:
                detail = "、".join(
                    f"{name} {n} 次" for name, n in guard.reasons.items() if n
                )
                status += f"（{detail}） · 最近拦截原因：{guard.last_reason}"
        page = [
            {
                "component": "VAlert",
                "props": {
                    "type": "error"
                    if self._error
                    else (
                        "warning"
                        if guard and guard.feed and "异常" in guard.feed.status
                        else "info"
                    ),
                    "variant": "tonal",
                },
                "text": status,
            }
        ]
        if self._history_error:
            page.append(
                {
                    "component": "VAlert",
                    "props": {"type": "warning"},
                    "text": self._history_error,
                }
            )
        elif self._history:
            page.extend(self._history.page(self._aliases))
        return page
