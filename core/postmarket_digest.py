"""盘后非紧急通知缓冲。

盘前/盘中通知不经过本模块；盘后风险告警仍即时发送。普通盘后报告先按日期落盘，
由 22:30 盈亏任务合成一条，既避免刷屏，也保留各任务完整产物供 Agent/日志查询。
"""

import fcntl
import json
import os
import re
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import _bootstrap


_DIR = os.path.join(_bootstrap.ROOT, 'db', 'postmarket_digest')
_SHANGHAI = ZoneInfo('Asia/Shanghai')
_ORDER = {'pnl': 0, 'mx_close': 10, 'sector_rotation': 20,
          'eod_info': 30, 'strategy_scan': 40, 'strategy_evolution': 50}


def _day(day: Optional[str] = None) -> str:
    return day or datetime.now(_SHANGHAI).date().isoformat()


def _path(day: Optional[str] = None) -> str:
    return os.path.join(_DIR, f'{_day(day)}.json')


def add_section(key: str, title: str, text: str, *, max_chars: int = 1200,
                day: Optional[str] = None, reason: str = '') -> None:
    """新增/覆盖一个盘后栏目。相同 key 重跑时覆盖，避免重复推送。"""
    body = str(text or '').strip()
    if not body:
        return
    # Keep the original intact. Mobile budgets belong to the renderer, not the
    # source archive; cutting here also used to sever numbered citations.
    day = _day(day)
    os.makedirs(_DIR, exist_ok=True)
    # Jobs run in separate processes. Lock a stable file across the full
    # read/modify/replace sequence; readers can use the atomic final path.
    with open(os.path.join(_DIR, '.write.lock'), 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = _path(day)
        payload: Dict = {'day': day, 'sections': {}}
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                payload.update(json.load(fh))
        except FileNotFoundError:
            pass
        payload['sections'][str(key)] = {
            'title': str(title or key), 'text': body,
            'updated_at': datetime.now(_SHANGHAI).isoformat(),
            **({'reason': reason} if reason else {}),
        }
        tmp = path + '.locked.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def load_sections(day: Optional[str] = None) -> List[Dict[str, str]]:
    try:
        with open(_path(day), 'r', encoding='utf-8') as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = payload.get('sections') if isinstance(payload, dict) else None
    if not isinstance(rows, dict):
        return []
    return [dict(value, key=key) for key, value in rows.items()
            if isinstance(value, dict) and value.get('text')]


def format_digest(day: Optional[str] = None) -> str:
    return _render_original(_ordered_sections(day))


def _ordered_sections(day):
    return sorted(load_sections(day), key=lambda row: (_ORDER.get(row['key'], 100),
                                                       row.get('updated_at') or ''))


def _render_original(sections):
    return '\n\n'.join(
        f"━━ {row.get('title') or row['key']} ━━\n{row['text'].strip()}"
        for row in sections
    )


def format_notification_digest(day: Optional[str] = None) -> str:
    day = _day(day)
    return _render_notification(day, _ordered_sections(day))


def render_digest(day: Optional[str] = None) -> tuple[str, str]:
    """Return the mobile text and full original from the same saved revision."""
    day = _day(day)
    sections = _ordered_sections(day)
    return _render_notification(day, sections), _render_original(sections)


def _render_notification(day, sections):
    from notify.stock_report import report, text
    from notify.report_details import history_reference
    if not sections:
        return ''
    rendered = []
    for section in sections:
        key = section['key']
        lines = [line.strip() for line in section['text'].splitlines() if line.strip()]
        if key == 'pnl':
            summary = [text(line, 80) for line in lines[:3]]
        elif key == 'mx_close':
            # Numbered model citations are not verified source URLs. Retain the
            # raw research in the archive without promoting its units/actions.
            unavailable = ('model_unavailable' in section.get('reason', '').split(',')
                           or '妙想暂不可用。' in lines)
            summary = (['妙想模型暂不可用，存档保留当日事实摘要。'] if unavailable else
                       ['模型复盘已生成，来源和指标口径待核验；原稿仅供研究，持仓动作以同日尾盘复核为准。'])
        elif key == 'strategy_scan':
            summary = [text(line, 95) for line in lines if line.startswith(('股票池:', '1.'))][:2]
        elif key == 'sector_rotation':
            summary = [text(line, 95) for line in lines if '看多:' in line or '看空:' in line][:2]
        elif key == 'strategy_evolution':
            score = next((line for line in lines if re.search(r'触发\d+/\d+只', line)), '')
            pool = re.search(r'触发\d+/(\d+)只', score)
            progress = next((match for line in lines
                             if (match := re.match(r'已完成\s+(\d+/\d+)\s+只', line))), None)
            if progress:
                summary = [f'本轮完成 {progress[1]} 只，策略评分暂未更新。']
            else:
                summary = [f'历史回测样本池{pool.group(1)}只；非全市场实盘收益。' if pool else '历史样本评估，非实盘收益。',
                           text(score, 95)]
        else:
            useful = [line for line in lines if not line.startswith(('━━', '【', '📢', '📑', '===', '#'))]
            summary = [text(line, 100) for line in useful[:2]]
        rendered.append((text(section['title'], 18),
                         [text(line, 70) for line in summary if line][:3 if key == 'pnl' else 2]
                         or ['本轮无可核验摘要，详见完整报告。']))
    return report('盘后汇总', _day(day), rendered[:6], [history_reference()])
