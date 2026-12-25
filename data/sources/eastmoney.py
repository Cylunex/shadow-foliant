# -*- coding: utf-8 -*-
"""data.sources.eastmoney —— 东方财富直连原子源(阶段 2 子集)。

直连东财公开 HTTP 接口,**不碰 akshare**。归一工具从 data/sources/_common.py 取;契约见 README.md。

本阶段落地东财域中**原先走 akshare 的三项**(其余东财能力如行情/K线/龙虎榜/datacenter 多数已在
a_stock_data_adapter 直连,阶段 3 再归位本模块):
  · global_news(page_size)  —— 全球财经快讯(替 ak.stock_info_global_em;np-weblist getFastNewsList)。
  · convertible_bonds()     —— 可转债比价表(替 ak.bond_cov_comparison;push2 clist b:MK0354,
        **按 f-code 直连映射**,不依赖 akshare 脆弱的位置列名)。
  · fund_nav(code)          —— 基金历史净值(东财 f10/lsjz JSON,纯 HTTP;原 datahub._fund_nav_eastmoney 归位)。

契约铁律:异常吞掉返空(空 DataFrame / [])、不读缓存、不做跨源降级 —— 那是 datahub._route 的事。
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from typing import List, Optional

import pandas as pd
import requests

from . import _common as C


_ULIST_LOG_LAST = 0.0
_ULIST_LOG_GAP = 60.0


def related_boards(code: str) -> dict:
    """个股所属的混合板块。上游不区分类别，不能直接当成概念标签。"""
    try:
        response = C.requests_session().get(
            "https://push2.eastmoney.com/api/qt/slist/get",
            params={"secid": C.em_secid(code), "spt": "3", "pi": "0", "pz": "100",
                    "po": "1", "fltt": "2", "invt": "2", "fields": "f12,f14"},
            headers={"User-Agent": C.DESKTOP_UA, "Referer": "https://quote.eastmoney.com/"},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("rc") != 0:
            return {}
        data = payload.get("data")
        rows = data.get("diff") if isinstance(data, dict) else None
        if isinstance(rows, dict):
            rows = list(rows.values())
        if not isinstance(rows, list):
            return {}
        boards, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            board_code, name = row.get("f12"), row.get("f14")
            if not isinstance(board_code, str) or not re.fullmatch(r"BK\d+", board_code):
                continue
            if not isinstance(name, str) or not name.strip() or name.strip() == "-" or board_code in seen:
                continue
            boards.append({"code": board_code, "name": name.strip()})
            seen.add(board_code)
        if not boards:
            return {}
        return {"industry": [], "concept": [], "region": [], "concept_tags": [],
                "unclassified_boards": boards, "source": "eastmoney",
                "classification_status": "mixed_unclassified"}
    except Exception:
        return {}


# ── 全球财经快讯 ─────────────────────────────────────────────────────────────
_GNEWS_URL = ("https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
              "?client=web&biz=web_724&fastColumn=102&sortEnd=&pageSize={ps}&req_trace=1")


def global_news(page_size: int = 50) -> List[dict]:
    """东财全球财经快讯 → [{title, content, time, url}](新→旧)。空/异常 → []。
    与 ak.stock_info_global_em() + datahub._news_em 逐字段一致(content=摘要,url=finance.eastmoney 文章页)。"""
    try:
        C.throttle('eastmoney')
        d = C.http_get_json(_GNEWS_URL.format(ps=max(int(page_size), 1)), timeout=10)
        lst = (((d or {}).get('data') or {}).get('fastNewsList')) or []
        out = []
        for it in lst[:page_size]:
            code = str(it.get('code', ''))
            out.append({
                'title': str(it.get('title', '')),
                'content': str(it.get('summary', '')),
                'time': str(it.get('showTime', '')),
                'url': f'https://finance.eastmoney.com/a/{code}.html' if code else '',
            })
        return out
    except Exception:
        return []


# ── 可转债比价表 ─────────────────────────────────────────────────────────────
# push2 clist,板块 b:MK0354=可转债。f-code 已对照 akshare 验证(2026-06-27):
#   f12=转债代码 f14=转债名称 f2=转债最新价 f3=转债涨跌幅 f237=转股溢价率 f236=转股价值
#   f232=正股代码 f234=正股名称。东财比价表无评级/到期收益/剩余年限/规模/换手 → None(由集思录补)。
_CB_FIELDS = ("f1,f152,f2,f3,f12,f13,f14,f227,f228,f229,f230,f231,f232,f233,f234,"
              "f235,f236,f237,f238,f239,f240,f241,f242,f26,f243")
_CB_URL = ("https://16.push2.eastmoney.com/api/qt/clist/get?pn={pn}&pz={pz}&po=1&np=1"
           "&ut=bd1d9ddb04089700cf9c27f6f7426281&fltt=2&invt=2&fid=f243&fs=b:MK0354&fields=" + _CB_FIELDS)


def _cb_num(v):
    """数值归一(与 datahub._cb_num 同口径):float→round3,'-'/NaN/异常→None。"""
    try:
        f = float(v)
        return round(f, 3) if f == f else None
    except Exception:
        return None


def _cb_row(r: dict) -> dict:
    price = _cb_num(r.get('f2'))
    prem = _cb_num(r.get('f237'))
    return {
        'code': str(r.get('f12', '')), 'name': str(r.get('f14', '')),
        'price': price, 'change_pct': _cb_num(r.get('f3')),
        'premium_pct': prem, 'conv_value': _cb_num(r.get('f236')),
        'double_low': round(price + prem, 2) if (price is not None and prem is not None) else None,
        'rating': '', 'stock_code': str(r.get('f232', '')), 'stock_name': str(r.get('f234', '')),
        'ytm_pct': None, 'remain_years': None, 'remain_scale_yi': None, 'turnover_pct': None,
    }


def convertible_bonds() -> List[dict]:
    """全市场可转债比价(双低策略用)→ list[dict](键见 datahub.convertible_bonds)。空/异常 → 已收集的部分。
    分页拉全(pz=100,~3-4 页);评级/到期收益/剩余年限/规模/换手 东财比价表不含 → None。"""
    out: List[dict] = []
    try:
        total = None
        pz = 100
        for pn in range(1, 12):
            C.throttle('eastmoney')
            d = C.http_get_json(_CB_URL.format(pn=pn, pz=pz), timeout=12)
            data = (d or {}).get('data') or {}
            diff = data.get('diff') or []
            if isinstance(diff, dict):      # 老接口 diff 为 dict
                diff = list(diff.values())
            if total is None:
                total = int(data.get('total') or 0)
            if not diff:
                break
            for r in diff:
                out.append(_cb_row(r))
            if len(out) >= total or len(diff) < pz:
                break
    except Exception:
        return out   # 中途失败返回已收集部分(非空胜空)
    return out


# ── 基金历史净值 ─────────────────────────────────────────────────────────────
_LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz?fundCode={code}&pageIndex={page}&pageSize={ps}"


def recent_money_income(code):
    """LSJZ money-fund rows quote income per 10,000 units, including weekends."""
    from fund.fund_contracts import now
    data = C.http_get_json(_LSJZ_URL.format(code=code, page=1, ps=20),
                           headers={'Referer': f'https://fundf10.eastmoney.com/jjjz_{code}.html'})
    rows = (data.get('Data') or {}).get('LSJZList') or []
    if not rows or any(str(row.get('NAVTYPE')) != '1' for row in rows):
        return pd.DataFrame()
    frame = pd.DataFrame(rows).rename(columns={'FSRQ': 'date', 'DWJZ': 'income_per_10000', 'LJJZ': 'yield_7d'})
    frame = frame[['date', 'income_per_10000', 'yield_7d']].copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
    for col in ('income_per_10000', 'yield_7d'):
        frame[col] = pd.to_numeric(frame[col], errors='coerce')
    frame = frame.dropna(subset=['date', 'income_per_10000']).sort_values('date').reset_index(drop=True)
    if frame['date'].duplicated().any():
        return pd.DataFrame()
    frame['unit_nav'] = 1.
    frame['daily_return'] = frame['income_per_10000'] / 100
    frame.attrs.update(source='eastmoney_lsjz_money', upstream='eastmoney', recent_only=True,
                       retrieved_at=now(), unit_nav_kind='accounting_reference', actions_status='ready',
                       quality={'status': 'ready', 'reasons': []})
    return frame


def _accumulation_evidence(row, previous):
    """Validate a single BC RMB return. Neither an empty BONUS nor a share name alone suffices."""
    from decimal import Decimal, InvalidOperation

    if "BONUS" not in row or isinstance(row["BONUS"], bool) or row["BONUS"] not in ("", 0, "0", "0.0000"):
        return None
    try:
        current = Decimal(str(row["NAV"]))
        prior = Decimal(str(previous["NAV"]))
        change = Decimal(str(row["NAVCHG"]))
        rate = Decimal(str(row["NAVCHGRT"]))
        if not all(x.is_finite() for x in (current, prior, change, rate)) or min(current, prior) <= 0:
            return None
        # NAVCHGRT is quoted in percentage points to four decimals. Large
        # discontinuities need separate split evidence even on this bond class.
        if current - prior != change or abs(rate) >= 10 or abs(change * 100 / prior - rate) > Decimal("0.00005"):
            return None
    except (InvalidOperation, KeyError, ValueError):
        return None
    return {"actions_status": "ready", "basis": "hk_accumulation_nav_change",
            "previous_date": previous["PDATE"], "previous_nav": float(prior),
            "nav_change": float(change), "return_pct": float(rate)}


def recent_hk_nav(code):
    """Resolve the exact RMB share class before reading its dated HKFDApi NAVs."""
    from urllib.parse import urlencode
    from fund.fund_contracts import now
    def fetch(params):
        url = 'https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx'
        return C.http_get_json(url + '?' + urlencode({'api': 'HKFDApi', **params}),
                               headers={'Referer': 'https://overseas.1234567.com.cn/FundList'})['Data']

    day = now()[:10]
    directory = fetch(dict(m='MethodFundList', action=1, pageindex=0, pagesize=5000, dy=1,
                           date1=day, date2=day, sortfield='Y', sorttype=-1, isbuy=0))
    matches = [row for row in directory if str(row.get('FCODE')) == code and
               row.get('CURRENCY') == '人民币' and row.get('HKFCODE')]
    if len(matches) != 1:
        return pd.DataFrame()
    share = matches[0]
    identity = share['HKFCODE']
    rows = fetch(dict(m='MethodJZ', action=2, hkfcode=identity, pageindex=0, pagesize=40, date1='', date2=''))
    if not rows or any(str(row.get('FCODE')) != code or row.get('HKFCODE') != identity or
                       row.get('CURRENCY') not in ('人民币', '元') for row in rows):
        return pd.DataFrame()
    frame = pd.DataFrame(rows).rename(columns={'PDATE':'date', 'NAV':'unit_nav', 'ACCNAV':'acc_nav',
                                                'NAVCHGRT':'daily_return'})
    frame = frame[['date', 'unit_nav', 'acc_nav', 'daily_return']].copy()
    frame['date'] = pd.to_datetime(frame['date'], errors='coerce')
    for col in ('unit_nav', 'acc_nav', 'daily_return'):
        frame[col] = pd.to_numeric(frame[col], errors='coerce')
    frame = frame.sort_values('date').reset_index(drop=True)
    if (frame['date'].isna().any() or frame['date'].duplicated().any()
            or any(not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(r["PDATE"])) for r in rows)
            or not frame['unit_nav'].between(0, float('inf'), inclusive='neither').all()
            or frame['date'].max() > pd.Timestamp(day)):
        return pd.DataFrame()
    # HSBC Asian Bond BC RMB is an accumulation class (968103). Other
    # classes, including distributing classes of this fund, remain unknown.
    dated = {}
    if (code, str(identity), share.get("SHORTNAME")) == ("968103", "1002200697", "汇丰亚洲债券BC类-人民币"):
        ordered = sorted(rows, key=lambda r: r["PDATE"])
        frame.attrs["unpaired_date"] = ordered[0]["PDATE"]
        for previous, row in zip(ordered, ordered[1:]):
            evidence = _accumulation_evidence(row, previous)
            if evidence:
                dated[row["PDATE"]] = evidence
    frame.attrs.update(source='eastmoney_hk_nav', upstream='eastmoney', recent_only=True,
                       retrieved_at=now(), actions_status='unknown', unit_nav_kind='confirmed',
                       dated_actions=dated,
                       actions={'reasons': ['hk_corporate_actions_unverified']},
                       quality={'status':'ready', 'reasons':[]})
    return frame


def fund_nav(code: str, checkpoint=None, *, recent_only: bool = False) -> pd.DataFrame:
    """东财 f10/lsjz JSON 翻页拉全部历史净值(纯 HTTP,无 JS exec)。
    返回标准列 DataFrame[date, unit_nav, acc_nav, daily_return] 升序;空/异常 → 空 DF。
    ⚠️ lsjz 必须带 Referer(否则返空,实测)。"""
    code = str(code).zfill(6)
    ref = f'http://fundf10.eastmoney.com/jjjz_{code}.html'
    from fund.fund_contracts import now
    rows: List[dict] = []
    ps, total, reasons, seen = 200, None, [], set()
    deadline = time.monotonic() + 25
    complete = False
    next_page = 1
    try:
        pages = iter(range(1,201))
        for page in pages:
            if time.monotonic() >= deadline:
                reasons.append('fetch_budget_exhausted'); break
            C.throttle('eastmoney')
            d = C.http_get_json(_LSJZ_URL.format(code=code, page=page, ps=ps),
                                headers={'Referer': ref}, timeout=min(8, max(1, deadline-time.monotonic())))
            total = d.get('TotalCount', total)
            total = int(total) if total is not None else None
            lst = ((d.get('Data') or {}).get('LSJZList')) or []
            if not lst:
                complete = total is not None and len(seen) >= total
                if not complete: reasons.append('unexpected_empty_page')
                break
            if not recent_only and page==1 and checkpoint and checkpoint.get('rows'):
                prior=checkpoint['rows']
                if lst[0].get('FSRQ')==prior[0].get('FSRQ') and total==checkpoint.get('total'):
                    rows=list(prior); seen={r.get('FSRQ') for r in rows}
                    next_page=checkpoint['next_page']
                    for _ in range(max(0,next_page-2)): next(pages,None)
                    continue
            fresh = [r for r in lst if r.get('FSRQ') not in seen]
            if not fresh:
                reasons.append('pagination_no_progress'); break
            rows.extend(fresh)
            seen.update(r.get('FSRQ') for r in fresh)
            next_page=page+1
            # A daily refresh only needs the newest page, including the prior NAV.
            if recent_only:
                complete = True
                break
            # Page number uses upstream's effective page size, never requested size.
            if total is not None and len(seen) >= total:
                complete = True; break
        else:
            reasons.append('page_budget_exhausted')
    except Exception:
        reasons.append('source_exception')
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).rename(columns={
        'FSRQ': 'date', 'DWJZ': 'unit_nav', 'LJJZ': 'acc_nav', 'JZZZL': 'daily_return',
    })
    keep = [c for c in ('date', 'unit_nav', 'acc_nav', 'daily_return') if c in df.columns]
    if 'date' not in keep or 'unit_nav' not in keep:
        return pd.DataFrame()
    df = df[keep].copy()
    df['date'] = pd.to_datetime(df['date'], errors='coerce')
    for c in ('unit_nav', 'acc_nav', 'daily_return'):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors='coerce')
    if 'acc_nav' not in df.columns:
        df['acc_nav'] = None
    df = df.sort_values('date').reset_index(drop=True)
    if not complete:
        df.attrs['pagination_checkpoint']={'rows':rows,'next_page':next_page,'total':total}
    if all(str(row.get('NAVTYPE')) == '0' for row in rows):
        df.attrs['unit_nav_kind'] = 'confirmed'
    df.attrs.update(source='eastmoney_lsjz', upstream='eastmoney', retrieved_at=now(),
                    recent_only=recent_only,
                    published_at=None, quality={'status': 'ready' if complete else 'partial',
                    'reasons': reasons or ([] if complete else ['unknown_total']), 'total': total})
    return df


# ── 批量实时行情(push2 ulist.np)───────────────────────────────────────────
def ulist_quote(codes: List[str]) -> dict:
    """东财 push2 ulist.np 批量行情(腾讯批量报价的跨源兜底)→ {code6: {...}}(与腾讯源同构精简)。
    与 adapter._eastmoney_ulist_quote 逐字段一致。空/异常 → {}。"""
    secids = []
    for c in codes:
        secids.append(C.em_secid(c))
    # f7=振幅 f51=涨停价 f52=跌停价 f114=静态市盈率(2026-07-17 补齐:与腾讯/新浪源逐键同构,
    # 否则 _batch_quote 用腾讯主源+东财补缺失代码时,同一次返回里两种键集混存,
    # 下游按 q['limit_up']/amplitude_pct 取值对东财补的票 KeyError 或静默丢字段)
    fields = 'f2,f3,f4,f5,f6,f7,f8,f9,f12,f14,f15,f16,f17,f18,f20,f21,f23,f10,f51,f52,f114,f124'
    url = ('https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&invt=2'
           f'&ut=bd1d9ddb04089700cf9c27f6f7426281&fields={fields}&secids=' + ','.join(secids))
    try:
        C.throttle('eastmoney')
        d = C.http_get_json(url, headers={'User-Agent': _DC_UA}, timeout=6)
        diff = (d.get('data') or {}).get('diff') or []
    except Exception as e:
        # 腾讯主源缺少少数代码时也会调用这里；机房出口被东财断连期间，一次持仓扫描可触发十几次。
        # 源路由已有腾讯/新浪兜底，日志按分钟限频即可，避免把真正任务错误淹没。
        global _ULIST_LOG_LAST
        now = time.monotonic()
        if now - _ULIST_LOG_LAST >= _ULIST_LOG_GAP:
            _ULIST_LOG_LAST = now
            print(f'[sources.eastmoney] ulist 批量行情失败: {type(e).__name__}'
                  ' (60s内同类仅提示一次)')
        return {}

    def _f(v):
        try:
            return float(v) if v not in (None, '', '-') else 0.0
        except (ValueError, TypeError):
            return 0.0

    result = {}
    for r in diff:
        code = str(r.get('f12', ''))
        if not code:
            continue
        result[code] = {
            'quote_time': (pd.to_datetime(_f(r.get('f124')), unit='s', utc=True).isoformat()
                           if _f(r.get('f124')) > 0 else ''),
            'name': r.get('f14'), 'price': _f(r.get('f2')), 'last_close': _f(r.get('f18')),
            'open': _f(r.get('f17')), 'change_amt': _f(r.get('f4')), 'change_pct': _f(r.get('f3')),
            'high': _f(r.get('f15')), 'low': _f(r.get('f16')),
            'amount_wan': _f(r.get('f6')) / 1e4, 'turnover_pct': _f(r.get('f8')),
            'pe_ttm': _f(r.get('f9')), 'mcap_yi': _f(r.get('f20')) / 1e8,
            'float_mcap_yi': _f(r.get('f21')) / 1e8, 'pb': _f(r.get('f23')),
            'vol_ratio': _f(r.get('f10')),
            # 与腾讯源同构补齐(缺数据 _f→0.0,对齐 sina 源零占位做法)
            'amplitude_pct': _f(r.get('f7')), 'limit_up': _f(r.get('f51')),
            'limit_down': _f(r.get('f52')), 'pe_static': _f(r.get('f114')),
        }
    return result


# ── 东财数据中心(datacenter:个股公司数据)───────────────────────────────────
# 共享:trust_env=False 限流 requests 会话(国内源不走代理,与原 adapter 同口径)+ datacenter 统一查询。
_DC_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
_DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_SESSION = requests.Session()
_SESSION.trust_env = False
try:
    from rate_limiter import throttled_session as _throttled_session
    _throttled_session(_SESSION)   # 按 host 自动限流(.get 已被包装)
except Exception:
    pass


def datacenter(report_name: str, columns: str = "ALL", filter_str: str = "",
               page_size: int = 50, sort_columns: str = "", sort_types: str = "-1") -> List[dict]:
    """东财数据中心统一查询 → list[dict](原始字段名)。失败 → []。"""
    params = {
        "reportName": report_name, "columns": columns, "filter": filter_str,
        "pageNumber": "1", "pageSize": str(page_size),
        "sortColumns": sort_columns, "sortTypes": sort_types,
        "source": "WEB", "client": "WEB",
    }
    try:
        r = _SESSION.get(_DC_URL, params=params, headers={"User-Agent": _DC_UA}, timeout=15)
        d = r.json()
        if d.get("result") and d["result"].get("data"):
            return d["result"]["data"]
    except Exception as e:
        print(f"[sources.eastmoney] 数据中心查询失败: {e}")
    return []


def margin(code: str, page_size: int = 30) -> List[dict]:
    """融资融券明细(日级)→ [{date,rzye,rzmre,rzche,rqye,rzrqye}]。"""
    rows = []
    for row in datacenter("RPTA_WEB_RZRQ_GGMX", filter_str=f'(SCODE="{C.norm_code(code)}")',
                          page_size=page_size, sort_columns="DATE", sort_types="-1"):
        rows.append({
            "date": str(row.get("DATE", ""))[:10], "rzye": row.get("RZYE", 0),
            "rzmre": row.get("RZMRE", 0), "rzche": row.get("RZCHE", 0),
            "rqye": row.get("RQYE", 0), "rzrqye": row.get("RZRQYE", 0),
        })
    return rows


def block_trade(code: str, page_size: int = 20) -> List[dict]:
    """大宗交易记录 → [{date,price,close,premium_pct,vol,amount,buyer,seller}]。"""
    rows = []
    for row in datacenter("RPT_DATA_BLOCKTRADE", filter_str=f'(SECURITY_CODE="{C.norm_code(code)}")',
                          page_size=page_size, sort_columns="TRADE_DATE", sort_types="-1"):
        close = row.get("CLOSE_PRICE") or 0
        deal_price = row.get("DEAL_PRICE") or 0
        premium = ((deal_price / close - 1) * 100) if close else 0
        rows.append({
            "date": str(row.get("TRADE_DATE", ""))[:10], "price": deal_price, "close": close,
            "premium_pct": round(premium, 2), "vol": row.get("DEAL_VOLUME", 0),
            "amount": row.get("DEAL_AMT", 0), "buyer": row.get("BUYER_NAME", ""),
            "seller": row.get("SELLER_NAME", ""),
        })
    return rows


def holder_num_change(code: str, page_size: int = 10) -> List[dict]:
    """股东户数变化(季度级)→ [{date,holder_num,change_num,change_ratio,avg_shares}]。"""
    rows = []
    for row in datacenter("RPT_HOLDERNUMLATEST", filter_str=f'(SECURITY_CODE="{C.norm_code(code)}")',
                          page_size=page_size, sort_columns="END_DATE", sort_types="-1"):
        rows.append({
            "date": str(row.get("END_DATE", ""))[:10], "holder_num": row.get("HOLDER_NUM", 0),
            "change_num": row.get("HOLDER_NUM_CHANGE", 0), "change_ratio": row.get("HOLDER_NUM_RATIO", 0),
            "avg_shares": row.get("AVG_FREE_SHARES", 0),
        })
    return rows


def dividend(code: str, page_size: int = 20) -> List[dict]:
    """分红送转历史 → [{date,bonus_rmb,transfer_ratio,bonus_ratio,plan}]。"""
    rows = []
    for row in datacenter("RPT_SHAREBONUS_DET", filter_str=f'(SECURITY_CODE="{C.norm_code(code)}")',
                          page_size=page_size, sort_columns="EX_DIVIDEND_DATE", sort_types="-1"):
        rows.append({
            "date": str(row.get("EX_DIVIDEND_DATE", ""))[:10], "bonus_rmb": row.get("PRETAX_BONUS_RMB", 0),
            "transfer_ratio": row.get("TRANSFER_RATIO", 0), "bonus_ratio": row.get("BONUS_RATIO", 0),
            "plan": row.get("ASSIGN_PROGRESS", ""),
        })
    return rows


def lockup_expiry(code: str, trade_date: str, forward_days: int = 90) -> dict:
    """限售解禁日历 → {history:[...], upcoming:[...]}(各项 {date,type,shares,ratio})。"""
    c = C.norm_code(code)

    def _rows(data):
        return [{"date": str(r.get("FREE_DATE", ""))[:10], "type": r.get("LIMITED_STOCK_TYPE", ""),
                 "shares": r.get("FREE_SHARES_NUM", 0), "ratio": r.get("FREE_RATIO", 0)} for r in data]

    history = _rows(datacenter("RPT_LIFT_STAGE", filter_str=f'(SECURITY_CODE="{c}")',
                               page_size=15, sort_columns="FREE_DATE", sort_types="-1"))
    end_str = (datetime.strptime(trade_date, "%Y-%m-%d") + timedelta(days=forward_days)).strftime("%Y-%m-%d")
    upcoming = _rows(datacenter(
        "RPT_LIFT_STAGE",
        filter_str=f'(SECURITY_CODE="{c}")(FREE_DATE>="{trade_date}")(FREE_DATE<="{end_str}")',
        page_size=20, sort_columns="FREE_DATE", sort_types="1"))
    return {"history": history, "upcoming": upcoming}


def dragon_tiger_board(code: str, trade_date: str, look_back: int = 30) -> dict:
    """个股龙虎榜聚合(datacenter)→ {records, seats:{buy,sell}, institution}。
    ⚠️ 顺带修原 adapter bug:records 为空时 buy_data/sell_data 未定义会 NameError(被 _route 吞成空),
    此处预置为 [],空龙虎榜时干净返回空结构。"""
    c = C.norm_code(code)
    start_str = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=look_back)).strftime("%Y-%m-%d")
    records = []
    for row in datacenter("RPT_DAILYBILLBOARD_DETAILSNEW",
                          filter_str=f'(TRADE_DATE>=\'{start_str}\')(TRADE_DATE<=\'{trade_date}\')(SECURITY_CODE="{c}")',
                          page_size=50, sort_columns="TRADE_DATE", sort_types="-1"):
        records.append({
            "date": str(row.get("TRADE_DATE", ""))[:10], "reason": row.get("EXPLANATION", ""),
            "net_buy": round((row.get("BILLBOARD_NET_AMT") or 0) / 10000, 1),
            "turnover": round(float(row.get("TURNOVERRATE") or 0), 2),
        })
    seats = {"buy": [], "sell": []}
    buy_data, sell_data = [], []      # 预置:records 为空时不触发 NameError(原 adapter bug)
    if records:
        latest_date = records[0]["date"]
        buy_data = datacenter("RPT_BILLBOARD_DAILYDETAILSBUY",
                              filter_str=f'(TRADE_DATE=\'{latest_date}\')(SECURITY_CODE="{c}")',
                              page_size=10, sort_columns="BUY", sort_types="-1")
        for row in buy_data[:5]:
            seats["buy"].append({"name": row.get("OPERATEDEPT_NAME", ""),
                                 "buy_amt": round((row.get("BUY") or 0) / 10000, 1),
                                 "sell_amt": round((row.get("SELL") or 0) / 10000, 1),
                                 "net": round((row.get("NET") or 0) / 10000, 1)})
        sell_data = datacenter("RPT_BILLBOARD_DAILYDETAILSSELL",
                               filter_str=f'(TRADE_DATE=\'{latest_date}\')(SECURITY_CODE="{c}")',
                               page_size=10, sort_columns="SELL", sort_types="-1")
        for row in sell_data[:5]:
            seats["sell"].append({"name": row.get("OPERATEDEPT_NAME", ""),
                                  "buy_amt": round((row.get("BUY") or 0) / 10000, 1),
                                  "sell_amt": round((row.get("SELL") or 0) / 10000, 1),
                                  "net": round((row.get("NET") or 0) / 10000, 1)})
    institution = {"buy_amt": 0, "sell_amt": 0, "net_amt": 0}
    for detail_data, side in [(buy_data, "buy"), (sell_data, "sell")]:
        for row in detail_data:
            if str(row.get("OPERATEDEPT_CODE", "")) == "0":
                amt = (row.get("BUY") or 0) if side == "buy" else (row.get("SELL") or 0)
                institution["buy_amt" if side == "buy" else "sell_amt"] += amt
    institution["buy_amt"] = round(institution["buy_amt"] / 10000, 1)
    institution["sell_amt"] = round(institution["sell_amt"] / 10000, 1)
    institution["net_amt"] = round(institution["buy_amt"] - institution["sell_amt"], 1)
    return {"records": records, "seats": seats, "institution": institution}


# ── 东财 push2 资金流(个股 + 板块)──────────────────────────────────────────
def _ff_secid(code: str) -> str:
    """个股资金流 secid(沿用原 adapter 简化口径:6 开头沪=1.,其余=0.)。"""
    c = C.norm_code(code)
    return f"1.{c}" if c.startswith("6") else f"0.{c}"


def fund_flow_minute(code: str) -> List[dict]:
    """个股资金流(分钟级,当日盘中)→ [{time,main_net,small_net,mid_net,large_net,super_net}]。"""
    params = {"secid": _ff_secid(code), "klt": 1, "fields1": "f1,f2,f3,f7",
              "fields2": "f51,f52,f53,f54,f55,f56,f57"}
    headers = {"User-Agent": _DC_UA, "Referer": "https://quote.eastmoney.com/",
               "Origin": "https://quote.eastmoney.com"}
    try:
        d = _SESSION.get("https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
                         params=params, headers=headers, timeout=10).json()
    except Exception as e:
        print(f"[sources.eastmoney] 资金流(分钟)请求失败: {e}")
        return []
    rows = []
    for line in d.get("data", {}).get("klines", []):
        p = line.split(",")
        if len(p) >= 6:
            rows.append({"time": p[0], "main_net": float(p[1]), "small_net": float(p[2]),
                         "mid_net": float(p[3]), "large_net": float(p[4]), "super_net": float(p[5])})
    return rows


def fund_flow_history(code: str) -> List[dict]:
    """个股资金流(日级,最近 120 交易日,单位元)→ [{date,main_net,small_net,mid_net,large_net,super_net}]。"""
    params = {"secid": _ff_secid(code), "fields1": "f1,f2,f3,f7",
              "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65", "lmt": "120"}
    headers = {"User-Agent": _DC_UA, "Referer": "https://quote.eastmoney.com/",
               "Origin": "https://quote.eastmoney.com"}
    try:
        d = _SESSION.get("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
                         params=params, headers=headers, timeout=15).json()
    except Exception as e:
        print(f"[sources.eastmoney] 资金流(120日)请求失败: {e}")
        return []
    rows = []
    for line in d.get("data", {}).get("klines", []):
        p = line.split(",")
        if len(p) >= 7:
            rows.append({"date": p[0],
                         "main_net": float(p[1]) if p[1] != "-" else 0,
                         "small_net": float(p[2]) if p[2] != "-" else 0,
                         "mid_net": float(p[3]) if p[3] != "-" else 0,
                         "large_net": float(p[4]) if p[4] != "-" else 0,
                         "super_net": float(p[5]) if p[5] != "-" else 0})
    return rows


def sector_fund_flow(sector_type: str = "industry", top_n: int = 50) -> List[dict]:
    """行业/概念板块资金流(push2 clist,主力净流入降序,单位元)。"""
    fs = "m:90+t:2" if sector_type == "industry" else "m:90+t:3"
    params = {"pn": "1", "pz": "300", "po": "1", "np": "1", "fltt": "2", "invt": "2",
              "fid": "f62", "fs": fs,
              "fields": "f12,f14,f2,f3,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87,f204,f205"}
    try:
        items = (_SESSION.get("https://push2.eastmoney.com/api/qt/clist/get", params=params,
                              headers={"User-Agent": _DC_UA}, timeout=15).json()
                 .get("data", {}).get("diff", []))
        if not items:
            return []
        return [{"name": it.get("f14", ""), "code": it.get("f12", ""), "change_pct": it.get("f3", 0),
                 "main_net_inflow": it.get("f62", 0), "main_net_inflow_pct": it.get("f184", 0),
                 "super_large_net_inflow": it.get("f66", 0), "large_net_inflow": it.get("f72", 0),
                 "medium_net_inflow": it.get("f78", 0), "small_net_inflow": it.get("f84", 0),
                 "leader": it.get("f204", ""), "leader_change": it.get("f205", 0)} for it in items[:top_n]]
    except Exception as e:
        print(f"[sources.eastmoney] 板块资金流请求失败({sector_type}): {e}")
        return []


def sector_fund_flow_bkzj(sector_type: str = "industry", top_n: int = 50) -> List[dict]:
    """行业/概念板块资金流 —— datacenter getbkzj(push2 被墙时的跨源兜底;分档字段补 0)。"""
    code = "m:90+t:2" if sector_type == "industry" else "m:90+t:3"
    try:
        items = (_SESSION.get("https://data.eastmoney.com/dataapi/bkzj/getbkzj",
                              params={"key": "f62", "code": code},
                              headers={"User-Agent": _DC_UA, "Referer": "https://data.eastmoney.com/"},
                              timeout=15).json().get("data") or {}).get("diff") or []
        if not items:
            return []
        items = sorted(items, key=lambda x: (x.get("f62") or 0), reverse=True)
        return [{"name": it.get("f14", ""), "code": it.get("f12", ""), "change_pct": it.get("f3") or 0,
                 "main_net_inflow": it.get("f62") or 0, "main_net_inflow_pct": it.get("f184") or 0,
                 "super_large_net_inflow": 0, "large_net_inflow": 0, "medium_net_inflow": 0,
                 "small_net_inflow": 0, "leader": "", "leader_change": 0} for it in items[:top_n]]
    except Exception as e:
        print(f"[sources.eastmoney] 板块资金流(bkzj兜底)请求失败({sector_type}): {e}")
        return []


# ── 东财 研报 / 新闻 / 基本面 ─────────────────────────────────────────────────
# (研报原 adapter 用默认 session;此处统一走 _SESSION=trust_env=False,与其余东财一致——
#  国内源不走代理,输出口径不变,实测逐字段一致。)
def reports(code: str, max_pages: int = 3) -> List[dict]:
    """个股研报列表(reportapi qType=0)→ list[dict](原始字段)。"""
    c = C.norm_code(code)
    out = []
    for page in range(1, max_pages + 1):
        params = {"industryCode": "*", "pageSize": "50", "industry": "*", "rating": "*",
                  "ratingChange": "*", "beginTime": "2000-01-01", "endTime": "2030-01-01",
                  "pageNo": str(page), "fields": "", "qType": "0", "orgCode": "", "code": c, "rcode": ""}
        try:
            d = _SESSION.get("https://reportapi.eastmoney.com/report/list", params=params,
                             headers={"User-Agent": _DC_UA, "Referer": "https://data.eastmoney.com/"},
                             timeout=30).json()
            rows = d.get("data") or []
            if not rows:
                break
            out.extend(rows)
            if page >= (d.get("TotalPage", 1) or 1):
                break
        except Exception as e:
            print(f"[sources.eastmoney] 研报请求失败: {e}")
            break
    return out


def industry_reports(industry_code: str = "*", max_pages: int = 5, begin: str = "2024-01-01") -> List[dict]:
    """行业研报列表(reportapi qType=1)→ list[dict](原始字段)。"""
    out = []
    for page in range(1, max_pages + 1):
        params = {"industryCode": industry_code or "*", "pageSize": "100", "industry": "*",
                  "rating": "*", "ratingChange": "*", "beginTime": begin, "endTime": "2030-01-01",
                  "pageNo": str(page), "fields": "", "qType": "1"}
        try:
            d = _SESSION.get("https://reportapi.eastmoney.com/report/list", params=params,
                             headers={"User-Agent": _DC_UA, "Referer": "https://data.eastmoney.com/"},
                             timeout=30).json()
            rows = d.get("data") or []
            if not rows:
                break
            out.extend(rows)
            if page >= (d.get("TotalPage", 1) or 1):
                break
        except Exception as e:
            print(f"[sources.eastmoney] 行业研报请求失败: {e}")
            break
    return out


def stock_news(code: str, page_size: int = 20) -> List[dict]:
    """东财个股新闻(search-api jsonp)→ [{title,content,time,source,url}](去 HTML 标签)。"""
    inner = json.dumps({
        "uid": "", "keyword": C.norm_code(code), "type": ["cmsArticleWebOld"],
        "client": "web", "clientType": "web", "clientVersion": "curr",
        "param": {"cmsArticleWebOld": {"searchScope": "default", "sort": "default",
                  "pageIndex": 1, "pageSize": page_size, "preTag": "", "postTag": ""}},
    }, separators=(',', ':'))
    headers = {"User-Agent": _DC_UA, "Referer": "https://so.eastmoney.com/"}
    try:
        text = _SESSION.get("https://search-api-web.eastmoney.com/search/jsonp",
                            params={"cb": "jQuery_news", "param": inner}, headers=headers, timeout=15).text
        d = json.loads(text[text.index("(") + 1: text.rindex(")")])
        container = (d.get("result", {}) or {}).get("cmsArticleWebOld", [])
        articles = container.get("list", []) if isinstance(container, dict) else (
            container if isinstance(container, list) else [])
        return [{
            "title": re.sub(r'<[^>]+>', '', a.get("title", "")),
            "content": re.sub(r'<[^>]+>', '', a.get("content", ""))[:200],
            "time": a.get("date", ""), "source": a.get("mediaName", ""), "url": a.get("url", ""),
        } for a in articles if isinstance(a, dict)]
    except Exception as e:
        print(f"[sources.eastmoney] 个股新闻请求失败: {e}")
        return []


def stock_info(code: str) -> dict:
    """东财个股基本面(push2 stock/get)→ {code,name,industry,total_shares,float_shares,mcap,float_mcap,list_date,price}。"""
    c = C.norm_code(code)
    params = {"fltt": "2", "invt": "2", "fields": "f57,f58,f84,f85,f127,f116,f117,f189,f43",
              "secid": f"{1 if c.startswith('6') else 0}.{c}"}
    try:
        d = _SESSION.get("https://push2.eastmoney.com/api/qt/stock/get", params=params,
                         headers={"User-Agent": _DC_UA}, timeout=10).json().get("data", {})
        return {
            "code": d.get("f57", ""), "name": d.get("f58", ""), "industry": d.get("f127", ""),
            "total_shares": d.get("f84", 0), "float_shares": d.get("f85", 0),
            "mcap": d.get("f116", 0), "float_mcap": d.get("f117", 0),
            "list_date": str(d.get("f189", "")), "price": d.get("f43", 0),
        }
    except Exception as e:
        print(f"[sources.eastmoney] 东财个股信息请求失败: {e}")
        return {}


# ── 行业 / 概念板块涨跌排名(push2 clist)──────────────────────────────────────
def _comparison(fs: str, pz: str, top_n: int) -> dict:
    params = {"pn": "1", "pz": pz, "po": "1", "np": "1", "fltt": "2", "invt": "2", "fs": fs,
              "fields": "f2,f3,f4,f12,f13,f14,f104,f105,f128,f136,f140,f141,f207,f124"}
    try:
        items = (_SESSION.get("https://push2.eastmoney.com/api/qt/clist/get", params=params,
                              headers={"User-Agent": _DC_UA}, timeout=15).json()
                 .get("data", {}).get("diff", []))
        if not items:
            return {"top": [], "bottom": [], "total": 0}
        rows = [{"rank": i + 1, "name": it.get("f14", ""), "change_pct": it.get("f3"),
                 "code": it.get("f12", ""), "up_count": it.get("f104", 0), "down_count": it.get("f105", 0),
                 "leader": it.get("f140", ""), "leader_change": it.get("f136", 0)}
                for i, it in enumerate(items)]
        result = C.ranked_sectors(rows, top_n)
        timestamps = [it.get("f124") for it in items if it.get("f14") and isinstance(it.get("f124"), int)
                      and 0 < it["f124"] <= time.time() + 60]
        if timestamps:
            from datetime import datetime, timezone
            result["quote_time"] = datetime.fromtimestamp(max(timestamps), timezone.utc).isoformat()
        return result
    except Exception as e:
        print(f"[sources.eastmoney] 板块对比请求失败({fs}): {e}")
        return {"top": [], "bottom": [], "total": 0}


def industry_comparison(top_n: int = 20) -> dict:
    """全行业涨跌幅排名(push2 m:90+t:2)→ {top,bottom,total}。"""
    return _comparison("m:90+t:2", "100", top_n)


def concept_comparison(top_n: int = 50) -> dict:
    """全概念板块涨跌幅排名(push2 m:90+t:3)→ {top,bottom,total}。"""
    return _comparison("m:90+t:3", "300", top_n)


# ── K线(push2his 日线)─────────────────────────────────────────────────────
_KLINE_URL = ('https://push2his.eastmoney.com/api/qt/stock/kline/get?'
              'secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56,f57'
              '&klt=101&fqt={fqt}&end=20500101&lmt={lmt}')
_PERIOD_DAYS = {"1mo": 30, "3mo": 90, "6mo": 180, "1y": 365, "2y": 730, "3y": 1095, "5y": 1825}


def _lmt(period: str) -> int:
    """period → 取数根数(自然日→交易日约 ×0.72,多取 30 根冗余)。"""
    return int(_PERIOD_DAYS.get(period, 365) * 0.72) + 30


def kline(code: str, period: str = "1y", interval: str = "1d", adjust: str = "raw") -> pd.DataFrame:
    """东财 push2his 日线。adjust='raw'→fqt=0(不复权,与新浪主源同口径)/ 'qfq'→fqt=1(前复权)。
    返回项目契约(DatetimeIndex='Date' + 大写 OCHLV,Volume「股」)或空 DF。仅日线。
    ⚠️ 指数代码与个股重码 → 放弃(交指数专路);成交量「手」×100 对齐「股」;解析<80% 视残缺弃用。"""
    if interval not in ('1d', 'daily', '101'):
        return pd.DataFrame()
    c = C.norm_code(code)
    if c in C.EM_INDEX_CODES:
        return pd.DataFrame()
    fqt = '1' if str(adjust) == 'qfq' else '0'   # raw 缓存须 fqt=0,否则历史价跳变污染
    url = _KLINE_URL.format(secid=C.em_secid(c), fqt=fqt, lmt=_lmt(period))
    try:
        C.throttle('eastmoney')
        d = C.http_get_json(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)  # 6s 短超时,死源快失败
        klines = ((d.get('data') or {}).get('klines')) or []
    except Exception:
        return pd.DataFrame()
    if not klines:
        return pd.DataFrame()
    rows = []
    for line in klines:
        p = line.split(',')             # date,open,close,high,low,volume(手),amount
        if len(p) < 6:
            continue
        try:
            # 东财成交量「手」(100 股)→ ×100 对齐新浪主源「股」口径
            rows.append((p[0], float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5]) * 100))
        except (ValueError, IndexError):
            continue
    # 解析完整性护栏:成功行 < 收到行 80% → 视残缺弃用(防残缺数据挤掉更完整的主源)
    if not rows or len(rows) < len(klines) * 0.8:
        return pd.DataFrame()
    df = pd.DataFrame(rows, columns=['Date', 'Open', 'Close', 'High', 'Low', 'Volume'])
    df['Date'] = pd.to_datetime(df['Date'], errors='coerce')
    return df.dropna(subset=['Date']).set_index('Date').sort_index()


if __name__ == '__main__':
    import sys
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    print('=== data.sources.eastmoney 直连自检 ===')
    n = global_news(5)
    print(f'global_news: {len(n)} 条;', (n[0] if n else None))
    cb = convertible_bonds()
    print(f'convertible_bonds: {len(cb)} 只;', (cb[0] if cb else None))
    fn = fund_nav('000001')
    print(f'fund_nav 000001: {len(fn)} 行;', (fn.tail(1).to_string() if not fn.empty else 'EMPTY'))
    kr = kline('600519', '6mo', adjust='raw')
    kq = kline('600519', '6mo', adjust='qfq')
    print(f'kline raw {len(kr)} 行 / qfq {len(kq)} 行; raw末收={kr["Close"].iloc[-1] if len(kr) else None}')
    print('OK' if (n and cb and not fn.empty and len(kr)) else '⚠️ 部分能力空(可能网络/被封)')


def equity_action_rows(report: str, start: str, end: str) -> list[dict]:
    """Fetch a complete bounded ex-date window, never convert errors to no events."""
    from data.provider_governor import provider_slot

    if report not in {"RPT_SHAREBONUS_DET", "RPT_IPO_ALLOTMENT"}:
        raise ValueError("unknown_action_report")
    for day in (start, end):
        if datetime.fromisoformat(day).date().isoformat() != day:
            raise ValueError("invalid_action_date")
    if start > end:
        raise ValueError("invalid_action_range")
    rows, seen = [], set()
    size = 500
    expected = None
    for page in range(1, 9):
        params = dict(reportName=report, columns="ALL", pageNumber=page, pageSize=size,
                      filter=f"(EX_DIVIDEND_DATE>='{start}')(EX_DIVIDEND_DATE<='{end}')",
                      sortColumns="EX_DIVIDEND_DATE,SECURITY_CODE", sortTypes="1,1",
                      source="WEB", client="WEB")
        with provider_slot("eastmoney"):
            response = _SESSION.get(_DC_URL, params=params, headers={"User-Agent": _DC_UA}, timeout=12)
            response.raise_for_status()
            body = response.json()
        result = body.get("result") or {}
        if body.get("success") is not True or body.get("code") != 0:
            raise ValueError("action_provider_unavailable")
        count, pages = result.get("count"), result.get("pages")
        items = result.get("data")
        if (type(count) is not int or type(pages) is not int or count < 0
                or pages != (count + size - 1) // size or pages > 8
                or expected not in (None, count) or not isinstance(items, list)
                or len(items) != min(size, count - len(rows))):
            raise ValueError("incomplete_action_pages")
        expected = count
        for row in items:
            code = str(row.get("SECURITY_CODE") or "")
            ex = str(row.get("EX_DIVIDEND_DATE") or "")[:10]
            if (not re.fullmatch(r"[0-9]{6}", code) or not start <= ex <= end
                    or datetime.fromisoformat(ex).date().isoformat() != ex or (code, ex) in seen):
                raise ValueError("invalid_or_duplicate_action")
            seen.add((code, ex))
            rows.append(row)
        if len(rows) == count:
            return rows
    raise ValueError("incomplete_action_pages")
