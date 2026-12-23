"""星驰上游健康检查接口：`/api/xingchi/health*`。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET  | `/health`          | 读缓存快照（**不打上游**，页面轮询用） |
| POST | `/health/probe`    | 立刻探一轮（可选深探针 = 真实生成 16 token） |
| GET  | `/health/history`  | 最近若干次结论（判「是刚坏的还是一直坏」） |
| POST | `/health/breaker`  | 手动清熔断（判错了不想等 90 秒时用） |

为什么不并进 `/api/xingchi/status`：那个接口回答「我有哪些号」，
这个回答「上游还能不能用」。两件事频率不同 —— status 跟随页面刷新，
probe 是真实计费请求，必须显式触发。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from admin.db import SessionLocal
from admin.platform.xingchi.services import healthcheck
from admin.security import require_admin

router = APIRouter(prefix="/health")


class ProbeBody(BaseModel):
    deep: bool = Field(default=True, description="是否跑一次真实生成探针（会花极少量额度）")
    limit: int = Field(default=2, ge=1, le=8, description="用几个账号探控制面")


@router.get("")
def health_snapshot(_=Depends(require_admin)):
    db = SessionLocal()
    try:
        return healthcheck.snapshot(db)
    finally:
        db.close()


@router.post("/probe")
def health_probe(body: ProbeBody | None = None, _=Depends(require_admin)):
    payload = body or ProbeBody()
    db = SessionLocal()
    try:
        sample = healthcheck.probe_now(db, deep=payload.deep, limit=payload.limit)
    finally:
        db.close()
    if not sample:
        raise HTTPException(503, detail="探针没返回结果")
    gen = sample.get("generation") or {}
    return {
        "ok": sample.get("ok"),
        "verdict": sample.get("verdict"),
        "reasons": sample.get("reasons") or [],
        "checked_at": sample.get("checked_at_iso"),
        "deep": sample.get("deep"),
        "network": {
            "dns": (sample.get("network") or {}).get("dns"),
            "tls": (sample.get("network") or {}).get("tls"),
        },
        "control_plane": {
            "ok": (sample.get("control_plane") or {}).get("ok"),
            "model": (sample.get("control_plane") or {}).get("model"),
            "accounts": (sample.get("control_plane") or {}).get("accounts"),
        },
        "generation": gen or None,
        "breaker": sample.get("breaker") or healthcheck.breaker_state(),
        "usage_15m": sample.get("usage_15m"),
    }


@router.get("/history")
def health_history(limit: int = 60, _=Depends(require_admin)):
    return {"items": healthcheck.history(min(max(limit, 1), healthcheck.HISTORY_MAX))}


@router.post("/breaker")
def clear_breaker(_=Depends(require_admin)):
    """手动清熔断：给「确认上游已经好了」的场景用，省一轮判定的等待。"""
    return healthcheck.clear_breaker()
