# 魔力值自动兑换

原作者为左岸（[andyxu8023](https://github.com/andyxu8023)）。此处导入的是上游 2.1.12 版本，作为本仓库后续修改的基础。 [上游源码（`fed743c`）](https://github.com/andyxu8023/MoviePilot-Plugins/tree/fed743cc172eae15ab26a9bdd7fb3d6b59b2ca5c/plugins.v3/autobonusexchange)

## 最大档位优先

在插件设置的「兑换策略」中选择「最大档位优先」。这个选项决定兑换方向，并遵守「保留魔力值」和单站次数设置。

- 优先兑换流量最大的上传档。只有该档的禁用按钮明确提示分享率过高时，才兑换流量最大的下载档。
- 最大档不可用或余额不足时，本轮停止，剩余魔力值留到下次。每笔成功后刷新商店，最大上传档重新可用时切回上传。
- 下载分支依赖站点提供的禁用提示。当前 API 商店适配器没有这类提示。演练模式只预览第一笔。

策略参考了 KK 编写的「NexusPHP 自动魔力兑换」油猴脚本 4.1。

![插件名：魔力值自动兑换](https://raw.githubusercontent.com/andyxu8023/MoviePilot-Plugins/main/images/5.png)
# 局部页面展示
![局部展示页面](https://raw.githubusercontent.com/andyxu8023/MoviePilot-Plugins/main/images/6.png)
# 配置页面
![配置页面](https://raw.githubusercontent.com/andyxu8023/MoviePilot-Plugins/main/images/7.png)
# 目前已知支持站点：红豆饭，AGSVPT，高清时间，高清视界，铂金家，萝莉，PT时间，高清杜比(需要配置cookie)，憨憨，青蛙，海胆之家。不支持站点：馒头。
# 已知支持站点中未包含的站点请自行测试
