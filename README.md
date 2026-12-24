# MoviePilot 插件集

在 MoviePilot 的插件市场添加以下第三方仓库地址，刷新后按插件名称搜索安装。

```text
https://github.com/edhnt455/MoviePilot-Plugins
```

## 插件目录

| 插件 | 功能 | 文档 |
| --- | --- | --- |
| [STRM 单人播放](plugins.v2/strmguard) | Emby 与绿联影视中心可共用一个 STRM 播放名额，本地视频不受限。 | [安装和配置](docs/strmguard/README.md) · [绿联接入](docs/strmguard/ugos.md) |

已添加旧版 STRMGuard 仓库的用户，请将插件市场中的地址更新为上方地址。插件 ID 仍为 `STRMGuard`，无需卸载。

## 添加插件

1. 在 `plugins.v2/<插件 ID 小写>/` 下创建插件，入口为 `__init__.py`，依赖随插件放在同目录。
2. 在 [package.v2.json](package.v2.json) 中用插件类名作为键登记插件，保持名称和版本与代码一致。
3. 在 `docs/<插件 ID 小写>/` 编写安装说明，在 `tests/test_<插件 ID 小写>/` 添加测试和 `__init__.py`，更新上方目录。

在仓库根目录使用 Python 3.12 安装各插件依赖并运行测试。

```sh
python -m pip install -r plugins.v2/strmguard/requirements.txt
python -m unittest discover -s tests -v
```
