# VarietyLink 综艺双版本助手 · v1.1 实施方案

当前为本地开发版，尚未发布。插件只管理一个综艺库，负责本地与 STRM 配对、Emby 双源合并和状态管理。唯一的媒体写操作是合并已核验的 Emby 条目。

## 1. 用户流程与职责

| 环节 | 负责方 | 预期行为 |
| --- | --- | --- |
| 下载、整理、洗版 | MoviePilot | 从 Normal 硬链接到 Link，Emby 可先收录本地版 |
| 上传与指针生成 | 115 STRM 助手 | 上传 Link 到网盘，保留本地文件，在 Strm 下生成对应指针。漏传和补建也在该助手处理 |
| 配对与合并 | VarietyLink | 核验同一集的两个版本，优先提交云端条目，回读播放来源 |
| 查看与修复 | VarietyLink | 显示缺失版本、入库状态、关联结果及异常，允许管理员重查和重新合并 |
| 删除与下载任务清理 | Emby 和现有清理插件 | 用户在 Emby 发起删除，具体联动取决于外部插件配置与验收结果 |

取消原第三步及 `cleanup.py`。VarietyLink 忽略删除事件，不触发其他插件清理，不提供联删开关、残留删除、上传取消或补清功能。不操作下载器、订阅、历史记录或媒体文件。外部插件即使未启用，也不由 VarietyLink 接管。

## 2. 当前实现

- [插件入口](../../plugins.v3/varietylink/__init__.py)负责配置、事件、状态页和停止监听。启用与自动合并默认关闭。启动时只读检查，监听整理完成、STRM 创建、写入和移入，以及带路径的 Emby 入库事件。文件先到时等待后续事件或手动重查，不轮询。
- [配对逻辑](../../plugins.v3/varietylink/pairing.py)按 Link、Strm 相对路径去掉最终扩展名匹配，保留画质标记。核对节目 TMDB ID、季和集，特别季 0 有效。多候选、越界、身份冲突或来源不明时跳过。
- 合并前查询 PlaybackInfo。已关联则跳过，否则仅对核验通过的一对来源调用 `POST /Videos/MergeVersions`，云端 ID 在前，回读验证。失败不自动重发。页面只在核验成功时显示「双源已关联」。
- [管理页](../../plugins.v3/varietylink/page.py)按节目、季、集展示，保留画质和相对路径，提供状态统计、异常与缺失分组、全量及单条重查、单条查询 115 和合并。管理接口依赖宿主管理员鉴权，按短期标识重新核对目标，拒绝客户端传入路径。
- 合并后回读优先核对云端条目，必要时再查本地条目。后续只剩一个可见条目时，核对两种协议及目标路径或 STRM 内容。证据不足时不合并。未解决的异常保留在对应条目上，重复失败通知去重。
- 配置步骤见[安装说明](README.md)。当前要求 Emby 与 MoviePilot 使用相同的 Link 和 Strm 绝对路径。Normal 只参与根目录校验。沿用宿主凭据，不保存密钥、Cookie 或签名播放地址。不建独立数据库，不另建播放代理。

### 客户端展示

STRMGuard 2.1 通过 MoviePilot 的插件管理器读取 VarietyLink 1.1 的进程内配对。只共享服务器标识、条目 ID 和季集号。核对上游服务器后，在现有入口内处理剧集列表和 PlaybackInfo。相同响应中两个已核验条目保留云端一行，来源按「☁️ 115云端」「💾 本地」排列，显式选本地时尊重选择。保持原播放链接、鉴权、单人名额和视频转发流程。详见[使用限制与回滚](README.md)。

## 3. 剩余验证与优化

- 本地已覆盖合并后隐藏任一版本、来源不一致及过期操作。发布前在隔离库核对 Emby 实际返回的来源 ID、协议和路径，验证不同画质以及重启后的识别结果。
- 在 MoviePilot 内验证管理页渲染、管理员与普通账号权限、按钮回显和监听重载。当前每批事件和手动重查读取全库索引，按真实库规模评估是否优化。

## 4. 现有清理插件的独立核查

115 STRM 助手 3.1.0 已补充综艺 Strm 到网盘 Link 的同步删除映射并回读确认，上传后仍保留本地文件。原有强制删除文件开关开启，匹配事件可能删除网盘原件。清理硬链接 2.3.3 的映射保持原样。媒体文件同步删除 2.0.3 已启用 Webhook 和源文件删除。下载器文件同步 2.0.0、自动删种 2.3 也已启用。定时删种不能证明 Emby 删除后会立即清理任务。

这些配置没有证明综艺联删已经生效。实际删除效果需在隔离环境核验，避免重复配置。检查整部、整季、跨季种子、跨库同 ID 和扫描移除的影响。不得用生产节目测试。外部清理链路不属于 VarietyLink 发布验收，插件也无法限制其他插件的删除范围。

## 5. 验收与发布

先运行[自动化测试](../../tests/test_varietylink/)，再用独立测试库、测试文件和有权限的客户端账号联调。

```sh
uv run --no-project --python 3.14 --with 'aiohttp>=3.12,<4' python -m unittest discover -s tests/test_varietylink -v
uv run --no-project --python 3.14 --with 'aiohttp>=3.12,<4' python -m unittest discover -s tests -v
uv run --no-project --python 3.14 --with httpx --with watchdog python tests/test_varietylink/smoke.py
uv run --no-project --python 3.14 --with fastapi --with httpx python tests/test_varietylink/admin_smoke.py
```

| 场景 | 验收条件 |
| --- | --- |
| 正常入库、延迟上传 | 本地先可用，上传后硬链接保留，后续入库事件能完成配对，重复事件不重复合并 |
| 多画质与异常 | 不同画质独立显示，缺季号、身份冲突、越界和多候选均不误合并，网盘离线不报文件缺失 |
| 合并与重启 | 记录列表条数、来源 ID 和协议，手动重查与重启后不重复写入 |
| 实际播放 | 分别记录来源名称、默认选择和手动切换结果。目标是优先「☁️ 115云端」、可切换「💾 本地」。优先提交不保证客户端顺序或名称，不重命名做种文件，不反复探测播放 |
| 删除事件 | 模拟整部、整季、单集及单版本删除，确认 VarietyLink 不发起合并、删除或下载器调用 |

前期单集副本测试曾在合并后看到 File 和 Http 两路来源，列表仍有两条，云端后来出现 HTTP 429。该结果不能替代当前插件的实机验收。

无需数据库迁移。回滚时关闭插件、停止监听并恢复前一版本。关闭插件不会撤销已完成的 Emby 合并。远程推送和真实环境部署另行确认。

## 6. 接口依据

- [MoviePilot V3.3.9 插件基类](https://github.com/jxxghp/MoviePilot/blob/v3.3.9/app/sdk/plugin/base.py)
- [Emby 合并接口](https://dev.emby.media/reference/RestAPI/VideosService.html)、[播放来源选择](https://dev.emby.media/doc/restapi/Playback-Guidelines.html) 与 [多版本命名](https://www.emby.media/support/articles/TV-Naming.html)
- [115 助手目录上传](https://github.com/DDSRem-Dev/MoviePilot-Plugins/blob/main/plugins.v3/p115strmhelper/helper/monitor/__init__.py) 与 [MediaSyncDel 删除逻辑](https://github.com/thsrite/MoviePilot-Plugins/blob/main/plugins.v3/mediasyncdel/__init__.py)。插件仓库主分支会更新，实施时按安装版本复核。
