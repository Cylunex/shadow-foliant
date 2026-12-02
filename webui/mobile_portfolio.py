"""Native read access to the single personal ledger, bound to its owner's OIDC subject."""
from __future__ import annotations

from functools import lru_cache
import re
import sqlite3
from contextlib import contextmanager
from application.mobile_ledger import MobileConfig

import jwt
from fastapi import APIRouter, HTTPException, Query, Request

PREFIX = "/api/mobile/v1"
SCOPE = "portfolio.read"
REDIRECT = "com.shadow.app:/foliant/oauth2redirect"
router = APIRouter(prefix=PREFIX)
MOBILE_VIEWS = ("snapshots", "funds", "fund-history", "fund-plans", "intraday", "market-briefing")


def mobile_config():
    try:
        return MobileConfig.load()
    except ValueError:
        raise HTTPException(503, "mobile access is not configured") from None


@lru_cache(maxsize=4)
def signing_keys(url):
    return jwt.PyJWKClient(url, timeout=5)


def authorize(authorization: str, config: MobileConfig):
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
        claims = jwt.decode(token, key.key, algorithms=[algorithm], audience=config.resource,
                            issuer=config.issuer, options={"strict_aud": True, "require": ["exp", "iat", "iss", "sub", "aud", "client_id"]})
    except jwt.PyJWKClientConnectionError:
        raise HTTPException(503, "identity service unavailable") from None
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid access token") from None
    scope = claims.get("scope")
    if (claims["client_id"] != config.client_id or claims["sub"] != config.owner_subject
            or not isinstance(scope, str) or SCOPE not in scope.split()):
        raise HTTPException(403, "personal ledger access denied")
    return {"issuer": config.issuer, "sub": claims["sub"], "client_id": config.client_id, "ledger": "primary", "source_scope": config.source_scope}


@router.get("/config")
def native_config():
    config = mobile_config()
    return {"issuer": config.issuer, "resource": config.resource, "client_id": config.client_id,
            "redirect_uri": REDIRECT, "scope": f"openid profile offline_access {SCOPE}"}


@router.get("/me")
def me(request: Request):
    return {**request.state.mobile_identity, "mobile_views": MOBILE_VIEWS}


def portfolio():
    from application.runtime import get_application_services
    return get_application_services().portfolio


def fields(row, names):
    return {name: row.get(name) for name in names}


@router.get("/portfolio")
def summary():
    from portfolio.portfolio_snapshot import get_snapshots
    data = portfolio().summary(all_holdings=True)["data"]
    snapshots = get_snapshots(limit=1, prepare=False)
    holdings = [fields(row, ("code", "name", "quantity", "cost_price")) for row in data["holdings"]]
    return {"currency": "CNY", "mobile_views": MOBILE_VIEWS, "total_cost": data["total_cost"], "holdings_count": data["holdings_count"],
            "holdings": holdings, "valuation": fields(snapshots[0], ("snap_date", "total_mv")) if snapshots else None}


TRADE_FIELDS = ("id", "code", "name", "trade_type", "trade_time", "price", "quantity", "amount", "commission", "tax")


@router.get("/trades")
def trades(cursor: str | None = Query(None, max_length=80), q: str = Query("", max_length=120)):
    from application.services import ApplicationError
    try:
        page = portfolio().trade_page(cursor=cursor, limit=50, query=q.strip())["data"]
    except ApplicationError as exc:
        raise HTTPException(400, "invalid trade cursor") from exc
    return {"records": [fields(row, TRADE_FIELDS) for row in page["records"]], "next_cursor": page["next_cursor"]}


@router.get("/trades/{trade_id}")
def trade(trade_id: int):
    if not 0 < trade_id < 2**63:
        raise HTTPException(404, "trade not found")
    row = portfolio().trade(id=trade_id)["data"]["record"]
    if row is None:
        raise HTTPException(404, "trade not found")
    return fields(row, TRADE_FIELDS)


@router.get("/snapshots")
def snapshots():
    from portfolio.portfolio_snapshot import get_snapshots
    columns = ("snap_date", "total_mv", "total_cost", "pnl_pct", "n_stocks", "daily_mv_change")
    return {"currency": "CNY", "records": [fields(row, columns) for row in get_snapshots(limit=365, prepare=False)]}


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
    result["total_mv"] = snapshot["total_mv"] if snapshot["valuation_count"] else None
    columns = ("code", "name", "shares", "cost_nav", "cost", "nav", "nav_date", "mv", "today_pnl",
               "pnl", "pnl_pct", "state", "unknown_cost_history", "unit_nav_kind",
               "reported_unit_nav", "income_per_10000", "yield_7d")
    result["holdings"] = [fields(row, columns) for row in snapshot["holdings"]]
    return result


@router.get("/fund-plans")
def fund_plans():
    import fund_db
    from fund.fund_service import pending_plans

    plans = ("id", "code", "name", "enabled", "period", "day_of", "amount", "anchor_date", "schedule_status")
    due = ("occurrence_id", "plan_id", "code", "name", "amount", "scheduled_date", "execution_date", "status")
    with existing_fund_storage():
        scheduled = fund_db.get_plans()
        pending = sorted(pending_plans(), key=lambda row: (str(row.get("execution_date") or ""),
                                                            str(row.get("occurrence_id") or "")))
    return {"currency": "CNY", "plans": [fields(plan, plans) for plan in scheduled],
            "pending": [fields(item, due) for item in pending]}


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
def fund_history(code: str):
    import fund_db

    if not re.fullmatch(r"[0-9]{6}", code):
        raise HTTPException(404, "fund not found")
    with existing_fund_storage():
        transactions = fund_db.get_transactions(code)
        if not transactions and not any(str(row["code"]).zfill(6) == code for row in fund_db.get_holdings()):
            raise HTTPException(404, "fund not found")
        navs = fund_db.recorded_nav_history(code, limit=90)
    columns = ("txn_type", "trade_date", "confirmation_date", "nav", "amount", "shares", "fee", "history_status")
    return {"code": code, "currency": "CNY", "navs": navs,
            "transaction_count": len(transactions),
            "transactions": [fields(row, columns) for row in reversed(transactions[-100:])]}


@router.get("/market-briefing")
def market_briefing():
    from webui.mobile_market_briefing import read_market_briefing
    return read_market_briefing()
