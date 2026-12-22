# 绿联影视中心与 Emby 共用一个 STRM 名额

适用于单实例 MoviePilot v2、Docker Host 网络、MediaWarp HTTPStrm 最终地址解析，以及使用 P115StrmHelper 生成的 HTTP STRM。默认关闭。先确认可以用局域网原 Web 端口管理 MoviePilot，避免切换后失去管理入口。

## 数据流和限制

- Emby 客户端 → 19090 → MediaWarp → Emby。按 Emby 原始 Path 识别 STRM，登录令牌摘要区分会话。同一令牌复用仍算一个会话。已确认本地文件时不占名额。
- 绿联与 MediaWarp 读取同一批 STRM。保持文件中的 HTTPS 域名和外部端口，调整该域名的上游到 19091。此端口将 MoviePilot 请求转回宿主机的原 HTTP Web 端口，限制 `/api/v1/plugin/P115StrmHelper/redirect_url`。网页、API 和 WebSocket 也会经过此端口。若网关支持单独分流上述路径，优先仅分流该路径，其他路径保留原上游。
- 先到先得，冲突返回 429。MediaWarp 解析最终地址时会代发 HEAD。仅在处理发起播放的 Emby 请求期间，为匹配媒体源 pickcode 或 id 及 User-Agent 的 HEAD 放行一次。需保留查询参数和 User-Agent，媒体源需有可识别的 HTTP 地址。无法解析或转码回退可能导致播放失败。
- 绿联请求没有可信账号标识，首次取链占用名额。为兼容探测，8 秒内允许同一来源、同资源、同 UA 的 HEAD 后跟一次 GET。该匹配无法证明是同一人。绿联再次取链（含切集、部分拖动及重试）也可能被拒，请等待超时。后台扫描、预加载和其他使用此直链接口的请求也可能占位。
- 采集器每 5 秒从绿联 video 库读取最近一天内所有 STRM 记录的最大访问时间戳。仅向宿主机回环 UDP 19092 发送采集时间和最后访问时间，无账号、路径、影片或密码。共享宿主机进程需可信。只读 SQL 使用系统 postgres 身份运行，脚本必须由 root 持有并禁止普通用户写入。无需开放数据库端口或向 MoviePilot 提供数据库权限。
- 有新记录就延续占用。绿联暂停与退出均按最后一次活动超时释放（默认 120 秒），不套用 Emby 暂停时间。退出补写可能延长等待。20 秒未收到采集数据时拒绝新 STRM 占用（503），已有会话仍可能继续。重启后绿联最近活动可恢复占用，Emby 内存状态会丢失。
- 不能撤销已发出的 302。直连旧上游、缓存直链、进度缺失、暂停超时后续播等都可能产生重叠。仅适合可信家庭用户。手机端观察到约每 5 秒更新一次，电视端以及不同固件需实测。跨平台功能尚未在用户生产环境验收。

## 部署

1. 检查宿主机有 Python 3、systemd、postgres 系统用户及 /usr/bin/psql。适配的影视中心版本为 1.22.1.0064 的表结构。核对本机 PostgreSQL Unix socket、端口 5433、库名 video、视图及时间单位。先从仓库取同版本的 ugos 目录并检查源码。以下命令在仓库根目录执行，需管理员权限。

```sh
sudo install -d -o root -g root -m 0755 /usr/local/lib/strmguard
sudo install -o root -g root -m 0644 ugos/heartbeat.py /usr/local/lib/strmguard/heartbeat.py
sudo install -o root -g root -m 0644 ugos/strmguard-heartbeat.service /etc/systemd/system/strmguard-heartbeat.service
sudo systemctl daemon-reload
sudo systemctl enable --now strmguard-heartbeat.service
sudo systemctl status strmguard-heartbeat.service --no-pager
```

2. 在 MoviePilot 更新插件。保留现有 Emby 入口和 MediaWarp 地址，打开「绿联与 Emby 共用名额」。填写原 MoviePilot HTTP Web 端口（示例 23000，不能填 API 后端或公网端口）及空闲代理端口（默认 19091）。同机反代用回环地址，异机反代用可访问的内网监听地址，仅向可信网关开放。保存并等待 5–10 秒，刷新详情确认采集在线。离线时检查 `journalctl -u strmguard-heartbeat.service -n 15`，不要修改数据库认证或开放端口。
3. 记录 fn-knock 原目标。确认本地 19091 的 MoviePilot 登录页可访问后，将 STRM 中的 MoviePilot 子域映射指向 `http://NAS内网地址:19091`。保持原认证、TLS、域名、外部端口及请求头，禁用直链缓存。不要把 Emby 的域名切到此端口。切换期间保持无人播放，保留局域网管理员入口。
4. 用无敏感内容的测试媒体验证双向抢占。A 先开 STRM，B 开另一部应被拒，B 播本地视频应成功。交换两端重复。绿联播放超过 120 秒，确认详情页持续占用，退出后等超时再试。若电视无法续期、首次播放失败或 MoviePilot 页面异常，立即回滚，勿以真实并行 115 下载试错。

## 回滚

先将 fn-knock 的 MoviePilot 上游恢复到记录的原目标，再关闭插件的绿联共用开关。保留 19090 即可恢复原 Emby 模式。执行 `sudo systemctl disable --now strmguard-heartbeat.service` 停止采集。无数据库迁移，无需改回 STRM 文件。
