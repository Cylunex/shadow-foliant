# 移动账本

## Requirements

The service MUST check the mobile access token, client, scope, audience and configured subject on every private read. It MUST return stable trade IDs and distinguish the date of the last valuation from current holdings cost.

### Scenarios

- A permitted user reads a portfolio without a market snapshot. The response contains the recorded cost and a null valuation.
- A valid token for another owner, client or audience cannot read the same trade.
- The same numeric ID in another personal ledger has a different source scope.

Executable scenarios are in `tests/test_mobile_portfolio.py`.
