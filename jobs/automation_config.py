import os, sys  # noqa: E401
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: F401  路径引导（搬入子目录后定位项目根）
"""自动化任务开关系统

设计目标：所有定时/工作流任务默认关闭，用户在 Admin UI 一键开启。
开关存储优先级：
  1. PostgreSQL 表 automation_switches（可在 UI 修改，运行时生效）
  2. env var AUTOMATION_<NAME>=true/false（无 DB 记录时回退）
  3. 内置默认（全部 False，保守起步）

注册了哪些自动化看 REGISTRY 字典。

接口：
  is_enabled(name)              查询
  set_enabled(name, on)         开关
  list_all()                    列所有 + 状态
  register(name, meta)          动态注册（启动时调）
"""

import os
from datetime import datetime
from typing import Dict, List, Any, Optional

from db_compat import connect as db_connect, USE_POSTGRES
from jobs.schedule_policy import BENCHMARK_REFRESH_TIMES, FUND_NAV_BACKFILL_TIMES, INTRADAY_POLL_MINUTES
from jobs.schedule_policy import DAILY_BACKTEST_RETRY_TIMES, EVENING_TIMES, MARKET_DATA_TIMES, WEEKEND_TIMES

_DB_PATH = _bootstrap.db_path('jobs_snapshots.db')


