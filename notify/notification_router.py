"""
通知路由层 — 借鉴 daily_stock_analysis/notification_routing.py 设计

特性：
  1. 多目的地：单条消息可同时发到多个渠道
  2. 分类路由：按 category（alert / report / system_error / daily_summary）
     路由到不同目的地，支持降噪和优先级
  3. 新增渠道：企业微信 / Telegram / Discord / Slack / Pushover / Ntfy
     已有邮件 + 钉钉 + 飞书沿用 NotificationService

环境变量配置（在 .env 中）：
  WECHAT_WORK_WEBHOOK   企业微信群机器人 Webhook
  TELEGRAM_BOT_TOKEN    Telegram Bot Token
  TELEGRAM_CHAT_ID      Telegram 接收对话 ID
  DISCORD_WEBHOOK_URL   Discord 频道 Webhook
  SLACK_WEBHOOK_URL     Slack Incoming Webhook

  NOTIFICATION_ROUTE_<CATEGORY>  逗号分隔的渠道列表（默认所有可用）
  例: NOTIFICATION_ROUTE_ALERT=dingtalk,telegram
       NOTIFICATION_ROUTE_REPORT=email,wechat_work
"""

import os
import json
import logging
import inspect
from contextvars import ContextVar
import hashlib
import requests
import re
from datetime import datetime
from time import perf_counter
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

try:
    from .plain_language import compact_notification
except ImportError:  # 兼容 notify 目录被直接加入 sys.path 的生产启动方式
    from plain_language import compact_notification

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

log = logging.getLogger(__name__)

try:
    from .archive_gateway import archive_action, ArchiveConflict, IN_ROUTER_DELIVERY, qq_bridge_url, qq_request_id
    from .delivery_policy import routine_delivery_allowed
except ImportError:
    from archive_gateway import archive_action, ArchiveConflict, IN_ROUTER_DELIVERY, qq_bridge_url, qq_request_id
    from delivery_policy import routine_delivery_allowed


_GATEWAY_REQUEST_ID = ContextVar("gateway_request_id", default=None)


class DeliveryResults(dict):
    """Existing channel-result mapping with separate archive diagnostics."""

    def __init__(self):
        super().__init__()
        self.archive_status = "unrecorded"
        self.message_id = None
        self.archive_outcomes = {}
        self.delivery_outcomes = {}
        self.policy_status = None


def report_delivery_issue(results):
    """Require channel acceptance, including a receipt from an earlier attempt."""
    if not results:
        return "notification_unconfirmed"
    prior = getattr(results, "delivery_outcomes", {})
    accepted = sum(ok or prior.get(channel) == "accepted" for channel, (ok, _) in results.items())
    if accepted == len(results):
        return None
    return "notification_partial" if accepted else "notification_unconfirmed"


def _certified_critical_event(source: str, key: str | None,
                              event: dict | None) -> bool:
    """Only the common intraday decision engine may open the investment gate."""
    if source != "jobs.intraday_decision_monitor" or not isinstance(event, dict):
        return False
    symbol = str(event.get("symbol") or "")
    epoch = str(event.get("epoch") or "")
    episode = event.get("episode")
    return (event.get("policy_version") == "critical-only-action-required-v1"
            and event.get("level") == "critical"
            and event.get("trigger_type") == "hard_risk_stop"
            and event.get("final_action") == "sell"
            and bool(re.fullmatch(r"\d{6}", symbol))
            and bool(re.fullmatch(r"[0-9a-f]{12}", epoch))
            and isinstance(episode, int) and episode > 0
            and key == f"critical-stop:{symbol}:{epoch}:sell:{episode}")


