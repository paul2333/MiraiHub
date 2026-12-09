"""批量注册任务的落库（`register_jobs` 表）。

## 这个模块解决什么

`jobrunner` 的进度是**进程内存**：前端刷新只能把「还在跑」的任务接回来，
任务一结束或服务重启，结果就查不到了。批量建号偏偏是分钟级任务，而且
每个号都要过 Turnstile、签到、建 key —— 用户最需要事后核对「哪几个成了、
哪几个失败了、为什么失败」。

所以这里把任务写成一条可查的库记录：

    POST /batch-register   → 建一行 status=running
    每建完一个号            → upsert 一次（ok/failed/items 同步更新）
    任务结束                → status=finished|failed + summary + finished_at
    进程重启                → 启动时把残留的 running 标成 interrupted

## 落库失败不能影响建号

建号本身是几十秒的浏览器操作，写进度只是观测。所有写操作都包在
try/except 里：库抖了只丢一条进度，不能让整批号白跑。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime

logger = logging.getLogger("admin.platform.xingchi.register_jobs")

PLATFORM = "xingchi"


def _session():
    from admin.db import SessionLocal

    return SessionLocal()


def _json_load(text: str, default):
    try:
        return json.loads(text or "")
    except Exception:  # noqa: BLE001
        return default


def _upsert(job_id: str, **fields) -> None:
    """按 job_id 写一行（存在则更新，不存在则插入）。"""
    from admin.models import RegisterJobRecord

    db = _session()
    try:
        row = db.get(RegisterJobRecord, job_id)
        if row is None:
            row = RegisterJobRecord(job_id=job_id, platform=PLATFORM)
            db.add(row)
        for key, value in fields.items():
            if value is not None:
                setattr(row, key, value)
        row.updated_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()


def create(job_id: str, *, key: str = "", title: str = "", total: int = 0,
           payload: dict | None = None) -> None:
    """建任务记录（存在则只补描述字段，**不覆盖已有进度**）。

    worker 线程在 `RUNNER.start()` 返回之前就已经开跑，它可能先写下第一条
    进度；这里如果无条件 upsert，会把 worker 刚写的 status/ok/failed 冲回
    「准备中/running」。所以存在即跳过状态写入。
    """
    from admin.models import RegisterJobRecord

    db = None
    try:
        db = _session()
        row = db.get(RegisterJobRecord, job_id)
        if row is None:
            row = RegisterJobRecord(job_id=job_id, platform=PLATFORM)
            db.add(row)
        if title:
            row.title = title
        if key:
            row.key = key
        if total:
            row.total = int(total)
        if payload is not None:
            row.payload_json = json.dumps(payload, ensure_ascii=False)
        if row.status is None:
            row.status = "running"
        row.updated_at = datetime.utcnow()
        db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("记录注册任务失败（job_id=%s），继续建号", job_id, exc_info=True)
    finally:
        if db is not None:
            db.close()


def progress(job_id: str, *, phase: str | None = None, items: list[dict] | None = None,
             ok: int | None = None, failed: int | None = None,
             done: int | None = None) -> None:
    """每建完一个号写一次。

    `items` 传全量（最多 50 条），这样前端刷新后能看到逐条明细，而不是
    只剩一个「成功 1 失败 4」的数字。
    """
    fields: dict = {"phase": phase, "ok": ok, "failed": failed, "done": done}
    if items is not None:
        fields["items_json"] = json.dumps(items, ensure_ascii=False)
    try:
        _upsert(job_id, **fields)
    except Exception:  # noqa: BLE001
        logger.warning("写注册任务进度失败（job_id=%s），继续建号", job_id, exc_info=True)


def finish(job_id: str, *, status: str, ok: int, failed: int, done: int,
           summary: str = "", error: str = "", items: list[dict] | None = None,
           phase: str = "已完成") -> None:
    fields: dict = {
        "status": status,
        "phase": phase,
        "ok": int(ok),
        "failed": int(failed),
        "done": int(done),
        "summary": summary[:500],
        "error": error[:500],
        "finished_at": datetime.utcnow(),
    }
    if items is not None:
        fields["items_json"] = json.dumps(items, ensure_ascii=False)
    try:
        _upsert(job_id, **fields)
    except Exception:  # noqa: BLE001
        logger.warning("写注册任务结果失败（job_id=%s）", job_id, exc_info=True)


def get(job_id: str):
    from admin.models import RegisterJobRecord

    db = _session()
    try:
        return db.get(RegisterJobRecord, job_id)
    finally:
        db.close()


def list_recent(limit: int = 10, *, platform: str | None = PLATFORM) -> list:
    from sqlalchemy import desc, select

    from admin.models import RegisterJobRecord

    db = _session()
    try:
        stmt = select(RegisterJobRecord).order_by(desc(RegisterJobRecord.created_at))
        if platform is not None:
            stmt = stmt.where(RegisterJobRecord.platform == platform)
        return list(db.execute(stmt.limit(max(1, min(limit, 100)))).scalars())
    finally:
        db.close()


def mark_interrupted() -> int:
    """服务启动时把「上一条命没跑完」的任务标成 interrupted。

    running 状态留在库里会被前端当成还在跑（一直显示进度条转圈）。进程
    重启后它已经不可能再推进了，必须显式收口。
    """
    from sqlalchemy import select

    from admin.models import RegisterJobRecord

    n = 0
    db = _session()
    try:
        rows = list(db.execute(
            select(RegisterJobRecord).where(RegisterJobRecord.status == "running")
        ).scalars())
        for row in rows:
            row.status = "interrupted"
            row.phase = "进程重启，任务中断"
            row.error = (row.error or "服务重启导致任务中断，已完成的账号不受影响")[:500]
            row.summary = row.summary or (
                f"进程重启中断：已成功 {row.ok or 0} 个、失败 {row.failed or 0} 个")
            row.finished_at = row.finished_at or datetime.utcnow()
            db.add(row)
            n += 1
        if n:
            db.commit()
    finally:
        db.close()
    return n


def snapshot(row) -> dict:
    """把库记录转成 jobrunner.snapshot() 的同形结构。

    前端 `useJob` / `JobProgress` / `toJobItem` 都按这个结构解析，
    所以进程重启后同样的 job_id 仍然能渲染出进度与明细，不用改组件。
    """
    items = _json_load(getattr(row, "items_json", ""), []) or []
    total = int(getattr(row, "total", 0) or 0)
    done = int(getattr(row, "done", 0) or 0)
    payload = _json_load(getattr(row, "payload_json", ""), {}) or {}
    created = getattr(row, "created_at", None) or datetime.utcnow()
    finished = getattr(row, "finished_at", None)
    elapsed = ((finished or datetime.utcnow()) - created).total_seconds()
    status = getattr(row, "status", "running")
    finish = finished or getattr(row, "updated_at", None) or datetime.utcnow()
    return {
        "job_id": getattr(row, "job_id", ""),
        "key": getattr(row, "key", ""),
        "title": getattr(row, "title", ""),
        "status": status,
        "phase": getattr(row, "phase", ""),
        "total": total,
        "done": done,
        "elapsed_s": round(elapsed, 1),
        "percent": int(done / total * 100) if total else 0,
        "current": "",
        "task_done": 0,
        "task_current": "",
        "items": items,
        "items_total": done,
        "items_truncated": False,
        "result": {
            "ok": int(getattr(row, "ok", 0) or 0),
            "failed": int(getattr(row, "failed", 0) or 0),
            "total": total,
            "refreshed": int(getattr(row, "ok", 0) or 0),
            "summary": getattr(row, "summary", "") or "",
            "persisted": True,
        },
        "error": getattr(row, "error", "") or None,
        # 供前端显示「这条是重启前的任务」
        "finished_at": finish.isoformat(timespec="seconds") if finish else None,
        "payload": payload,
    }


def pending_count(row) -> int:
    """这条任务还有多少个号没建（用于「继续跑」）。"""
    total = int(getattr(row, "total", 0) or 0)
    done = int(getattr(row, "done", 0) or 0)
    return max(0, total - done)
