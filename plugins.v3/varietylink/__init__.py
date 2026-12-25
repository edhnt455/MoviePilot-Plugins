from contextlib import suppress
from pathlib import Path
from secrets import token_hex
from threading import Event, Lock, Thread

from app.schemas.types import EventType
from app.sdk.events import eventmanager
from app.sdk.plugin import _PluginBase
from app.sdk.services import MediaServerHelper, StorageHelper

from .page import Row, render
from .pairing import Emby, Result, inspect_pair, inventory, presentation_index, validate

# 旧配置在进程重启时不能重新触发写操作。
SESSION = token_hex(4)
DEFAULTS = {
    "enabled": False,
    "auto": False,
    "presentation": True,
    "server": "",
    "library": "",
    "storage": "",
    "normal": "",
    "link": "",
    "strm": "",
    "cloud": "",
    "check": "",
    "merge": "",
}


def watch(root, callback):
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event):
            if not event.is_directory and event.event_type in (
                "created",
                "modified",
                "closed",
                "moved",
            ):
                path = event.dest_path or event.src_path
                if Path(path).suffix.lower() == ".strm":
                    callback(path)

    observer = Observer()
    observer.schedule(Handler(), str(root), recursive=True)
    observer.start()
    return observer


def remote_status(cfg, path):
    try:
        from app.chain.storage import StorageChain

        storage = StorageHelper().get_storage(cfg["storage"])
        if storage.id != cfg["storage"] or storage.type != "u115":
            raise ValueError
        target = Path(cfg["cloud"]) / path
        item = StorageChain().get_file_item_strict(storage=storage.id, path=target)
        if item is None:
            return "未找到"
        if (
            item.storage == storage.id
            and item.type == "file"
            and Path(item.path) == target
        ):
            return "已找到"
    except Exception:  # noqa: BLE001 - 存储提供方异常可能包含凭据
        return "服务不可用"
    return "服务不可用"


def field(data, key):
    return data.get(key) if isinstance(data, dict) else getattr(data, key, None)


