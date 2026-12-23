# 纯日志模式（v1.3.0 实验功能）

适用绿联 UGOS、MoviePilot Host 网络和单实例 STRMGuard。保留原有两条代理入口和「绿联与 Emby 共用名额」。新开关默认关闭。启用后忽略数据库角色和旧版快速释放开关，不访问 PostgreSQL，不需要给 MoviePilot 挂载日志。安装采集服务本身不会切换模式。

## 安装

确认 19092 空闲，系统有 Python 3.9+ 和 systemd，两个日志文件存在。审核代码后在仓库根目录以管理员身份执行。服务以 root 读取权限为 0600 的日志，限制文件系统写入、进程能力和网络，仅允许本机访问。不要将接口反代到公网。

```sh
install -d -m 0755 /opt/strmguard-logfeed
install -m 0644 ugos/logfeed.py /opt/strmguard-logfeed/logfeed.py
install -m 0644 ugos/strmguard-logfeed.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now strmguard-logfeed.service
curl -fsS http://127.0.0.1:19092/v1/status
```

返回 version=1 和秒级时间戳 at、busy、opened、closed。busy 是未确认结束的最近 STRM 上报时间，过期时间由插件判断。后两项为最近核实关闭的任务起止时间。零表示未找到。其他本机用户也可以查看这些时间。路径只在内存中处理。

## 切换和验证

空闲时升级插件，开启「纯日志模式」并保存，保留原有直链代理、Emby 和绿联超时设置。用测试源验证绿联持续播放 40 秒以上后 Emby STRM 仍被拒绝，本地视频仍可播。正常退出后约 1～3 秒重试，检查插件详情。再测暂停、异常断网和电视端。停用纯日志模式前确认原数据库角色仍有效，关闭开关并保存即可恢复原模式。确认没有使用者后可执行 `systemctl disable --now strmguard-logfeed.service`。

## 判定和局限

- 服务启动时读取 /var/ugreen/log 下 video_serv.slog 和 transcode_serv.slog 的上一份未压缩日志和当前日志，之后在收到查询时增量读取，跟随文件轮转。没有数据库轮询。路径权限检查的请求和响应通过 request_id 关联，按 path_hash 匹配进度，只统计 .strm。任务和路径信息最多保留约一天。
- 入口成功发出直链时占位至少 30 秒，之后依赖最近进度，默认 20 秒超时。正常退出需任务、销毁事件、路径和最后上报秒数吻合。仍有直链占位时，还需发放时间在该任务开始后 8 秒内且早于关闭。未确认时等待超时。插件在下次请求核验，页面倒计时只显示本地占位。
- 暂停太久后恢复、上报稀疏、未走代理、日志格式变化、连续多次轮转、缺少路径映射或服务故障都可能漏拦。服务异常时跳过绿联核验，已确认的本地占位及 Emby 互斥继续有效。多端同时操作、切换清晰度和电视端需实测。保留旧数据库配置方便回滚。