def _certified_scheduled_report(category: str, source: str, key: str | None,
                                channels: Optional[List[str]], fallback: str | None,
                                externally_deduplicated: bool,
                                critical_event: dict | None) -> bool:
    """Permit only the slot-ledger-backed QQ report through the quiet policy."""
    return (category == "report"
            and source == "scripts.foliant_scheduled_snapshot"
            and bool(re.fullmatch(
                r"scheduled-qq:\d{4}-\d{2}-\d{2}T(?:10:15|11:25|14:35|20:45)\+08:00(?::[0-9a-f]{16}:[1-9][0-9]?)?",
                key or ""))
            and channels == ["qq"] and fallback is None
            and externally_deduplicated and critical_event is None)


def _certified_market_event(category: str, source: str, key: str | None,
                            event: dict | None) -> bool:
    if (category != "market_risk" or source != "jobs.intraday_decision_monitor"
            or not isinstance(event, dict)):
        return False
    from application.market_risk_notice import VERSION
    day = str(event.get("trade_date") or "")
    episode = event.get("episode")
    return (event.get("policy_version") == VERSION
            and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", day))
            and type(episode) is int and episode > 0
            and event.get("level") in {1, 2}
            and isinstance(event.get("indices"), dict)
            and key == f"market-risk:{day}:{episode}")


def _submitted_body(channel: str, title: str, content: str) -> str:
    from notify.stock_report import is_report
    if channel == "dingtalk" and is_report(content):
        return content
    if channel == "wechat_work":
        return f"## {title}\n\n{content}"
    if channel in {"telegram", "slack"}:
        return f"*{title}*\n\n{content}"
    if channel == "dingtalk":
        return f"# {title}\n\n{content}"
    return content


def _qq_archive_summary(content: str) -> str:
    """Keep long weekly material in encrypted archive; QQ gets a bounded index."""
    from notify.weekly_report import archive_summary
    return archive_summary(content)


def _receipt(ok: bool, message: str) -> dict:
    # Sender text may contain webhook URLs, tokens, addresses, or response bodies.
    match = re.fullmatch(r"HTTP ([1-5][0-9]{2})(?: app:rejected)?", message or "")
    if not ok and match and match.group(1) == "504":
        # A bridge deadline does not prove that the provider rejected the send.
        return {"status": "unknown", "http_status": 504, "provider_code": None,
                "error_code": "http_timeout_unknown"}
    if not ok and (message in {"unknown channel", "webhook 未启用", "feishu 未启用",
                               "当前 webhook_type 不是 dingtalk", "EMAIL_ENABLED 未开",
                               "NotificationService 无 send_email"} or "未配置" in (message or "")):
        return {"status": "failed", "http_status": None, "provider_code": None,
                "error_code": "channel_unavailable"}
    rejected = bool(match) or message == "provider_rejected"
    return {"status": "accepted" if ok else "failed" if rejected else "unknown",
            "http_status": int(match.group(1)) if match else None,
            "provider_code": "accepted" if ok else "rejected" if rejected else None,
            "error_code": "http_rejected" if match and not ok else
                          "provider_rejected" if rejected and not ok else
                          "transport_unknown" if not ok else None}


# =============================================================================
# 新增渠道实现
# =============================================================================

def _send_wechat_work(title: str, content: str) -> Tuple[bool, str]:
    """企业微信群机器人"""
    url = os.getenv('WECHAT_WORK_WEBHOOK', '').strip()
    if not url:
        return False, 'WECHAT_WORK_WEBHOOK 未配置'
    payload = {
        'msgtype': 'markdown',
        'markdown': {'content': f'## {title}\n\n{content}'},
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200:
            return False, f'HTTP {r.status_code}'
        ret = r.json()
        if ret.get('errcode') == 0:
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code} app:rejected'
    except Exception:
        return False, 'request_error'


def _send_telegram(title: str, content: str) -> Tuple[bool, str]:
    """Telegram Bot"""
    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    chat_id = os.getenv('TELEGRAM_CHAT_ID', '').strip()
    if not token or not chat_id:
        return False, 'TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 未配置'
    url = f'https://api.telegram.org/bot{token}/sendMessage'
    payload = {
        'chat_id': chat_id,
        'text': f'*{title}*\n\n{content}',
        'parse_mode': 'Markdown',
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200:
            return False, f'HTTP {r.status_code}'
        ret = r.json()
        if ret.get('ok'):
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code} app:rejected'
    except Exception:
        return False, 'request_error'


