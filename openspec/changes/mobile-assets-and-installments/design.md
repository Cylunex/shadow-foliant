# 移动资产与定投接口

## 合并资产

`GET /api/mobile/v1/portfolio/combined` 复用移动持仓的报价和可用于当前持仓的存档价格，基金采用账本净值估值，现金只读取本人账本最新一条已核验且无歧义的现金余额。返回 CNY 十进制字符串，各项数据日期及覆盖范围。跨账本疑似重复标的的股票侧金额、缺失估值和未折算的外币基金不计入合计。缺项时 `total` 为 null，`known_total` 只涵盖已有金额。移动功能通过 `combined-assets` 声明。

## 定投期次

`POST /api/mobile/v1/fund-occurrences/{occurrence_id}/action` 需要本人账号、独立写入授权、`X-Foliant-Source` 和 `Idempotency-Key`。请求包含 `action`、期次 `revision`。确认时还需要渠道回执中的实际金额、净值、份额、费用、申请日、净值日、确认日和扣款日，可提供外部回执编号。服务端沿用期次保存的基金、账户和渠道绑定，并在一个事务中写入实际成交、更新期次和保存幂等回执。跳过把尚无成交的期次设为已取消，不产生基金流水。部分确认期次可以继续录入回执。

私有移动配置需显式设置 `fund_occurrence_write`。统一 Shadow 登录沿用 `shadow_portfolio_read` 启用的本人主体、受众和原生客户端绑定。独立投资授权的客户端还须由发行方登记 `portfolio.fund.occurrence.write`，并设置 `native_fund_occurrence_write` 后才会声明和接受该范围。能力关闭或令牌缺少权限时，期次仍可只读浏览。

## 上线时的入口映射

在现有统一登录代理中新增两条精确转发。合并总览只允许 GET，期次动作只允许 POST，期次标识限制为 64 位小写十六进制。分别将 `/api/life/foliant/v1/portfolio/combined` 和 `/api/life/foliant/v1/fund-occurrences/{occurrence_id}/action` 转至对应的 `/api/mobile/v1/` 路径。继续保留现有 Host 绑定及 Authorization、X-Foliant-Source 和 Idempotency-Key 请求头。其余现有路由权限沿用各自约定。
