# STRM 单人播放 · MoviePilot v2

两个独立的 Emby 账号共用一个 STRM 播放名额。先开始播放的登录会话可以拖动进度、切换集数和更换网络。另一个登录会话仍能播放本地 MKV、MP4 等文件。所有来源的 `.strm` 文件都受限制。

**v1.2.1 可选跨平台模式** 让绿联原生影视中心和 Emby 共用名额，同公网 IP 也不豁免。升级默认保持关闭。启用前先阅读 [绿联 Host 网络接入与回滚](ugos/README.md)。新开播时并行核验 Emby 和绿联，无后台轮询，无需额外采集服务。首次接入需要配置数据库角色及反代，尚未在真实 TV 上验证。

## 安装

1. 保留已配置好的 MediaWarp。在 MoviePilot v2 的插件市场添加下列第三方仓库地址，刷新后搜索 **STRM 单人播放** 并安装。

   ```text
   https://github.com/edhnt455/MoviePilot-STRMGuard
   ```

2. 在 Emby 控制台的 API 密钥页面为本插件新建专用 Key，填入插件设置。该密钥用于查询原始文件路径，保存在 MoviePilot 插件配置中。请保护配置备份，不要分享密钥。
3. 填写 MoviePilot 能访问的 MediaWarp 根地址，例如同容器的 `http://127.0.0.1:9000`。端口按已有配置填写。不要指向本插件自身或回指本插件的域名。
4. 默认监听 `127.0.0.1:19090`，适用于同机同网络命名空间的反向代理。Docker 桥接模式需要将监听地址改为 `0.0.0.0`，再通过容器内网连接，或在 MoviePilot 服务已有的 ports 列表追加 `"127.0.0.1:19090:19090"` 供宿主机反代使用。启用并保存，进入插件详情确认显示「STRM 名额空闲」。
5. **把两个 SenPlayer 的播放入口都切到本插件。** 已有 HTTPS 反代时，保留原域名，将其上游从 MediaWarp 改到本插件，转发所有路径及 WebSocket，保留鉴权头、查询参数和 Range，关闭播放链接缓存。两端沿用各自账号。不要将管理服务或本插件的明文 HTTP 端口直接暴露到公网。

流量顺序为 SenPlayer → HTTPS 入口 → STRMGuard → MediaWarp → Emby。MediaWarp 仍负责 302，网盘视频流量继续由客户端直接获取。本地视频通过插件流式转发。无需修改 MoviePilot 核心、115 STRM 助手或 MediaWarp 二进制。

## 验收与回滚

建议先用可控的测试 STRM 和本地样片，不要拿两个真实 115 播放做首次并发测试。

- A 播放 STRM，刷新插件详情查看占用。持续播放超过 120 秒，确认倒计时被进度上报刷新。若名额提前释放，暂停使用并检查进度上报和代理路径。
- B 播放另一部 STRM 应收到 HTTP 429，播放器可能仅显示播放失败。B 播放本地视频应成功。
- A 停止后 B 再次播放应成功。A 强退时等待失联超时。更换网络、拖动进度和切集后再次检查。
- 回滚时先把反代或两端地址恢复为原 MediaWarp 入口，再停用本插件。可撤销专用 API Key 并移除新增的端口映射。

## 规则与边界

- 用客户端登录令牌的内存摘要区分会话，不绑定 IP。一个账号在不同设备登录也可能互斥。同一令牌不能区分两个人，请勿共享。登录令牌用于关联请求，上游仍负责认证与授权。仅供可信用户使用。
- 识别常见 Emby 视频流、HLS 和条目下载路径。根据 MediaSourceId 或条目 ID 查询 Emby 原始 Path。路径查询异常时交给上游。双端状态查询异常时跳过故障项，明确占用仍拦截。Emby 入口 HEAD 探测、浏览和 PlaybackInfo 不占名额，预加载真实视频流可能提前占用。
- 依赖客户端通过同一入口发送 Sessions/Playing、Progress、Stopped。默认 120 秒没有心跳就释放，暂停自首次暂停上报起保留 300 秒。重启、保存配置会清空内存状态。仅支持单实例，多个进程不共享名额。
- 本插件限制新播放请求，不能撤销已发出的 302 链接。直连 Emby、缓存直链、客户端自行解析 STRM、未覆盖的路由或心跳缺失均可能造成重叠。无法保证 115 不触发风控。

## 开发验证

使用 Python 3.12，在独立虚拟环境运行。

```sh
python -m pip install -r plugins.v2/strmguard/requirements.txt
python -m unittest discover -s tests -v
# 联调需在 PATH 中提供 ffprobe
python tests/mediawarp_smoke.py /path/to/MediaWarp
```

最后一项需自备 [DDSRem MediaWarp 0.1.12](https://github.com/DDSRem-Dev/MediaWarp/releases/tag/v0.1.12)，在临时端口启动程序，使用模拟 Emby，开启最终地址解析，模拟 MoviePilot 302 与最终视频地址。单元测试替代了 MoviePilot 基类与日志模块，无法替代真实客户端验收。
