# 本人移动账本读取

The service MUST verify the existing personal ledger binding on each mobile read and return the ledger source header.

- An authorized user reads stock valuation history in ascending date order and sees the actual dates. Missing fund valuation or daily profit stays null. Coverage counts identify partial figures.
- A fund holding and its dated history may carry a matching stored `unit_nav_kind` (`confirmed` or `accounting_reference`). Each accounting reference may report per-10,000-unit income in CNY and seven-day annualized yield in percentage points. Exact reported numbers are decimal strings. An absent or null field stays unknown, and an untyped value cannot establish an ordinary unit NAV or a return. No raw evidence, external quote request or schema change is required.
- A saved fund installment exposes its scheduled date, execution date and pending status. Reading the installment leaves the plan and the books unchanged.
- A mobile intraday view shows the final persisted observation and its quality. The market briefing uses a persisted product. Opening these views MUST NOT start research or a market scan.
- A second subject, wrong audience, wrong client, or missing scope cannot read any of these pages.

The mobile HTTP contract is exercised in `tests/test_mobile_portfolio.py`.
