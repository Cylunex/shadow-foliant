from types import SimpleNamespace

import pandas as pd

import _bootstrap
import fund_data
import fund_db
from data.sources._common import ranked_sectors


def test_sector_filter_before_count_and_slice():
    rows = [{"name": " ", "change_pct": 2}, {"name": "A", "change_pct": "-"},
            {"name": "B", "change_pct": 0}, {"name": "C", "change_pct": -1}]
    result = ranked_sectors(rows, 1)
    assert result["total"] == 2
    assert result["top"][0] == {"rank": 1, "name": "B", "change_pct": 0}
    assert result["bottom"][0]["name"] == "C"


def test_dividend_per_ten_shares(monkeypatch):
    def info(symbol, indicator):
        if indicator == '拆分详情':
            return pd.DataFrame()
        return pd.DataFrame([{'除息日': '2026-10-20', '每10份分红': '每10份派现金0.5500元'}])
    monkeypatch.setattr(fund_data, '_ak', lambda: SimpleNamespace(fund_open_fund_info_em=info))
    monkeypatch.setattr(fund_data, 'throttle', lambda *args: None)
    result = fund_data.get_corporate_actions('000999', force=True)
    assert result['status'] == 'ready'
    assert round(result['events'][0]['value'], 5) == 0.055


def test_confirmed_nav_archive_skips_network(monkeypatch):
    cached = {'quality': {'status': 'ready'}, 'source': 'test', 'date': '2026-11-27', 'unit_nav': 1.03}
    monkeypatch.setattr(fund_db, 'cached_confirmed_nav', lambda *_: cached)
    monkeypatch.setattr(fund_data, 'fund_type', lambda _: (_ for _ in ()).throw(AssertionError()))
    result = fund_data.latest_nav('000999')
    assert result['unit_nav'] == cached['unit_nav'] and result['source'] == 'test'
    assert set(result['timing_ms']) == {'archive'}


def test_money_income_is_not_an_observed_unit_price(monkeypatch):
    from data.sources import eastmoney
    row = {'NAVTYPE': '1', 'FSRQ': '2026-09-01', 'DWJZ': '0.234', 'LJJZ': '1.02'}
    monkeypatch.setattr(eastmoney.C, 'http_get_json', lambda *a, **k: {'Data': {'LSJZList': [row]}})
    frame = eastmoney.recent_money_income('000999')
    assert frame.iloc[0]['unit_nav'] == 1 and frame.iloc[0]['income_per_10000'] == 0.234
    assert frame.attrs['unit_nav_kind'] == 'accounting_reference'
    monkeypatch.setattr(eastmoney.C, 'throttle', lambda *_: None)
    assert eastmoney.fund_nav('000999', recent_only=True).attrs.get('unit_nav_kind') is None
    row['NAVTYPE'] = '0'
    assert eastmoney.recent_money_income('000999').empty
    assert eastmoney.fund_nav('000999', recent_only=True).attrs['unit_nav_kind'] == 'confirmed'


def test_hk_share_class_uses_named_fields_and_currency(monkeypatch):
    from data.sources import eastmoney
    member = {'FCODE': '968999', 'CURRENCY': '人民币', 'HKFCODE': '12345'}
    nav = {**member, 'PDATE': '2026-09-01', 'NAV': '9.23', 'ACCNAV': '', 'NAVCHGRT': '0.1'}
    def response(url, **kwargs):
        return {'Data': [member] if 'MethodFundList' in url else [nav]}
    monkeypatch.setattr(eastmoney.C, 'http_get_json', response)
    frame = eastmoney.recent_hk_nav('968999')
    assert frame.iloc[0]['unit_nav'] == 9.23
    assert frame.attrs['actions_status'] == 'unknown'
    nav['FCODE'] = '968000'
    assert eastmoney.recent_hk_nav('968999').empty
