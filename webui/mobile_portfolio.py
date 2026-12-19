"""Native access to the single personal ledger, bound to its owner's OIDC subject."""
from __future__ import annotations

from functools import lru_cache
import json
import logging
import re
import sqlite3
from time import perf_counter
from urllib.parse import urlsplit
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Literal
from zoneinfo import ZoneInfo
from application.mobile_ledger import MobileConfig
from webui.mobile_stock_day import trade_fees, trading_day_result
from webui.portfolio_quotes import portfolio_quote_time, portfolio_quotes

import jwt
from fastapi import APIRouter, Header, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

PREFIX = "/api/mobile/v1"
SCOPE = "portfolio.read"
CAPTURE_SCOPE = "portfolio.trade.import"
FUND_OCCURRENCE_SCOPE = "portfolio.fund.occurrence.write"
REDIRECT = "com.shadow.app:/foliant/oauth2redirect"
router = APIRouter(prefix=PREFIX)
MOBILE_VIEWS = ("snapshots", "funds", "fund-history", "fund-plans", "intraday", "market-briefing", "combined-assets", "trade-filters",
                "decision-loop", "selection-review", "weekly-contribution")
log = logging.getLogger(__name__)


def mobile_config():
    try:
        return MobileConfig.load()
    except ValueError:
        raise HTTPException(503, "mobile access is not configured") from None


@lru_cache(maxsize=4)
def signing_keys(url):
    return jwt.PyJWKClient(url, timeout=5)


def granted_scopes(claims):
    """Authelia uses an scp list. Also accept the RFC 9068 scope string."""
    scope, scp = claims.get("scope"), claims.get("scp")
    if "scope" in claims and not isinstance(scope, str):
        return set()
    if "scp" in claims and (not isinstance(scp, list) or any(
            not isinstance(item, str) or item.split() != [item] for item in scp)):
        return set()
    from_string = set(scope.split()) if scope is not None else None
    from_list = set(scp) if scp is not None else None
    if from_string is not None and from_list is not None and from_string != from_list:
        return set()
    return from_string if from_string is not None else from_list or set()


def authorize(authorization: str, config: MobileConfig, *, host: str = "", capture: bool = False):
    life = bool(config.life_capture_resource and host.lower() ==
                urlsplit(config.life_capture_resource).netloc.lower())
    life = life and (capture or config.shadow_portfolio_read)
    audience = config.life_capture_resource if life else config.resource
    client_id = config.life_capture_client_id if life else config.client_id
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 16384:
        raise HTTPException(401, "bearer token required")
    try:
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg")
        if str(header.get("typ")).lower() not in {"at+jwt", "application/at+jwt"} or algorithm not in ("RS256", "ES256"):
            raise jwt.InvalidTokenError()
        key = signing_keys(config.jwks_uri).get_signing_key_from_jwt(token)
        if getattr(key, "algorithm_name", algorithm) != algorithm:
            raise jwt.InvalidTokenError()
        claims = jwt.decode(token, key.key, algorithms=[algorithm], audience=audience,
                            issuer=config.issuer, options={"require": ["exp", "iat", "iss", "sub", "aud", "client_id"]})
        if claims["aud"] not in (audience, [audience]) or (life and not claims.get("jti")):
            raise jwt.InvalidTokenError()
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(503, "identity service unavailable") from None
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid access token") from None
    scopes = granted_scopes(claims)
    if (claims["client_id"] != client_id or claims["sub"] != config.owner_subject
            or ("openid" if life else SCOPE) not in scopes):
        raise HTTPException(403, "personal ledger access denied")
    return {"issuer": config.issuer, "sub": claims["sub"], "client_id": client_id,
            "ledger": "primary", "source_scope": config.source_scope,
            "capture_trade_import": config.capture_trade_import and (capture if life else CAPTURE_SCOPE in scopes),
            "fund_occurrence_write": config.fund_occurrence_write and
            (life or config.native_fund_occurrence_write and FUND_OCCURRENCE_SCOPE in scopes),
            **({"life_capture": True} if life and capture else {})}


@router.get("/config")
def native_config():
    config = mobile_config()
    return {"issuer": config.issuer, "resource": config.resource, "client_id": config.client_id,
            "redirect_uri": REDIRECT, "scope": f"openid profile offline_access {SCOPE}",
            "capture_trade_scope": CAPTURE_SCOPE if config.capture_trade_import else None,
            "fund_occurrence_scope": FUND_OCCURRENCE_SCOPE if config.fund_occurrence_write and config.native_fund_occurrence_write else None}


