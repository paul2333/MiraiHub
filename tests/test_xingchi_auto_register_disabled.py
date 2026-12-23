"""星驰自动注册总闸（services/registration_gate.py，2026-12-23 起默认关闭）。

站点注册已要求邮箱验证码：批量注册 / 单次随机注册 / 边封边蹬自动补号必须全部停用，
人工登录与导入凭据不受影响。这组用例把「关掉」钉成可回归的事实：

  * 总闸默认关，显式 XINGCHI_AUTO_REGISTER=1 才开；
  * 平台声明不再带 batch-register / random-register，前端入口随之消失；
  * 四个后端入口一律 410，且**不建后台任务**（不拉浏览器、不写库）；
  * 定时任务 xingchi_autofill 被调度到时只回 skipped，不探活、不清号、不建号；
  * 打开总闸后行为与关闭前一致（可逆）。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _client(xrouter):
    app = FastAPI()
    app.include_router(xrouter.router)
    app.dependency_overrides[xrouter.require_admin] = lambda: True
    return TestClient(app)


def _router(monkeypatch):
    """拿到路由模块，并把「起后台任务」换成会报错的桩：关闭时绝不允许走到那一步。"""
    from admin.platform.xingchi.routers import accounts as xrouter

    def forbidden_start(*args, **kwargs):
        raise AssertionError("自动注册关闭时不得创建后台任务")

    monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start", forbidden_start)
    return xrouter


def test_gate_defaults_off_and_env_opens(monkeypatch):
    from admin.platform.xingchi.services import registration_gate as gate

    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    assert gate.enabled() is False
    assert "邮箱验证码" in gate.disabled_message()
    monkeypatch.setenv(gate.AUTO_REGISTER_ENV, "1")
    assert gate.enabled() is True
    assert gate.disabled_message() == ""
    monkeypatch.setenv(gate.AUTO_REGISTER_ENV, "0")
    assert gate.enabled() is False


def test_platform_declaration_drops_register_actions(monkeypatch):
    from admin.platform.xingchi.services import registration_gate as gate
    from admin.platform import xingchi as x

    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    actions = x._declared_actions()
    assert "batch-register" not in actions and "random-register" not in actions
    assert "browser-login" in actions and "import" in actions and "checkin" in actions
    assert x._auto_register_enabled() is False
    assert x._auto_register_disabled_reason()

    monkeypatch.setenv(gate.AUTO_REGISTER_ENV, "1")
    actions = x._declared_actions()
    assert "batch-register" in actions and "random-register" in actions
    assert x._auto_register_enabled() is True


def test_batch_register_returns_410_without_starting_job(monkeypatch):
    from admin.platform.xingchi.services import registration_gate as gate
    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    xrouter = _router(monkeypatch)
    resp = _client(xrouter).post("/api/xingchi/batch-register", json={"count": 3})
    assert resp.status_code == 410, resp.text
    assert "邮箱验证码" in resp.text


def test_login_capture_register_mode_410_but_login_still_works(monkeypatch):
    from admin.platform.xingchi.services import registration_gate as gate
    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    xrouter = _router(monkeypatch)
    client = _client(xrouter)

    resp = client.post("/api/xingchi/login-capture", json={"mode": "register"})
    assert resp.status_code == 410, resp.text

    class FakeJob:
        id = "job-login"

    started = []
    monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start",
                        lambda *a, **k: started.append(a) or FakeJob())
    ok = client.post("/api/xingchi/login-capture", json={"mode": "login"})
    assert ok.status_code == 200 and ok.json()["job_id"] == "job-login", ok.text
    assert started, "人工登录抓取必须照常可用"


def test_autofill_routes_refused_when_gate_off(monkeypatch):
    from admin.platform.xingchi.services import registration_gate as gate
    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    xrouter = _router(monkeypatch)
    client = _client(xrouter)

    assert client.post("/api/xingchi/autofill/run").status_code == 410
    assert client.put("/api/xingchi/autofill", json={"enabled": True}).status_code == 410

    class FakeDB:
        def close(self):
            pass

    monkeypatch.setattr(xrouter, "SessionLocal", lambda: FakeDB())
    monkeypatch.setattr(xrouter.xaccounts, "get_autofill_config",
                        lambda db: {"enabled": True, "target": 120})
    monkeypatch.setattr(xrouter.xaccounts, "usable", lambda db: [])
    monkeypatch.setattr(xrouter.xaccounts, "list_accounts", lambda db: [])
    payload = client.get("/api/xingchi/autofill").json()
    assert payload["auto_register"] is False
    assert "邮箱验证码" in payload["auto_register_reason"]


def test_scheduled_autofill_task_is_a_noop_when_gate_off(monkeypatch):
    """定时任务行还在：被调度到时必须只回 skipped，不碰库、不探活、不建号。"""
    from admin.platform.xingchi.services import registration_gate as gate
    monkeypatch.delenv(gate.AUTO_REGISTER_ENV, raising=False)
    xrouter = _router(monkeypatch)

    def forbidden(*args, **kwargs):
        raise AssertionError("总闸关闭时自动补号不得触碰数据库或建号")

    monkeypatch.setattr(xrouter, "SessionLocal", forbidden)
    monkeypatch.setattr(xrouter.xaccounts, "probe_usability", forbidden)
    monkeypatch.setattr(xrouter.xaccounts, "get_autofill_config", forbidden)
    monkeypatch.setattr(xrouter, "_register_worker", forbidden)

    out = xrouter._run_autofill()
    assert out["skipped"] == "auto_register_disabled", out
    assert "邮箱验证码" in out["reason"]


def test_gate_on_restores_batch_register(monkeypatch):
    """可逆性：显式打开总闸后，批量注册照旧起任务。"""
    from admin.platform.xingchi.services import registration_gate as gate
    monkeypatch.setenv(gate.AUTO_REGISTER_ENV, "1")
    xrouter = _router(monkeypatch)

    class FakeJob:
        id = "job-batch"

    monkeypatch.setattr(xrouter.jobrunner.RUNNER, "start", lambda *a, **k: FakeJob())
    monkeypatch.setattr(xrouter.register_jobs, "create", lambda *a, **k: None)
    resp = _client(xrouter).post("/api/xingchi/batch-register", json={"count": 2})
    assert resp.status_code == 200 and resp.json()["job_id"] == "job-batch", resp.text
