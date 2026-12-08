# 轮椅竞速场地的看板读数和播放配置的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`choose-announcement-output` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-scoreboard-program` | `edition`、`accepted` |
| 2 | `activate-scoreboard-program` | `edition`、`epoch` |
| 3 | `bind-display-controller` | `generation` |
| 4 | `ingest-scoreboard-frame` | `recorded` |
| 5 | `bind-display-controller` | `generation` |
| 6 | `ingest-scoreboard-frame` | `recorded` |
| 7 | `choose-announcement-output` | `selected`、`epoch` |
| 8 | `record-announcement-result` | `recorded`、`item` |
| 9 | `read-feedback-summary` | 业务成功 |
| 10 | `ingest-scoreboard-frame` | `recorded` |
| 11 | `choose-announcement-output` | `selected` |
| 12 | `bind-display-controller` | HTTP 409 |
| 13 | `read-decision-receipt` | 业务成功 |
| 14 | `sample-outcomes` | 业务成功 |

## 固定窗口抽查脚本

`fixtures/audit-demo.json` 演示“颁奖赛段漏抽”的回归场景：同一窗口内构造 `awards`
（3 条，2 条可读、1 条延迟）、`lap-race`（1 条可读）和 `victory-ceremony`（1 条
延迟）三个赛段，封存后追加一条晚到的 `awards` 延迟反馈，再回读并重跑。

```sh
python3 -m service --db state/audit-demo.sqlite3 demo --scenario fixtures/audit-demo.json
```

脚本逐步校验：首次 `create-feedback-audit` 返回 `created=true` 且整窗普查 5 条；
`awards` 赛段可读比例为 2/3（不会被误判为全部可读）；晚到反馈后的
`read-feedback-audit` 与同参数重跑都返回原批次（`created=false`，仍为 5 条，
`awards` 仍为 2 读 1 延迟）。动作字段与名额取舍见 [HTTP 接口](API.md) 与
[运维说明](OPERATIONS.md)。
