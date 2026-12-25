import os, sys  # noqa: E401
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _bootstrap  # noqa: F401  路径引导
"""LLM Token 用量遥测 —— 借鉴 daily_stock_analysis 的 LLMUsage 表设计

回答的问题:**多智能体系统每天/每个环节烧了多少 token、走了哪个 provider/model?**

平台 SDK 由专用用量文件记录，普通路由与直连兜底调用 record 写入 llm_usage。
查询时合并两条互斥路径，不回写平台记录。本模块是**纯旁路遥测**:
  - 任何异常都被吞掉(record 永不抛),绝不阻塞/拖慢真实 LLM 调用;
  - 拿不到 usage(provider 未回 usage 字段)也记一行(tokens=0,标 ok),保留调用计数。

生产存储走 db_compat 的 PostgreSQL 适配层，与 ai_recommendations 同库。
SQLite 兼容分支只服务隔离单元测试。
聚合在 Python 端做(窗口内行数不大),规避 SQL 方言差异。

接口:
  record(call_type, used, prompt_tokens, completion_tokens, total_tokens, thinking=False, ok=True)
  record_from_resp(call_type, used, resp, thinking=False)   # 从 openai resp.usage 抽取
  summary(days=30) -> dict   # 总量 / 按 model / 按 call_type / 按天 / 最近 N 条
"""

import json
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from db_compat import connect as _connect, USE_POSTGRES

_DB_PATH = _bootstrap.db_path('jobs_snapshots.db')
_SHANGHAI = ZoneInfo('Asia/Shanghai')
_MAX_OUTBOX_BYTES = 16 * 1024 * 1024
_table_ready = False


def _ensure_table():
    global _table_ready
    if _table_ready:
        return
    try:
        with closing(_connect(_DB_PATH)) as conn:
            cur = conn.cursor()
            # 调度子进程各自初始化。正常表只读检查，避免反复加排他锁或用报错探测列。
            if USE_POSTGRES:
                cur.execute("""SELECT attname, to_regclass('idx_llm_usage_ts') IS NOT NULL
                               FROM pg_attribute WHERE attrelid=to_regclass('llm_usage')
                               AND attnum > 0 AND NOT attisdropped""")
                rows = cur.fetchall()
                columns = {row[0] for row in rows}
                indexed = bool(rows and rows[0][1])
            else:
                cur.execute('PRAGMA table_info(llm_usage)')
                columns = {row[1] for row in cur.fetchall()}
                cur.execute('PRAGMA index_list(llm_usage)')
                indexed = any(row[1] == 'idx_llm_usage_ts' for row in cur.fetchall())
            if not columns:
                identity = 'SERIAL PRIMARY KEY' if USE_POSTGRES else 'INTEGER PRIMARY KEY AUTOINCREMENT'
                cur.execute(f"""CREATE TABLE IF NOT EXISTS llm_usage (
                    id {identity},
                    ts TEXT, call_type TEXT, provider TEXT, model TEXT,
                    prompt_tokens INTEGER DEFAULT 0,
                    completion_tokens INTEGER DEFAULT 0,
                    total_tokens INTEGER DEFAULT 0,
                    cache_hit_tokens INTEGER DEFAULT 0,
                    cache_miss_tokens INTEGER DEFAULT 0,
                    thinking INTEGER DEFAULT 0, ok INTEGER DEFAULT 1)""")
            else:
                guard = ' IF NOT EXISTS' if USE_POSTGRES else ''
                for name in ('cache_hit_tokens', 'cache_miss_tokens'):
                    if name not in columns:
                        cur.execute(f'ALTER TABLE llm_usage ADD COLUMN{guard} {name} INTEGER DEFAULT 0')
            if not indexed:
                cur.execute('CREATE INDEX IF NOT EXISTS idx_llm_usage_ts ON llm_usage(ts)')
            conn.commit()
        _table_ready = True
    except Exception as e:
        # 失败时关闭未提交事务，保留下次初始化机会。
        print(f'[llm_usage] 建表失败(忽略遥测): {type(e).__name__}')


