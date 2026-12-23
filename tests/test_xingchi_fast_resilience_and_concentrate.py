"""Fast failover, zero excessive cooldowns, slot wait, pooling, and reward concentration."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules


def test_single_account_focus_concentrates_until_hard_cap_then_spills_and_shifts(h):
    pytest.skip("fork 独有的 focus/集中度：生产 XINGCHI_CONCENTRATE=0 已关闭，未迁移")
    gw, xa = lease.gw, lease.xa
    h.reset_pool([
        dict(auth=dict(key='k1', balance=100.0)),
        dict(auth=dict(key='k2', balance=99.0)),
        dict(auth=dict(key='k3', balance=98.0)),
    ])
    # First request establishes Account 1 as focus
    r1 = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert r1.status_code == 200
    assert r1.headers['X-Xingchi-Account'] == '1'
    assert xa.focus_account_id() == 1

    # Even if Account 1's balance dips slightly below Account 2, fresh requests keep burning Account 1
    h.update(1, auth_json=json.dumps(dict(key='k1', balance=95.0)))
    r2 = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert r2.status_code == 200
    assert r2.headers['X-Xingchi-Account'] == '1'

    # While Account 1 is at hard_cap (10/10), request 11 spills immediately to Account 2
    # without dropping Account 1's focus
    leases = [gw._AccountLease(1, None) for _ in range(10)]
    try:
        r_spill = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
        assert r_spill.status_code == 200
        assert r_spill.headers['X-Xingchi-Account'] == '2'
        assert xa.focus_account_id() == 1
    finally:
        for owned in leases:
            owned.release()

    # Once Account 1 depletes (balance=0), focus cleanly shifts to Account 2
    with xa.account_lock(1):
        h.update(1, auth_json=json.dumps(dict(key='k1', balance=0)),
                 balance_remain=0, balance_synced_at=datetime(2026, 1, 1))
    r_next = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert r_next.status_code == 200
    assert r_next.headers['X-Xingchi-Account'] == '2'
    assert xa.focus_account_id() == 2


def test_explicit_primary_account_id_pin_and_clear(h):
    pytest.skip("fork 独有的 primary_account_id 钉号：随集中度一起未迁移")
    xa = lease.xa
    h.reset_pool([
        dict(auth=dict(key='k1', balance=500.0)),
        dict(auth=dict(key='k2', balance=10.0)),
    ])
    receipt = xa.set_configured_concurrency(primary_account_id=2)
    assert receipt['primary_account_id'] == 2

    res = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert res.status_code == 200
    assert res.headers['X-Xingchi-Account'] == '2'

    cleared = xa.set_configured_concurrency(clear_primary=True)
    assert cleared['primary_account_id'] is None
    xa.set_focus_account(None)

    res2 = h.run(h.forward(lease.Source(lease.wire(lease.event()))))
    assert res2.status_code == 200
    assert res2.headers['X-Xingchi-Account'] == '1'


@pytest.mark.parametrize('body', [
    '{"error":{"message":"Upstream request failed","type":"upstream_error"}}',
    '{"error":{"message":"request looped back from upstream ext-channel-1","type":"request_loop_detected"}}',
])
def test_transient_400_upstream_errors_rotate_immediately_without_cooldown(h, body):
    gw = lease.gw
    h.reset_pool([{}, {}])
    source = lease.Source(lease.wire(lease.event()))
    sleeps = []

    async def no_sleep(delay):
        sleeps.append(delay)

    h.mp.setattr(gw.asyncio, 'sleep', no_sleep)
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(400, body)) if len(h.opens) == 1 else source

    res = h.run(h.forward())
    assert res.status_code == 200
    assert [row['key'] for row in h.opens] == ['synthetic-key-1', 'synthetic-key-2']
    assert sleeps == []
    assert h.account(1).cool_until is None


@pytest.mark.parametrize('status', [500, 502, 503, 504])
def test_transient_5xx_rotates_with_zero_delay_or_short_same_account_retry(h, status):
    pytest.skip("上游契约：只有结构化 503 才瞬时重试（退避 0.25/0.75），500/502/504 不得获得重试；"
                "fork 的「全部 5xx 立即轮转」会破坏上游 28 项测试，未迁移")
    gw = lease.gw
    sleeps = []

    async def rec_sleep(delay):
        sleeps.append(delay)

    h.mp.setattr(gw.asyncio, 'sleep', rec_sleep)

    # Multi-account: 0-delay immediate failover
    h.reset_pool([{}, {}])
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(status, 'err')) if len(h.opens) == 1 else source
    res = h.run(h.forward())
    assert res.status_code == 200
    assert [row['key'] for row in h.opens] == ['synthetic-key-1', 'synthetic-key-2']
    assert sleeps == []

    # Single-account: ultra-short 0.05s retry
    h.reset_pool([{}])
    h.opens.clear()
    source2 = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(status, 'err')) if len(h.opens) == 1 else source2
    res2 = h.run(h.forward())
    assert res2.status_code == 200
    assert len(h.opens) == 2
    assert sleeps == [0.05]


def test_429_applies_short_3s_cooldown_and_preserves_focus(h):
    pytest.skip("上游 429 按站点级限流处理（不换号、回 Retry-After），与 fork 的 3s 短冷却是不同设计")
    gw, xa = lease.gw, lease.xa
    h.reset_pool([dict(auth=dict(key='k1', balance=500)), dict(auth=dict(key='k2', balance=100))])
    xa.set_focus_account(1)
    xa.sticky_set(h.affinity('s429'), 1)

    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(429, 'rate limited')) if len(h.opens) == 1 else source

    before = xa._now()
    res = h.run(h.forward(sid='s429'))
    assert res.status_code == 200
    assert [row['key'] for row in h.opens] == ['k1', 'k2']
    cool_until = h.account(1).cool_until
    assert cool_until is not None
    delta = (cool_until - before).total_seconds()
    assert 0.5 <= delta <= 10.0, f'expected ~3s short cooldown, got {delta}s'
    assert xa.focus_account_id() == 1


def test_client_not_allowed_does_not_cooldown_account(h):
    gw = lease.gw
    h.reset_pool([{}, {}])
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(403, '{"error":{"code":"client_not_allowed"}}'))
    res = h.run(h.forward())
    assert res.status_code == 403
    assert len(h.opens) == 1
    assert h.account(1).cool_until is None


def test_preopen_balance_exhausted_marks_unavailable_and_fails_over(h):
    pytest.skip("依赖 fork 独有的 focus API（set_focus_account）；余额判定按上游结构化 code 口径")
    gw, xa = lease.gw, lease.xa
    h.reset_pool([dict(auth=dict(key='k1', balance=100)), dict(auth=dict(key='k2', balance=50))])
    xa.set_focus_account(1)
    source = lease.Source(lease.wire(lease.event()))
    h.transport = lambda *a, **k: (_ for _ in ()).throw(gw.client.UpstreamError(402, '{"error":{"code":"INSUFFICIENT_BALANCE"}}')) if len(h.opens) == 1 else source

    res = h.run(h.forward())
    assert res.status_code == 200
    assert [row['key'] for row in h.opens] == ['k1', 'k2']
    assert xa.balance_unavailable(1) is True


def test_burst_requests_wait_for_slot_instead_of_failing_503(h):
    gw, xa = lease.gw, lease.xa
    h.mp.setenv('XINGCHI_SLOT_WAIT_SECONDS', '2.0')
    h.reset_pool([dict(max_in_flight=1), dict(max_in_flight=1)])

    async def slow_stream():
        src1 = lease.Source(lease.wire(lease.event()), block_read=True)
        src2 = lease.Source(lease.wire(lease.event()), block_read=True)
        src3 = lease.Source(lease.wire(lease.event()), block_read=False)
        sources = [src1, src2, src3]
        h.transport = lambda *a, **k: sources.pop(0)

        t1 = asyncio.create_task(h.forward(sid='b1'))
        t2 = asyncio.create_task(h.forward(sid='b2'))
        await lease.wait_until(lambda: src1.read_entered.is_set() and src2.read_entered.is_set())
        assert xa.inflight_snapshot()['counts'] == {'1': 1, '2': 1}

        # 3rd concurrent request arrives while both slots are full -> waits on INFLIGHT_EVENTS
        t3 = asyncio.create_task(h.forward(sid='b3'))
        await asyncio.sleep(0.05)
        assert not t3.done(), '3rd request should wait for a slot instead of returning immediate 503'

        src1.read_continue.set()
        src2.read_continue.set()
        r1, r2, r3 = await asyncio.gather(t1, t2, t3)
        assert (r1.status_code, r2.status_code, r3.status_code) == (200, 200, 200)

    h.run(slow_stream())


def test_pooled_client_streams_and_reuses_keepalive_connections(monkeypatch):
    # 连接池现在是 opt-in（保持上游 urllib opener 默认行为），这里显式打开。
    monkeypatch.setenv('XINGCHI_HTTP_POOL', '1')
    import urllib3
    from admin.platform.xingchi.core import client as xclient

    class FakeRawResponse:
        def __init__(self, status=200, chunks=None, *, closed_after_read=True):
            self.status = status
            self.headers = {'Content-Type': 'text/event-stream'}
            self._chunks = list(chunks or [])
            self._closed = False
            self._closed_after_read = closed_after_read
            self.closed_calls = 0
            self.release_calls = 0

        def isclosed(self):
            return self._closed

        def read(self, amt=None, decode_content=True):
            data = b''.join(self._chunks)
            self._chunks.clear()
            if self._closed_after_read:
                self._closed = True
            return data

        def read1(self, amt=65536, decode_content=True):
            if not self._chunks:
                if self._closed_after_read:
                    self._closed = True
                return b''
            chunk = self._chunks.pop(0)
            if not self._chunks and self._closed_after_read:
                self._closed = True
            return chunk

        def close(self):
            self.closed_calls += 1
            self._closed = True

        def release_conn(self):
            self.release_calls += 1

    calls = []
    queued = [
        FakeRawResponse(200, [b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'],
                        closed_after_read=True),
        FakeRawResponse(200, [b'data: partial\n\n'], closed_after_read=False),
        FakeRawResponse(429, [b'{"error":"rate_limited"}'], closed_after_read=False),
    ]

    class FakePool:
        def request(self, method, url, **kwargs):
            calls.append((method, url, kwargs))
            return queued.pop(0)

    monkeypatch.setattr(xclient._DEFAULT_OPENER, '_pool', FakePool())

    # 1. Normal stream to EOF: releases keep-alive connection without closing socket
    first_raw = queued[0]
    with xclient.open_stream('/v1/responses', {'input': 'hi'}, 'sk-test') as resp:
        data = resp.read1(4096)
        assert b'response.completed' in data
    assert first_raw.closed_calls == 0
    assert first_raw.release_calls == 1
    method, url, kwargs = calls[0]
    assert method == 'POST'
    assert url == xclient.BASE + '/v1/responses'
    assert kwargs['preload_content'] is False
    assert kwargs['redirect'] is False
    assert isinstance(kwargs['timeout'], urllib3.Timeout)
    lower_headers = {k.lower(): v for k, v in kwargs['headers'].items()}
    assert lower_headers['user-agent'] == xclient.CODEX_UA
    assert lower_headers['originator'] == 'codex_cli_rs'
    assert lower_headers['authorization'] == 'Bearer sk-test'

    # 2. Early exit before EOF: closes response and still releases connection
    second_raw = queued[0]
    with xclient.open_stream('/v1/responses', {'input': 'hi2'}, 'sk-test') as resp:
        assert resp.read1(4096) == b'data: partial\n\n'
    assert second_raw.closed_calls == 1
    assert second_raw.release_calls == 1

    # 3. Upstream >= 400: drains error body, releases connection, raises UpstreamError
    err_raw = queued[0]
    with pytest.raises(xclient.UpstreamError) as exc_info:
        xclient.open_stream('/v1/responses', {'input': 'hi3'}, 'sk-test')
    assert exc_info.value.status == 429
    assert 'rate_limited' in exc_info.value.body
    assert err_raw.release_calls == 1