def _send_discord(title: str, content: str) -> Tuple[bool, str]:
    """Discord Webhook"""
    url = os.getenv('DISCORD_WEBHOOK_URL', '').strip()
    if not url:
        return False, 'DISCORD_WEBHOOK_URL 未配置'
    payload = {
        'embeds': [{
            'title': title,
            'description': content,
            # 通用通知卡片使用中性蓝；市场方向由正文中的 A 股红涨绿跌表达。
            'color': 0x4F7CFF,
            'timestamp': datetime.utcnow().isoformat(),
        }]
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code in (200, 204):
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code}'
    except Exception:
        return False, 'request_error'


def _send_slack(title: str, content: str) -> Tuple[bool, str]:
    """Slack Incoming Webhook"""
    url = os.getenv('SLACK_WEBHOOK_URL', '').strip()
    if not url:
        return False, 'SLACK_WEBHOOK_URL 未配置'
    payload = {
        'text': f'*{title}*',
        'attachments': [{'text': content, 'color': '#4F7CFF'}],
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code in (200, 204):
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code}'
    except Exception:
        return False, 'request_error'


def _send_dingtalk_via_legacy(title: str, content: str) -> Tuple[bool, str]:
    """复用现有 NotificationService 的钉钉/飞书发送（避免重写）"""
    try:
        from notification_service import NotificationService
        ns = NotificationService()
        cfg = ns.config
        if not cfg.get('webhook_enabled'):
            return False, 'webhook 未启用'
        if cfg.get('webhook_type') != 'dingtalk':
            return False, '当前 webhook_type 不是 dingtalk'
        url = cfg.get('webhook_url', '').strip()
        if not url:
            return False, 'WEBHOOK_URL 未配置'
        keyword = cfg.get('webhook_keyword', '')
        safe_title = f'{keyword} {title}' if keyword else title
        payload = {
            'msgtype': 'markdown',
            'markdown': {'title': safe_title, 'text': _submitted_body('dingtalk', title, content)},
        }
        bridge = qq_bridge_url(url)
        r = requests.post(url, json=payload, timeout=30 if bridge else 10)
        if bridge:
            _GATEWAY_REQUEST_ID.set(qq_request_id(r))
        if r.status_code != 200:
            return False, f'HTTP {r.status_code}'
        ret = r.json()
        if ret.get('errcode') == 0 or ret.get('ok') == True:
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code} app:rejected'
    except Exception:
        return False, 'request_error'


def _send_feishu_via_legacy(title: str, content: str) -> Tuple[bool, str]:
    """飞书机器人 — 复用现有配置"""
    try:
        from notification_service import NotificationService
        ns = NotificationService()
        cfg = ns.config
        if not cfg.get('webhook_enabled') or cfg.get('webhook_type') != 'feishu':
            return False, 'feishu 未启用'
        url = cfg.get('webhook_url', '').strip()
        if not url:
            return False, 'WEBHOOK_URL 未配置'
        payload = {
            'msg_type': 'interactive',
            'card': {
                'header': {'title': {'tag': 'plain_text', 'content': title}},
                'elements': [{'tag': 'markdown', 'content': content}],
            }
        }
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code != 200:
            return False, f'HTTP {r.status_code}'
        ret = r.json()
        if ret.get('StatusCode') == 0 or ret.get('code') == 0:
            return True, f'HTTP {r.status_code}'
        return False, f'HTTP {r.status_code} app:rejected'
    except Exception:
        return False, 'request_error'


