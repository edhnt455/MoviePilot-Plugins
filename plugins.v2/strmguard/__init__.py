import asyncio
import threading
import time
from urllib.parse import urlsplit

from aiohttp import web
from app.log import logger
from app.plugins import _PluginBase

from .guard import Guard
from .shared import UGOS

DEFAULTS = {
    "enabled": False,
    "host": "127.0.0.1",
    "port": "19090",
    "upstream": "",
    "key": "",
    "timeout": "120",
    "ugos_timeout": "20",
    "pause": "300",
    "shared": False,
    "fast_close": False,
    "log_mode": False,
    "db_role": "strmguard_reader",
    "mp_port": "23000",
    "gateway_port": "19091",
}


class STRMGuard(_PluginBase):
    plugin_name = "STRM 单人播放"
    plugin_desc = "在 MediaWarp 前限制 STRM 同时播放，本地视频不占用名额。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/cloud.png"
    plugin_version = "1.4.0"
    plugin_author = "edhnt455"
    author_url = "https://github.com/edhnt455"
    plugin_config_prefix = "strmguard_"
    plugin_order = 30
    _thread = None
    _guard = None
    _error = ""

    def init_plugin(self, config=None):
        self.stop_service()
        self._error = ""
        cfg = {**DEFAULTS, **(config or {})}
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
                log_mode=cfg["log_mode"] is True,
                fast_close=cfg["fast_close"] is True,
                ugos_timeout=int(cfg["ugos_timeout"]) if mp else 20,
                role=(cfg["db_role"] or "").strip() or DEFAULTS["db_role"],
            )
        except (ValueError, TypeError, AttributeError):
            self._error = (
                "请检查监听地址、端口、MediaWarp 地址、Emby API Key 和超时设置。"
            )
            logger.error(self._error)
            return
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
        for key, label, hint in fields + [
            (
                "mp_port",
                "MoviePilot 原 Web 端口",
                "仅跨平台模式使用，填写宿主机上的 HTTP 端口",
            ),
            (
                "db_role",
                "绿联数据库角色",
                "仅数据库模式使用，填写已获授权的只读角色，需可查询播放历史视图。插件不会创建账号。",
            ),
            (
                "ugos_timeout",
                "绿联与直链释放时间（秒）",
                "默认 20 秒，至少 10 秒。按最后一次绿联记录或直链占位计时，电视端上报较慢时请调大。",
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
                                "label": "绿联与 Emby 共用名额（按需查询）",
                                "color": "primary",
                                "class": "mt-5",
                            },
                        },
                        {
                            "component": "VAlert",
                            "props": {"type": "warning", "variant": "tonal"},
                            "text": "仅限 Host 网络，默认查询本机数据库。纯日志模式需只读挂载绿联日志目录到 /run/strmguard/logs，启用后忽略数据库角色和快速释放开关。查询异常时跳过该项，可能出现并播。停用前先恢复反代。",
                        },
                    ]
                )
            if key == "db_role":
                children.append(
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "log_mode",
                            "label": "纯日志模式（优先内置读取，未挂载目录时兼容旧版服务）",
                            "color": "primary",
                            "class": "mt-5",
                        },
                    }
                )
            if key == "ugos_timeout":
                children.append(
                    {
                        "component": "VSwitch",
                        "props": {
                            "model": "fast_close",
                            "label": "绿联退出快速释放（实验性，需只读挂载转码日志）",
                            "color": "primary",
                            "class": "mt-5",
                        },
                    }
                )
            children.append(
                {
                    "component": "VTextField",
                    "props": {
                        "model": key,
                        "class": "mt-5 mb-3",
                        "label": label,
                        "hint": hint,
                        "persistent-hint": True,
                        "type": "password" if key == "key" else "text",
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
                status += f" · 绿联与直链释放时间 {guard.ugos_timeout} 秒"
                status += f" · 已识别 Emby 探测 {guard.feed.probes} 次"
            if guard.log_mode:
                status += " · 纯日志模式，直链首次占位至少 30 秒"
                status += " · 内置日志读取" if guard.logs else " · 旧版服务 19092"
            if guard.fast_close:
                status += f" · 绿联快速释放核验成功 {guard.close_hits} 次 · {guard.close_status}"
            if guard.lookup_errors:
                status += f" · 媒体路径查询异常放行 {guard.lookup_errors} 次"
            status += f" · 本次运行已拦截 {guard.blocked} 次请求"
            if guard.cooldown_hits:
                status += f" · 冷却命中 {guard.cooldown_hits} 次"
            if guard.blocked:
                detail = "、".join(
                    f"{name} {n} 次" for name, n in guard.reasons.items() if n
                )
                status += f"（{detail}） · 最近拦截原因：{guard.last_reason}"
        return [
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
