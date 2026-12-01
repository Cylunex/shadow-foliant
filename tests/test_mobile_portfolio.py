import json
import os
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
        path.write_text(json.dumps(self.config))
        for patcher in [patch.dict(os.environ, FOLIANT_MOBILE_CONFIG_FILE=str(path))]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.private = rsa.generate_private_key(65537, 2048)
        keys = patch("webui.mobile_portfolio.signing_keys").start()
        self.addCleanup(patch.stopall)
        keys.return_value.get_signing_key_from_jwt.return_value = SimpleNamespace(key=self.private.public_key(), algorithm_name="RS256")
        self.ledger = patch("webui.mobile_portfolio.portfolio").start().return_value
        self.ledger.trade.return_value = {"data": {"record": {"id": 19, "name": "示例", "code": "000001", "order_id": "internal"}}}
        self.ledger.trade_page.return_value = {"data": {"records": [{"id": 19}], "next_cursor": None}}
        self.ledger.summary.return_value = {"data": {"total_cost": 80, "holdings_count": 1,
                                                     "holdings": [{"name": "示例", "quantity": 2, "note": "internal"}]}}

    def header(self, typ="at+jwt", **claims):
        token = jwt.encode(dict({"iss": self.config["issuer"], "sub": "owner-a", "aud": self.config["resource"],
                                 "exp": int(time.time())+300, "iat": int(time.time()), "scope": "portfolio.read",
                                 "client_id": "mobile"}, **claims), self.private, algorithm="RS256", headers={"typ": typ, "kid": "test"})
        return {"Authorization": "Bearer " + token}

    def test_native_contract_uses_the_ledger_and_returns_only_mobile_fields(self):
        self.assertNotIn("owner_subject", self.client.get(PREFIX+"/config").json())
        headers = self.header()
        identity = self.client.get(PREFIX+"/me", headers=headers).json()
        self.assertEqual(identity["ledger"], "primary")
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
        self.assertEqual(self.client.get(PREFIX+"/trades", headers=headers).json()["records"][0]["id"], 19)
        row = self.client.get(PREFIX+"/trades/19", headers=headers).json()
        self.assertEqual(row["name"], "示例")
        self.assertEqual(row["code"], "000001")
        self.assertNotIn("order_id", row)
        self.client.get(PREFIX+"/trades", params={"q": " 示例 ", "cursor": "opaque"}, headers=headers)
        self.ledger.trade_page.assert_called_with(cursor="opaque", limit=50, query="示例")
        with patch("portfolio.portfolio_snapshot.get_snapshots", return_value=[]):
            self.assertIsNone(self.client.get(PREFIX+"/portfolio", headers=headers).json()["valuation"])

    def test_all_private_reads_enforce_owner_client_type_scope_and_audience(self):
        for path in ["/me", "/portfolio", "/trades", "/trades/19"]:
            for headers, status in [({},401), (self.header(sub="owner-b"),403), (self.header(client_id="other"),403),
                                    (self.header(scope="openid"),403), (self.header(typ="JWT"),401),
                                    (self.header(exp=1),401), (self.header(aud="https://other.example.com"),401),
                                    (self.header(aud=[self.config["resource"], "other"]),401), (self.header(iss="https://other.example.com"),401)]:
                with self.subTest(path=path, status=status):
                    self.assertEqual(self.client.get(PREFIX+path, headers=headers).status_code, status)
        self.ledger.trade.assert_not_called()
        self.ledger.summary.assert_not_called()
        self.assertIn(self.client.post(PREFIX+"/trades", headers=self.header()).status_code, (403,405))