def _send_email_via_legacy(title: str, content: str) -> Tuple[bool, str]:
    """邮件 — 用通用 send_email(subject,content)。不复用股票监测专用接口(那个要 name/symbol 会 KeyError)。"""
    try:
        from notification_service import NotificationService
        ns = NotificationService()
        if not ns.config.get('email_enabled'):
            return False, 'EMAIL_ENABLED 未开'
        if not (ns.config.get('email_password') or '').strip():
            return False, 'EMAIL_PASSWORD 未配置(QQ邮箱需填授权码)'
        if hasattr(ns, 'send_email'):
            ok = ns.send_email(title, content)
            return (bool(ok), 'ok' if ok else 'send failed')
        return False, 'NotificationService 无 send_email'
    except Exception:
        return False, 'send_failed'


def _send_qq(title: str, content: str) -> Tuple[bool, str]:
    """QQ 机器人 Webhook"""
    url = os.getenv('QQ_WEBHOOK_URL', '').strip()
    if not url:
        return False, 'QQ_WEBHOOK_URL 未配置'
    payload = {
        'msgtype': 'markdown',
        'markdown': {'title': title, 'text': content},
    }
    try:
        # The local bridge allows 25 seconds for CLI startup plus the actual
        # provider receipt. The caller must outlive that budget.
        r = requests.post(url, json=payload, timeout=30)
        if qq_bridge_url(url):
            _GATEWAY_REQUEST_ID.set(qq_request_id(r))
        if r.status_code in (200, 204):
            return True, f'HTTP {r.status_code}'
        # A response body may echo private content or infrastructure details.
        return False, f'HTTP {r.status_code}'
    except Exception:
        return False, 'request_error'


# =============================================================================
# 渠道注册表
# =============================================================================

CHANNELS = {
    'email':       _send_email_via_legacy,
    'dingtalk':    _send_dingtalk_via_legacy,
    'feishu':      _send_feishu_via_legacy,
    'wechat_work': _send_wechat_work,
    'telegram':    _send_telegram,
    'discord':     _send_discord,
    'slack':       _send_slack,
    'qq':          _send_qq,
}


def list_available_channels() -> List[str]:
    """返回当前环境配置已就绪的渠道（环境变量已填）"""
    avail = []
    for name in CHANNELS:
        if name == 'email' and os.getenv('EMAIL_ENABLED', '').lower() == 'true':
            avail.append(name)
        elif name == 'dingtalk' and os.getenv('WEBHOOK_TYPE', '').lower() == 'dingtalk' \
                and os.getenv('WEBHOOK_ENABLED', '').lower() == 'true':
            avail.append(name)
        elif name == 'feishu' and os.getenv('WEBHOOK_TYPE', '').lower() == 'feishu' \
                and os.getenv('WEBHOOK_ENABLED', '').lower() == 'true':
            avail.append(name)
        elif name == 'wechat_work' and os.getenv('WECHAT_WORK_WEBHOOK'):
            avail.append(name)
        elif name == 'telegram' and os.getenv('TELEGRAM_BOT_TOKEN') and os.getenv('TELEGRAM_CHAT_ID'):
            avail.append(name)
        elif name == 'discord' and os.getenv('DISCORD_WEBHOOK_URL'):
            avail.append(name)
        elif name == 'slack' and os.getenv('SLACK_WEBHOOK_URL'):
            avail.append(name)
        elif name == 'qq' and os.getenv('QQ_WEBHOOK_URL'):
            avail.append(name)
    return avail


# =============================================================================
# 路由配置(2026-06-12 重构:webhook 与邮件分离,默认 webhook,邮件只发存档类)
# =============================================================================

CATEGORIES = ['alert', 'report', 'archive', 'system_error', 'daily_summary']

# 内置默认路由 — 全部默认走 QQ webhook;只有 archive(长文存档:周报/AI评估等)走 邮件+QQ。
# 每个类别可用 env NOTIFICATION_ROUTE_<CATEGORY> 覆盖。
DEFAULT_ROUTES: Dict[str, List[str]] = {
    'alert':         ['qq'],            # 即时告警(监控触发/任务失败/风险预警)
    'report':        ['qq'],            # 日常报告(晨报/早盘/尾盘/选股/进化日报)
    'archive':       ['email', 'qq'],   # 长文存档(周报/AI评估周报等,需要留档检索的)
    'system_error':  ['qq'],
    'daily_summary': ['qq'],
}


