# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 固定窗口反馈抽查

`create-feedback-audit` 把一个赛段（`dispatch_receipt.segment`，即决策输入的
`discipline`）分层的固定窗口抽查**封存**为不可变批次；`read-feedback-audit`
回读原批次；`list-feedback-audits` 列出批次元数据。

### create-feedback-audit

请求字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `scope` | 是 | 播报范围标识，沿用既有小写标识符规则 |
| `from` / `until` | 是 | 曝光时间窗口（`dispatch_receipt.at BETWEEN from AND until`），需 `from < until`；`from` 别名 `start`，`until` 别名 `end` |
| `sealed_at` | 是 | 封存截止逻辑时间（别名 `at`）；只有 `outcome.received <= sealed_at` 的反馈会冻结进批次 |
| `epoch` | 否 | 发布代际；给出时必须已存在于 `transition`，省略则覆盖窗口内所有代际 |
| `batch` | 否 | 运营指定的批次标识；省略时由窗口与名额参数的规范摘要确定性生成 `audit-<hash>` |
| `limit` | 否 | 抽查名额 1–1000，默认 100；别名 `quota`、`budget`、`sample_size` |
| `min_per_segment` | 否 | `balanced` 模式下每个赛段的保底席位数 0–50，默认 2；别名 `floor`、`segment_floor` |
| `mode` | 否 | `balanced`（默认，保底后按人口比例分配余数）、`proportional`（严格按赛段曝光量比例）、`equal`（赛段间均分）；别名 `allocation` |

幂等与封存语义：

- 窗口定义（scope、epoch、from、until、sealed_at、limit、floor、mode）的规范
  摘要唯一确定批次。相同请求重跑返回原批次，响应 `created=false`，不会抽取第二
  批样本；即使用另一个 `batch` 名提交同一窗口定义，也回读原批次。
- 同一 `batch` 标识携带不同窗口或名额参数时返回 409 `audit_conflict`。
- 封存时把每条中选记录的反馈标签快照写入 `feedback_audit_sample`。封存后到达的
  反馈仍可经 `record-announcement-result` 入库，但回读只查快照，绝不重新关联
  `outcome`，因此晚到记录不能改写已封存比例。
- 封存截止后才收到的反馈在快照中为 `pending`，不进入可读比例分母；响应同时给出
  `pending` 计数与保守口径 `confirmed_read_rate = read / sampled`。

响应主要字段：`batch`、`created`、`status="sealed"`、`window`、`sealed_at`、
`allocation_policy`、`decision`（本次名额决策的文字说明）、`population`（窗口内
有实际曝光的记录总数）、`sampled`（中选席位数）、`overall`、`segments[]`、
`tradeoff`、`items[]`、`next`。每个 `segments` 元素包含：

- 分配台账：`segment`、`population`、`population_share`、`ideal_seats`、
  `proportional_seats`（最大余数法的纯比例席位）、`allocated`、
  `allocation_share`、`deviation_seats`；
- 封存统计：`sampled`、`read`（`announcement_read`）、`delayed`
  （`announcement_delayed`）、`pending`、`labeled`、
  `read_rate = read / labeled`（封存前已收到反馈的可读比例，无已标注样本时为
  `null`）、`confirmed_read_rate = read / sampled`。

`tradeoff` 交代名额不足时的代价：`objective_chosen`（`complete_window`、
`overall_proportionality`、`equal_segment_visibility`、
`minority_visibility_with_proportional_remainder` 或
`minority_visibility`）、`objective_sacrificed`、`unseen_segments`（零席位赛段
及其曝光量与占比）、`unsampled_records`、
`reallocated_vs_proportional_seats`（相对纯比例分配被挪动的席位数）、
`over_represented` / `under_represented` 与 `decision` 文字说明。

### read-feedback-audit

按 `batch`（必填）回读；也可不传 `batch` 而传与创建时完全相同的窗口参数，按摘要
定位。支持 `limit`（1–1000，默认 100）、`after`（按样本全局 `position` 的游标）
和可选 `segment` 过滤 `items` 分页；比例始终由冻结快照实时聚合，分页不影响
`segments` 与 `overall`。未知批次返回 404 `unknown_audit_batch`；窗口从未封存
返回 404 `audit_not_sealed`。

### list-feedback-audits

可选 `scope`、`epoch`、`limit`（1–100，默认 20），按封存顺序倒序返回批次元数据
（不含样本明细）。

可运行的完整故事脚本见 `fixtures/audit-demo.json`：

```sh
python3 -m service --db state/audit-demo.sqlite3 demo --scenario fixtures/audit-demo.json
```

