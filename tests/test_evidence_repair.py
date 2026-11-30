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