def _parse_channels(raw: str) -> List[str]:
    """逗号分隔字符串 → 已注册渠道列表(过滤未知)。"""
    return [c.strip() for c in raw.split(',') if c.strip() in CHANNELS]


def _get_routes_for(category: str, title: str = '') -> List[str]:
    """获取某类别的目的渠道列表。优先级(高 → 低):
      1. title 关键字路由 NOTIFICATION_ROUTE_<CAT>__KW_<词>=ch1,ch2 (title 含"词"则用)
      2. 整 category 覆盖 NOTIFICATION_ROUTE_<CAT>=ch1,ch2
      3. 内置默认 DEFAULT_ROUTES[category]
      4. ['qq'] 兜底

    关键字路由示例(2026-06-22): 大部分通知只 QQ, 特定几个标题额外发邮件:
      NOTIFICATION_ROUTE_REPORT=dingtalk                    # 默认 report 只 QQ
      NOTIFICATION_ROUTE_REPORT__KW_选股=email,dingtalk      # title 含"选股"额外发邮件
      NOTIFICATION_ROUTE_REPORT__KW_进化=email,dingtalk      # 含"进化"也发邮件
    一条消息匹配多个关键字时, 取**字典序第一个命中**的 env(行为可预测)。
    """
    cat_upper = category.upper()

    # 1) title 关键字路由
    if title:
        prefix = f'NOTIFICATION_ROUTE_{cat_upper}__KW_'
        matched = []
        for env_name, env_val in os.environ.items():
            if not env_name.startswith(prefix):
                continue
            keyword = env_name[len(prefix):]
            if keyword and keyword in title:
                channels = _parse_channels(env_val)
                if channels:
                    matched.append((env_name, channels))
        if matched:
            matched.sort(key=lambda x: x[0])
            return matched[0][1]

    # 2) 整 category 覆盖
    raw = os.getenv(f'NOTIFICATION_ROUTE_{cat_upper}', '').strip()
    if raw:
        return _parse_channels(raw)

    # 3) 内置默认
    routes = DEFAULT_ROUTES.get(category)
    if routes:
        avail = set(list_available_channels())
        ready = [c for c in routes if c in avail]
        return ready or list(routes)

    # 4) 兜底
    return ['qq']