# 内置自动化清单（name -> meta）
REGISTRY: Dict[str, Dict[str, Any]] = {
    # 2026-08-30:北向净流入能力正式退役，不再采集或进入任何策略判断。
    # 开关名 = hub.register 的任务名(对齐后 webui 开关经 jobs_hub._wrap 闸门真正生效)。
    # core=True 标记"常驻核心任务"(默认开,建议别关;关掉会影响下游)。
    # ===== 常驻核心:盘前/盘中/盘后主流程(原先不在开关表里 → webui 看不到,现补全)=====
    'revision_replay': {
        'cn': '历史财务数据修订回放',
        'schedule': '01:00–07:30 夜间分批，03:00–04:00 备份时段暂停',
        'category': '数据', 'default': True,
        'description': '核对原选股实际引用的财务版本，每批最多两次完整重算，保留原选股结果。',
    },
    'morning_strategy': {
        'cn': '☀️ 晨间市场报告',
        'schedule': '09:00 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '龙虎榜/美股/新闻/题材/A股大盘/持仓综合判断，只推一条“涨跌+加减仓”短消息',
    },
    'strategy_prefetch': {
        'cn': '🏦 问财参考盘前预取',
        'schedule': '09:15 每日(盘前)',
        'category': '数据', 'default': True,
        'description': '按低价擒牛、低估值、主力资金、小市值、净利增长顺序逐组隔离预取（主力使用短等待）；09:45 仅与本地主链对照，不参与准入或评分',
    },
    'strategy_prefetch_retry': {
        'cn': '🔁 问财策略盘前补取',
        'schedule': '09:30 每日(仅补 09:15 缓存缺口)',
        'category': '数据', 'default': True,
        'description': '按低价擒牛、低估值、主力资金、小市值、净利增长顺序独立补取09:15缺失项，单组失败不阻断09:45本地PIT选股',
    },
    'unified_selection': {
        'cn': '🎯 综合选股 TOP15 + 最终TOP5',
        'schedule': '09:45 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': 'local-fusion-v2：TOP15按本地三赛道配额产生，TOP5再对完整候选独立复排；问财/妙想仅参考',
    },
    'morning_portfolio': {
        'cn': '☀️ 早盘持仓分析',
        'schedule': '10:05 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '持仓逐只风险分+浮盈+买点+盘中异动；含组合级强力买入/适度买入/持有/适度卖出/优先卖出五档动作；并挑今日 top15 重点候选及早盘 AI 研判',
    },
    'morning_portfolio_ai': {
        'cn': '☀️ 早盘 AI 研判(morning_portfolio 内)',
        'schedule': '10:05 每日(morning_portfolio 内,一次 LLM)',
        'category': '核心', 'default': True,
        'description': '早盘对持仓"风险/买点/异动"子集做一次 LLM 研判(整体基调+重点处理1-2只+早盘纪律);只喂子集控 token、不逐只。关掉则早盘分析回到纯规则',
    },
    'noon_portfolio': {
        'cn': '🕦 午间重点盯盘',
        'schedule': '11:20 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '复用当日盘中决策快照，同时复核全部真实持仓、正式TOP5与TOP15观察池；只做批量行情',
    },
    'intraday_decision_monitor': {
        'cn': '⏱️ 持仓与正式候选盘中阈值监控',
        'schedule': f'A股交易时段每{INTRADAY_POLL_MINUTES}分钟（午休/非交易日跳过）',
        'category': '核心', 'default': True, 'core': True,
        'description': '只批量刷新持仓+正式TOP15报价；买入区/止损/止盈/动作升级或行情整体降级时提醒，不调用LLM/问财/F10/慢K线',
    },
    'mx_selection_review': {
        'cn': '🔍 选股过妙想第二意见',
        'schedule': '10:30 起，综合选股完成后',
        'category': '核心', 'default': True, 'core': True,
        'depends_on': ['unified_selection'],
        'dependency_wait_sec': 900,
        'description': '运行五组妙想外部参考，并只对正式 TOP5 做逐股诊断；不改变正式候选',
    },
    'iwencai_openapi_shadow_premarket': {
        'cn': '🔬 问财 OpenAPI 盘前影子采样',
        'schedule': '09:05 交易日',
        'category': '数据', 'default': True,
        'description': '同问句五组独立限额采样；只缓存诊断，不影响正式选股',
    },
    'iwencai_openapi_shadow': {
        'cn': '🔬 问财 OpenAPI 影子对照',
        'schedule': '10:40 起，综合选股完成后',
        'category': '数据', 'default': True,
        'depends_on': ['unified_selection'],
        'dependency_wait_sec': 900,
        'description': '盘前五组采样与旧问财对照；不改变正式候选和通知',
    },
    'iwencai_openapi_shadow_afternoon': {
        'cn': '🔬 问财 OpenAPI 午后影子采样',
        'schedule': '14:45 交易日',
        'category': '数据', 'default': True,
        'depends_on': ['unified_selection'],
        'description': '限额复采五组并附加诊断，正式候选不变',
    },
    'iwencai_openapi_shadow_postclose': {
        'cn': '🔬 问财 OpenAPI 收盘影子采样',
        'schedule': '16:30 交易日',
        'category': '数据', 'default': True,
        'depends_on': ['unified_selection'],
        'description': '限额复采五组并附加诊断，正式候选不变',
    },
    'noon_report': {
        'cn': '📊 午盘简报',
        'schedule': '12:00 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '大盘/板块/热门股 + 持仓盘中概况(红绿/领涨领跌)',
    },
    'losna_followups': {
        'cn': 'Losna策略与持仓复盘', 'schedule': '17:20',
        'category': '研究', 'default': True, 'core': False,
        'description': '核对当日研究是否按期交付，冻结公开策略与私人持仓复盘证据',
    },
    'losna_research': {
        'cn': 'Losna冻结候选研究', 'schedule': '09:58，名单晚到时盘中补建',
        'category': '研究', 'default': True, 'core': False,
        'description': '把已发布冻结事实交给Losna受限研究，未收到结果仍准时报表',
    },
    'daily_equity_exit': {
        'cn': '个股超限清仓日报', 'schedule': '10:05早盘合并，10:06回执核对（交易日）',
        'category': '持仓', 'default': True, 'core': True,
        'description': '仅计个股，ETF单列；超过15只合并早盘提醒，休市日不重复旧行情',
    },
    'daily_equity_exit_retry': {
        'cn': '个股超限日报回执核对', 'schedule': '10:05至11:30每10分钟（交易日）',
        'category': '持仓', 'default': True, 'core': True,
        'description': '核对同日稳定业务键，不重复发送结果未知的报告',
    },
    'afternoon_portfolio': {
        'cn': '🧹 尾盘持仓总结',
        'schedule': '14:30 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '持仓统一动作与正式候选尾盘计划合并；通知发有界摘要，完整盘中决策快照供Agent查询',
    },
    'kline_prefetch': {
        'cn': '📥 K线缓存预热',
        'schedule': f"{MARKET_DATA_TIMES['kline_prefetch']} 每交易日(复权数据就绪后)",
        'category': '数据', 'default': True,
        'description': '18:00复权因子就绪且PIT同步优先完成后，全量预拉持仓+监测+当日正式候选+选股指数成分的raw/qfq日线到共享缓存；不使用尚未完成的收盘批次',
    },
    'closing_trade_plans': {
        'cn': '次日规则计划',
        'schedule': f"{MARKET_DATA_TIMES['closing_trade_plans']} 每交易日",
        'category': '核心', 'default': True, 'core': True,
        'depends_on': ['kline_prefetch'],
        'description': '只读已预热的当日收盘前复权日线，重算持仓与正式候选的次日参考计划；缺失逐股降级，不请求外部数据、不发送通知',
    },
    'portfolio_indicator_snapshot': {
        'cn': '📸 持仓指标快照',
        'schedule': f"{MARKET_DATA_TIMES['portfolio_indicator_snapshot']} 起，K线缓存预热完成后",
        'category': '核心', 'default': True, 'core': True,
        'depends_on': ['kline_prefetch'],
        'description': '持仓+监测列表算 MyTT/缠论/VaR 快照(早盘晨报扫描全靠它);尾接风险预警/形态告警[开关]。关掉会让次日分析读不到快照',
    },
    'daily_market_snapshot': {
        'cn': '📷 大盘快照',
        'schedule': '16:48 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '龙虎榜市场快照入库',
    },
    'factor_collection': {
        'cn': '🧬 因子采集',
        'schedule': f"{MARKET_DATA_TIMES['factor_collection']} 起，K线缓存预热完成后",
        'category': '核心', 'default': True, 'core': True,
        'depends_on': ['kline_prefetch'],
        'description': '收盘后采集 OHLCV+技术指标+估值打分因子快照',
    },
    'research_data_sync': {
        'cn': '🗄️ 本地研究数据同步',
        'schedule': f"{MARKET_DATA_TIMES['research_data_sync']} 每交易日",
        'category': '数据', 'default': True, 'core': True,
        'description': '18:00复权因子完成后优先拉取全市场复权日线、估值和PIT财务；成功入库后更新正式选股1/3/5/10/20日后验',
    },
    'selection_benchmark_refresh': {
        'cn': '选股复盘基准更新',
        'schedule': '、'.join(BENCHMARK_REFRESH_TIMES) + ' 每日',
        'category': '数据', 'default': True,
        'description': '按双源交易日历更新沪深 300 日线。仅写入合格行情，已覆盖时跳过下载。',
    },
    'research_calendar_refresh': {
        'cn': '🗓️ 双源交易日历维护',
        'schedule': f"{MARKET_DATA_TIMES['research_calendar_refresh']} 每自然日",
        'category': '数据', 'default': True, 'core': True,
        'description': '独立刷新当日开闭市证据；节假日亦运行，来源不足时保持未知',
    },
    'research_data_sync_retry': {
        'cn': '🔁 本地研究数据补跑',
        'schedule': f"{MARKET_DATA_TIMES['research_data_sync_retry']} 每交易日（仅首轮未完成时）",
        'category': '数据', 'default': True,
        'description': '仅当18:05研究快照未完整入库时补行情与多源估值；复用部分进度，有界串行调用BaoStock，源数据不足记跳过，盘前再试',
    },
    'research_data_sync_premarket_retry': {
        'cn': '🌅 盘前研究数据补跑',
        'schedule': f"{MARKET_DATA_TIMES['research_data_sync_premarket_retry']} 每交易日（仅前一交易日未完成时）",
        'category': '数据', 'default': True,
        'description': '08:35 按双源交易日历补前一交易日行情与多源估值，估值默认120秒预算；允许整份估值最多晚一个交易日，不混用不同日期',
    },
    'a500_constituents_refresh': {
        'cn': '📊 A500 成分盘前校验',
        'schedule': f"{MARKET_DATA_TIMES['a500_constituents_refresh']} 每交易日",
        'category': '数据', 'default': True, 'core': True,
        'description': '从中证官网抓取 A500 成分，按双源交易日历核对最近交易日与 500 只覆盖；缺失时市场加仓总闸失败关闭',
    },
    'dragon_tiger_archive': {
        'cn': '🐉 龙虎榜归档',
        'schedule': '18:30 每日(晚间出全量)',
        'category': '核心', 'default': True, 'core': True,
        'description': '每交易日盘后拉龙虎榜存库(不做 AI)',
    },
    'daily_pnl_snapshot': {
        'cn': '💰 当日盈亏快照',
        'schedule': '22:30 每日',
        'category': '核心', 'default': True, 'core': True,
        'description': '合并股票日涨跌+基金日收益落库，并在22:30把妙想/轮动/策略等非紧急盘后报告合成一条；风险告警仍即时发',
    },
    'weekend_portfolio': {
        'cn': '📊 周末持仓深度合并(周报+压力情景)',
        'schedule': f"周日 {WEEKEND_TIMES['weekend_portfolio'][1]}",
        'category': '可选研判', 'default': True, 'core': False,
        'description': 'F 合并:顺序跑 ①8情景压力AI(最脆弱情景/减仓对冲)→ ②持仓综合周报(评级/减仓加仓Top5/4象限/已实现盈亏)。合 portfolio_stress_ai+weekly_analysis',
    },
    'weekly_analysis': {
        'cn': '📊 周日持仓综合周报',
        'schedule': f"已并入 weekend_portfolio(周日{WEEKEND_TIMES['weekend_portfolio'][1]})第①步",
        'category': '可选研判', 'default': True, 'core': False,
        'description': '评级变化/减仓加仓Top5/4象限体检/已实现盈亏/周末新闻',
    },
    'weekly_db_cleanup': {
        'cn': '🧹 每周数据库清理',
        'schedule': f"周日 {WEEKEND_TIMES['weekly_db_cleanup'][1]}",
        'category': '核心', 'default': True, 'core': True,
        'description': '清理过期分析记录；空间回收由 PostgreSQL autovacuum 管理',
    },
    'mx_daily_analysis': {
        'cn': '🌙 妙想收盘复盘',
        'schedule': f"{EVENING_TIMES['daily_pnl_snapshot']} 盈亏快照后",
        'category': '核心', 'default': True, 'core': True,
        'description': '合并当日盈亏后复核尾盘持仓、正式选股与基金覆盖，结果进入同一条盘后汇总',
    },
    'sector_rotation': {
        'cn': '📈 题材轮动雷达',
        'schedule': '17:30 每日(盘后)',
        'category': '核心', 'default': True,
        'description': '盘后智策板块引擎:看多/看空板块+轮动潜力+热度榜+关键机会，结果进入22:30盘后汇总',
    },
    'mx_weekend_outlook': {
        'cn': '🔮 周末妙想研判',
        'schedule': f"周日 {WEEKEND_TIMES['mx_weekend_outlook'][1]}",
        'category': '核心', 'default': True,
        'description': '周末用东财妙想做前瞻:本周复盘+下周展望+热点题材+重点行业,充分利用周末空档(非交易日照跑)',
    },
    # ===== 常驻核心(已在表内)=====
    'eod_outcomes': {
        'cn': '🎯 盘后后验合并',
        'schedule': f"{MARKET_DATA_TIMES['eod_outcomes']} 起，K线缓存预热完成后",
        'category': '核心',
        'default': True,  # A 合并:推荐池收盘价回填胜率 + 决策信号 K线后验,二者皆"盘后读K线做后验",合一个任务
        'depends_on': ['kline_prefetch'],
        'description': '盘后①推荐池收盘价回填真实盈亏(只记账不推持仓止盈止损)②决策信号过 horizon 判 hit/miss',
    },
    'ai_eval_weekly': {
        'cn': 'AI 推荐周度评估推送',
        'schedule': '周日 20:30',
        'category': '核心',
        'default': True,  # 盈利反馈环:按 source 出真实盈亏评估,回喂选股决策;无 AI 调用,开销低
        'description': '按 source 评估过去 30 天推荐真实盈亏(胜率/平均收益/盈亏比)',
    },
    'strategy_policy_weekly': {
        'cn': '🧠 本地选股策略委员会',
        'schedule': f"周日 {WEEKEND_TIMES['strategy_policy_weekly'][1]}",
        'category': '核心',
        'default': True,
        'description': '基于本地策略成熟后验，由一次LLM提出有界配额/门槛调整，程序校验后版本化应用',
    },
    'portfolio_stress_ai': {
        'cn': '🛡️ 组合压力情景叙事官',
        'schedule': f"已并入 weekend_portfolio(周日{WEEKEND_TIMES['weekend_portfolio'][1]})第②步",
        'category': '核心',
        'default': True,  # 仍 True:由 weekend_portfolio 调用时要执行(可单独关掉它的子步骤)
        'description': '周末跑全8宏观情景压力+集中度,AI 给最脆弱情景/风险担当持仓/具体减仓对冲建议',
    },
    'announcement_scan': {
        'cn': '📢 公告事件分级',
        'schedule': '18:35 每日(三合一)',
        'category': '核心',
        'default': True,  # announcements 端点零调用;AI 分类+重大性分级,利空强→reduce信号+告警(黑天鹅预警)
        'description': '对持仓+选股拉近5天公告,AI 分类+利好利空强度分级,利空强即时告警并写决策信号',
    },
    # exit_advice / portfolio_health_ai 已并入 afternoon_portfolio(尾盘持仓总结 eod_review),
    # 不再单独定时;模块仍供 MCP(exit_advice/portfolio_health_check)与前端"🧹清仓助手"页按需调用。
    'daily_backtest': {
        'cn': '📐 盘后策略回测',
        'schedule': f"{MARKET_DATA_TIMES['daily_backtest']} 起，K线缓存预热完成后（默认一/三/五完整，其余交易日轻扫描）",
        'category': '核心',
        'default': True,
        'depends_on': ['kline_prefetch'],
        'description': f"默认一/三/五跑全池策略进化，二/四只做当日策略扫描；依赖K线预热，按股保留完成结果，{'、'.join(DAILY_BACKTEST_RETRY_TIMES)}续跑当天未完成的批次，报告进入22:30盘后汇总",
    },

    # 新增工作流（默认全关）
    'wf_selection_to_rec': {
        'cn': '🔗 工作流：综合选股 → 战绩追踪',
        'schedule': '09:45 每日(unified_selection 内)',
        'category': '工作流',
        'default': True,  # 零成本(只记录不监控不调AI),给选股算真实胜率,反哺门槛
        'description': '正式 TOP15 进入兼容推荐记录；多赛道真实表现以规范化候选后验为准',
    },
    'wf_overnight_to_rec': {
        'cn': '🔗 工作流 A：晨间策略 → AI 推荐池',
        'schedule': '09:00 每日(morning_strategy 内)',
        'category': '工作流',
        'default': True,
        'description': '把 morning_strategy 输出的 candidate_stocks 自动入推荐池 + 启用监控(喂盈利闭环)',
    },
    'wf_daily_strategy_scan': {
        'cn': '🔗 工作流 B：盘后策略扫描 → AI 分析 → 推荐池',
        'schedule': f"{MARKET_DATA_TIMES['daily_backtest']} 起(daily_backtest 尾部,进化后用最新基因组情报)",
        'category': '工作流',
        'default': True,  # 盈利闭环的"新血"来源:每日产出带目标/止损的 AI 推荐供监控+评估
        'description': '正式TOP5/TOP15优先，再对持仓和热门池跑 InStock 13 策略；统一锁定当次基因组快照',
    },
    'wf_weekly_backtest': {
        'cn': '🔗 工作流 C：周末回测推送',
        'schedule': '周日 20:00',
        'category': '工作流',
        'default': True,
        'description': '对 10 套策略跑过去 30 天回测，推送"最有效策略" TOP 5',
    },
    'wf_daily_pattern_alert': {
        'cn': '🔗 工作流 D：形态+基本面 E 级预警',
        'schedule': f"{MARKET_DATA_TIMES['portfolio_indicator_snapshot']} 起(portfolio_indicator_snapshot 内,复用同一份K线)",
        'category': '工作流',
        'default': True,
        'description': '对持仓股扫 TA-Lib 反转形态 + 基本面 E 级警报，立即推送',
    },
    # ↓↓↓ 个人策略专属（按你 7 条规则定制）
    'wf_daily_candidate_pool': {
        'cn': '🧪 个人口味候选实验',
        'schedule': '仅手动运行',
        'category': '实验',
        'default': False,
        'description': '独立旧规则实验，不属于正式选股，也不作为本地融合失败时的候选兜底',
    },
    # wf_weekly_portfolio_report 已并入 weekly_analysis(周日 12:05,4象限体检随周报常开)
    'wf_position_guard_check': {
        'cn': '🎯 个人策略：盘中加仓信号',
        'schedule': '已退役(2026-06-25 随 stock_monitor),仅手动/MCP',
        'category': '个人策略',
        'default': False,  # 2026-06-25 随 stock_monitor_check 退役(加仓决策权在用户);模块保留供手动
        'description': '[已退役,不再定时] 触发跌幅时审核 ✅建议加/⚠️警告止损',
    },
    'wf_position_profit_check': {
        'cn': '🎯 个人策略：减仓信号（方案 A）',
        'schedule': '14:30 每日(并入 afternoon_portfolio 尾盘总结一条推送)',
        'category': '个人策略',
        'default': True,
        'description': '30/60/100% 阶梯减仓 + 跌破 MA20 减半 / 跌破 MA60 清仓(2026-06-27 并入尾盘总结;开关关则该段不出现;webui 手动仍可单推 alert)',
    },

    # ↓↓↓ 基金模块（长期/定投）
    'fund_evening': {
        'cn': '🏦 基金：晚间合并(净值入库+止盈检查)',
        'schedule': f"{EVENING_TIMES['fund_evening']} 每日",
        'category': '基金',
        'default': True,  # B 合并:顺序跑 净值入库 → 定投止盈检查(止盈依赖新净值),合一个调度入口
        'description': '盘后先①拉最新净值入库+算基金单日收益,再②按新净值查定投止盈达标。合 fund_nav_refresh+fund_target_check',
    },
    'fund_nav_backfill': {
        'cn': '基金补齐迟到净值',
        'schedule': '、'.join(FUND_NAV_BACKFILL_TIMES) + ' 每日',
        'category': '基金', 'default': True,
        'description': '休市日也核对上一交易日的披露，仅凭可核验的历史持仓和净值修正近 35 天的部分盈亏',
    },
    'fund_nav_refresh': {
        'cn': '🏦 基金：盘后净值入库',
        'schedule': f"已并入 fund_evening({EVENING_TIMES['fund_evening']}),作其子步骤",
        'category': '基金',
        'default': True,  # 仍 True:由 fund_evening 调用时要执行(只是不再单独注册调度);可单独关掉它的子步骤
        'description': '对持有基金 + 定投计划标的拉最新净值落 fund_nav 缓存(fund_evening 第①步)',
    },
    'fund_premarket': {
        'cn': '🏦 基金：盘前合并(定投提醒+估值分位)',
        'schedule': '08:55 每日(盘前)',
        'category': '基金',
        'default': True,  # E 合并:顺序跑 定投到期提醒 → 宽基估值分位播报,合一个盘前调度入口
        'description': '盘前先①定投到期提醒/自动记账,再②宽基指数估值分位播报。合 fund_dca_reminder+fund_valuation_signal',
    },
    'fund_dca_reminder': {
        'cn': '🏦 基金：定投到期提醒',
        'schedule': '已并入 fund_premarket(08:55),作其子步骤',
        'category': '基金',
        'default': True,  # 仍 True:由 fund_premarket 调用时要执行(只是不再单独注册调度);可单独关掉它的子步骤
        'description': '检查启用的定投计划,到当期定投日则提醒(阶段一只提醒不自动下单/记账)',
    },
    'fund_target_check': {
        'cn': '🏦 基金：定投止盈检查',
        'schedule': f"已并入 fund_evening({EVENING_TIMES['fund_evening']}),作其子步骤",
        'category': '基金',
        'default': True,  # 仍 True:由 fund_evening 调用时要执行(只是不再单独注册调度);可单独关掉它的子步骤
        'description': '对设了止盈目标的持有基金,按最新净值算浮盈,达标则提醒赎回(fund_evening 第②步)',
    },
    'fund_valuation_signal': {
        'cn': '🏦 基金：宽基估值分位播报',
        'schedule': '已并入 fund_premarket(08:55),作其子步骤',
        'category': '基金',
        'default': True,  # 仍 True:由 fund_premarket 调用时要执行(只是不再单独注册调度);可单独关掉它的子步骤
        'description': '扫常用宽基指数滚动PE分位,低估的提示加投(估值定投择时依据)',
    },
    'rag_ingest': {
        'cn': '🔎 运维：语义检索语料摄取',
        'schedule': f"{EVENING_TIMES['rag_ingest']} 每日（默认关闭）",
        'category': '运维',
        'default': False,
        'description': '已停用；仅 RAG_ENABLED=true 且手动开启时才摄取历史语料',
    },
}


