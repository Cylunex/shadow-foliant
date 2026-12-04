# Stock Web access control

The executable route matrix is `webui/access_control.py`. Every FastAPI method/path template is
listed there exactly once and application import fails if a new route is not classified.

| Class | Identity | Current route areas |
| --- | --- | --- |
| Public | none | `GET /healthz`, safe `GET /api/health`, OIDC login and callback |
| Readiness | Agent Bearer, audience `foliant`, scope `stock.read` | detailed readiness endpoints |
| User | OIDC session with `stock-users` | quotes, stock/fund research, market data, screeners, backtests, macro, aggregate evaluation and strategy deployment views |
| Administrator | user plus `stock-admins` | all portfolio and trade data, fund holdings/plans/transactions, monitors, workflows, briefing with holdings, signals, jobs/task runs, cockpit, LLM usage and environment configuration |
| Machine read | Agent Bearer, audience `foliant`, scope `stock.read` | runtime health and Agent cockpit machine endpoints |
| Machine research | Agent Bearer, scope plus exact Foliant capability grant | versioned Agent research, selection, backtest and Run endpoints |

Unknown API and authentication paths are denied. Browser sessions are never accepted by machine
routes, and Agent Bearers never create browser sessions. Unsafe browser methods additionally require
the configured canonical Origin. Administrator writes emit an allowlisted audit event containing only
request ID, actor ID, method, route template, policy, result, and status code; bodies and route values
are never logged.

Versioned Agent routes require both their coarse `stock.read`/`stock.research` scope and the exact
`foliant.*` capability listed in the Shadow Agent registry. Proxy source addresses and loopback alone
never authorize detailed readiness or machine data.

The first integration phase does not claim multi-tenancy. Existing global financial and operational
records stay administrator-only until each resource has an ownership model and server-side
resource-level authorization.

## Android 个人账本

手机使用系统浏览器 PKCE，回调登记为 `com.shadow.app:/foliant/oauth2redirect`。在身份中心为 public client 登记 Foliant 受众及 `portfolio.read`。服务从 `FOLIANT_MOBILE_CONFIG_FILE` 指向的私有 JSON 读取以下配置。当前服务只有一个个人主账本，每次移动读取均重新核对绑定的发行方和本人 subject。生产绑定按实际受信身份登记。

```json
{
  "issuer": "https://id.example.com",
  "jwks_uri": "https://id.example.com/keys",
  "resource": "https://stock.example.com",
  "client_id": "shadow-app-foliant",
  "owner_subject": "REPLACE_OWNER_SUBJECT"
}
```

公开的 `GET /api/mobile/v1/config` 提供授权参数；同前缀的 `me`、`portfolio`、`trades`、`trades/{id}` 使用资源访问令牌。成交列表接受上一页返回的 cursor。组合中成本来自当前持仓，市值来自带估值日期的最近快照。无快照时 valuation 为 null。

`/me` 返回 `source_scope`，授权后的读取响应通过 `X-Foliant-Source` 返回同一标识，并带有 `Cache-Control: no-store`。App 读取时核对响应来源。App 发送成交卡时同时携带稳定成交编号和此摘要。为 Losna 提供 `trades.get` 的 Foliant 进程须读取同一份本人账本配置。缺少绑定时，带来源的卡片无法通过核对。旧客户端的纯数字历史引用保留原有访问条件。

同花顺摇一摇的成交录入由 `POST /api/mobile/v1/trades/capture` 提供。启用时在同一私有 JSON 设置 `"capture_trade_import": true`，并为该 public client 的 Foliant 资源登记 `portfolio.trade.import`。App 在用户首次选择录入时请求该额外授权。提交需要本人账本绑定、`X-Foliant-Source` 和稳定的 `Idempotency-Key`。服务按成交编号及精确成交字段核对已有记录，对新增成交原子更新持仓，并返回新增和跳过数量。

Shadow 也可在现有登录的 Life 资源下提交成交。配置 `life_capture_resource`（例如 `https://life.example.com`）与 `life_capture_client_id`，并仅在这个资源的域名上将 `/api/life/foliant/trades/capture` 转发到录入端点，保留 Life 的 Host。该入口要求令牌的签发方、唯一受众、原生客户端、已认证本人和令牌编号匹配。该会话适用于这个录入入口，两个入口共用账本和幂等回执。
