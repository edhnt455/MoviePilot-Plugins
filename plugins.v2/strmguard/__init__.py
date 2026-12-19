import asyncio
import threading
import time
from urllib.parse import urlsplit

from aiohttp import web
from app.log import logger
from app.plugins import _PluginBase

from .guard import Guard

DEFAULTS = {
    "enabled": False,
    "host": "127.0.0.1",
    "port": "19090",
    "upstream": "",
    "key": "",
    "timeout": "120",
    "pause": "300",
}


class STRMGuard(_PluginBase):
    plugin_name = "STRM 单人播放"
    plugin_desc = "在 MediaWarp 前限制 STRM 同时播放，本地视频不占用名额。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/cloud.png"
    plugin_version = "1.0.0"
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
            guard = Guard(
                upstream, cfg["key"].strip(), int(cfg["timeout"]), int(cfg["pause"])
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
            try:
                await runner.setup()
                await web.TCPSite(runner, host, port).start()
                ready.set()
                while not self._stop.is_set():
                    await asyncio.sleep(0.2)
            finally:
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
            ("timeout", "失联释放时间（秒）", "至少 10 秒，需播放器持续上报进度"),
            ("pause", "暂停保留时间（秒）", "从首次暂停上报开始计算，至少 10 秒"),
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
                "text": "两端均须通过本插件访问。不同登录会话共用一个 STRM 名额，本地视频不限。保存配置会清除占用。",
            },
        ]
        for key, label, hint in fields:
            children.append(
                {
                    "component": "VTextField",
                    "props": {
                        "model": key,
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
            status = "STRM 名额空闲"
            if lease:
                state = "已暂停" if lease.paused else "占用中"
                status = f"STRM {state} · 条目 {lease.item} · 若无新上报，约 {max(0, int(lease.expires - time.monotonic()))} 秒后释放"
            status += f" · 本次运行已拦截 {guard.blocked} 次请求"
        return [
            {
                "component": "VAlert",
                "props": {
                    "type": "error" if self._error else "info",
                    "variant": "tonal",
                },
                "text": status,
            }
        ]