def _split_used(used: str):
    """'deepseek:deepseek-chat' → ('deepseek', 'deepseek-chat')。无冒号则 provider=used。"""
    s = str(used or '')
    if ':' in s:
        p, m = s.split(':', 1)
        return p.strip(), m.strip()
    return s.strip(), ''


def _as_int(v) -> int:
    try:
        return int(v) if v not in (None, '') else 0
    except (TypeError, ValueError):
        return 0


def record(call_type: str, used: str,
           prompt_tokens=0, completion_tokens=0, total_tokens=0,
           thinking: bool = False, ok: bool = True,
           cache_hit_tokens=0, cache_miss_tokens=0) -> None:
    """落一行用量。永不抛异常(纯旁路遥测)。used='provider:model'。

    cache_hit_tokens/cache_miss_tokens:命中/未命中缓存的输入 token(DeepSeek 上下文缓存,
    命中按约 1/10 计价)。二者之和≈prompt_tokens;命中率 = hit/(hit+miss)。
    """
    try:
        provider, model = _split_used(used)
        if provider in ('', 'none'):   # 路由全失败的占位,不记
            return
        pt, ct = _as_int(prompt_tokens), _as_int(completion_tokens)
        tt = _as_int(total_tokens) or (pt + ct)
        ch, cm = _as_int(cache_hit_tokens), _as_int(cache_miss_tokens)
        _ensure_table()
        if not _table_ready:
            return
        conn = _connect(_DB_PATH)
        cur = conn.cursor()
        cur.execute('''INSERT INTO llm_usage
            (ts, call_type, provider, model, prompt_tokens, completion_tokens,
             total_tokens, cache_hit_tokens, cache_miss_tokens, thinking, ok)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
            (datetime.now(_SHANGHAI).replace(tzinfo=None).isoformat(), str(call_type or 'misc'), provider, model,
             pt, ct, tt, ch, cm, 1 if thinking else 0, 1 if ok else 0))
        conn.commit()
        conn.close()
    except Exception:
        pass  # 遥测失败绝不影响主路径


def _usage_attr(u, key):
    """从 usage 对象(pydantic/dict 皆可)取一个字段,缺失返回 None。"""
    if u is None:
        return None
    if isinstance(u, dict):
        return u.get(key)
    v = getattr(u, key, None)
    if v is None:
        # openai SDK 把未知字段塞 model_extra(DeepSeek 的 prompt_cache_* 即在此)
        extra = getattr(u, 'model_extra', None) or getattr(u, '__pydantic_extra__', None)
        if isinstance(extra, dict):
            return extra.get(key)
    return v


def _extract_cache(u, prompt_tokens: int):
    """抽缓存命中/未命中 token(借鉴 daily_stock_analysis 的多源口径,精简为我们用到的两类):

      - DeepSeek:usage.prompt_cache_hit_tokens / prompt_cache_miss_tokens(hit+miss≈prompt)
      - OpenAI 兼容:usage.prompt_tokens_details.cached_tokens 作命中,miss=prompt-hit

    取不到返回 (0, 0)。"""
    try:
        hit = _usage_attr(u, 'prompt_cache_hit_tokens')
        miss = _usage_attr(u, 'prompt_cache_miss_tokens')
        if hit is not None or miss is not None:
            ch, cm = _as_int(hit), _as_int(miss)
            return ch, (cm if (miss is not None) else max(prompt_tokens - ch, 0))
        details = _usage_attr(u, 'prompt_tokens_details')
        cached = _usage_attr(details, 'cached_tokens') if details is not None else None
        if cached is not None:
            ch = _as_int(cached)
            return ch, max(prompt_tokens - ch, 0)
    except Exception:
        pass
    return 0, 0


def record_from_resp(call_type: str, used: str, resp: Any, thinking: bool = False) -> None:
    """从 openai 风格响应对象抽取 usage 后落库。resp.usage 缺失则记一行 0 token。"""
    pt = ct = tt = ch = cm = 0
    try:
        u = getattr(resp, 'usage', None)
        if u is not None:
            pt = _as_int(_usage_attr(u, 'prompt_tokens'))
            ct = _as_int(_usage_attr(u, 'completion_tokens'))
            tt = _as_int(_usage_attr(u, 'total_tokens'))
            ch, cm = _extract_cache(u, pt)
    except Exception:
        pass
    record(call_type, used, pt, ct, tt, thinking=thinking, ok=True,
           cache_hit_tokens=ch, cache_miss_tokens=cm)


def _platform_rows(cutoff: datetime, now: datetime):
    """Read only Foliant SDK receipts. Never return request IDs or arbitrary event data."""
    path = os.getenv('SHADOW_LLM_USAGE_OUTBOX', '').strip()
    rows, seen = [], set()
    if not path:
        return rows, 'not_configured'
    partial = False
    reasoning_alias = os.getenv('SHADOW_LLM_REASONING_ALIAS', 'reasoning-default').strip()
    try:
        with open(path, 'rb') as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > _MAX_OUTBOX_BYTES:
                partial = True
                stream.seek(size - _MAX_OUTBOX_BYTES - 1)
                stream.readline()
            for line in stream:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError
                    if event.get('app_id') != 'foliant':
                        continue
                    stamp = datetime.fromisoformat(event['started_at'].replace('Z', '+00:00'))
                    stamp = stamp.astimezone(_SHANGHAI) if stamp.tzinfo else stamp.replace(tzinfo=_SHANGHAI)
                    if not cutoff <= stamp <= now:
                        continue
                    identity = event['request_id']
                    if not isinstance(identity, str) or not identity:
                        raise ValueError
                    if identity in seen:
                        continue
                    agent = event['agent_id'].removeprefix('foliant-').replace('-', '_')
                    pt = max(0, int(event.get('input_tokens') or 0))
                    ct = max(0, int(event.get('output_tokens') or 0))
                    hit = min(pt, max(0, int(event.get('cached_tokens') or 0)))
                    miss = pt - hit if event.get('cached_tokens') is not None else 0
                    rows.append((stamp.replace(tzinfo=None).isoformat(), agent or 'misc',
                                 str(event.get('provider') or 'shadow'), str(event.get('actual_model') or ''),
                                 pt, ct, pt + ct, event.get('model_alias') == reasoning_alias,
                                 event['status'] == 'success', hit, miss))
                    seen.add(identity)
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                    partial = True
    except OSError:
        return rows, 'unavailable'
    return rows, 'partial' if partial else 'ok'


def summary(days: int = 30) -> Dict[str, Any]:
    """近 N 天用量汇总。返回 totals / by_model / by_call_type / by_day / recent。"""
    out: Dict[str, Any] = {
        'days': days, 'enabled': True,
        'totals': {'calls': 0, 'success_calls': 0, 'failure_calls': 0,
                   'success_ratio': None,
                   'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0,
                   'cache_hit_tokens': 0, 'cache_miss_tokens': 0, 'cache_hit_ratio': None},
        'by_model': [], 'by_call_type': [], 'by_day': [], 'recent': [],
    }
    try:
        _ensure_table()
        if not _table_ready:
            out['enabled'] = False
            return out
        now = datetime.now(_SHANGHAI)
        cutoff = now - timedelta(days=days)
        with closing(_connect(_DB_PATH)) as conn:
            cur = conn.cursor()
            cur.execute('''SELECT ts, call_type, provider, model,
                              prompt_tokens, completion_tokens, total_tokens, thinking, ok,
                              cache_hit_tokens, cache_miss_tokens
                       FROM llm_usage WHERE ts >= ? AND ts <= ?''',
                        (cutoff.replace(tzinfo=None).isoformat(), now.replace(tzinfo=None).isoformat()))
            rows = cur.fetchall()
        platform, state = _platform_rows(cutoff, now)
        out['sources'] = {'direct_calls': len(rows), 'platform_calls': len(platform),
                          'platform_status': state}
        rows.extend(platform)
        rows.sort(key=lambda row: row[0], reverse=True)
    except Exception as e:
        out['enabled'] = False
        out['error'] = f'{type(e).__name__}: {str(e)[:80]}'
        return out

    def _ratio(hit: int, miss: int):
        """缓存命中率 = hit/(hit+miss);无缓存数据(分母 0)返回 None。"""
        denom = hit + miss
        return round(hit / denom, 4) if denom > 0 else None

    by_model: Dict[str, Dict[str, int]] = {}
    by_type: Dict[str, Dict[str, int]] = {}
    by_day: Dict[str, Dict[str, int]] = {}
    t = out['totals']
    for r in rows:
        ts, ctype, provider, model = r[0], r[1] or 'misc', r[2] or '', r[3] or ''
        pt, ct, tt = _as_int(r[4]), _as_int(r[5]), _as_int(r[6])
        ch, cm = _as_int(r[9]), _as_int(r[10])
        t['calls'] += 1
        if bool(r[8]):
            t['success_calls'] += 1
        else:
            t['failure_calls'] += 1
        t['prompt_tokens'] += pt
        t['completion_tokens'] += ct
        t['total_tokens'] += tt
        t['cache_hit_tokens'] += ch
        t['cache_miss_tokens'] += cm
        mk = f'{provider}:{model}' if model else provider
        for d, k in ((by_model, mk), (by_type, ctype), (by_day, str(ts)[:10])):
            b = d.setdefault(k, {'calls': 0, 'total_tokens': 0,
                                 'cache_hit_tokens': 0, 'cache_miss_tokens': 0})
            b['calls'] += 1
            b['total_tokens'] += tt
            b['cache_hit_tokens'] += ch
            b['cache_miss_tokens'] += cm

    t['cache_hit_ratio'] = _ratio(t['cache_hit_tokens'], t['cache_miss_tokens'])
    t['success_ratio'] = round(t['success_calls'] / t['calls'], 4) if t['calls'] else None

    def _finish(b: Dict[str, int]) -> Dict[str, Any]:
        b['cache_hit_ratio'] = _ratio(b['cache_hit_tokens'], b['cache_miss_tokens'])
        return b

    out['by_model'] = sorted(
        [{'model': k, **_finish(v)} for k, v in by_model.items()],
        key=lambda x: -x['total_tokens'])
    out['by_call_type'] = sorted(
        [{'call_type': k, **_finish(v)} for k, v in by_type.items()],
        key=lambda x: -x['total_tokens'])
    out['by_day'] = sorted(
        [{'day': k, **_finish(v)} for k, v in by_day.items()], key=lambda x: x['day'])
    out['recent'] = [
        {'ts': str(r[0]), 'call_type': r[1] or 'misc', 'provider': r[2] or '',
         'model': r[3] or '', 'total_tokens': _as_int(r[6]),
         'cache_hit_tokens': _as_int(r[9]), 'cache_miss_tokens': _as_int(r[10]),
         'thinking': bool(r[7]), 'ok': bool(r[8])}
        for r in rows[:50]]
    return out


if __name__ == '__main__':
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
    print('=== llm_usage 自检 ===')
    record('selftest', 'deepseek:deepseek-chat', 100, 50, 150,
           cache_hit_tokens=80, cache_miss_tokens=20)
    record('selftest', 'deepseek:deepseek-reasoner', 200, 300, 500, thinking=True,
           cache_hit_tokens=150, cache_miss_tokens=50)

    # 模拟 DeepSeek usage 对象(extra 字段走 model_extra),验证 record_from_resp 抽缓存
    class _U:
        prompt_tokens = 300
        completion_tokens = 120
        total_tokens = 420
        model_extra = {'prompt_cache_hit_tokens': 256, 'prompt_cache_miss_tokens': 44}

    class _Resp:
        usage = _U()

    record_from_resp('selftest_resp', 'deepseek:deepseek-chat', _Resp())
    import json
    print(json.dumps(summary(days=1), ensure_ascii=False, indent=2))
