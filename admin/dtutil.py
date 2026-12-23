"""时间字段的序列化兜底。

## 为什么需要它（2026-12-09 模型配置页 500）

MySQL 的 `DATETIME` 列在非严格模式下允许写入 ``0000-00-00 00:00:00``。
pymysql 用 ``convert_datetime`` 解析列值，**解析失败时不抛异常**，而是把原始
字节串原样返回 —— 于是 ORM 属性 `row.created_at` 明明声明成 `DateTime`，
实际拿到的却是 `str`：

    AttributeError: 'str' object has no attribute 'isoformat'

任何 ``xxx.isoformat()`` 都会炸成 500，而且只炸「刚好有脏行」的那一页，
看起来像随机故障。``model_configs`` 里 79 行零值日期就是这么来的
（历史导入用没带列名的 `INSERT ... SELECT`，列错位后把时间戳写成了 0）。

## 口径

| 输入 | 输出 |
|---|---|
| `datetime` / `date` | ISO8601 字符串（不带时区，与库里 UTC 口径一致） |
| `'0000-00-00 00:00:00'` | `None` —— 零值日期等于「没有时间」，不是 1970 年 |
| `'2026-12-09 05:39:07'` | `'2026-12-09T05:39:07'` |
| epoch 秒 / 毫秒 | 换算成 UTC 时间 |
| 认不出来的字符串 | `None`（宁可少一个字段，也不让整个列表接口挂掉） |

**不要**在这里补时区偏移：全库口径本来就是「naive UTC」，加上 `+08:00`
会让前端既有的格式化逻辑整体偏 8 小时。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Optional

__all__ = ["coerce_datetime", "iso_utc"]

#: 零值日期：`0000-00-00`，后面可能跟时间也可能不跟
_ZERO_DATE = re.compile(r"^0{4}-0{2}-0{2}")
#: 库里的标准形态：`YYYY-MM-DD HH:MM:SS[.ffffff]`
_SQL_LIKE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def coerce_datetime(value: Any) -> Optional[datetime]:
    """把任意时间表示收敛成 naive `datetime`；无法识别一律返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        # 带时区的折算回 UTC 再去掉 tzinfo，保持与库内 naive-UTC 口径一致
        if value.tzinfo is not None:
            try:
                return value.astimezone(timezone.utc).replace(tzinfo=None)
            except (ValueError, OSError):
                return value.replace(tzinfo=None)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e11:        # 毫秒
            ts /= 1000.0
        try:
            return datetime.utcfromtimestamp(ts)
        except (OverflowError, OSError, ValueError):
            return None

    text = str(value).strip()
    if not text or _ZERO_DATE.match(text):
        return None
    match = _SQL_LIKE.match(text)
    if match:
        try:
            return datetime(*(int(part) for part in match.groups()))
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def iso_utc(value: Any) -> Optional[str]:
    """`coerce_datetime()` 的字符串版：不可解析时返回 None 而不是抛异常。"""
    moment = coerce_datetime(value)
    return moment.isoformat() if moment is not None else None
