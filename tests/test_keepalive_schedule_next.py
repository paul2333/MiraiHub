"""保活跑完之后，下一轮不能排回同一晚。

`_next_keepalive_at()` 给计划时刻加了 ±28 分钟的随机抖动。抖动是双向的：
22:00:04 刚跑完一次，正抖动会把「今天 22:19:47」算成下一个时刻，
于是同一晚再跑一轮全池换票 —— 实际间隔 19 分钟，不是 24 小时。
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta

import pytest

from admin import scheduler as sch
from admin.config import settings


def _keepalive_hour() -> int:
    hours = sorted({h for h in settings.KEEPALIVE_HOURS if 0 <= h <= 23})
    return hours[0] if hours else 22


def _now_just_after_plan() -> tuple[datetime, int, object]:
    """计划时刻过后 4 秒（UTC naive）与当时的本地小时差。"""
    tz = sch._tz_offset()
    hour = _keepalive_hour()
    now_local = datetime(2026, 12, 4, hour, 0, 4)
    return now_local - tz, hour, tz


def test_jitter_alone_can_land_back_on_the_same_night(monkeypatch):
    """先钉住旧行为：只靠抖动，下一轮会回到今晚。这是本修复的动机。"""
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: high)   # 正上限抖动
    nxt = sch._next_keepalive_at(now)
    assert nxt > now
    assert (nxt + tz).date() == (now + tz).date()


def test_next_run_after_a_finished_keepalive_is_tomorrow(monkeypatch):
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    nxt = sch._next_keepalive_at(now, skip_today=True)
    assert nxt > now
    assert (nxt + tz).date() > (now + tz).date()
    # 间隔应接近一整天，而不是十几分钟
    assert (nxt - now).total_seconds() > 23 * 3600


def test_negative_jitter_still_moves_to_tomorrow(monkeypatch):
    """负抖动时旧实现本来就落到明天；新参数不能把它算反。"""
    now, _hour, tz = _now_just_after_plan()
    monkeypatch.setattr(random, "uniform", lambda low, high: low)    # 负上限抖动
    nxt = sch._next_keepalive_at(now, skip_today=True)
    assert (nxt + tz).date() > (now + tz).date()


def test_plan_not_due_yet_keeps_todays_slot(monkeypatch):
    """还没到今天的计划时刻时，仍然必须是今天（不能一口气推到明天）。"""
    tz = sch._tz_offset()
    hour = _keepalive_hour()
    if hour < 3:
        pytest.skip("保活小时过早，这个时间点构造不出「还没到今天计划」的同日样本")
    now_local = datetime(2026, 12, 4, hour, 0, 0) - timedelta(hours=2)
    now = now_local - tz
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    nxt = sch._next_keepalive_at(now)
    assert (nxt + tz).date() == now_local.date()


# ---------------------------------------------------------------------------
# #190：默认间隔 4 小时，且「界面上改的间隔」必须真的决定调度
#
# 旧实现：`preset` 模式下 next_run_at() 对保活直接 return _next_keepalive_at()
# （每天一个本地整点），interval_minutes 完全不参与计算 —— 把 1440 改成 120
# 看不出任何区别。而观测到的上游吊销窗口只有 5~6 小时，一天一次的空档太长。
# ---------------------------------------------------------------------------


@pytest.fixture()
def schedules():
    """干净的任务表 + 一个会话。其它用例留下的 schedule 会造成串味。"""
    from admin.db import SessionLocal, init_db
    from admin.models import Schedule

    init_db()
    session = SessionLocal()
    session.query(Schedule).delete()
    session.commit()
    try:
        yield session
    finally:
        session.query(Schedule).delete()
        session.commit()
        session.close()


def _keepalive_row(session):
    from admin.models import Schedule

    return session.query(Schedule).filter(Schedule.task == "keepalive_tokens").one()


def test_default_keepalive_is_four_hour_interval(schedules):
    """新装：interval 模式 + 240 分钟，界面显示与实际节奏一致。"""
    from admin.schedule_timing import display_name, timing_of

    sch.ensure_keepalive_schedule(schedules)
    row = _keepalive_row(schedules)
    assert row.interval_minutes == 240
    assert timing_of(row).mode == "interval"
    gap = row.next_run_at - datetime.utcnow()
    assert timedelta(hours=3) < gap <= timedelta(hours=4, minutes=5)
    assert "每 4 小时" in display_name(row)


def test_legacy_daily_row_migrates_to_four_hours(schedules):
    """存量记录（空 timing_config + 1440）升级后按 4 小时跑，逾期立刻补。"""
    from admin.models import Schedule
    from admin.schedule_timing import timing_of

    schedules.add(Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                           interval_minutes=1440, enabled=1, timing_config="",
                           last_run_at=datetime.utcnow() - timedelta(hours=23),
                           next_run_at=datetime.utcnow() + timedelta(hours=1)))
    schedules.commit()

    sch.ensure_keepalive_schedule(schedules)
    row = _keepalive_row(schedules)
    assert row.interval_minutes == 240
    assert timing_of(row).mode == "interval"
    # 上一轮已在 23 小时前 —— 按新节奏早就到期，不能又排到明天
    assert row.next_run_at <= datetime.utcnow() + timedelta(minutes=2)


def test_user_supplied_interval_survives_migration(schedules):
    """用户把间隔改成 120（#190 的现场）：保留数字，只切模式。"""
    from admin.models import Schedule
    from admin.schedule_timing import timing_of

    schedules.add(Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                           interval_minutes=120, enabled=1, timing_config="",
                           last_run_at=datetime.utcnow() - timedelta(minutes=30),
                           next_run_at=datetime.utcnow() + timedelta(hours=20)))
    schedules.commit()

    sch.ensure_keepalive_schedule(schedules)
    row = _keepalive_row(schedules)
    assert row.interval_minutes == 120
    assert timing_of(row).mode == "interval"
    # 从「上次执行 + 120 分钟」推：约 90 分钟后，而不是 20 小时后
    assert row.next_run_at <= datetime.utcnow() + timedelta(minutes=91)