@router.get("/me")
def me(request: Request):
    return {**request.state.mobile_identity, "mobile_views": MOBILE_VIEWS}


def portfolio():
    from application.runtime import get_application_services
    return get_application_services().portfolio


def fields(row, names):
    return {name: row.get(name) for name in names}


def snapshot_quotes(snapshot):
    try:
        rows = json.loads(snapshot.get("holdings_json") or "[]")
    except (TypeError, ValueError):
        return {}
    if not isinstance(rows, list):
        return {}
    return {row["code"]: row for row in rows if isinstance(row, dict)
            and isinstance(row.get("code"), str) and row.get("price_source") == "quote"}


def _finite_decimal(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def stock_price_fields(holding, value, previous_close=None):
    quantity = _finite_decimal(holding.get("quantity"))
    price = _finite_decimal(value)
    if quantity is None or quantity <= 0 or price is None or price <= 0:
        return {}
    result = {"price": price, "mv": round(quantity * price, 2)}
    cost = _finite_decimal(holding.get("cost_price"))
    if cost is not None:
        result["pnl"] = round(quantity * (price - cost), 2)
        result["pnl_pct"] = (price - cost) / cost if cost > 0 else None
    close = _finite_decimal(previous_close)
    if close is not None and close > 0:
        result["today_pnl"] = round(quantity * (price - close), 2)
        result["today_change_pct"] = (price - close) / close
    return result


def holding_valuation(holding, quote, saved, snap_date):
    from portfolio.portfolio_snapshot import _resolve_price

    quote = quote or {}
    previous_close = quote.get("last_close") or quote.get("prev_close")
    live = stock_price_fields(holding, quote.get("price"), previous_close)
    previous = _finite_decimal((saved or {}).get("price"))
    _, _, anomaly = _resolve_price(quote.get("price"), float(previous or 0), 0)
    warning = {"quote_anomaly": True} if anomaly else {}
    if live and not anomaly:
        return live | {"valuation_basis": "quote", "quote_as_of": portfolio_quote_time(quote)}
    if saved and snap_date:
        fallback = stock_price_fields(holding, previous)
        if fallback and _finite_decimal(holding.get("quantity")) == _finite_decimal(saved.get("qty")):
            return warning | fallback | {"valuation_basis": "snapshot", "valuation_date": snap_date}
        if fallback:
            return warning | {"estimated_mv": fallback["mv"], "estimate_date": snap_date}
    return warning


def current_stock_valuation(holdings):
    from webui.mobile_assets import asset_business_day

    valued = [row for row in holdings if "mv" in row]
    known = sum((row["mv"] for row in valued), Decimal(0)) if valued or not holdings else None
    bases = {row["valuation_basis"] for row in valued}
    dates = sorted(day for row in valued
                   if (day := asset_business_day(row.get("quote_as_of") or row.get("valuation_date"))))
    complete = len(valued) == len(holdings)
    return {
        "status": "complete" if complete else "partial" if valued else "unavailable",
        "total_mv": known if complete else None, "known_mv": known,
        "valued_count": len(valued), "position_count": len(holdings),
        "basis": next(iter(bases)) if len(bases) == 1 else "mixed" if bases else None,
        "as_of_from": dates[0] if dates else None, "as_of_to": dates[-1] if dates else None,
    }


@router.get("/portfolio")
def summary():
    from portfolio.portfolio_snapshot import get_snapshots
    data = portfolio().summary(all_holdings=True)["data"]
    snapshots = get_snapshots(limit=2, prepare=False, include_holdings=True)
    snapshot = snapshots[-1] if snapshots else None
    stored = snapshot_quotes(snapshot) if snapshot else {}
    snap_date = snapshot.get("snap_date") if snapshot else None
    quotes = portfolio_quotes(data["holdings"])
    holdings = []
    for row in data["holdings"]:
        code = str(row.get("code") or "")
        values = holding_valuation(row, quotes.get(code), stored.get(code), snap_date)
        holdings.append(fields(row, ("code", "name", "quantity", "cost_price")) | values)
    try:
        trading = trading_day_result(holdings, snapshots, portfolio().trade_page)
    except Exception as exc:
        log.warning("Mobile trade comparison unavailable (%s)", type(exc).__name__)
        trading = None
    return {"currency": "CNY", "mobile_views": MOBILE_VIEWS, **({"trading_day": trading} if trading else {}),
            "total_cost": data["total_cost"], "holdings_count": data["holdings_count"],
            "holdings": holdings, "current_valuation": current_stock_valuation(holdings),
            "valuation": fields(snapshot, ("snap_date", "total_mv")) if snapshot else None}


TRADE_FIELDS = ("id", "code", "name", "trade_type", "trade_time", "price", "quantity", "amount", "commission", "tax")


@router.get("/trades")
def trades(
    cursor: str | None = Query(None, max_length=80),
    q: str = Query("", max_length=120),
    start_on: date | None = None,
    end_on: date | None = None,
    direction: Literal["buy", "sell"] | None = None,
):
    from application.services import ApplicationError
    try:
        filters = {key: value for key, value in (
            ("start_on", start_on), ("end_on", end_on), ("direction", direction)
        ) if value is not None}
        page = portfolio().trade_page(cursor=cursor, limit=50, query=q.strip(), **filters)["data"]
    except ApplicationError as exc:
        raise HTTPException(exc.status_code, exc.message) from None
    return {"records": [fields(row, TRADE_FIELDS) for row in page["records"]], "next_cursor": page["next_cursor"]}


class CapturedTrade(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=75)
    code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    trade_time: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+08:00$")
    trade_type: str = Field(pattern=r"^(买入|卖出)$")
    quantity: int = Field(strict=True, gt=0, le=2147483647)
    price: Decimal = Field(gt=0, max_digits=14, decimal_places=4)
    amount: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=4)
    commission: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=4)
    tax: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=4)
    broker_execution_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,48}$")
    broker_order_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,48}$")


