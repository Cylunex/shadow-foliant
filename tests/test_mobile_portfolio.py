import json
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from application.mobile_ledger import MobileConfig
from webui.api_server import app
from webui.mobile_portfolio import PREFIX


class MobilePortfolioTest(TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.config = dict(issuer="https://id.example.com", jwks_uri="https://id.example.com/keys",
                           resource="https://stock.example.com", client_id="mobile", owner_subject="owner-a")
        path = Path(self.temporary.name, "mobile.json")
        self.config_path = path
        path.write_text(json.dumps(self.config))
        for patcher in [patch.dict(os.environ, FOLIANT_MOBILE_CONFIG_FILE=str(path))]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.private = rsa.generate_private_key(65537, 2048)
        keys = patch("webui.mobile_portfolio.signing_keys").start()
        self.addCleanup(patch.stopall)
        keys.return_value.get_signing_key_from_jwt.return_value = SimpleNamespace(key=self.private.public_key(), algorithm_name="RS256")
        self.ledger = patch("webui.mobile_portfolio.portfolio").start().return_value
        self.quote_reader = patch("webui.mobile_portfolio.portfolio_quotes", return_value={}).start()
        self.ledger.trade.return_value = {"data": {"record": {"id": 19, "name": "示例", "code": "000001", "order_id": "internal"}}}
        self.ledger.trade_page.return_value = {"data": {"records": [{"id": 19}], "next_cursor": None}}
        self.ledger.summary.return_value = {"data": {"total_cost": 80, "holdings_count": 1,
                                                     "holdings": [{"name": "示例", "quantity": 2, "note": "internal"}]}}

    def test_mobile_portfolio_distinguishes_buy_day_result_from_change_since_close(self):
        self.ledger.summary.return_value["data"]["holdings"] = [
            {"code": "000001", "quantity": 100, "cost_price": 11}]
        self.quote_reader.return_value = {
            "000001": {"price": 11, "last_close": 10, "quote_time": "20261113150000"}}
        fill = dict(code="000001", trade_type="买入", position_effect="apply", quantity=100, price=11,
                    amount=1100, commission=2, tax=0, delta_qty=100, pos_quantity=100, id=4,
                    trade_time="2026-11-13T02:00:00Z")
        self.ledger.trade_page.return_value = {"data": {"records": [fill], "next_cursor": None}}
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[]):
            response = self.client.get(PREFIX + "/portfolio", headers=self.header())
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["trading_day"]["net"], "-2.00")
        self.assertEqual(float(result["holdings"][0]["today_pnl"]), 100)

    def test_mobile_trade_detail_does_not_expand_default_trade_projection(self):
        from application.services import PortfolioAccessService

        row = {"id": 19, "source": "ui_manual", "profit_loss": -17.28, "note": "测试备注"}
        service = PortfolioAccessService(portfolio_db=SimpleNamespace(get_trades=lambda **kwargs: [row]))
        detail = service.trade(id=19, mobile_detail=True)["data"]["record"]
        self.assertEqual(detail["note"], row["note"])
        self.assertEqual(detail["profit_loss"], -17.28)
        default = service.trade(id=19)["data"]["record"]
        self.assertNotIn("note", default)
        self.assertNotIn("profit_loss", default)

    def header(self, typ="at+jwt", **claims):
        grant = dict({"iss": self.config["issuer"], "sub": "owner-a", "aud": self.config["resource"],
                                 "exp": int(time.time())+300, "iat": int(time.time()), "scope": "portfolio.read",
                                 "client_id": "mobile"}, **claims)
        if claims.get("scope", "default") is None:
            grant.pop("scope")
        token = jwt.encode(grant, self.private, algorithm="RS256", headers={"typ": typ, "kid": "test"})
        return {"Authorization": "Bearer " + token}

    def test_authelia_scope_array_and_standard_scope_string_remain_restricted(self):
        for claims, expected in [
                ({"scope": None, "scp": ["openid", "portfolio.read"]}, 200),
                ({"scope": "portfolio.read openid", "scp": ["openid", "portfolio.read"]}, 200),
                ({"scope": None, "scp": ["openid"]}, 403),
                ({"scope": None, "scp": "portfolio.read"}, 403),
                ({"scope": None, "scp": ["portfolio.read", 9]}, 403),
                ({"scope": None, "scp": ["portfolio.read openid"]}, 403),
                ({"scope": "portfolio.read", "scp": ["openid"]}, 403),
        ]:
            with self.subTest(claims=claims):
                self.assertEqual(self.client.get(PREFIX+"/me", headers=self.header(**claims)).status_code, expected)

    def test_native_contract_uses_the_ledger_and_returns_only_mobile_fields(self):
        self.assertNotIn("owner_subject", self.client.get(PREFIX+"/config").json())
        headers = self.header()
        identity = self.client.get(PREFIX+"/me", headers=headers).json()
        self.assertEqual(identity["ledger"], "primary")
        self.assertIn("fund-history", identity["mobile_views"])
        self.assertEqual(identity["source_scope"], MobileConfig(**self.config).source_scope)
        other = MobileConfig(**dict(self.config, owner_subject="owner-b"))
        self.assertNotEqual(identity["source_scope"], other.source_scope)
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[{"snap_date":"2026-11-13","total_mv":90}]):
            response = self.client.get(PREFIX+"/portfolio", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-Foliant-Source"], identity["source_scope"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["valuation"]["snap_date"], "2026-11-13")
        self.assertNotIn("note", response.json()["holdings"][0])
        self.assertEqual(identity["mobile_views"], response.json()["mobile_views"])
        self.assertEqual(self.client.get(PREFIX+"/trades", headers=headers).json()["records"][0]["id"], 19)
        row = self.client.get(PREFIX+"/trades/19", headers=headers).json()
        self.assertEqual(row["name"], "示例")
        self.assertEqual(row["code"], "000001")
        self.assertNotIn("order_id", row)
        self.assertNotIn("profit_loss", row)
        fill = self.ledger.trade.return_value["data"]["record"]
        fill.update(trade_type="卖出", profit_loss=0, source="ui_manual", note="分批卖出")
        self.ledger.trade_page.return_value["data"]["records"] = [fill]
        detail = self.client.get(PREFIX + "/trades/19", headers=headers).json()
        self.assertEqual((detail["profit_loss"], detail["source"], detail["note"]), (None, "ui_manual", "分批卖出"))
        self.assertFalse(detail["fees_known"])
        listed = self.client.get(PREFIX + "/trades", headers=headers).json()["records"][0]
        self.assertTrue({"source", "note", "profit_loss"}.isdisjoint(listed))
        fill["profit_loss"] = None
        self.assertIsNone(self.client.get(PREFIX + "/trades/19", headers=headers).json()["profit_loss"])
        fill.update(price=11, quantity=100, pos_cost_price=10, commission=5, tax=None, extra={"tax": 1})
        estimate = self.client.get(PREFIX + "/trades/19", headers=headers).json()
        self.assertEqual(estimate["profit_loss"], 94)
        self.assertTrue(estimate["profit_loss_estimated"])
        fill["extra"] = {}
        self.assertIsNone(self.client.get(PREFIX + "/trades/19", headers=headers).json()["profit_loss"])
        self.client.get(PREFIX+"/trades", params={"q": " 示例 ", "cursor": "opaque"}, headers=headers)
        self.ledger.trade_page.assert_called_with(cursor="opaque", limit=50, query="示例")
        from datetime import date
        filtered = self.client.get(PREFIX+"/trades",
                                   params={"start_on": "2026-11-12", "end_on": "2026-11-13", "direction": "sell"},
                                   headers=headers)
        self.assertEqual(filtered.status_code, 200)
        self.ledger.trade_page.assert_called_with(cursor=None, limit=50, query="", direction="sell",
                                                  start_on=date(2026, 11, 12), end_on=date(2026, 11, 13))
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[]):
            self.assertIsNone(self.client.get(PREFIX+"/portfolio", headers=headers).json()["valuation"])

    def test_all_private_reads_enforce_owner_client_type_scope_and_audience(self):
        for path in ["/me", "/portfolio", "/portfolio/combined", "/trades", "/trades/19", "/snapshots", "/funds", "/funds/000002/history", "/fund-plans", "/intraday", "/market-briefing",
                     "/decision-loop", "/selection-review", "/weekly-contribution"]:
            for headers, status in [({},401), (self.header(sub="owner-b"),403), (self.header(client_id="other"),403),
                                    (self.header(scope="openid"),403), (self.header(typ="JWT"),401),
                                    (self.header(exp=1),401), (self.header(aud="https://other.example.com"),401),
                                    (self.header(aud=[self.config["resource"], "other"]),401), (self.header(iss="https://other.example.com"),401)]:
                with self.subTest(path=path, status=status):
                    self.assertEqual(self.client.get(PREFIX+path, headers=headers).status_code, status)
        self.ledger.trade.assert_not_called()
        self.ledger.summary.assert_not_called()
        self.assertIn(self.client.post(PREFIX+"/trades", headers=self.header()).status_code, (403,405))

    def test_capture_import_requires_opt_in_write_scope_and_the_same_ledger(self):
        scope = "portfolio.read portfolio.trade.import"
        key = "ths_" + "a" * 64
        ledger = MobileConfig(**self.config).source_scope
        fill = {"name": "示例", "trade_time": "2020-01-02T10:08:02+08:00",
                "trade_type": "卖出", "quantity": 700, "price": "16.08"}

        def post(source=ledger, body=None, **claims):
            headers = self.header(**claims) | {"X-Foliant-Source": source, "Idempotency-Key": key}
            return self.client.post(PREFIX + "/trades/capture", headers=headers, json=body or {"rows": [fill]})

        with patch("application.runtime.get_application_services") as runtime:
            self.assertEqual(post(scope=scope).status_code, 403)
            self.config_path.write_text(json.dumps(dict(self.config, capture_trade_import=True)))
            self.assertEqual(self.client.get(PREFIX + "/config").json()["capture_trade_scope"], "portfolio.trade.import")
            self.assertEqual(post().status_code, 403)
            self.assertEqual(post(source="other", scope=scope).status_code, 403)
            self.assertEqual(post(scope=scope, sub="other").status_code, 403)
            self.assertEqual(post(scope=scope, body={"rows": [dict(fill, trade_time="2020-01-02")]}).status_code, 422)
            runtime.assert_not_called()
            importer = runtime.return_value.trade_entry.import_capture
            importer.return_value = {"status": "complete", "imported": 0, "skipped_existing": 1}
            response = post(scope=scope)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers["X-Foliant-Source"], ledger)
            self.assertEqual(response.json()["skipped_existing"], 1)
            importer.assert_called_once_with(rows=[fill], actor_id="mobile:" + ledger, idempotency_key=key)

    def test_life_access_token_can_only_import_under_its_own_resource_for_the_same_owner(self):
        resource = "https://life.example.com"
        settings = dict(self.config, capture_trade_import=True, life_capture_resource=resource,
                        life_capture_client_id="shadow-android")
        self.config_path.write_text(json.dumps(settings))
        fill = {"code": "002026", "trade_time": "2020-01-02T10:08:02+08:00",
                "trade_type": "卖出", "quantity": 700, "price": "16.08"}
        key = "ths_" + "a" * 64
        life = {"aud": [resource], "client_id": "shadow-android", "scope": None,
                "scp": ["openid", "profile"], "jti": "life-token"}

        def post(host="life.example.com", **changes):
            token = self.header(**(life | changes))
            return self.client.post(PREFIX + "/trades/capture",
                headers=token | {"Host": host, "Idempotency-Key": key}, json={"rows": [fill]})

        with patch("application.runtime.get_application_services") as runtime:
            self.assertEqual(post(host="stock.example.com").status_code, 401)
            self.assertEqual(post(sub="other").status_code, 403)
            self.assertEqual(post(client_id="browser-app").status_code, 403)
            self.assertEqual(post(aud=[resource, self.config["resource"]]).status_code, 401)
            self.assertEqual(post(jti=None).status_code, 401)
            self.assertEqual(self.client.get(PREFIX + "/portfolio",
                headers=self.header(**life) | {"Host": "life.example.com"}).status_code, 401)
            runtime.assert_not_called()
            importer = runtime.return_value.trade_entry.import_capture
            importer.return_value = {"status": "complete", "imported": 0, "skipped_existing": 1}
            response = post()
            self.assertEqual(response.status_code, 200, response.text)
            ledger = MobileConfig(**settings).source_scope
            self.assertEqual(response.headers["X-Foliant-Source"], ledger)
            importer.assert_called_once_with(rows=[fill], actor_id="mobile:" + ledger, idempotency_key=key)

    def test_shadow_account_can_read_only_on_the_bound_life_origin(self):
        resource = "https://life.example.com"
        settings = dict(self.config, life_capture_resource=resource, life_capture_client_id="shadow-android",
                        shadow_portfolio_read=True)
        self.config_path.write_text(json.dumps(settings))
        life = dict(aud=[resource], client_id="shadow-android", scope=None, scp=["openid"], jti="shadow-token")

        def read(host="life.example.com", **claims):
            return self.client.get(PREFIX + "/me", headers=self.header(**(life | claims)) | {"Host": host})

        response = read()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Foliant-Source"], MobileConfig(**settings).source_scope)
        self.assertFalse(response.json()["capture_trade_import"])
        self.assertEqual(read(host="stock.example.com").status_code, 401)
        self.assertEqual(read(aud=[resource, settings["resource"]]).status_code, 401)
        self.assertEqual(read(client_id=settings["client_id"]).status_code, 403)
        self.assertEqual(read(sub="other").status_code, 403)
        self.assertEqual(read(scp=["profile"]).status_code, 403)
        self.assertEqual(self.client.get(PREFIX + "/me", headers=self.header()).status_code, 200)

    def test_mobile_snapshots_and_observations_keep_dates_and_quality(self):
        headers = self.header()
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[
            {"snap_date": "2026-11-13", "total_mv": 90, "pnl_pct": None, "holdings_json": "private"}]) as history:
            response = self.client.get(PREFIX + "/snapshots", headers=headers)
        history.assert_called_once_with(limit=1097, prepare=False, through=None)
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[{"total_mv": i} for i in range(1097)]) as older:
            archive = self.client.get(PREFIX + "/snapshots?to=2024-02-29", headers=headers).json()
            self.assertEqual(older.call_args.kwargs["through"].isoformat(), "2024-02-29")
            self.assertEqual(archive["through"], "2024-02-29")
            self.assertTrue(archive["truncated"])
            self.assertEqual(len(archive["records"]), 1096)
            self.assertEqual(archive["records"][0]["total_mv"], 1)
        self.assertFalse(response.json()["truncated"])
        self.assertEqual(response.headers["X-Foliant-Source"], MobileConfig(**self.config).source_scope)
        self.assertEqual(response.json()["records"][0]["total_mv"], 90)
        self.assertNotIn("holdings_json", response.json()["records"][0])
        self.ledger.intraday_decision.return_value = {"data": None, "status": "missing"}
        self.assertEqual(self.client.get(PREFIX + "/intraday", headers=headers).json()["status"], "missing")
        self.ledger.intraday_decision.return_value = {"status": "degraded", "data": {
            "trade_date": "2026-11-13", "holdings": [{"symbol": "000001", "action_cn": "数据不足",
            "price_actionable": False, "requested_action": "sell", "internal": "private"}]}}
        result = self.client.get(PREFIX + "/intraday", headers=headers).json()
        self.assertEqual(result["status"], "degraded")
        self.assertIs(result["holdings"][0]["price_actionable"], False)
        self.assertNotIn("requested_action", result["holdings"][0])

    def test_fund_pages_preserve_unknown_valuation_and_exclude_account_metadata(self):
        headers = self.header()
        with patch("fund_db.init_db", side_effect=AssertionError("read attempted schema setup")), patch("fund.fund_service.holdings_snapshot", return_value={
            "as_of": "2026-11-13", "total_mv": 0, "valuation_count": 0, "total_count": 1, "fresh_count": 0,
            "holdings": [{"code": "000002", "shares": 10, "state": "partial", "note": "private"}]}):
            result = self.client.get(PREFIX + "/funds", headers=headers).json()
        self.assertIsNone(result["total_mv"])
        self.assertIsNone(result["confirmed_daily_pnl"])
        self.assertIsNone(result["holdings"][0]["nav"])
        self.assertNotIn("note", result["holdings"][0])
        with patch("fund_db.init_db", side_effect=AssertionError("read attempted schema setup")), patch("fund_db.get_plans", return_value=[
            {"id": 2, "code": "000002", "enabled": 0, "amount": 100, "account": "private", "currency": "usd"}]), patch(
                "fund.fund_service.pending_plans", return_value=[{"plan_id": 2, "status": "partial", "rule": {}, "currency": "HKD"}]):
            result = self.client.get(PREFIX + "/fund-plans", headers=headers).json()
        self.assertIsNone(result["currency"])
        self.assertEqual(result["plans"][0]["currency"], "USD")
        self.assertEqual(result["pending"][0]["currency"], "HKD")
        self.assertEqual(result["plans"][0]["enabled"], 0)
        self.assertEqual(result["pending"][0]["status"], "partial")
        self.assertNotIn("rule", result["pending"][0])
        self.assertNotIn("account", result["plans"][0])

    def test_combined_assets_use_confirmed_cash_and_exclude_potential_cross_book_duplicates(self):
        stocks = [{"code": "000001", "mv": "120.04", "quote_as_of": "2026-11-29T20:00:00Z", "today_pnl": "-3.25"},
                  {"code": "510000", "mv": "50", "quote_as_of": "2026-11-29T20:00:00Z", "today_pnl": "7"},
                  {"code": "000003", "mv": None}]
        funds = {"holdings": [{"code": "510000", "shares": 25, "mv": "50.01", "nav_date": "2026-11-27", "today_pnl": "2.00"},
                             {"code": "000002", "shares": 2, "mv": "5", "profile": {"currency": "USD"}},
                             {"code": "000004", "shares": 0, "mv": 0}]}
        with patch("webui.mobile_portfolio.summary", return_value={"holdings": stocks}), patch(
            "fund.fund_service.holdings_snapshot", return_value=funds
        ), patch("webui.mobile_assets._cash", return_value={"status": "confirmed", "amount": "30.07", "as_of": "2026-11-28"}):
            response = self.client.get(PREFIX + "/portfolio/combined", headers=self.header())
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["known_total"], "200.12")
        self.assertEqual(set(part.split(";")[0] for part in response.headers["Server-Timing"].split(", ")),
                         {"stocks", "funds", "cash", "combined"})
        self.assertIsNone(result["total"])
        stocks, funds, cash = result["components"]
        self.assertEqual((stocks["valued_count"], stocks["excluded_count"], stocks["as_of_to"]), (1, 1, "2026-11-30"))
        self.assertEqual((stocks["daily_pnl"], stocks["daily_pnl_on"], stocks["daily_pnl_count"]), ("-3.25", "2026-11-30", 1))
        self.assertEqual((funds["position_count"], funds["amount"]), (2, "50.01"))
        self.assertEqual((funds["daily_pnl"], funds["daily_pnl_on"]), ("2.00", "2026-11-27"))
        self.assertEqual((cash["status"], cash["amount"]), ("complete", "30.07"))

    def test_combined_assets_remain_complete_when_stock_funds_are_deduplicated(self):
        duplicate = {"code": "510000", "mv": "50"}
        stock = {"code": "000001", "mv": "120.04"}
        funds = {"holdings": [{"code": "510000", "shares": 25, "mv": "50.01"}]}
        for holdings, equity, total in (([stock, duplicate], "120.04", "170.05"), ([duplicate], "0.00", "50.01")):
            with self.subTest(equity=equity), patch("webui.mobile_portfolio.summary", return_value={"holdings": holdings}), patch(
                "fund.fund_service.holdings_snapshot", return_value=funds
            ), patch("webui.mobile_assets._cash", return_value={"status": "missing"}):
                result = self.client.get(PREFIX + "/portfolio/combined", headers=self.header()).json()
                self.assertEqual((result["status"], result["total_scope"], result["total"]), ("complete", "securities_only", total))
                stocks = result["components"][0]
                self.assertEqual((stocks["status"], stocks["amount"], stocks["excluded_count"]), ("complete", equity, 1))
                self.assertEqual(stocks["valued_count"], len(holdings) - 1)

    def test_combined_assets_report_verified_empty_positions_separately_from_missing_cash(self):
        with patch("webui.mobile_portfolio.summary", return_value={"holdings": []}), patch(
            "fund.fund_service.holdings_snapshot", return_value={"holdings": []}
        ), patch("webui.mobile_assets._cash") as cash:
            cash.return_value = {"status": "confirmed", "amount": "0", "as_of": "2024-01-02"}
            response = self.client.get(PREFIX + "/portfolio/combined", headers=self.header()).json()
            self.assertEqual((response["status"], response["total"]), ("complete", "0.00"))
            self.assertEqual(response["total_scope"], "cash_and_securities")
            cash.return_value = {"status": "missing", "as_of": None}
            response = self.client.get(PREFIX + "/portfolio/combined", headers=self.header()).json()
            self.assertEqual((response["status"], response["total_scope"], response["total"]),
                             ("complete", "securities_only", "0.00"))
            self.assertIsNone(response["components"][2]["amount"])
            cash.return_value = {"status": "ambiguous", "as_of": "2024-01-02"}
            response = self.client.get(PREFIX + "/portfolio/combined", headers=self.header()).json()
            self.assertIsNone(response["total"])
            self.assertEqual(response["components"][2]["reason"], "ambiguous")

    def test_combined_timeout_keeps_responsive_sources_and_explains_missing_value(self):
        from threading import Event
        from webui.mobile_assets import combined_overview

        release = Event()
        def slow_funds():
            release.wait(3)
            return {"holdings": []}
        try:
            with patch("webui.mobile_assets._READ_TIMEOUT_SECONDS", .15), patch(
                "webui.mobile_assets._cash", return_value={"status": "missing"},
            ):
                result = combined_overview(lambda: {"holdings": [{"code":"000001", "mv": 20}]}, slow_funds)
            self.assertEqual((result["total"], result["known_total"], result["status"]), (None, "20.00", "partial"))
            self.assertEqual(result["components"][1]["reason"], "timeout")
        finally:
            release.set()

    def test_shared_occurrence_write_does_not_require_or_advertise_an_unregistered_native_scope(self):
        settings = dict(self.config, fund_occurrence_write=True, shadow_portfolio_read=True,
                        life_capture_resource="https://life.example.com", life_capture_client_id="shadow-android")
        self.config_path.write_text(json.dumps(settings))
        shared = self.header(aud=[settings["life_capture_resource"]], client_id="shadow-android",
                             scope="openid", jti="shadow-test") | {"Host": "life.example.com"}
        self.assertTrue(self.client.get(PREFIX + "/me", headers=shared).json()["fund_occurrence_write"])
        self.assertIsNone(self.client.get(PREFIX + "/config").json()["fund_occurrence_scope"])
        native = self.header(scope="portfolio.read portfolio.fund.occurrence.write")
        self.assertFalse(self.client.get(PREFIX + "/me", headers=native).json()["fund_occurrence_write"])
        self.config_path.write_text(json.dumps(dict(settings, native_fund_occurrence_write=True)))
        self.assertEqual(self.client.get(PREFIX + "/config").json()["fund_occurrence_scope"],
                         "portfolio.fund.occurrence.write")
        self.assertTrue(self.client.get(PREFIX + "/me", headers=native).json()["fund_occurrence_write"])

    def test_mobile_occurrence_actions_require_authority_and_commit_receipt_once(self):
        import fund_db
        from fund.fund_ledger import _save, read

        settings = dict(self.config, fund_occurrence_write=True, native_fund_occurrence_write=True, shadow_portfolio_read=True,
                        life_capture_resource="https://life.example.com", life_capture_client_id="shadow-android")
        self.config_path.write_text(json.dumps(settings))
        scope = "portfolio.read portfolio.fund.occurrence.write"
        binding = MobileConfig(**settings).source_scope
        db_file = str(Path(self.temporary.name) / "occurrences.db")
        first, second = "a" * 64, "b" * 64
        receipt = {"amount": "50.00", "nav": "1.2", "shares": "40", "fee": "2",
                   "application_date": "2024-05-01", "nav_date": "2024-05-01",
                   "confirmation_date": "2024-05-02", "settlement_date": "2024-05-01"}

        def submit(key, body, token=None, source=binding, seq="1"):
            token = token if token is not None else self.header(scope=scope)
            return self.client.post(PREFIX + f"/fund-occurrences/{key}/action", json=body,
                                    headers=token | {"X-Foliant-Source": source, "Idempotency-Key": "dca_" + seq * 32})

        with patch.object(fund_db, "_conn", side_effect=lambda: sqlite3.connect(db_file)), patch.object(fund_db, "is_postgres", return_value=False):
            fund_db.init_db()
            with sqlite3.connect(db_file) as db:
                for key in (first, second):
                    _save(db.cursor(), "occurrence", key, {
                        "occurrence_id": key, "code": "000001", "plan_id": 1, "execution_date": "2024-05-01",
                        "scheduled_date": "2024-05-01", "amount": "100", "status": "pending",
                        "account": "fixture-account", "channel": "fixture-channel",
                    })

            def pending(token):
                return self.client.get(PREFIX + "/fund-plans", headers=token).json()["pending"]

            self.assertEqual(pending(self.header())[0]["actions"], [])
            self.assertNotIn("revision", pending(self.header())[0])
            before = {row["occurrence_id"]: row for row in pending(self.header(scope=scope))}
            self.assertEqual(before[first]["actions"], ["confirm", "skip"])
            body = {"action": "confirm", "revision": before[first]["revision"], "receipt": receipt}
            self.assertEqual(submit(first, body, self.header()).status_code, 403)
            self.assertEqual(submit(first, body, source="unbound").status_code, 403)
            self.assertEqual(submit(first, dict(body, receipt=None)).status_code, 422)
            self.assertEqual(submit(first, dict(body, receipt=dict(receipt, shares="37"))).status_code, 422)
            self.assertFalse(read(["000001"])["transactions"])

            saved = submit(first, body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json(), {"occurrence_id": first, "status": "partial", "confirmed_amount": "50.00"})
            self.assertEqual(submit(first, body).json(), saved.json())
            self.assertEqual(submit(first, body, seq="2").status_code, 409)
            partial = {row["occurrence_id"]: row for row in pending(self.header(scope=scope))}[first]
            self.assertEqual(partial["actions"], ["confirm"])
            self.assertEqual(submit(first, {"action": "skip", "revision": partial["revision"]}, seq="3").status_code, 409)
            self.assertEqual(submit(first, dict(body, revision=partial["revision"]), seq="4").status_code, 409)

            shared = self.header(aud=[settings["life_capture_resource"]], client_id="shadow-android",
                                 scope=None, scp=["openid"], jti="shadow-test") | {"Host": "life.example.com"}
            skipped = submit(second, {"action": "skip", "revision": before[second]["revision"]}, shared, seq="5")
            self.assertEqual(skipped.status_code, 200, skipped.text)
            self.assertEqual(skipped.json()["status"], "cancelled")
            self.assertEqual([row["occurrence_id"] for row in pending(shared)], [first])
            cleared = submit(first, dict(body, revision=partial["revision"],
                                          receipt=dict(receipt, external_id="fixture-next")), seq="6")
            self.assertEqual(cleared.status_code, 200, cleared.text)
            self.assertEqual(cleared.json()["status"], "confirmed")
            self.assertEqual(pending(shared), [])
            transactions = read(["000001"])["transactions"]
            self.assertEqual(len(transactions), 2)
            self.assertEqual({(t["account"], t["channel"]) for t in transactions}, {("fixture-account", "fixture-channel")})

    def test_native_fund_reads_follow_persisted_ledger_and_pending_occurrences(self):
        import fund_db
        from fund.fund_contracts import now

        db_file = str(Path(self.temporary.name) / "fund.db")
        headers = self.header()
        today = now()[:10]
        with patch.object(fund_db, "_conn", side_effect=lambda: sqlite3.connect(db_file)), patch.object(fund_db, "is_postgres", return_value=False):
            fund_db.init_db()
            with sqlite3.connect(db_file) as db:
                db.execute("INSERT INTO fund_holdings(code,name,shares,cost_nav) VALUES(?,?,?,?)",
                           ("000002", "示例基金", 50, 1.2))
                db.execute("INSERT INTO fund_nav(code,nav_date,unit_nav) VALUES(?,?,?)", ("000002", today, 1.3))
                db.execute("INSERT INTO fund_dca_plans(id,code,name,amount,day_of,period,enabled) VALUES(1,?,?,?,?,?,1)",
                           ("000002", "示例基金", 25, 5, "monthly"))
                db.execute("INSERT INTO fund_transactions(code,txn_type,amount,trade_date,note) VALUES(?,?,?,?,?)",
                           ("000002", "申购", 60, today, "private"))
                from fund.fund_ledger import _save
                _save(db.cursor(), "occurrence", "sample", {"occurrence_id": "sample", "plan_id": 1,
                      "code": "000002", "execution_date": today, "amount": 25, "status": "pending"})
            self.assertEqual(self.client.get(PREFIX + "/funds", headers=self.header(sub="other")).status_code, 403)
            funds = self.client.get(PREFIX + "/funds", headers=headers)
            self.assertEqual(funds.status_code, 200, funds.text)
            result = funds.json()
            self.assertEqual(result["total_mv"], 65)
            self.assertEqual(result["holdings"][0]["cost"], 60)
            self.assertEqual(result["holdings"][0]["nav_date"], today)
            self.assertIsNone(result["holdings"][0]["today_pnl"])
            plans = self.client.get(PREFIX + "/fund-plans", headers=headers).json()
            self.assertEqual(plans["plans"][0]["amount"], 25)
            self.assertEqual(plans["pending"][0]["currency"], "CNY")
            self.assertEqual(plans["pending"][0]["currency_source"], "legacy_default")
            self.assertEqual(plans["pending"][0]["plan_id"], plans["plans"][0]["id"])

            history = self.client.get(PREFIX + "/funds/000002/history", headers=headers).json()
            self.assertEqual(history["code"], "000002")
            self.assertEqual(history["currency"], "CNY")
            with sqlite3.connect(db_file) as db:
                _save(db.cursor(), "profile", "000002", {"code": "000002", "currency": "USD"})
            foreign = self.client.get(PREFIX + "/funds/000002/history", headers=headers).json()
            self.assertEqual(foreign["currency"], "USD")
            self.assertEqual(foreign["transactions"], history["transactions"])
            self.assertEqual(history["navs"][0], {"nav_date": today, "unit_nav": 1.3, "acc_nav": None})
            self.assertEqual(history["transactions"][0]["history_status"], "legacy_unverified")
            self.assertEqual(history["transactions"][0]["amount"], 60)
            self.assertNotIn("note", history["transactions"][0])
            self.assertEqual(self.client.get(PREFIX + "/funds/000003/history", headers=headers).status_code, 404)

    def test_dated_fund_disclosures_preserve_units_precision_and_owner(self):
        import fund_db
        from fund.fund_contracts import now
        from fund.fund_ledger import _save
        from datetime import date, timedelta

        today = date.fromisoformat(now()[:10])
        d0, d1, d2 = [str(today - timedelta(days=days)) for days in range(3)]
        db_file = str(Path(self.temporary.name) / "disclosures.db")
        with patch.object(fund_db, "_conn", side_effect=lambda: sqlite3.connect(db_file)), patch.object(fund_db, "is_postgres", return_value=False):
            fund_db.init_db()
            with sqlite3.connect(db_file) as db:
                for code in ("000001", "000002", "000003"):
                    db.execute("INSERT INTO fund_holdings(code,name,shares,cost_nav) VALUES(?,?,?,?)", (code, "样本", 10000, 1))
                    for when in (d0, d1, d2):
                        db.execute("INSERT INTO fund_nav(code,nav_date,unit_nav) VALUES(?,?,?)", (code, when, 1))
                money = {"unit_nav_kind": "accounting_reference", "actions_status": "ready", "secret": "hidden"}
                _save(db.cursor(), "nav_snapshot", "000001", {"code":"000001", "metadata":money, "records":[
                    {"date":d0, "unit_nav":"1.00000", "evidence":money, "yield_7d":"-1.27000000000012345%"},
                    {"date":d1, "unit_nav":1, "income_per_10000":"0.000012345678901234", "yield_7d":0},
                    {"date":d2, "unit_nav":2, "income_per_10000":400, "evidence":money}]})
                _save(db.cursor(), "nav_snapshot", "000002", {"code":"000002", "metadata":money, "records":[
                    {"date":d0, "unit_nav":1, "cash_dividend":0.124, "split_ratio":1, "income_per_10000":0.24,
                     "evidence":{"source":"akshare_fund_em", "actions_status":"ready"}},
                    {"date":d1, "unit_nav":1, "evidence":{}, "yield_7d":9},
                    {"date":d2, "unit_nav":1, "evidence":"damaged"}]})
                _save(db.cursor(), "nav_snapshot", "000003", {"code":"000003", "metadata":None, "records":[None, {}]})
            for path in ("/funds", "/funds/000001/history", "/funds/000002/history"):
                self.assertEqual(self.client.get(PREFIX + path, headers=self.header(sub="another")).status_code, 403)
            funds = self.client.get(PREFIX+"/funds", headers=self.header()).json()["holdings"]
            self.assertEqual(funds[0]["unit_nav_kind"], "accounting_reference")
            self.assertEqual(funds[0]["reported_unit_nav"], "1.00000")
            self.assertEqual(funds[0]["yield_7d"], "-1.27000000000012345")
            self.assertIsNone(funds[0]["income_per_10000"])
            self.assertIsNone(funds[0]["today_pnl"])
            self.assertEqual(funds[1]["unit_nav_kind"], "confirmed")
            self.assertEqual(funds[1]["today_pnl"], 1240)
            self.assertIsNone(funds[2]["unit_nav_kind"])
            legacy = fund_db.get_nav_pairs(["000002"])["000002"]
            self.assertEqual((legacy["cash_dividend"], legacy["split_ratio"], legacy["income_per_10000"]), (0.124, 1, 0.24))
            self.assertIsInstance(legacy["income_per_10000"], float)
            self.assertEqual(legacy["actions_status"], "ready")
            def history(code):
                return self.client.get(PREFIX + "/funds/" + code + "/history", headers=self.header()).json()["navs"]
            money_rows = history("000001")
            self.assertNotIn("secret", str(money_rows))
            self.assertEqual(money_rows[1]["income_per_10000"], "0.000012345678901234")
            self.assertEqual(money_rows[1]["yield_7d"], "0")
            self.assertIsNone(money_rows[2].get("unit_nav_kind"))
            self.assertIsNone(money_rows[2].get("income_per_10000"))
            ordinary = history("000002")
            self.assertEqual(ordinary[0]["unit_nav_kind"], "confirmed")
            self.assertIsNone(ordinary[0].get("income_per_10000"))
            self.assertIsNone(ordinary[1]["unit_nav_kind"])
            self.assertIsNone(ordinary[2]["unit_nav_kind"])
            self.assertEqual(len(history("000003")), 3)

    def test_mobile_market_briefing_returns_the_projected_result_with_ledger_source(self):
        with patch("webui.mobile_market_briefing.read_market_briefing", return_value={"saved_at": None, "indices": []}):
            result = self.client.get(PREFIX + "/market-briefing", headers=self.header())
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["indices"], [])
        self.assertEqual(result.headers["X-Foliant-Source"], MobileConfig(**self.config).source_scope)

    def test_mobile_stock_history_reads_uninitialized_and_legacy_storage_without_ddl(self):
        from portfolio import portfolio_snapshot
        path = str(Path(self.temporary.name) / "snapshots.db")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE unrelated(id INTEGER)")
        with patch.object(portfolio_snapshot, "_conn", side_effect=lambda: sqlite3.connect("file:" + path + "?mode=ro", uri=True)), patch.object(portfolio_snapshot, "is_postgres", return_value=False):
            self.assertEqual(self.client.get(PREFIX + "/snapshots", headers=self.header()).json()["records"], [])
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE stock_portfolio_snapshots(snap_date DATE, total_mv REAL, total_cost REAL, pnl_pct REAL, n_stocks INTEGER)")
                db.execute("INSERT INTO stock_portfolio_snapshots VALUES('2026-10-01', 120, 100, 0.2, 1)")
            row = self.client.get(PREFIX + "/snapshots", headers=self.header()).json()["records"][0]
            self.assertEqual(row["snap_date"], "2026-10-01")
            self.assertIsNone(row["daily_mv_change"])
            portfolio = self.client.get(PREFIX + "/portfolio", headers=self.header()).json()
            self.assertEqual(portfolio["valuation"]["snap_date"], "2026-10-01")
            self.assertNotIn("pnl", portfolio["holdings"][0])

    def test_mobile_stock_pnl_uses_latest_verified_quote_and_matching_quantity(self):
        from portfolio import portfolio_snapshot
        path = str(Path(self.temporary.name) / "snapshots.db")
        holdings = [
            {"code": "000001", "quantity": 10, "cost_price": 5},
            {"code": "000002", "quantity": 10, "cost_price": 5},
            {"code": "000003", "quantity": 10, "cost_price": 5},
            {"code": "000004", "quantity": 10, "cost_price": 5},
            {"code": "000005", "quantity": 10, "cost_price": 0},
        ]
        quotes = [
            {"code": "000001", "qty": 10, "price": 6, "price_source": "quote"},
            {"code": "000002", "qty": 10, "price": 4.5, "price_source": "quote"},
            {"code": "000003", "qty": 20, "price": 6, "price_source": "quote"},
            {"code": "000004", "qty": 10, "price": 5, "price_source": "cost_missing"},
            {"code": "000005", "qty": 10, "price": 2, "price_source": "quote"},
        ]
        self.ledger.summary.return_value = {"data": {"total_cost": 200, "holdings_count": 5, "holdings": holdings}}
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TABLE stock_portfolio_snapshots(
                snap_date DATE, total_mv REAL, total_cost REAL, pnl_pct REAL, n_stocks INTEGER, holdings_json TEXT)""")
            db.execute("INSERT INTO stock_portfolio_snapshots VALUES(?, 220, 200, 0.1, 5, ?)",
                       ("2026-12-02", json.dumps([dict(quotes[0], price=7)])))
            db.execute("INSERT INTO stock_portfolio_snapshots VALUES(?, 220, 200, 0.1, 5, ?)",
                       ("2026-12-03", json.dumps(quotes)))
        with patch.object(portfolio_snapshot, "_conn", side_effect=lambda: sqlite3.connect("file:" + path + "?mode=ro", uri=True)), patch.object(portfolio_snapshot, "is_postgres", return_value=False):
            response = self.client.get(PREFIX + "/portfolio", headers=self.header())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["valuation"], {"snap_date": "2026-12-03", "total_mv": 220})
        self.assertEqual(body["current_valuation"], {
            "status": "partial", "total_mv": None, "known_mv": 125, "basis": "snapshot",
            "position_count": 5, "valued_count": 3, "as_of_from": "2026-12-03", "as_of_to": "2026-12-03",
        })
        rows = {row["code"]: row for row in body["holdings"]}
        self.assertEqual((rows["000001"]["pnl"], rows["000001"]["pnl_pct"]), (10, 0.2))
        self.assertEqual((rows["000002"]["pnl"], rows["000002"]["pnl_pct"]), (-5, -0.1))
        self.assertEqual((rows["000005"]["pnl"], rows["000005"]["pnl_pct"]), (20, None))
        self.assertNotIn("pnl", rows["000003"])
        self.assertNotIn("pnl", rows["000004"])

    def test_mobile_holdings_share_web_quotes_and_keep_fallback_timestamps_distinct(self):
        from webui.api_server import portfolio_stocks
        from webui.portfolio_quotes import portfolio_quotes

        holdings = [
            {"code": "000001", "quantity": 10, "cost_price": 5},
            {"code": "000002", "quantity": 10, "cost_price": 7},
            {"code": "000003", "quantity": 10, "cost_price": 6},
        ]
        quotes = {
            "000001": {"price": 6, "last_close": 5.5, "quote_time": "20261203150000"},
            "000002": {"price": 6.5, "retrieved_at": "2026-12-03T15:00:00+08:00"},
            "000003": {"price": 0},
        }
        saved = {"snap_date": "2026-12-02", "total_mv": 182, "holdings_json": json.dumps([
            {"code": "000003", "qty": 10, "price": 7, "price_source": "quote"},
        ])}
        self.ledger.summary.return_value = {"data": {"total_cost": 180, "holdings_count": 3, "holdings": holdings}}
        self.quote_reader.side_effect = portfolio_quotes
        with (
            patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[saved]),
            patch("portfolio_db.portfolio_db.get_all_stocks", return_value=holdings),
            patch("webui.read_cache._MEM_CACHE", {}),
            patch("cache.cache_get", return_value=None),
            patch("cache.cache_set"),
            patch("datahub.quotes", return_value=quotes) as fetch,
        ):
            web = portfolio_stocks()["data"]
            response = self.client.get(PREFIX + "/portfolio", headers=self.header())
        fetch.assert_called_once_with(["000001", "000002", "000003"])
        self.assertEqual(response.status_code, 200, response.text)
        first, second, third = response.json()["holdings"]
        self.assertEqual((first["price"], first["mv"], first["today_pnl"]),
                         (web[0]["price"], web[0]["mv"], web[0]["today_change"]))
        self.assertEqual((first["pnl"], first["pnl_pct"], first["quote_as_of"]), (10, 0.2, "2026-12-03T15:00:00+08:00"))
        self.assertEqual(second["pnl"], -5)
        self.assertIsNone(second["quote_as_of"])
        self.assertNotIn("today_pnl", second)
        self.assertEqual((third["price"], third["valuation_basis"], third["valuation_date"]), (7, "snapshot", "2026-12-02"))
        self.assertNotIn("today_pnl", third)

    def test_web_holdings_use_verified_fund_name_and_keep_the_quote(self):
        from webui.api_server import portfolio_stocks

        holding = {"code": "164902", "name": "油气基金", "quantity": 100, "cost_price": 1.17}
        with (
            patch("portfolio_db.portfolio_db.get_all_stocks", return_value=[holding]),
            patch("webui.api_server.portfolio_quotes", return_value={"164902": {"price": 1.120}}),
            patch("datahub.cached_listed_names", return_value={}),
        ):
            row, = portfolio_stocks()["data"]
        self.assertEqual((row["name"], row["price"], row["cost"]), ("交银添利 LOF", 1.120, 1.17))

    def test_missing_fund_schema_returns_retryable_status_without_creating_tables(self):
        import fund_db
        path = str(Path(self.temporary.name) / "old.db")
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE unrelated(id INTEGER)")
        with patch.object(fund_db, "_conn", side_effect=lambda: sqlite3.connect("file:" + path + "?mode=ro", uri=True)):
            for url in ("/funds", "/fund-plans", "/funds/000001/history"):
                response = self.client.get(PREFIX + url, headers=self.header())
                self.assertEqual(response.status_code, 503, response.text)
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [("unrelated",)])

    def test_published_research_is_read_only_and_uses_mobile_ledger_binding(self):
        headers = self.header()
        granted = self.client.get(PREFIX + "/me", headers=headers).json()
        for path in ("decision-loop", "selection-review", "weekly-contribution"):
            self.assertIn(path, granted["mobile_views"])
            self.assertIn(self.client.post(PREFIX + "/" + path, headers=headers).status_code, (403, 405))
        data = {"model_books": [
            {"baseline": "fusion", "private": True,
             "blocker": {"stage": "execution_evidence", "trade_date": "2026-11-20",
                         "missing": {"111111": ["volume"]}, "target_id": "private"},
             "latest": {"status": "unverified", "net_return_pct": 99},
             "period_performance": {"net_return_pct": None, "max_drawdown_pct": -3},
             "pending_targets": {"due": 2, "oldest": "private"}}],
            "model_orders": [{"baseline": "fusion", "state": "filled", "count": 5, "owner": "private"}],
            "capsule": {"market_as_of": "2026-11-20", "opportunity_set": "private"},
            "research_cases": {"theses": ["private"]}, "research_budget": {"note": "private"}}
        with patch("application.decision_loop.DecisionLoopService.dashboard", return_value=data):
            response = self.client.get(PREFIX + "/decision-loop", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-Foliant-Source"], granted["source_scope"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertNotIn("private", response.text)
        book = response.json()["model_books"][0]
        self.assertEqual(book["blocker"]["missing"], {"111111": ["volume"]})
        self.assertIsNone(book["period_performance"]["net_return_pct"])
        self.assertEqual(book["latest"], {"status": "unverified"})

    def test_selection_review_reuses_verified_pairs_and_restricts_windows(self):
        from webui.api_server import selection_review

        path = PREFIX + "/selection-review"
        headers = self.header()
        with patch("data.research_store.ResearchStore") as store, patch("analysis.selection_review.published_review") as review:
            for query in ("days=0", "days=1097", "days=7&to=2999-01-01", "horizon=21", "days=90&horizon=-1"):
                self.assertEqual(self.client.get(path + "?" + query, headers=headers).status_code, 422)
            self.assertIn("复盘范围或持有期无效", str(selection_review(12, 5)))
            store.assert_not_called()
            review.return_value = {"rows": [{"date": "2026-10-29", "top5": 5.1, "benchmark": None, "excess": None}]}
            response = self.client.get(path + "?days=90&horizon=10", headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), review.return_value)
            store.assert_called_once_with(ensure_schema=False)
            self.assertEqual(review.call_args.kwargs["days"], 90)
            self.assertEqual(review.call_args.kwargs["horizon"], 10)
            self.assertEqual(selection_review(90, 10)["data"], response.json())
            for days in (1, 12, 1096):
                self.assertEqual(self.client.get(path + f"?days={days}&to=2024-02-29", headers=headers).status_code, 200)
                self.assertEqual(review.call_args.kwargs["as_of"].isoformat(), "2024-02-29")
                self.assertEqual(review.call_args.kwargs["days"], days)

    def test_weekly_contribution_keeps_pairs_separate_and_limits_frozen_evidence(self):
        headers = self.header()
        path = PREFIX + "/weekly-contribution"
        with patch("data.research_store.ResearchStore") as store, patch("application.weekly_contribution.weekly_contribution") as weekly:
            self.assertEqual(self.client.get(path + "?week_of=bad-date", headers=headers).status_code, 422)
            store.assert_not_called()
            weekly.return_value = {"start": "2026-11-16", "summary": {"nominated": 1}, "batches": [{
                "date": "2026-11-18", "state": "awaiting_labels", "packet_id": "private",
                "reviews": [{"symbol": "111111", "evidence": [
                    {"id": "claim", "fact": {"pe_ttm": 7, "source": "private"}}]}],
                "paper_pair": {"status": "marked", "difference_pp": 1.5,
                               "blind": {"fees": 2, "fills": [{"status": "partially_filled"}, {"status": "unfilled"}]}}}]}
            result = self.client.get(path + "?week_of=2026-11-18", headers=headers)
            self.assertEqual(result.status_code, 200, result.text)
            weekly.assert_called_once_with(store.return_value, week_of="2026-11-18")
            self.assertNotIn("private", result.text)
            batch = result.json()["batches"][0]
            self.assertEqual(batch["state"], "awaiting_labels")
            self.assertEqual(batch["reviews"][0]["evidence"][0]["fact"], {"pe_ttm": 7})
            self.assertEqual(batch["paper_pair"]["blind"], {"total": 2, "filled": 1, "fees": 2})
            weekly.side_effect = ValueError("future_week")
            self.assertEqual(self.client.get(path + "?week_of=2099-11-18", headers=headers).status_code, 422)


def test_combined_includes_redeemed_funds_for_daily_change_only():
    from fund.fund_service import holdings_snapshot
    from webui.mobile_assets import combined_overview

    d = "2026-12-15"
    for held in (True, False):
        holdings = [dict(code="000002", shares=0, cost_nav=1)]
        if held:
            holdings.append(dict(code="000001", shares=100, cost_nav=1))
        with patch("fund.fund_service.ledger.list_saved", return_value=[]), \
                patch("webui.mobile_assets._cash", return_value={"status": "missing"}):
            data = holdings_snapshot(d, holdings=holdings, navs={
                "000001": dict(unit_nav=1.05, prev_nav=1, nav_date=d),
                "000002": dict(unit_nav=0.8, prev_nav=1, nav_date=d)},
                transactions=[dict(code="000002", txn_type="赎回", confirmation_date=d,
                                   delta_shares=-100, cash_received=80)])
            funds = combined_overview(lambda: {"holdings": []}, lambda: data)["components"][1]
            assert float(funds["amount"]) == (105 if held else 0)
            assert funds["position_count"] == int(held)
            assert funds["daily_pnl"] == ("-15.00" if held else "-20.00")


def test_mobile_rejects_anomaly_and_separates_changed_quantity_estimates():
    from webui.mobile_portfolio import holding_valuation, current_stock_valuation

    saved = {"price": 10, "qty": 100}
    row = holding_valuation({"quantity": 100}, {"price": 45}, saved, "2026-12-10")
    assert row["quote_anomaly"] and row["valuation_basis"] == "snapshot" and row["mv"] == 1000
    changed = holding_valuation({"quantity": 30}, {}, saved, "2026-12-10")
    assert changed == {"estimated_mv": 300, "estimate_date": "2026-12-10"}
    assert current_stock_valuation([changed])["total_mv"] is None


def test_day_result_reconciles_applied_fills_and_never_counts_record_only_or_unknown_fees():
    from datetime import date
    from webui.mobile_stock_day import trading_day_result

    today = date(2026, 12, 15)
    def run(start, end, fills, *, more=None, change=None):
        before = [dict(code="000001", qty=start, price=10, price_source="quote")] if start else []
        snapshots = [{"snap_date": "2026-12-14", "n_stocks": len(before), "holdings_json": json.dumps(before)}]
        holdings = [dict(code="000001", quantity=end, price=11, valuation_basis="quote", today_pnl=change,
                         quote_as_of="2026-12-15T15:00:00+08:00")] if end else []
        def read(**kwargs):
            assert kwargs == dict(start_on=today, end_on=today, limit=500)
            return {"data": {"records": fills, "next_cursor": more}}
        return trading_day_result(holdings, snapshots, read, today=today)

    buy = dict(id=1, code="000001", trade_type="买入", position_effect="apply", price=11, quantity=100,
               amount=1100, commission=2, tax=0, delta_qty=100, pos_quantity=100, trade_time="2026-12-15T02:30:00Z")
    sell = dict(buy, id=2, trade_type="卖出", price=12, amount=1200, delta_qty=-100, pos_quantity=0, tax=1)
    assert run(0, 100, [buy])["net"] == "-2.00"
    assert run(100, 0, [sell])["net"] == "197.00"
    assert run(200, 100, [dict(sell, pos_quantity=100)])["net"] == "297.00"
    assert run(0, 0, [sell, buy, dict(buy, position_effect="record_only")])["net"] == "95.00"
    assert run(200, 100, [dict(sell, pos_quantity=100)], change=90) is None
    assert run(0, 100, [dict(buy, position_effect="unknown")]) is None
    assert run(0, 100, [dict(buy, tax=None)])["net"] == "-2.00"
    assert run(0, 100, [dict(buy, commission=None)]) is None
    assert run(100, 0, [dict(sell, tax=None)]) is None
    assert run(0, 100, [dict(buy, delta_qty=None)]) is None
    assert run(0, 100, [dict(buy, trade_time="2026-12-15T16:00:00+08:00")]) is None
    assert run(0, 200, [buy]) is None
    assert run(0, 100, [buy], more="next") is None
    assert run(100, 100, [dict(buy, position_effect="record_only")]) is None


def test_combined_preserves_closed_day_result_and_separates_cash_events():
    from application.account_reconciliation import AccountReconciliation
    from webui.mobile_assets import combined_overview

    day = "2026-12-15"
    facts = [dict(kind=kind, amount=amount, date=day, currency="CNY") for kind, amount in
             [("dividend", "12.00"), ("dividend", "1.00"), ("fee", "2.00"), ("deposit", "100.00")]]
    account = AccountReconciliation.__new__(AccountReconciliation)
    account.repo = SimpleNamespace(list=lambda *args, **kwargs: facts)
    cash = account.mobile_cash(owner="example", through=day)
    account.repo = SimpleNamespace(list=lambda *args, **kwargs: facts * 500)
    assert account.mobile_cash(owner="example", through=day)["cash_events"]["fee"] == "1000.00"
    stock = {"holdings": [], "trading_day": {"date": day, "net": "197.00", "codes": ["510000"]}}
    with patch("webui.mobile_assets._cash", return_value=cash):
        result = combined_overview(lambda: stock, lambda: {"holdings": []})
        stocks, funds, cash_row = result["components"]
        assert stocks["amount"] == "0.00" and stocks["trading_day"]["net"] == "197.00"
        assert cash_row["amount"] is None
        assert cash_row["cash_events"] == {"date": day, "dividend": "13.00", "fee": "2.00"}
        both = combined_overview(lambda: stock, lambda: {"holdings": [{"code": "510000", "shares": 2, "mv": 3}]})
        assert "trading_day" not in both["components"][0]
