## 新增要求

### 本人只读研究

移动研究查询 MUST 使用当前移动账本的本人授权和来源校验。服务 MUST 只发布已支持的入口，不能通过研究查询修改持仓、订单或行情。

- 无令牌访问三条 GET 路由时返回 401。其他主体或错误受众应被拒绝，POST 不可执行。
- 本人有权限时，三个入口出现在 `mobile_views`，查询返回对应来源并禁止缓存。缺失成交依据时保留阻塞交易日及字段，不能把未核验收益算作零。

### 复盘口径

移动和 Web 查询 MUST 共用复盘窗口和配对标准。周度报告 MUST 分别标明价格可比样本和模拟含费可比样本。

- 在相同日期查询近 90 天和 10 个交易日，移动与 Web 的发布数据一致。非法窗口返回 422。
- 对含费组已有结果但价格标签仍未齐的周，保留含费结果及等待状态，价格差留空。未来周返回 422。

使用 `python -m pytest -q tests/test_mobile_portfolio.py tests/test_web_auth.py tests/test_weekly_contribution.py tests/test_selection_performance.py` 执行回归。