class CapturedTrades(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[CapturedTrade] = Field(min_length=1, max_length=300)


@router.post("/trades/capture")
def import_capture(body: CapturedTrades, request: Request,
                   key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^ths_[a-f0-9]{64}$")],
                   source_scope: Annotated[str | None, Header(alias="X-Foliant-Source")] = None):
    from application.runtime import get_application_services
    from application.services import ApplicationError

    identity = request.state.mobile_identity
    if not identity["capture_trade_import"] or (not identity.get("life_capture") and source_scope != identity["source_scope"]):
        raise HTTPException(403, "trade import grant or ledger binding missing")
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    for index, row in enumerate(body.rows, 1):
        try:
            if datetime.fromisoformat(row.trade_time) > now:
                raise ValueError()
        except ValueError:
            raise HTTPException(422, f"第 {index} 行成交时间无效或晚于当前时间") from None
    try:
        return get_application_services().trade_entry.import_capture(
            rows=[row.model_dump(mode="json", exclude_none=True) for row in body.rows],
            actor_id="mobile:" + identity["source_scope"], idempotency_key=key,
        )
    except ApplicationError as exc:
        raise HTTPException(exc.status_code, exc.message) from None


@router.get("/trades/{trade_id}")
def trade(trade_id: int):
    if not 0 < trade_id < 2**63:
        raise HTTPException(404, "trade not found")
    row = portfolio().trade(id=trade_id, mobile_detail=True)["data"]["record"]
    if row is None:
        raise HTTPException(404, "trade not found")
    result = fields(row, TRADE_FIELDS + ("source", "note"))
    if row.get("trade_type") == "卖出":
        result["fees_known"] = trade_fees(row) is not None
        result["profit_loss"] = row.get("profit_loss") if result["fees_known"] else None
        if result["profit_loss"] is None and trade_fees(row) is not None:
            from portfolio.realized_pnl import realized_profit
            estimate = realized_profit(row)
            if estimate is not None:
                result.update(profit_loss=estimate, profit_loss_estimated=True)
    return result


# At most one snapshot or published NAV per date, including a leap day.
HISTORY_DAYS = 1096


@router.get("/snapshots")
def snapshots(to: date | None = None):
    from portfolio.portfolio_snapshot import get_snapshots
    columns = ("snap_date", "total_mv", "total_cost", "pnl_pct", "n_stocks", "daily_mv_change",
               "quote_count", "fallback_count", "anomaly_count")
    rows = get_snapshots(limit=HISTORY_DAYS + 1, prepare=False, through=to)
    return {"currency": "CNY", "through": to, "truncated": len(rows) > HISTORY_DAYS,
            "records": [fields(row, columns) for row in rows[-HISTORY_DAYS:]]}


@contextmanager
def existing_fund_storage():
    try:
        yield
    except Exception as exc:
        # Old installations may not yet have the fund ledger migration.
        missing = getattr(exc, "pgcode", None) in {"42P01", "42703"}
        if isinstance(exc, sqlite3.OperationalError):
            missing = str(exc).startswith(("no such table:", "no such column:"))
        if missing:
            raise HTTPException(503, "fund storage is not ready") from exc
        raise


@router.get("/funds")
def funds():
    from fund.fund_service import holdings_snapshot

    with existing_fund_storage():
        snapshot = holdings_snapshot()
    result = fields(snapshot, ("as_of", "total_count", "fresh_count", "valuation_count", "confirmed_daily_pnl"))
    result["currency"] = "CNY"
    active = [row for row in snapshot["holdings"] if _finite_decimal(row.get("shares")) != 0]
    exited = [row for row in snapshot["holdings"] if _finite_decimal(row.get("shares")) == 0]
    known = [v for row in active if (v := _finite_decimal(row.get("mv_cny"))) is not None]
    result["known_mv"] = sum(known, Decimal(0)) if known or not active else None
    result["currency_subtotals"] = snapshot.get("currency_subtotals", {})
    result["total_count"] = len(active)
    result["valuation_count"] = len(known)
    result["fresh_count"] = sum(row.get("today_pnl_cny") is not None for row in active)
    result["total_mv"] = result["known_mv"] if len(known) == len(active) else None
    columns = ("code", "name", "currency", "mv_cny", "today_pnl_cny", "shares", "cost_nav", "cost", "nav", "nav_date", "mv", "today_pnl",
               "pnl", "pnl_pct", "state", "unknown_cost_history", "unit_nav_kind",
               "reported_unit_nav", "income_per_10000", "yield_7d")
    from fund.nav_disclosure import progress
    try:
        result["nav_progress"] = progress({**snapshot, "holdings": active})
    except Exception:
        result["nav_progress"] = None
    columns += ("nav_status", "nav_note")
    result["holdings"] = [fields(row, columns) for row in active]
    result["exited"] = [dict(fields(row, columns), exited=True) for row in exited]
    result["daily_pnl_position_count"] = len(active) + len(exited)
    result["daily_pnl_count"] = snapshot["fresh_count"]
    return result


@router.get("/portfolio/combined")
def combined(request: Request = None, response: Response = None):
    from fund.fund_service import holdings_snapshot
    from webui.mobile_assets import combined_overview

    started = perf_counter()
    timings = {}
    result = combined_overview(summary, holdings_snapshot, timings=timings)
    timings["combined"] = (perf_counter() - started) * 1000
    metrics = ", ".join(f"{part};dur={elapsed:.1f}" for part, elapsed in timings.items())
    if response is not None:
        response.headers["Server-Timing"] = metrics
    if request is not None:
        # Correlate with the access log without including asset values or credentials.
        log.info("mobile_combined request_id=%s status=%s timing=%s",
                 getattr(request.state, "request_id", ""), result["status"], metrics)
    return result


def _plan_amount(row, names):
    # A share class's valuation currency does not establish the plan debit currency.
    currency = str(row.get("currency") or "").strip().upper()
    result = fields(row, names)
    if not currency:
        return {**result, "currency": "CNY", "currency_source": "legacy_default"}
    if not re.fullmatch(r"[A-Z]{3}", currency):
        return {**result, "currency": None, "currency_source": "invalid"}
    return {**result, "currency": currency, "currency_source": "record"}


@router.get("/fund-plans")
def fund_plans(request: Request):
    import fund_db
    from fund.fund_contracts import fingerprint, now
    from fund.fund_service import pending_plans
    from fund.occurrence_actions import actions_for

    plans = ("id", "code", "name", "enabled", "period", "day_of", "amount", "anchor_date", "schedule_status")
    due = ("occurrence_id", "plan_id", "code", "name", "amount", "scheduled_date", "execution_date", "status", "confirmed_amount")
    with existing_fund_storage():
        scheduled = fund_db.get_plans()
        pending = sorted(pending_plans(), key=lambda row: (str(row.get("execution_date") or ""),
                                                            str(row.get("occurrence_id") or "")))
    can_write = request.state.mobile_identity["fund_occurrence_write"]
    today = now()[:10]
    rows = []
    for item in pending:
        row = _plan_amount(item, due)
        key = item.get("occurrence_id")
        actions = actions_for(item, today) if can_write and isinstance(key, str) and re.fullmatch(r"[a-f0-9]{64}", key) else []
        if row["currency"] is None:
            actions = [action for action in actions if action != "confirm"]
        row["actions"] = actions
        if actions:
            row["revision"] = fingerprint(item)
        rows.append(row)
    projected = [_plan_amount(plan, plans) for plan in scheduled]
    currencies = {item["currency"] for item in projected + rows}
    return {"currency": next(iter(currencies), "CNY") if len(currencies) <= 1 else None,
            "plans": projected, "pending": rows}


class FundReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    nav: Decimal = Field(gt=0, max_digits=14, decimal_places=6)
    shares: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    fee: Decimal = Field(ge=0, max_digits=18, decimal_places=2)
    application_date: date
    nav_date: date
    confirmation_date: date
    settlement_date: date
    external_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,96}$")


class FundOccurrenceAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm", "skip"]
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    receipt: FundReceipt | None = None

    @model_validator(mode="after")
    def check_receipt(self):
        if (self.receipt is not None) != (self.action == "confirm"):
            raise ValueError("confirmation requires a receipt")
        return self


@router.post("/fund-occurrences/{occurrence_id}/action")
def fund_occurrence_action(
    occurrence_id: Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")], body: FundOccurrenceAction, request: Request,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^dca_[a-f0-9]{32}$")],
    source_scope: Annotated[str | None, Header(alias="X-Foliant-Source")] = None,
):
    from fund.occurrence_actions import OccurrenceConflict, OccurrenceMissing, resolve

    identity = request.state.mobile_identity
    if not identity["fund_occurrence_write"] or source_scope != identity["source_scope"]:
        raise HTTPException(403, "当前投资授权不允许处理定投期次")
    try:
        with existing_fund_storage():
            return resolve(
                occurrence_id, action=body.action, revision=body.revision,
                trade=body.receipt.model_dump(mode="json", exclude_none=True) if body.receipt else None,
                source_scope=source_scope, request_key=key,
            )
    except OccurrenceMissing as exc:
        raise HTTPException(404, str(exc)) from None
    except OccurrenceConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/intraday")
def intraday():
    observation = portfolio().intraday_decision()
    snapshot = observation.get("data") or {}
    result = fields(snapshot, ("trade_date", "generated_at"))
    result["status"] = observation["status"]
    columns = ("symbol", "name", "action_cn", "reason", "price_actionable")
    for group in ("holdings", "formal_top5", "formal_top15_watch"):
        result[group] = [fields(row, columns) for row in snapshot.get(group) or []]
    return result


