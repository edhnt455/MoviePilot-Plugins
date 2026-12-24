# MoviePilot 插件集

在 MoviePilot 的插件市场添加以下第三方仓库地址，刷新后按插件名称搜索安装。

```text
https://github.com/edhnt455/MoviePilot-Plugins
```

## 插件目录

| 插件 | 功能 | 文档 |
| --- | --- | --- |
| [STRM 单人播放](plugins.v3/strmguard) | Emby 与绿联影视中心可共用一个 STRM 播放名额，本地视频不受限。 | [安装和配置](docs/strmguard/README.md) · [绿联接入](docs/strmguard/ugos.md) |

已添加旧版 STRMGuard 仓库的用户，请将插件市场中的地址更新为上方地址。插件 ID 仍为 `STRMGuard`，无需卸载。

## 添加插件

1. 在 `plugins.v3/<插件 ID 小写>/` 下创建插件，入口为 `__init__.py`，依赖写入同目录的 `pyproject.toml`。
2. 在 [package.v3.json](package.v3.json) 中用插件类名作为键登记插件，保持名称和版本与代码一致。
3. 在 `docs/<插件 ID 小写>/` 编写安装说明，在 `tests/test_<插件 ID 小写>/` 添加测试和 `__init__.py`，更新上方目录。

V3 使用 STRMGuard 2.0.0，V2 保留 [1.5.0](plugins.v2/strmguard)。两版沿用相同插件 ID 和配置字段。切换宿主前先备份配置并停止旧实例，避免两个代理争用端口。

## 本地验证

在仓库根目录使用 uv 运行，默认测试 V3。

```sh
uv run --no-project --python 3.14 --with 'aiohttp>=3.12,<4' python -m unittest discover -s tests -v
MP_GENERATION=v2 uv run --no-project --python 3.12 --with-requirements plugins.v2/strmguard/requirements.txt python -m unittest discover -s tests -v
```
