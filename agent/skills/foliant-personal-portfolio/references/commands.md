# 常用命令导航

先按目的选命令，再用目录获取准确参数。所有名称均由 `application/personal_skill.py` 注册。

| 目的 | 命令 |
| --- | --- |
| 最新/指定股票/成交日/录入日的成交 | `trades.list` |
| 连续翻阅历史成交 | `trades.page {"limit":50}`，从 `data.records` 读取本页，下次原样传入 `data.next_cursor` 为 `cursor`，返回 `null` 表示读到末页 |
| 按稳定编号打开一笔历史成交 | `trades.get {"id":123}`，结果位于 `data.record`，记录不存在时为 `null` |
| 成交预检、录入和回执恢复 | `trades.preview`、`trades.import`、`trades.receipt` |
| 持仓、盘中决策、每日盈亏、绩效与曲线 | `portfolio.summary`、`portfolio.intraday`、`portfolio.daily-pnl`、`portfolio.performance`、`portfolio.curve` |
| 交易习惯、持仓分级、加减仓信号 | `portfolio.habits`、`portfolio.classify`、`portfolio.actions` |
| 大盘总览、质量、指数、新闻和板块 | `market.overview`、`market.quality`、`market.indices`、`market.news`、`market.sectors` |
| 个股信息、新闻、已有研究、按需研究、回测 | `stock.info`、`stock.news`、`stock.research-latest`、`stock.research`、`stock.backtest` |
| 正式选股与盘前事实 | `selection.latest`、`selection.premarket` |
| 盯盘查看、增改和移除 | `monitors.list`、`monitors.upsert`、`monitors.remove` |
| 推荐查看、加入盯盘、关闭推荐 | `recommendations.list`、`recommendations.monitor`、`recommendations.close` |
| 信号、变化、方向后验及归档 | `signals.list`、`signals.changes`、`signals.winrate`、`signals.status` |
| 个人参数、单项调整、修改回执、正式策略集及证据 | `strategy.parameters`、`strategy.update`、`strategy.history`、`strategy.deployment`、`strategy.evidence` |
| 任务计划、历史运行和单次结果 | `tasks.list`、`tasks.runs`、`tasks.status` |
| 基金持仓、申赎记录、定投计划、资料、净值、对比与模拟 | `fund.holdings`、`fund.transactions`、`fund.plans`、`fund.info`、`fund.nav`、`fund.compare`、`fund.dca-backtest` |
| 跨资产概览、系统总览 | `assets.overview`、`system.cockpit` |

股票成交的合成输入示例：

```json
{"rows":[{"code":"600001","name":"示例股票","trade_type":"买入","quantity":100,"price":10,"trade_time":"2026-01-05 10:30:00"}],"update_position":true,"idempotency_key":"example-message-001"}
```

不得将示例写入真实账本。订单及费用字段含义沿用 `portfolio/trade_import_service.py`，不在 Losna 维护第二份业务模型。

读取 `portfolio.daily-pnl` 时，同时报告 `fund_fresh_count / fund_total_count`。若 `fund_pending_count` 大于 0，日合计标为已更新部分。月度或区间汇总同时检查 `mtd_partial_fund_days` 或 `period_partial_fund_days`，并保留最近一次修订信息。

## 核对账户和通知

读取 `portfolio.intraday` 时，用 `data_quality.checked_at` 和各行 `quote_as_of` 核对时效。
`snapshot_valid` 是生成时有效数，`valid` 是回读时仍有效的数量。过期报价只用于回顾。
若报价有效但缺计划，查看 `plans[代码]` 中的 `expected_bar_date`、`input_bar_date`、
`input_cached_at` 和 `blockers`。缓存写入时间不能代替末根日线日期。

| 查询 | 判断依据 |
| --- | --- |
| `portfolio.alerts {"trade_date":"2026-01-05","symbol":"600001"}` | 指定上海交易日，可选 symbol 和 event_key。snapshot_only 是普通事件，not_attempted 是未调用渠道，unknown 保留未知。按 event_key 关联同一次风险，attempt_key 区分尝试。accepted 只表示渠道接受。 |
| `fund.pnl-gaps {"days":90}` | 只读检查最近指定自然日内的部分基金快照，按日期显示持仓依据、净值日期与来源、缺项原因、可更新数量和最近回补结果。缺项代码只来自历史持仓，不能从当日总数反推。 |
| `strategy.evidence {}` | 在 model_books 选择正式账。pending_order_windows 按执行日期和记录类型汇总。first_action_gap 指向最早缺失的公司行动凭证。日终全局统计不能直接当作单本账的阻塞原因。 |

### 关键预警的输入契约

计划仅在所属正式交易日有效，截止当日收盘或计划原有有效期。前复权依据来自正式清单或明确标记的前复权序列。若上游直接返回券商可卖和可交易依据，沿用其字段。额外证据入口仅供受信任的上游进程，未配置时不推断可卖、复权或交易状态。

`FOLIANT_INTRADAY_EVIDENCE_FILE` 仅指定由运营方维护的私有 JSON 文件路径。上游在核实券商回执和行情回执后原子替换。不得让聊天输入或模型直接填报。输入结构如下。

- 顶层 version 为 1，selection_run_id 与正式批次相同，holdings 是按证券代码索引的对象。
- 每条持仓提供 exchange、quantity、sellable_quantity、sellability_source（broker）、sellability_as_of 和 broker_receipt。持仓、市场需一致，时间带时区且同日、未超八分钟。
- 同一条中提供 quote_receipt、quote_provider、quote_as_of、price、adjustment_basis（qfq）和布尔型 tradeable。来源、时间、价格与当批行情逐项比对。原行情已明确停牌、不可交易或口径冲突时无法放行。
- 不在持仓的代码不参与。文件不改变价格、持仓、止损阈值或交易权限。data_quality.execution_evidence 反映读取状态，critical_notification_policy.input_gaps 列出每只缺项。

明确失败的通知在同批风险仍符合条件、同一交易日且首次触线后三十分钟内，最多重试一次。重试由盘中监控发起，存档再次核对原渠道失败记录。超时、未知、已接受和过期事件不重发。

### 历史证据

日终作业保留原交易日成交及估值要求。补到完整公司行动覆盖时，仅允许有来源、完整分页、全类别覆盖且明确无事件的凭证修复对应日。纯分红接口、未知权益、缺乏结算依据的拆股或税额仍须保留缺口。补核记录标记 reconstructed_history，禁止当作当时可见的策略证据。

基金日常净值写入保留原增量窗口。部分收益快照复核覆盖最近 365 个自然日，盘前在剩余预算内轮转补取最多四只基金的历史缺项。仅在历史持仓数量一致、可核实数量增加时重算，保留股票分项。先查看 fund.pnl-gaps 的 last_reconciliation，再评估月累计和胜率。
