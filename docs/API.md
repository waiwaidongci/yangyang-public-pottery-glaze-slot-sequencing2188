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

## 早取与补录取件

`review-glaze-turnover` 的 `complete` 可携带 `collected_at`（UTC Unix 秒）与 `freed`
（布尔）登记一次取件；`freed=true` 表示陶坯已实际空出，台架有效占用截到该时刻，
后续订单即可复用该空档。原审批的资源区间不修改，`inspect-handoff` 的 `collections`
按序号保留每次取件。

完结后用 `record-handoff-collection` 补录，字段为 `handoff`、`expected_sequence`、
`actor`、`recorded_at`、`collected_at`、`freed`、`note`。序号必须接续，同序号同内容
重试返回已存记录。当最新一条为 `freed=false` 且与其它在办交接的资源区间重叠时，响应的
`reschedule` 列出需要改期的交接（`handoff`）及冲突资源（`subjects`）。取件时间若不在
该交接任一资源区间内，返回 422 `collection_outside_claim`；向未完结交接补录返回 409
`transition_denied`；序号错位返回 409 `handoff_moved`。
