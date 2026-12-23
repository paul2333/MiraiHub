"""Offline regressions for dashboard isolation, overload and stream cleanup."""
import asyncio
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient


def test_observation_overload_does_not_block_event_loop_or_gateway_threads(monkeypatch):
    monkeypatch.setattr('admin.observation._QUEUE_WAIT', .01)
    from admin.observation import run_observation

    async def run():
        release = threading.Event()
        started = [threading.Event(), threading.Event()]

        def slow(index):
            started[index].set()
            assert release.wait(3)
            return index

        tasks = [asyncio.create_task(run_observation(slow, i)) for i in range(2)]
        try:
            for _ in range(200):
                if all(event.is_set() for event in started):
                    break
                await asyncio.sleep(.005)
            assert all(event.is_set() for event in started)
            assert anyio.to_thread.current_default_thread_limiter().borrowed_tokens == 0
            with pytest.raises(HTTPException) as error:
                await run_observation(lambda: None)
            assert error.value.status_code == 503
            assert await asyncio.wait_for(asyncio.to_thread(lambda: 'chat'), .5) == 'chat'
        finally:
            release.set()
            assert await asyncio.gather(*tasks) == [0, 1]
        assert await run_observation(lambda: 'reused') == 'reused'

    asyncio.run(run())


def test_observation_route_keeps_query_validation_and_authentication():
    from fastapi import APIRouter, Depends, Query
    from admin.observation import ObservationRoute
    router = APIRouter(route_class=ObservationRoute)
    def auth():
        return 'authenticated'
    @router.get('/probe')
    def probe(count: int = Query(1, ge=1), user=Depends(auth)):
        return {'count': count, 'user': user}
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get('/probe?count=3').json() == {'count': 3, 'user': 'authenticated'}
        assert client.get('/probe?count=0').status_code == 422


def test_cancelled_observation_keeps_capacity_until_sql_finishes(monkeypatch):
    monkeypatch.setattr('admin.observation._QUEUE_WAIT', .01)
    from admin.observation import run_observation
    release = threading.Event()
    entered = [threading.Event(), threading.Event()]
    def sql(index):
        entered[index].set()
        assert release.wait(3)
    async def run():
        tasks = [asyncio.create_task(run_observation(sql, i)) for i in range(2)]
        try:
            for _ in range(200):
                if all(event.is_set() for event in entered):
                    break
                await asyncio.sleep(.005)
            assert all(event.is_set() for event in entered)
            tasks[0].cancel()
            await asyncio.sleep(.01)
            assert not tasks[0].done()
            with pytest.raises(HTTPException):
                await run_observation(lambda: None)
        finally:
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            assert isinstance(results[0], asyncio.CancelledError)
        assert await run_observation(lambda: True)
    asyncio.run(run())


def test_stats_pool_cannot_consume_gateway_pool():
    from admin import db
    assert db.stats_engine.pool is not db.engine.pool
    assert db.scheduler_engine.pool is not db.engine.pool
    assert db.stats_engine.pool.size() == 2


def test_full_traffic_queue_never_falls_back_to_redis_on_loop(monkeypatch):
    from admin import traffic_stats as ts
    full = queue.Queue(maxsize=1)
    full.put(None)
    monkeypatch.setattr(ts, '_write_queue', full)
    monkeypatch.setattr(ts, '_writer_thread', SimpleNamespace(is_alive=lambda: True))
    monkeypatch.setattr(ts, '_pending', 0)
    monkeypatch.setattr(ts, '_QUEUE_ENABLED', True)
    async def run():
        assert ts._offload(lambda: pytest.fail('synchronous write')) is True
        assert ts._pending == 0
    asyncio.run(run())


def test_initial_traffic_probe_is_offloaded_before_redis_is_ready(monkeypatch):
    from admin import traffic_stats as ts
    jobs = queue.Queue(maxsize=2)
    monkeypatch.setattr(ts, '_write_queue', jobs)
    monkeypatch.setattr(ts, '_writer_thread', SimpleNamespace(is_alive=lambda: True))
    monkeypatch.setattr(ts, '_redis_ready', False)
    monkeypatch.setattr(ts, '_pending', 0)
    monkeypatch.setattr(ts, '_QUEUE_ENABLED', True)
    async def run():
        assert ts._offload(lambda: None)
        assert jobs.qsize() == 1
    asyncio.run(run())


def test_singleflight_timeout_does_not_start_a_duplicate_query(monkeypatch):
    from admin import stats_cache as cache
    key = cache.cache_key('overload_test', ())
    event = threading.Event()
    monkeypatch.setitem(cache._inflight, key, event)
    monkeypatch.setattr(cache, '_INFLIGHT_WAIT', .01)
    compute = Mock()
    with pytest.raises(HTTPException) as error:
        cache.cached(key, compute)
    assert error.value.status_code == 503
    compute.assert_not_called()


def test_batch_stops_before_starting_more_accounts_and_closes_sessions():
    from admin.platform.shared import run_account_batch
    stopped = threading.Event()
    sessions = []
    def factory():
        session = Mock()
        session.get.side_effect = lambda model, ident: SimpleNamespace(id=ident)
        sessions.append(session)
        return session
    def worker(session, account):
        stopped.set()
        return {'account_id': account.id, 'ok': True}
    rows = run_account_batch(range(1, 101), worker, concurrency=1,
                             session_factory=factory, should_stop=stopped.is_set)
    assert len(sessions) == 1
    assert len(rows) == 100
    assert all(row.get('skipped') == 'stopping' for row in rows[1:])
    sessions[0].close.assert_called_once()