def test_explicit_preset_keepalive_keeps_daily_cadence(schedules):
    """显式选了「系统预设」的记录不被迁移 —— 用户的选择优先。"""
    from admin.models import Schedule
    from admin.schedule_timing import ScheduleTiming, timing_of

    schedules.add(Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                           interval_minutes=1440, enabled=1,
                           timing_config=ScheduleTiming(mode="preset").json(),
                           next_run_at=datetime(2030, 1, 1)))
    schedules.commit()

    sch.ensure_keepalive_schedule(schedules)
    row = _keepalive_row(schedules)
    assert row.interval_minutes == 1440
    assert timing_of(row).mode == "preset"


def test_opt_out_env_restores_daily_preset(schedules, monkeypatch):
    """`ADMIN_KEEPALIVE_INTERVAL_MINUTES=0` 回到「每天整点」的老节奏。"""
    from admin.schedule_timing import timing_of

    monkeypatch.setattr(settings, "KEEPALIVE_INTERVAL_MINUTES", 0)
    sch.ensure_keepalive_schedule(schedules)
    row = _keepalive_row(schedules)
    assert row.interval_minutes == 1440
    assert timing_of(row).mode == "preset"


def test_interval_math_is_used_for_keepalive_rows():
    """interval 模式的保活走区间计算，不再回到整点。"""
    from admin.models import Schedule
    from admin.schedule_timing import ScheduleTiming, next_run_at

    row = Schedule(task="keepalive_tokens", interval_minutes=240,
                   timing_config=ScheduleTiming(mode="interval").json())
    now = datetime(2026, 12, 12, 3)
    gap = next_run_at(row, now) - now
    # 区间任务抖 ±3%（240 分钟 → ±7.2 分钟）
    assert timedelta(hours=3, minutes=50) <= gap <= timedelta(hours=4, minutes=10)


def test_patch_interval_only_switches_keepalive_to_interval(schedules):
    """界面上只改间隔数字（没选周期）时，必须真的按这个数字跑。"""
    from admin.models import Schedule
    from admin.routers import schedules as routes
    from admin.schedule_timing import timing_of

    row = Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                   interval_minutes=1440, enabled=1, timing_config="",
                   next_run_at=datetime.utcnow() + timedelta(hours=20))
    schedules.add(row)
    schedules.commit()

    response = routes.patch_schedule(row.id, routes.SchedulePatch(interval_minutes=180),
                                     True, schedules)
    assert response["ok"] is True
    schedules.refresh(row)
    assert row.interval_minutes == 180
    assert timing_of(row).mode == "interval"
    gap = row.next_run_at - datetime.utcnow()
    assert timedelta(minutes=150) < gap <= timedelta(minutes=190)


def test_patch_with_explicit_timing_keeps_preset_daily(schedules):
    """显式传了周期（preset）就按周期走，不被「改间隔」这一刀改写。"""
    from admin.models import Schedule
    from admin.routers import schedules as routes
    from admin.schedule_timing import ScheduleTiming, timing_of

    row = Schedule(name="每日 token 保活刷新", task="keepalive_tokens",
                   interval_minutes=1440, enabled=1, timing_config="",
                   next_run_at=datetime.utcnow() + timedelta(hours=20))
    schedules.add(row)
    schedules.commit()

    routes.patch_schedule(row.id,
                          routes.SchedulePatch(interval_minutes=180,
                                               timing=ScheduleTiming(mode="preset")),
                          True, schedules)
    schedules.refresh(row)
    assert timing_of(row).mode == "preset"