class VarietyLink(_PluginBase):
    plugin_name = "综艺双版本助手"
    plugin_desc = "核对综艺本地版与 115 STRM，按需合并 Emby 播放来源。"
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/cloud.png"
    plugin_version = "1.1.0"
    plugin_author = "edhnt455"
    author_url = "https://github.com/edhnt455"
    plugin_config_prefix = "varietylink_"
    plugin_order = 31
    _worker = None
    _observer = None
    _status = "未启用"
    _rows = ()
    _presentation = None

    def init_plugin(self, config=None):
        self.stop_service()
        self._presentation = None
        self._rows = ()
        self._status = "未启用"
        cfg = {k: (config or {}).get(k, v) for k, v in DEFAULTS.items()}
        if cfg["enabled"] is not True:
            return
        try:
            merge, check = cfg["merge"] or "", cfg["check"] or ""
            cfg.update(merge="", check="")
            if (merge or check) and self.update_config(cfg) is False:
                raise ValueError
            if merge:
                prefix, _, item = merge.partition("/")
                merge = item if prefix == SESSION else ""
                self._expired = not merge
            else:
                self._expired = False
            if merge and not (merge.isascii() and merge.isdigit()):
                raise ValueError
            service = MediaServerHelper().get_service(cfg["server"], "emby")
            storage = StorageHelper().get_storage(cfg["storage"])
            if storage.type != "u115" or storage.id != cfg["storage"]:
                raise ValueError
            self._instance = service.instance
            self._roots = validate(cfg, self._instance.get_emby_virtual_folders())
            self._cfg = cfg
            self._pending = set()
            self._lock = Lock()
            self._scan_lock = Lock()
            self._blocked = {}
            self._notified = set()
            self._wake = Event()
            self._stop = Event()
            self._status = "正在检查"
            self._observer = watch(self._roots[1], self._schedule)
            self._worker = Thread(target=self._run, args=(merge, check), daemon=True)
            self._worker.start()
        except Exception:  # noqa: BLE001 - 隔离宿主和监听器启动异常
            self.stop_service()
            self._status = "启动失败，请检查服务、存储、目录挂载和监听权限"

    def _schedule(self, value):
        if not value or not self._observer:
            return
        path = Path(value)
        if ".." in path.parts:
            return
        for root in self._roots:
            if path.is_relative_to(root) and path != root:
                with self._lock:
                    self._pending.add(path.relative_to(root).with_suffix(""))
                    self._wake.set()

    @eventmanager.register(EventType.TransferComplete)
    def transfer(self, event):
        info = field(event.event_data, "transferinfo")
        for path in field(info, "file_list_new") or []:
            self._schedule(path)
        self._schedule(field(field(info, "target_item"), "path"))

    @eventmanager.register(EventType.WebhookMessage)
    def webhook(self, event):
        data = event.event_data
        if field(data, "channel") == "emby" and field(data, "event") in (
            "library.new",
            "item.added",
        ):
            self._schedule(field(data, "item_path"))

    def _run(self, merge, check):
        changed = set()
        while not self._stop.is_set():
            with self._scan_lock:
                if self._stop.is_set():
                    return
                self._scan(changed, merge, check, automatic=bool(changed))
            merge = check = ""
            self._wake.wait()
            if self._stop.wait(0.8):
                return
            with self._lock:
                changed, self._pending = self._pending, set()
                self._wake.clear()

    def _scan(self, changed, merge="", check="", automatic=False):
        api = None
        errors = set()
        try:
            api = Emby(self._instance)
            files = inventory(self._roots)
            index, shows = api.index(self._cfg["library"], self._stop.is_set)
            rows = {r.key: r for r in self._rows if changed and r.key not in changed}
            matched = False
            for key, sides in sorted(files.items()):
                if self._stop.is_set():
                    return
                if changed and key not in changed:
                    continue
                requested = merge or (automatic and self._cfg["auto"] is True)
                result = inspect_pair(
                    api,
                    sides,
                    index,
                    shows,
                    requested,
                    self._blocked,
                    self._stop.is_set,
                )
                matched |= bool(
                    merge
                    and result.cloud
                    == (merge.cloud if isinstance(merge, Result) else merge)
                )
                remote = "未查询"
                if check == str(key) and len(sides[0]) == 1:
                    remote = remote_status(
                        self._cfg, sides[0][0].relative_to(self._roots[0])
                    )
                rows[key] = Row(
                    key, result, len(sides[0]), len(sides[1]), remote, token_hex(16)
                )
            self._rows = tuple(rows[k] for k in sorted(rows))
            if self._cfg["presentation"] is True:
                self._presentation = presentation_index(self._rows, index)
            for row in self._rows:
                if (
                    "失败" in row.result.state
                    or "未确认" in row.result.state
                    or row.remote == "服务不可用"
                ):
                    errors.add((row.key, row.result.state, row.remote))
            self._status = (
                f"共 {len(rows)} 组，异常或缺失 {sum(r.problem for r in self._rows)} 组"
            )
            if self._expired:
                self._status += " · 合并码无效或已过期，未执行"
                self._expired = False
            if merge and not matched:
                self._status += " · 未匹配指定云端 ID"
            if check and not any(
                str(k) == check and len(v[0]) == 1 for k, v in files.items()
            ):
                self._status += " · 未找到唯一的本地文件"
        except Exception:  # noqa: BLE001 - 不输出含连接信息的第三方异常
            self._presentation = None
            errors = self._notified | {("scan",)}
            self._status = "检查失败，请核对目录和 Emby 连接。下方保留上次结果"
        finally:
            if api:
                api.client.close()
        if errors - self._notified and not self._stop.is_set():
            with suppress(Exception):
                self.post_message(title=self.plugin_name, text=self._status)
        self._notified = errors

    def stop_service(self):
        if self._observer:
            self._stop.set()
            self._wake.set()
            self._observer.stop()
            self._observer.join()
            self._observer = None
        if self._worker and self._worker.is_alive():
            self._worker.join()
        if self._worker:
            with self._scan_lock:
                self._worker = None

    def get_state(self):
        return bool(self._worker and self._worker.is_alive())

    def variety_presentation(self):
        if self.get_state() and not self._stop.is_set():
            return self._presentation
        return None

    def get_api(self):
        from app.api.dependencies.auth import get_current_active_superuser
        from fastapi import Depends

        return [
            {
                "path": "/manage",
                "methods": ["POST"],
                "auth": "bear",
                "dependencies": [Depends(get_current_active_superuser)],
                "endpoint": self.manage,
                "summary": "综艺双版本管理",
            }
        ]

    def manage(self, payload: dict):
        from fastapi import HTTPException

        action = payload.get("action")
        if set(payload) != {"action", "token"} or action not in (
            "refresh",
            "inspect",
            "remote",
            "merge",
        ):
            raise HTTPException(400, "无效操作")
        if not self.get_state():
            raise HTTPException(409, "插件未运行")
        with self._scan_lock:
            if self._stop.is_set():
                raise HTTPException(409, "插件已停止")
            if action == "refresh":
                self._scan(set())
            else:
                row = next((r for r in self._rows if r.token == payload["token"]), None)
                if (
                    not row
                    or (action == "merge" and not row.mergeable)
                    or (action == "remote" and row.local != 1)
                ):
                    raise HTTPException(409, "条目已变化，请刷新")
                self._scan(
                    {row.key},
                    merge=row.result if action == "merge" else "",
                    check=str(row.key) if action == "remote" else "",
                )
            return {"success": True, "message": self._status}

    def get_form(self):
        services = MediaServerHelper().get_services(type_filter="emby")
        options = {
            "server": [(name, name) for name in services],
            "library": [
                (f"{name} / {f['Name']}", str(f["Id"]))
                for name, s in services.items()
                if s.instance
                for f in s.instance.get_emby_virtual_folders()
            ],
            "storage": [
                (s.name or s.id, s.id)
                for s in StorageHelper.get_storagies()
                if s.type == "u115"
            ],
        }
        children = []
        labels = (
            "启用",
            "新事件自动合并",
            "通过 STRMGuard 2.1+ 合并展示，优先 115 云端",
            "Emby 服务",
            "综艺库（选择对应服务）",
            "115 存储",
            "Normal 根目录",
            "Link 根目录",
            "Strm 根目录",
            "115 Link 根目录",
            "本次查询 115（详情中的相对路径，不含扩展名）",
            "本次重新合并（详情中的合并码/云端条目 ID）",
        )
        for key, label in zip(DEFAULTS, labels, strict=True):
            props = {"model": key, "label": label}
            component = "VSwitch" if isinstance(DEFAULTS[key], bool) else "VTextField"
            if key in options:
                component = "VSelect"
                props["items"] = [{"title": t, "value": v} for t, v in options[key]]
            children.append({"component": component, "props": props})
        return [{"component": "VForm", "content": children}], DEFAULTS.copy()

    def get_page(self):
        page = render(
            self._rows,
            self._status,
            SESSION,
            f"plugin/{type(self).__name__}/manage",
            self.get_state(),
        )

        if self.get_state() and self._cfg["presentation"] is True:
            count = len(self._presentation[1]) // 2 if self._presentation else 0
            page.insert(
                1,
                {
                    "component": "div",
                    "text": f"已核验 {count} 组双源。通过 STRMGuard 2.1+ 入口可合并展示，默认优先 115 云端。直连 Emby 保留原样。",
                },
            )
        return page