@router.get("/funds/{code}/history")
def fund_history(code: str, to: date | None = None):
    import fund_db
    from fund.fund_currency import fund_currency
    from fund.fund_ledger import saved_item

    if not re.fullmatch(r"[0-9]{6}", code):
        raise HTTPException(404, "fund not found")
    with existing_fund_storage():
        transactions = fund_db.get_transactions(code, through=to.isoformat()) if to else fund_db.get_transactions(code)
        if to:
            cutoff = to.isoformat()
            transactions = [row for row in transactions if row.get("trade_date")
                            and str(row["trade_date"])[:10] <= cutoff
                            and str(row.get("confirmation_date") or row["trade_date"])[:10] <= cutoff]
        if not transactions and not any(str(row["code"]).zfill(6) == code for row in fund_db.get_holdings()):
            raise HTTPException(404, "fund not found")
        navs = fund_db.recorded_nav_history(code, limit=HISTORY_DAYS + 1, through=to)
        currency = fund_currency(saved_item("profile", code))
    columns = ("txn_type", "currency", "trade_date", "confirmation_date", "nav", "amount", "shares", "fee", "history_status")
    return {"code": code, "currency": currency, "navs": navs[:HISTORY_DAYS],
            "through": to, "navs_truncated": len(navs) > HISTORY_DAYS,
            "transaction_count": len(transactions),
            "transactions": [fields(row, columns) for row in reversed(transactions[-100:])]}


@router.get("/market-briefing")
def market_briefing():
    from webui.mobile_market_briefing import read_market_briefing
    return read_market_briefing()


@router.get("/decision-loop")
def decision_loop():
    from application.decision_loop import DecisionLoopService
    from webui.mobile_research import settlement_view

    return settlement_view(DecisionLoopService().dashboard())


@router.get("/selection-review")
def selection_review(days: int = 30, horizon: int = 5, to: date | None = None):
    from webui.decision_loop_routes import InvalidReviewWindow, published_selection_review

    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    end = to or today
    if end > today or end.toordinal() < days or not 1 <= days <= HISTORY_DAYS:
        raise HTTPException(422, "复盘日期范围无效")
    try:
        return published_selection_review(days, horizon, mobile_end=end)
    except InvalidReviewWindow as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/weekly-contribution")
def weekly_contribution_view(week_of: date | None = None):
    from application.weekly_contribution import weekly_contribution
    from data.research_store import ResearchStore
    from webui.mobile_research import weekly_view

    try:
        report = weekly_contribution(ResearchStore(ensure_schema=False),
                                     week_of=week_of.isoformat() if week_of else None)
    except ValueError as exc:
        if str(exc) != "future_week":
            raise
        raise HTTPException(422, "请选择本周或更早的日期") from None
    return weekly_view(report)
