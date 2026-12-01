# 本人移动账本读取

The service MUST verify the existing personal ledger binding on each mobile read and return the ledger source header.

- An authorized user reads stock valuation history in ascending date order and sees the actual dates. Missing fund valuation or daily profit stays null. Coverage counts identify partial figures.
- A saved fund installment exposes its scheduled date, execution date and pending status. Reading the installment leaves the plan and the books unchanged.
- A mobile intraday view shows the final persisted observation and its quality. The market briefing uses a persisted product. Opening these views MUST NOT start research or a market scan.
- A second subject, wrong audience, wrong client, or missing scope cannot read any of these pages.

The mobile HTTP contract is exercised in `tests/test_mobile_portfolio.py`.
