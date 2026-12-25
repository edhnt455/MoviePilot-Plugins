import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def load_plugin():
    path = Path(__file__).resolve().parents[2] / "plugins.v3/autobonusexchange/__init__.py"
    spec = importlib.util.spec_from_file_location("autobonusexchange", path)
    plugin = importlib.util.module_from_spec(spec)
    dependencies = {
        name: Mock()
        for name in (
            "pytz", "app.core.config", "app.db.site_oper", "app.helper.sites",
            "app.log", "app.schemas.types", "app.utils.http", "app.utils.string",
            "apscheduler.schedulers.background", "apscheduler.triggers.cron",
        )
    }
    dependencies["app.plugins"] = Mock(_PluginBase=object)
    with patch.dict(sys.modules, dependencies):
        spec.loader.exec_module(plugin)
    return plugin


plugin = load_plugin()


class LargestTierTest(unittest.TestCase):
    def setUp(self):
        self.exchange = plugin.AutoBonusExchange()
        self.exchange._strategy = "largest_tier"
        self.adapter = plugin.NexusPHPBonusAdapter()

    def shop(self, disabled="", bonus=1000, download_disabled=False):
        def form(option, name, cost, button="兑换", blocked=False):
            state = 'class="disabled"' if blocked else ""
            return (
                '<form action="?action=exchange" method="post">'
                f'<input name="option" value="{option}"><h1>{name}</h1>'
                f'<td align="center">{cost}</td>'
                f'<input type="submit" value="{button}" {state}></form>'
            )

        html = (
            f"魔力值：<span>{bonus:,}.0</span>"
            + form(1, "增加 20 GB 上传量", 30)
            + form(2, "增加 1 TiB 上傳量", 600, disabled or "兑换", bool(disabled))
            + form(3, "增加 20 GB 下载量", 30)
            + form(4, "增加 100 GiB 下載量", 200, blocked=download_disabled)
            + form(5, "捐赠 5 TiB 上传量", 800)
        )
        info = self.adapter.parse_bonus_page(html)
        info["user_ratio"] = 3
        return info

    def test_shop_balance_uses_same_parser_as_exchange_confirmation(self):
        for html, expected in (
            ("魔力值：<span>211,557.0</span>", 211557.0),
            ("魔力值（当前 0", 0.0),
            ("当前    387,176.0            ）换东东！", 387176.0),
            ("[使用</a>]: 7,105,672.0", 7105672.0),
            ("<h1>增加 100 GB 上传量</h1>", None),
        ):
            with self.subTest(html=html):
                self.assertEqual(self.adapter.parse_bonus_page(html)["current_bonus"], expected)
                self.assertEqual(self.adapter._parse_page_bonus(html), expected)

    def test_login_page_detection(self):
        self.assertTrue(self.adapter.is_login_page(
            '<form action="takelogin.php"><input type="password"></form>'))
        self.assertFalse(self.adapter.is_login_page('<a href="login.php">登录</a>'))

    def test_missing_balance_stops_before_submitting(self):
        request = Mock()
        request.get_res.return_value = Mock(status_code=200, text='<form action="?action=exchange">')
        shop = self.shop()
        shop["current_bonus"] = None
        self.exchange._fetch_bonus_info = Mock(return_value=(shop, None))
        with patch.object(plugin, "RequestUtils", return_value=request):
            _, result = self.exchange._exchange_site({
                "name": "测试站", "url": "https://example.invalid/", "cookie": "fake",
            })
        self.assertEqual(result["status"], "failed")
        self.assertIn("无法从商店页面识别当前魔力值", result["error"])
        request.post_res.assert_not_called()

    def test_largest_upload_and_download(self):
        self.exchange._exchange_type = "download"
        for label, option in (("", 2), ("分享率过高", 4), ("Share ratio is too high", 4)):
            with self.subTest(label=label):
                item, reason = self.exchange._pick_next_step(self.shop(label))
                self.assertEqual(item["option"], option)
                self.assertEqual(reason, "")

    def test_no_smaller_tier_or_download_on_other_blocks(self):
        self.exchange._keep_balance = 100
        for info in (
            self.shop(bonus=699),
            self.shop("分享率过高", bonus=299),
            self.shop("分享率过高", download_disabled=True),
            self.shop("魔力不足"),
            self.shop("已达每日次数上限"),
        ):
            with self.subTest(info=info):
                item, reason = self.exchange._pick_next_step(info)
                self.assertIsNone(item)
                self.assertTrue(self.exchange._is_benign_stop(reason), reason)

    def test_switches_to_download_then_back_to_upload_after_refresh(self):
        self.exchange._max_steps = 3
        self.exchange._rate_limit_ms = 0
        request = Mock()
        request.get_res.return_value = Mock(status_code=200, text='<form action="?action=exchange">')
        shop_states = [
            self.shop(bonus=2000),
            self.shop("分享率已很高", bonus=1400),
            self.shop(bonus=1200),
            self.shop(bonus=600),
            self.shop(bonus=600),
        ]
        self.exchange._fetch_bonus_info = Mock(side_effect=[(info, None) for info in shop_states])
        with (
            patch.object(plugin, "RequestUtils", return_value=request),
            patch.object(plugin.NexusPHPBonusAdapter, "exchange_item", return_value={"success": True}) as buy,
        ):
            _, result = self.exchange._exchange_site({
                "name": "测试站", "url": "https://example.invalid/", "cookie": "fake",
            })
        self.assertEqual([call.kwargs["item_id"] for call in buy.call_args_list], [2, 4, 2])
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["bonus_after"], 600)

    def test_dry_run_only_previews_current_next_step(self):
        result = {}
        with patch.object(self.exchange, "_latest_site_traffic", return_value=None):
            self.exchange._dry_run_site("测试站", "", self.shop("分享率过高"), result)
        self.assertEqual(result["dry_run"]["steps"], 1)
        self.assertEqual(result["dry_run"]["cost"], 200)
