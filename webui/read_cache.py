"""Shared short-lived read cache and deadline pool for the HTTP routes."""

import concurrent.futures as _cf


_MEM_CACHE: dict = {}  # 进程内存兜底:key -> (expire_ts, value)。Redis 未装/不可用时避免重复抓取风暴。


def _cache_or(key, ttl, compute, keep=lambda v: v is not None):
    """短TTL 缓存包装:命中即返,否则现算;仅当 keep(结果) 为真才写缓存。
    两级:① 进程内存(L1,始终生效,跨刷新去重)② Redis(L2,跨进程共享,未装则自动跳过)。
    生产 Redis 常未装(venv 缺 redis 包)→ 旧实现等价直算,盘外重复加载每次都打外部接口卡 10s+;
    现 L1 内存兜底让同键 ttl 内秒回。用于报价/压力测试/指数等重复抓取。"""
    import time
    now = time.time()
    ent = _MEM_CACHE.get(key)
    if ent and ent[0] > now:
        return ent[1]
    # L2 Redis 命中
    try:
        from cache import cache_get
        hit = cache_get(key)
        if hit is not None:
            _MEM_CACHE[key] = (now + ttl, hit)
            return hit
    except Exception:
        pass
    val = compute()
    if keep(val):
        _MEM_CACHE[key] = (now + ttl, val)
        try:
            from cache import cache_set
            cache_set(key, val, ttl)
        except Exception:
            pass
    return val


_DEADLINE_POOL = _cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="deadline")


def _with_deadline(fn, seconds, default):
    """在共享线程池跑 fn,超 seconds 秒就放弃返回 default(被弃线程后台自然跑完,结果丢弃)。
    用于外部行情/净值抓取:弱网/盘外接口可能阻塞 10s+,页面不该被拖死。
    注意:不能用 `with ThreadPoolExecutor()`——其 __exit__ 会 shutdown(wait=True) 阻塞等线程跑完,
    使超时护栏形同虚设;故用模块级常驻池 + 仅对 future 设超时。"""
    fut = _DEADLINE_POOL.submit(fn)
    try:
        return fut.result(timeout=seconds)
    except Exception:
        return default