def send(category: str, title: str, content: str,
         only_channels: Optional[List[str]] = None,
         fallback: Optional[str] = None, *, source: Optional[str] = None,
         source_run_id: Optional[str] = None, idempotency_key: Optional[str] = None,
         business_as_of: Optional[str] = None, original_body: Optional[str] = None,
         planned_at: Optional[str] = None, sensitivity: str = "private",
         compact: bool = True, externally_deduplicated: bool = False,
         critical_event: Optional[dict] = None,
         market_event: Optional[dict] = None) -> Dict[str, Tuple[bool, str]]:
    """统一发送入口(所有业务推送都应走这里,不要在业务代码里直连 webhook)

    Args:
        category: alert / report / archive / system_error / daily_summary
        title: 消息标题
        content: 消息内容（支持 markdown）
        only_channels: 强制使用某些渠道（覆盖路由配置）
        fallback: 主渠道全部失败时的兜底渠道。⚠️ 2026-06-18 默认从 'email' 改为 None:
                  之前 QQ 偶发失败会自动补发邮件, 用户看到"QQ+邮件都收到"误以为双推。
                  现在严格按路由配置, 要兜底显式传 fallback='email'。

    Returns:
        {channel_name: (ok, message)} 每个渠道的发送结果
    """
    if source is None:
        frame = inspect.currentframe()
        try:
            source = str(frame.f_back.f_globals.get("__name__", "unknown")) if frame and frame.f_back else "unknown"
        finally:
            del frame
    # Ordinary task reports do not need a critical monitor event. Monitoring
    # and the protected scheduled CLI retain their existing certification.
    if (category != "test"
            and not (routine_delivery_allowed(category, source, idempotency_key)
                     and critical_event is None and market_event is None)
            and not _certified_scheduled_report(
                category, source, idempotency_key, only_channels, fallback,
                externally_deduplicated, critical_event)
            and not _certified_critical_event(source, idempotency_key,
                                              critical_event)
            and not _certified_market_event(category, source, idempotency_key,
                                            market_event)):
        silent = DeliveryResults()
        silent.policy_status = "silent_critical_only"
        return silent
    targets = only_channels or _get_routes_for(category, title)
    if critical_event or market_event:
        # Critical investment events have one stable destination. A changed
        # route configuration must not create a second channel attempt.
        targets = ["qq"]
        fallback = None
    retry_of = (critical_event or {}).get("retry_of")
    if retry_of:
        if not _certified_critical_event(source, idempotency_key, critical_event):
            raise ValueError("invalid_critical_retry")
        idempotency_key += ":retry1"
    source_run_id = source_run_id or os.getenv("FOLIANT_TASK_RUN_ID") or None
    # 即时消息统一去掉装饰和专业术语，并限制手机端长度；archive 长文保持完整。
    delivery_content = compact_notification(category, content) if compact else content
    if category == "alert" and not idempotency_key:
        # Independent schedulers may raise the same event at once. Use the
        # submitted event text rather than caller path/run ID as its identity;
        # changed quote, reason or decision remains a separate event.
        event_text = f"{title}\n{original_body if original_body is not None else content}"
        digest = hashlib.sha256(event_text.encode("utf-8")).hexdigest()
        day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        idempotency_key = f"alert-event:{day}:{digest}"
        source = "notification_event"
    results = DeliveryResults()
    message_id = uuid4().hex

    def attempt(ch: str, *, fallback_from: Optional[str] = None) -> None:
        sender = CHANNELS.get(ch)
        if sender is None:
            results[ch] = (False, 'unknown channel')
            return
        delivery_id = None
        archive_ready = False
        target_label = None
        if ch == "dingtalk":
            from notification_service import NotificationService
            if qq_bridge_url(NotificationService().config.get("webhook_url") or ""):
                target_label = "qq"
        channel_content = (_qq_archive_summary(delivery_content)
                           if category == "archive" and (target_label or ch) == "qq" else delivery_content)
        try:
            prepared = archive_action("prepare", {
                "message_id": message_id, "source": source,
                "source_run_id": source_run_id, "category": category,
                "title": title, "original_body": original_body if original_body is not None else content,
                "channel": ch, "final_body": _submitted_body(ch, title, channel_content),
                "idempotency_key": idempotency_key, "business_as_of": business_as_of,
                "sensitivity": sensitivity, "planned_at": planned_at,
                "fallback_from": fallback_from, "retry_of": retry_of,
                **({"target_label": target_label} if target_label else {}),
            })
            results.message_id = prepared["message_id"]
            if not prepared["should_send"]:
                results[ch] = (False, "archive_suppressed")
                results.archive_outcomes[ch] = "suppressed"
                results.delivery_outcomes[ch] = prepared.get("status", "unknown")
                return
            delivery_id = prepared["delivery_id"]
            archive_ready = bool(archive_action("start", {"delivery_id": delivery_id})["started"])
            if not archive_ready:
                results[ch] = (False, "archive_start_suppressed")
                results.archive_outcomes[ch] = "unknown"
                return
        except ArchiveConflict:
            results[ch] = (False, "archive_identity_conflict")
            results.archive_outcomes[ch] = "suppressed"
            return
        except Exception:
            # Alerts and externally serialized reports may continue with a visible
            # archive gap. Other idempotent calls stop when the outcome is unknown.
            if critical_event or market_event:
                results[ch] = (False, "archive_unavailable")
                results.archive_outcomes[ch] = "unknown"
                return
            if (idempotency_key and category != "alert"
                    and (not externally_deduplicated or
                         source == "scripts.foliant_scheduled_snapshot")):
                results[ch] = (False, "archive_unavailable")
                results.archive_outcomes[ch] = "unknown"
                return
            results.archive_outcomes[ch] = "unrecorded"
            log.warning("message archive unavailable before %s delivery; source=%s", ch, source)
        started = perf_counter()
        request_token = _GATEWAY_REQUEST_ID.set(None)
        try:
            token = IN_ROUTER_DELIVERY.set(True)
            try:
                results[ch] = sender(title, channel_content)
            finally:
                IN_ROUTER_DELIVERY.reset(token)
        except Exception:
            results[ch] = (False, "sender_exception")
        finally:
            request_id = _GATEWAY_REQUEST_ID.get()
            _GATEWAY_REQUEST_ID.reset(request_token)
        receipt = _receipt(*results[ch])
        results.delivery_outcomes[ch] = receipt["status"]
        if (target_label or ch) == "qq":
            print(f'[notify.qq] message_id={results.message_id or message_id} '
                  f'gateway_request_id={request_id or "-"} status={receipt["status"]} '
                  f'http={receipt["http_status"] or "-"} reason={receipt["error_code"] or "-"} '
                  f'elapsed_ms={round((perf_counter() - started) * 1000)}', flush=True)
        if archive_ready and delivery_id:
            try:
                if request_id:
                    receipt["gateway_request_id"] = request_id
                recorded = archive_action("finish", {"delivery_id": delivery_id, **receipt})["recorded"]
                results.archive_outcomes[ch] = "recorded" if recorded else "unknown"
            except Exception:
                results.archive_outcomes[ch] = "unknown"
                log.warning("message archive finish unavailable; source=%s channel=%s", source, ch)

    targets = list(dict.fromkeys(targets))
    for ch in targets:
        attempt(ch)

    # 兜底:主渠道全军覆没 → 尝试 fallback。默认 None(不兜底, 保持路由约定)。
    if (fallback and fallback in CHANNELS and fallback not in results
            and results and all(_receipt(ok, message)["status"] == "failed"
                                for ok, message in results.values())):
        attempt(fallback, fallback_from=','.join(targets))

    outcomes = set(results.archive_outcomes.values())
    results.archive_status = (
        "suppressed" if "suppressed" in outcomes else
        "recorded" if outcomes == {"recorded"} else
        "partial" if "recorded" in outcomes else
        "unknown" if "unknown" in outcomes else "unrecorded")

    # 审计日志:让"实际发到哪些渠道 / 哪些成功"可观察(否则无法验证路由配置生效)
    audit = ' '.join(f'{ch}={results.delivery_outcomes.get(ch, message)}'
                     for ch, (_, message) in results.items())
    print(f'[notify] {category} id={results.message_id or message_id} → {audit}', flush=True)
    return results


# =============================================================================
# 命令行自检
# =============================================================================

if __name__ == '__main__':
    print('=== Notification Router 自检 ===')
    print('可用渠道:', list_available_channels())
    print()
    print('默认路由 (category 级):')
    for cat in CATEGORIES:
        print(f'  {cat:14s} -> {_get_routes_for(cat)}')
    # title 关键字路由
    kw_envs = [k for k in os.environ if '__KW_' in k and k.startswith('NOTIFICATION_ROUTE_')]
    if kw_envs:
        print('\n关键字路由 (title 命中关键字时优先):')
        for k in sorted(kw_envs):
            print(f'  {k}={os.environ[k]}')
    else:
        print('\n关键字路由: (未配置)')
    print('\nChannels 注册表:', list(CHANNELS.keys()))
    print('\n实际路由演示(假定 category=report):')
    for title in ['🎯 综合选股 TOP 15', '💰 今日盈亏 +1234', '📊 尾盘持仓分析',
                  '🌙 妙想收盘复盘', '🧬 策略进化日报', '基金止盈提醒']:
        print(f'  "{title}" -> {_get_routes_for("report", title)}')