def test_sse_oversized_partial_frame_closes_producer(monkeypatch):
    from admin import mobile_stream
    monkeypatch.setattr(mobile_stream, 'MAX_FRAME_BYTES', 32)
    closed = []
    async def source():
        try:
            yield b'data: ' + b'x' * 64
        finally:
            closed.append(True)
    async def run():
        with pytest.raises(ValueError, match='size limit'):
            async for _ in mobile_stream.events(source()):
                pass
    asyncio.run(run())
    assert closed == [True]


def test_cancelled_sse_reader_returns_producer_resources():
    from admin.mobile_stream import events
    closed = []
    async def source():
        try:
            yield b'data: {}' + b'\n\n'
            await asyncio.sleep(60)
        finally:
            closed.append(True)
    async def run():
        stream = events(source(), interval=60)
        await stream.__anext__()
        task = asyncio.create_task(stream.__anext__())
        await asyncio.sleep(.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await stream.aclose()
    asyncio.run(run())
    assert closed == [True]


def test_capture_is_not_restored_and_runtime_switch_is_not_persisted(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from admin import runtime_settings, request_payload
    from admin.config import settings
    from admin.models import Base, SystemSetting
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, 'LOG_REQUEST_PAYLOAD', False)
    monkeypatch.setattr(request_payload, '_override', None)
    try:
        with Session(engine) as db:
            db.add(SystemSetting(key='runtime:LOG_REQUEST_PAYLOAD', value='True'))
            db.commit()
            runtime_settings.apply_overrides(db)
            assert request_payload.body_wanted() == 0
            runtime_settings.save(db, {'LOG_REQUEST_PAYLOAD': True})
            assert request_payload.body_wanted() > 0
            assert db.get(SystemSetting, 'runtime:LOG_REQUEST_PAYLOAD') is None
            runtime_settings.save(db, {'LOG_REQUEST_PAYLOAD': None})
            assert request_payload.body_wanted() == 0
    finally:
        engine.dispose()


def test_new_key_defaults_to_individual_routing_and_existing_keys_are_preserved(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from admin.models import Base, ApiKey
    from admin.routers import keys
    engine = create_engine('sqlite://')
    Base.metadata.create_all(engine)
    monkeypatch.setattr(keys, '_encode_key', lambda raw: 'test-encrypted')
    try:
        with Session(engine) as db:
            old = ApiKey(name='old', key_hash='old', key_prefix='old', aggregate=True)
            db.add(old)
            db.commit()
            result = keys.create_key(keys.KeyIn(name='default'), _=True, db=db)
            assert result['aggregate'] is False
            assert db.get(ApiKey, old.id).aggregate is True
            result = keys.create_key(keys.KeyIn(name='explicit', aggregate=True), _=True, db=db)
            assert result['aggregate'] is True
    finally:
        engine.dispose()


def test_concurrent_activity_samples_share_current_snapshot(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from admin.routers import logs
    entered, release = threading.Event(), threading.Event()
    calls = []
    def fetch(key, limit):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return {'active': [{'id': 'current'}]}
    monkeypatch.setattr(logs, '_activity_fetch', fetch)
    monkeypatch.setattr(logs, '_activity_live_signature', lambda key: 'current-generation')
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(logs._activity_sample, None, 40)
        assert entered.wait(2)
        # Observe the follower entering Event.wait, without a timing race.
        with logs._activity_sample_lock:
            flight = next(iter(logs._activity_sample_cache.values()))
        waiting = threading.Event()
        original_wait = flight['event'].wait
        def wait(timeout=None):
            waiting.set()
            return original_wait(timeout)
        monkeypatch.setattr(flight['event'], 'wait', wait)
        second = pool.submit(logs._activity_sample, None, 40)
        assert waiting.wait(2)
        release.set()
        assert first.result(2) == second.result(2)
    assert len(calls) == 1


def test_scheduler_stops_dispatching_remaining_due_jobs(monkeypatch):
    import time
    from datetime import datetime
    from admin import scheduler, jobrunner
    monkeypatch.setattr(scheduler, '_stop_event', threading.Event())
    monkeypatch.setattr(scheduler, '_last_platform_seed', time.monotonic())
    monkeypatch.setattr(jobrunner, 'admission_closed', lambda: False)
    monkeypatch.setattr(jobrunner, 'take_job_lease', lambda: object())
    released = Mock()
    monkeypatch.setattr(jobrunner, 'release_job_lease', released)
    calls = []
    def one(schedule, db, now):
        calls.append(schedule.id)
        scheduler.request_stop()
    monkeypatch.setattr(scheduler, '_run_one', one)
    db = Mock()
    db.query.return_value.filter.return_value.all.return_value = [
        SimpleNamespace(id=i, task='test', next_run_at=datetime(2000, 1, 1))
        for i in range(3)]
    result = scheduler._scheduler_round(db)
    assert result['dispatched'] == 1
    assert calls == [0]
    released.assert_called_once()
