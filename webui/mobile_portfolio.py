"""Native read access to the single personal ledger, bound to its owner's OIDC subject."""
from __future__ import annotations

from functools import lru_cache
from application.mobile_ledger import MobileConfig

import jwt
from fastapi import APIRouter, HTTPException, Query, Request

PREFIX = "/api/mobile/v1"
SCOPE = "portfolio.read"
REDIRECT = "com.shadow.app:/foliant/oauth2redirect"
router = APIRouter(prefix=PREFIX)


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
    return request.state.mobile_identity


def portfolio():
    from application.runtime import get_application_services
    return get_application_services().portfolio


def fields(row, names):
    return {name: row.get(name) for name in names}


@router.get("/portfolio")
def summary():
    from portfolio.portfolio_snapshot import get_snapshots
    data = portfolio().summary(all_holdings=True)["data"]
    snapshots = get_snapshots(limit=1)
    holdings = [fields(row, ("code", "name", "quantity", "cost_price")) for row in data["holdings"]]
    return {"currency": "CNY", "total_cost": data["total_cost"], "holdings_count": data["holdings_count"],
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
