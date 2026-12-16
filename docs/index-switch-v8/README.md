# Windows V8 的接入差异

这里保留带 V8 盘中风控和独立监控程序的版本所用的源代码差异，便于与当前主线分别维护。主线已有自己的兼容入口，不要把两种入口叠加。

- `engine.patch` 的基线为已具有 `regime_guard`、`timing_policy`、`intraday_selection` 的 V8 引擎。它将日线名单与盘中命中项合并，在原有复核后取更严格的日线和盘中额度，交给原有发布事务累计。V8 打包时将公共包中的 `index_snapshot.py` 原样放到 `yao_scout` 目录。
- `timing-watch.patch` 的基线为已有 `watch-v1` 与 `holdings-watch-v1` 的监控源代码。在二者同级放置公共包 `index_switch`，数据在同级 `index-switch-v1`。收盘后反馈入口调用 `refresh_close`，五分钟入口只将名单加入待复核范围，持仓入口调用 `holding` 后仍执行原有交易条件、持仓版本和重复提醒检查。
- 两份补丁均以各自的源码根目录为基准。可在副本上用 `git apply --check` 检查是否匹配。它们不安装后台任务，不包含可执行程序、通知配置或用户行情库。

公共包位于 [index_switch](../../daily-engine/src/services/yao_scout/index_switch)。数据格式及模型限制见[使用说明](../INDEX_SWITCH.md)。