def _init_table():
    if USE_POSTGRES:
        return
    conn = db_connect(_DB_PATH)
    cur = conn.cursor()
    cur.execute('''
        CREATE TABLE IF NOT EXISTS automation_switches (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            enabled     INTEGER NOT NULL DEFAULT 0,
            updated_at  TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            note        TEXT
        )
    ''')
    conn.commit()
    conn.close()


_init_table()


def _switches(name=None):
    conn = None
    try:
        conn = db_connect(_DB_PATH)
        cur = conn.cursor()
        if name is None:
            cur.execute('SELECT name,enabled FROM automation_switches')
        else:
            cur.execute('SELECT name,enabled FROM automation_switches WHERE name=?', (name,))
        return {key: bool(enabled) for key, enabled in cur.fetchall()}
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


def is_enabled(name: str) -> bool:
    """DB overrides the environment and registry defaults."""
    return _enabled(name, _switches(name))


def _enabled(name, switches):
    if name in switches:
        return switches[name]
    env_val = os.getenv(f'AUTOMATION_{name.upper()}', '').strip().lower()
    if env_val in ('1', 'true', 'yes', 'on'):
        return True
    if env_val in ('0', 'false', 'no', 'off'):
        return False
    meta = REGISTRY.get(name, {})
    return bool(meta.get('default', False))


