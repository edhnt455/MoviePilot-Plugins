import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock, patch

source = Path(__file__).resolve().parents[2] / "plugins.v3/varietylink/__init__.py"
spec = importlib.util.spec_from_file_location("varietylink_test", source)
plugin = importlib.util.module_from_spec(spec)
host = {
    spec.name: plugin,
    "app.sdk.plugin": Obj(_PluginBase=object),
    "app.sdk.events": Obj(eventmanager=Obj(register=lambda event: lambda f: f)),
    "app.sdk.services": Obj(MediaServerHelper=Mock(), StorageHelper=Mock()),
    "app.schemas.types": Obj(EventType=Obj(TransferComplete=1, WebhookMessage=2)),
}
with patch.dict(sys.modules, host):
    spec.loader.exec_module(plugin)
pairing = plugin.pairing


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.cfg = dict(
            plugin.DEFAULTS,
            enabled=True,
            server="test",
            storage="drive",
            library="123",
            cloud="/115",
        )
        for key in ("normal", "link", "strm"):
            (base / key).mkdir()
            self.cfg[key] = str(base / key)
        self.roots = [base / "link", base / "strm"]
        self.folders = [{"Id": "123", "Path": self.roots, "Name": "综艺"}]
        self.paths = [self.roots[0] / "节目.4K.mkv", self.roots[1] / "节目.4K.strm"]
        for p in self.paths:
            p.touch()
        self.index = {
            p: [
                {
                    "Id": str(i),
                    "SeriesId": str(i),
                    "ParentIndexNumber": 0,
                    "IndexNumber": 1,
                }
            ]
            for i, p in enumerate(self.paths, 1)
        }
        self.shows = {"1": "123", "2": "123"}
        self.api = Mock()
        self.sources = {
            "1": [pairing.Source("1", "File")],
            "2": [pairing.Source("2", "Http")],
        }
        self.api.sources.side_effect = self.sources.__getitem__
        self.api.merge.side_effect = lambda c, l: self.sources[c].extend(
            self.sources[l]
        )
        self.blocked = {}

    def inspect(self, request=True):
        return str(
            pairing.inspect_pair(
                self.api,
                [[p] for p in self.paths],
                self.index,
                self.shows,
                request,
                self.blocked,
                lambda: False,
            )
        )

    def test_special_and_duplicate(self):
        self.assertIn("可合并", self.inspect(False))
        self.inspect("3")
        self.api.merge.assert_not_called()
        self.assertIn("S00E01", self.inspect())
        self.assertIn("双源已关联", self.inspect())
        self.api.merge.assert_called_once_with("2", "1")

    def test_timeout(self):
        self.api.merge.side_effect = TimeoutError("secret")
        self.assertNotIn("secret", self.inspect())
        self.inspect()
        self.assertEqual(self.api.merge.call_count, 1)

    def test_conflicts(self):
        self.shows["2"] = "456"
        self.assertIn("冲突", self.inspect())
        self.shows["2"] = "123"
        row = self.index[self.paths[0]][0]
        for k, v in (
            ("ParentIndexNumber", None),
            ("IndexNumber", 2),
            ("IndexNumberEnd", 3),
        ):
            with patch.dict(row, {k: v}):
                self.assertIn("资料不足", self.inspect())
        self.index[self.paths[0]].append(row)
        self.assertIn("多候选", self.inspect())
        self.index.clear()
        self.assertIn("待 Emby", self.inspect())
        self.api.merge.assert_not_called()

    def test_other_sources(self):
        self.sources["1"].append(pairing.Source("3", "File"))
        self.assertIn("来源不明确", self.inspect())
        self.api.merge.assert_not_called()

    def test_files(self):
        local, cloud = self.roots
        (local / "节目.4K.mp4").touch()
        (local / "节目.HD.mkv").touch()
        (cloud / "节目.HD.strm").symlink_to(self.paths[0])
        files = pairing.inventory(self.roots)
        self.assertEqual(len(files), 2)
        self.assertEqual(len(files[Path("节目.4K")][0]), 2)
        self.assertFalse(files[Path("节目.HD")][1])

    def test_roots(self):
        self.assertEqual(pairing.validate(self.cfg, self.folders), self.roots)
        for k, v in (
            ("normal", self.cfg["link"]),
            ("cloud", "/a/../b"),
            ("library", "456"),
        ):
            with self.assertRaises(ValueError):
                pairing.validate(dict(self.cfg, **{k: v}), self.folders)

    def test_remote(self):
        plugin.StorageHelper.return_value.get_storage.return_value = Obj(
            id="drive", type="u115"
        )
        chain = Mock()
        with patch.dict(sys.modules, {"app.chain.storage": Obj(StorageChain=chain)}):
            method = chain.return_value.get_file_item_strict
            method.return_value = None
            self.assertEqual(plugin.remote_status(self.cfg, "a"), "未找到")
            method.return_value = Obj(path="/115/a", storage="drive", type="file")
            self.assertEqual(plugin.remote_status(self.cfg, "a"), "已找到")
            method.side_effect = TimeoutError
            self.assertEqual(plugin.remote_status(self.cfg, "a"), "服务不可用")

    def test_lifecycle(self):
        from threading import Event

        service = plugin.MediaServerHelper.return_value.get_service.return_value
        service.instance.get_emby_virtual_folders.return_value = self.folders
        plugin.StorageHelper.return_value.get_storage.return_value = Obj(
            id="drive", type="u115"
        )
        self.api.index.return_value = self.index, self.shows
        done = Event()
        self.api.client.close.side_effect = done.set
        app = plugin.VarietyLink()
        with (
            patch.object(plugin, "watch") as watcher,
            patch.object(plugin, "Emby", return_value=self.api),
        ):
            try:
                app.init_plugin(dict(self.cfg, auto=True))
                self.assertTrue(done.wait(2))
                self.api.merge.assert_not_called()
                done.clear()
                app.webhook(
                    Obj(
                        event_data={
                            "channel": "emby",
                            "event": "item.deleted",
                            "item_path": str(self.paths[1]),
                        }
                    )
                )
                app._schedule("/other/节目.4K.strm")
                self.assertFalse(app._pending)
                app.transfer(
                    Obj(
                        event_data={
                            "transferinfo": Obj(file_list_new=[str(self.paths[0])])
                        }
                    )
                )
                self.assertTrue(done.wait(3))
                self.api.merge.assert_called_once_with("2", "1")
                self.assertIn("双源已关联", str(app.get_page()))
            finally:
                app.stop_service()
            watcher.return_value.stop.assert_called_once()
            self.assertFalse(app.get_state())

    def test_manual_merge_requires_current_session(self):
        from threading import Event

        service = plugin.MediaServerHelper.return_value.get_service.return_value
        service.instance.get_emby_virtual_folders.return_value = self.folders
        plugin.StorageHelper.return_value.get_storage.return_value = Obj(
            id="drive", type="u115"
        )
        self.api.index.return_value = self.index, self.shows
        done = Event()
        self.api.client.close.side_effect = done.set
        app = plugin.VarietyLink()
        app.update_config = Mock(return_value=True)
        with (
            patch.object(plugin, "watch"),
            patch.object(plugin, "Emby", return_value=self.api),
        ):
            for code, calls in (("expired", 0), (plugin.SESSION, 1)):
                done.clear()
                try:
                    app.init_plugin(dict(self.cfg, merge=f"{code}/2"))
                    self.assertTrue(done.wait(2))
                    self.assertEqual(app.update_config.call_args.args[0]["merge"], "")
                    self.assertEqual(self.api.merge.call_count, calls)
                finally:
                    app.stop_service()

    def test_hidden_local_verified_by_path(self):
        self.index.pop(self.paths[0])
        self.sources["2"].append(
            pairing.Source("different-id", "File", str(self.paths[0]))
        )
        self.assertIn("双源已关联", self.inspect())
        self.sources["2"][-1] = pairing.Source("1", "File", "/other/show.mkv")
        self.assertIn("待核验", self.inspect())
        self.api.merge.assert_not_called()

    def test_hidden_strm_verified_without_disclosing_url(self):
        self.index.pop(self.paths[1])
        self.assertIn("待 Emby 入库", self.inspect())
        url = "https://example.invalid/file?signature=private"
        self.sources["1"].append(pairing.Source("abc", "Http", url))
        self.assertIn("待核验", self.inspect())
        self.paths[1].write_text(url + "\n")
        status = self.inspect()
        self.assertIn("双源已关联", status)
        self.assertNotIn("private", status)
        self.sources["1"].append(pairing.Source("extra", "Http", url))
        self.assertIn("待核验", self.inspect())
        self.api.merge.assert_not_called()

    def test_readback_falls_back_to_local(self):
        def merge(cloud, local):
            self.sources[local].extend(self.sources.pop(cloud))

        self.api.merge.side_effect = merge
        self.assertIn("双源已关联", self.inspect())
        self.api.merge.assert_called_once()

    def test_page_grouping(self):
        rows = [
            plugin.Row(
                Path("show/4K"),
                pairing.Result("可合并", ("123", 0, 3), "节目", "2", "1"),
                1,
                1,
                "未查询",
                "opaque",
            ),
            plugin.Row(
                Path("show/HD"), pairing.Result("仅 STRM"), 0, 1, "未查询", "missing"
            ),
        ]
        data = str(
            plugin.render(rows, "共 2 组", "demo", "plugin/VarietyLink/manage", True)
        )
        for label in (
            "特别季",
            "第 3 集",
            "节目",
            "仅看异常与缺失 · 1",
            "仅 STRM",
            "合并双源",
            "查询 115",
            "全部重查",
            "待确认节目",
        ):
            self.assertIn(label, data)
        self.assertNotIn("'action': 'merge', 'token': 'missing'", data)
        self.assertNotIn("'action': 'remote', 'token': 'missing'", data)

    def test_admin_action_revalidates_and_rejects_replay(self):
        from threading import Event

        class Rejected(Exception):
            pass

        service = plugin.MediaServerHelper.return_value.get_service.return_value
        service.instance.get_emby_virtual_folders.return_value = self.folders
        plugin.StorageHelper.return_value.get_storage.return_value = Obj(
            id="drive", type="u115"
        )
        self.api.index.return_value = self.index, self.shows
        done = Event()
        self.api.client.close.side_effect = done.set
        app = plugin.VarietyLink()
        with (
            patch.object(plugin, "watch"),
            patch.object(plugin, "Emby", return_value=self.api),
            patch.dict(sys.modules, {"fastapi": Obj(HTTPException=Rejected)}),
        ):
            try:
                app.init_plugin(dict(self.cfg, auto=True))
                self.assertTrue(done.wait(2))
                with self.assertRaises(Rejected):
                    app.manage(
                        {"action": "merge", "token": "fake", "path": "/tmp/file"}
                    )
                app.manage({"action": "refresh", "token": ""})
                self.api.merge.assert_not_called()
                command = {"action": "merge", "token": app._rows[0].token}
                self.index[self.paths[0]][0]["Id"] = "5"
                self.sources["5"] = [pairing.Source("5", "File")]
                app.manage(command)
                self.api.merge.assert_not_called()
                self.assertIn("条目已变化", str(app.get_page()))
                app.manage({"action": "inspect", "token": app._rows[0].token})
                command["token"] = app._rows[0].token
                app.manage(command)
                self.api.merge.assert_called_once_with("2", "5")
                with self.assertRaises(Rejected):
                    app.manage(command)
            finally:
                app.stop_service()

    def test_stale_listing_and_unavailable_source(self):
        self.sources.pop("1")
        self.assertIn("来源查询失败", self.inspect())
        self.sources["2"].append(pairing.Source("1", "File"))
        self.assertIn("双源已关联", self.inspect())
        self.api.merge.assert_not_called()

    def test_presentation_snapshot(self):
        for items in self.index.values():
            items[0]["ServerId"] = "server"
        self.sources["1"] = [pairing.Source("mediasource_1", "File")]
        self.sources["2"] = [pairing.Source("mediasource_2", "Http")]
        self.assertIn("可合并", self.inspect(False))
        self.sources["2"].extend(self.sources["1"])
        result = pairing.inspect_pair(
            self.api,
            [[p] for p in self.paths],
            self.index,
            self.shows,
            False,
            {},
            lambda: False,
        )
        row = Obj(result=result)
        server, pairs = pairing.presentation_index([row], self.index)
        self.assertEqual(server, "server")
        self.assertEqual(pairs, {"1": ("2", "1", 0, 1), "2": ("2", "1", 0, 1)})
        self.assertIsNone(pairing.presentation_index([row, row], self.index))
        self.index[self.paths[0]][0]["ServerId"] = "other"
        self.assertIsNone(pairing.presentation_index([row], self.index))
