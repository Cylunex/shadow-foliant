"""Shared short-lived read cache and deadline pool for the HTTP routes."""

from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from threading import Lock
from time import monotonic


# 快照版本、股票代码等会产生大量一次性键。只保留最近使用的条目。
_MAX_ENTRIES = 512
_MEM_CACHE: dict = {}  # key -> (expires_at, value)
# 最长的路由计算预算为 90 秒，另留 Redis 连接时间。
_READ_TIMEOUT = 100
_INFLIGHT: dict[str, tuple[float, Future]] = {}
_ACTIVE_KEYS = ContextVar("active_read_keys", default=())
_LOCK = Lock()
_NEXT_PRUNE = 0.0


def _remember(key, entry, expires_at, value):
    global _NEXT_PRUNE
    with _LOCK:
        now = monotonic()
        if _INFLIGHT.get(key) is not entry or expires_at <= now:
            return False
        if now >= _NEXT_PRUNE:
            _NEXT_PRUNE = now + 60
            expired = [k for k, (expiry, _) in _MEM_CACHE.items() if expiry <= now]
            for k in expired:
                del _MEM_CACHE[k]
        if len(_MEM_CACHE) >= _MAX_ENTRIES:
            del _MEM_CACHE[next(iter(_MEM_CACHE))]
        _MEM_CACHE[key] = (expires_at, value)
        return True


def _load(key, entry, expires_at, ttl, compute, keep):
    try:
        from cache import cache_get
        hit = cache_get(key)
        if hit is not None:
            _remember(key, entry, expires_at, hit)
            return hit
    except Exception:
        pass
    value = compute()
    if keep(value) and _remember(key, entry, expires_at, value):
        try:
            from cache import cache_set
            cache_set(key, value, ttl)
        except Exception:
            pass
    return value


def _cache_or(key, ttl, compute, keep=lambda v: v is not None):
    """先读进程缓存，再读 Redis。同键并发未命中共享一次读取，失败后允许重试。"""
    active = _ACTIVE_KEYS.get()
    if key in active:
        raise RuntimeError("recursive read cache lookup")
    with _LOCK:
        now = monotonic()
        entry = _MEM_CACHE.pop(key, None)
        if entry and entry[0] > now:
            _MEM_CACHE[key] = entry
            return entry[1]
        # 首次调用若卡在外部源，过期后允许其他请求接管，禁止迟到的结果覆盖新值。
        pending = _INFLIGHT.get(key)
        leader = pending is None or now >= pending[0]
        if leader:
            pending = _INFLIGHT[key] = (now + _READ_TIMEOUT, Future())
        deadline, future = pending

    # Redis、行情源和等待均在锁外，不阻塞其他键或嵌套读取。
    if not leader:
        return future.result(timeout=max(0, deadline - monotonic()))
    token = _ACTIVE_KEYS.set((*active, key))
    try:
        value = _load(key, pending, now + ttl, ttl, compute, keep)
        future.set_result(value)
        return value
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        _ACTIVE_KEYS.reset(token)
        with _LOCK:
            if _INFLIGHT.get(key) is pending:
                del _INFLIGHT[key]


_DEADLINE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="deadline")


def _with_deadline(fn, seconds, default):
    """超时取消仍在排队的任务。已开始的调用在共享线程池中自行结束。"""
    # 让池内计算也能识别同一调用链中已在读取的键。
    fut = _DEADLINE_POOL.submit(copy_context().run, fn)
    try:
        return fut.result(timeout=seconds)
    except Exception:
        fut.cancel()
        return default