def set_enabled(name: str, on: bool, note: str = '') -> bool:
    """更新 DB，立即生效"""
    conn = db_connect(_DB_PATH)
    cur = conn.cursor()
    if USE_POSTGRES:
        cur.execute('''
            INSERT INTO automation_switches(name, enabled, note, updated_at)
            VALUES (?, ?, ?, NOW())
            ON CONFLICT(name) DO UPDATE SET
                enabled = EXCLUDED.enabled,
                note = EXCLUDED.note,
                updated_at = NOW()
        ''', (name, bool(on) if USE_POSTGRES else (1 if on else 0), note))
    else:
        cur.execute('''
            INSERT INTO automation_switches(name, enabled, note)
            VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                enabled = excluded.enabled,
                note = excluded.note,
                updated_at = CURRENT_TIMESTAMP
        ''', (name, 1 if on else 0, note))
    conn.commit()
    conn.close()
    return True


def list_all() -> List[Dict[str, Any]]:
    """返回所有自动化任务清单 + 当前状态"""
    out = []
    switches = _switches()
    for name, meta in REGISTRY.items():
        out.append({
            'name': name,
            'cn': meta.get('cn', name),
            'schedule': meta.get('schedule', ''),
            'category': meta.get('category', '其他'),
            'description': meta.get('description', ''),
            'default': meta.get('default', False),
            'core': meta.get('core', False),
            'depends_on': list(meta.get('depends_on') or []),
            'dependency_wait_sec': meta.get('dependency_wait_sec'),
            'enabled': _enabled(name, switches),
        })
    return out


def get_recent_runs(name: str, limit: int = 10) -> List[Dict]:
    """从 job_runs 拉某 task 最近运行记录"""
    try:
        conn = db_connect(_DB_PATH)
        cur = conn.cursor()
        cur.execute('''
            SELECT started_at, finished_at, status, error
            FROM job_runs WHERE job_name = ?
            ORDER BY id DESC LIMIT ?
        ''', (name, limit))
        rows = cur.fetchall()
        conn.close()
        return [{'started_at': r[0], 'finished_at': r[1],
                 'status': r[2], 'error': r[3]} for r in rows]
    except Exception:
        return []


if __name__ == '__main__':
    import sys, io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    print('=== 自动化开关系统自检 ===')
    print(f'已注册: {len(REGISTRY)} 项')
    for item in list_all():
        flag = '✅' if item['enabled'] else '⚪'
        print(f"  {flag} [{item['category']:>4s}] {item['cn']:35s} | {item['schedule']}")
