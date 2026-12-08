# 运维说明

CLI 及 HTTP 使用同一 SQLite 文件。SEARCH_DB 可配置路径，SEARCH_HOST
和 SEARCH_PORT 可配置 HTTP 监听。默认绑定 127.0.0.1:8080。服务面向可信操作人员，
对外部署时由调用方提供认证、网络访问控制和 TLS。

连接开启外键校验，WAL 允许读取已提交快照。动作、审计及可选回执在同一写事务内
提交。业务拒绝会完整回滚当前动作。只读审计可以和业务动作并行。

维护时用 SQLite 的备份接口创建一致备份。恢复前停止进程并确认目标路径；
重启后运行 `python3 -m service.probe` 检查状态。容器重建时保留 Compose 卷。

## 固定窗口反馈抽查

运营在一个赛段时间窗（`scope` + `epoch` + `from/until` 曝光时间）上发起
`create-feedback-audit`。服务在同一写事务内完成：统计窗口内全部有曝光的回执、
按赛段分配名额、确定性等距抽条、把截止 `sealed_at` 前已收到的反馈标签快照进
`feedback_audit_sample`，然后封存批次。之后无论反馈如何晚到，`read-feedback-audit`
只回读快照，比例不再变化；同一窗口定义重跑只返回原批次（`created=false`），不会
产生第二批样本。

名额分配的系统决策（响应 `tradeoff` 中逐项交代代价）：

1. 名额不少于窗口记录数时整窗普查（`census`），比例即全量比例。
2. `balanced`（默认）：每个赛段先保 `min_per_segment`（默认 2，不足则取全部）
   个席位，让少数赛段一定被看见；剩余席位按各赛段剩余曝光量用最大余数法按比例
   分配。相对纯比例被挪动的席位数见
   `tradeoff.reallocated_vs_proportional_seats`，超配/欠配赛段见
   `over_represented` / `under_represented`。
3. 当名额连保底席位都不够时，系统明确选择**优先少数赛段可见**：按赛段曝光量
   从小到大（名称兜底）每段一席，直到名额用完；拿不到席位的赛段列入
   `tradeoff.unseen_segments` 并给出其记录数与占比（例如“2 个赛段未见，覆盖
   90/95 条记录（94.7%）”），这些赛段本批次不产出可读比例。
4. `mode=proportional` 严格按曝光占比分配（最大余数法），保整体赛段占比，但
   零席位的小赛段同样列入 `unseen_segments`——这是“保占比”一方付出的可见性
   代价。`mode=equal` 在赛段间轮询均分，大赛段的欠配通过 `deviation_seats`
   量化。

可读比例口径：主指标 `segments[].read_rate = 封存前已标注中
announcement_read / 已标注数`；封存前未收到反馈的样本计为 `pending`，不计入
分母，但在 `pending` 计数和保守口径 `confirmed_read_rate = read / sampled`
中可见。运营核对颁奖赛段时应同时看 `population`、`allocated`、`labeled` 与
`pending`，避免把“反馈未到”误读成“播报不可读”或反之。

性能：1000 条记录的窗口内，创建封存（含写入最多 1000 条快照）与整批回读均在
数十毫秒量级；回归测试 `tests/test_feedback_audit.py` 断言整批回读低于 2 秒。
回读只走 `feedback_audit` 主键与 `(batch, segment, position)` 索引，且不再
关联 `outcome`。

命令行示例：

```sh
python3 -m service --db state/live.sqlite3 create-feedback-audit --input audit-request.json
python3 -m service --db state/live.sqlite3 read-feedback-audit --json '{"batch":"audit-…","limit":1000}'
python3 -m service --db state/live.sqlite3 list-feedback-audits --json '{"scope":"river-track"}'
python3 -m service --db state/audit-demo.sqlite3 demo --scenario fixtures/audit-demo.json
```
