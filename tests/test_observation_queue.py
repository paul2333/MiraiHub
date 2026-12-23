"""Dashboard bursts wait asynchronously while SQL concurrency stays bounded."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import anyio
import pytest
from fastapi import HTTPException


async def wait_until(predicate):
    with anyio.fail_after(2):
        while not predicate():
            await asyncio.sleep(.001)


def test_dashboard_burst_queues_without_consuming_gateway_threads():
    from admin import observation as obs

    async def run():
        release = threading.Event()
        lock = threading.Lock()
        running = peak = 0

        def query(index):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            try:
                assert release.wait(3)
                return index
            finally:
                with lock:
                    running -= 1

        tasks = [asyncio.create_task(obs.run_observation(query, i)) for i in range(6)]
        try:
            await wait_until(lambda: running == 2 and
                             obs._limiter.get().statistics().tasks_waiting == 4)
            assert anyio.to_thread.current_default_thread_limiter().borrowed_tokens == 0
            assert await asyncio.wait_for(anyio.to_thread.run_sync(lambda: 'gateway'), .5) == 'gateway'
        finally:
            release.set()
            results = await asyncio.gather(*tasks)
        assert results == list(range(6))
        assert peak == 2
        assert obs._admission.get().borrowed_tokens == 0
        assert await obs.run_observation(lambda: 'reused') == 'reused'

    asyncio.run(run())


def test_queue_is_bounded_and_cancelled_waiter_returns_its_slot(monkeypatch):
    from admin import observation as obs
    monkeypatch.setattr(obs, '_MAX_WAITING', 1)

    async def run():
        release = threading.Event()
        query = Mock(side_effect=lambda: release.wait(3))
        active = [asyncio.create_task(obs.run_observation(query)) for _ in range(2)]
        waiting = replacement = None
        try:
            await wait_until(lambda: query.call_count == 2)
            waiting = asyncio.create_task(obs.run_observation(query))
            await wait_until(lambda: obs._limiter.get().statistics().tasks_waiting == 1)
            with pytest.raises(HTTPException) as error:
                await obs.run_observation(query)
            assert error.value.status_code == 503
            assert error.value.headers == {'Retry-After': '2'}
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            assert obs._admission.get().borrowed_tokens == 2
            replacement = asyncio.create_task(obs.run_observation(query))
            await wait_until(lambda: obs._limiter.get().statistics().tasks_waiting == 1)
            assert query.call_count == 2
        finally:
            release.set()
            await asyncio.gather(*active, *[t for t in (waiting, replacement) if t],
                                 return_exceptions=True)
        assert query.call_count == 3
        assert obs._admission.get().borrowed_tokens == 0

    asyncio.run(run())


def test_queued_timeout_does_not_execute_query_or_leak_capacity(monkeypatch):
    from admin import observation as obs
    monkeypatch.setattr(obs, '_QUEUE_WAIT', .02)

    async def run():
        release = threading.Event()
        active_query = Mock(side_effect=lambda: release.wait(3))
        active = [asyncio.create_task(obs.run_observation(active_query)) for _ in range(2)]
        rejected_query = Mock()
        try:
            await wait_until(lambda: active_query.call_count == 2)
            with pytest.raises(HTTPException) as error:
                await obs.run_observation(rejected_query)
            assert error.value.status_code == 503
            rejected_query.assert_not_called()
            assert obs._admission.get().borrowed_tokens == 2
        finally:
            release.set()
            await asyncio.gather(*active)
        assert await obs.run_observation(lambda: True)

    asyncio.run(run())


def test_log_totals_share_slow_query_instead_of_failing_after_one_second(monkeypatch):
    from admin import stats_cache as cache
    from admin.routers import logs
    entered, release, waiting = threading.Event(), threading.Event(), threading.Event()
    key = ('queue-regression', 'totals')
    monkeypatch.setattr(cache, '_l1', cache.OrderedDict())
    monkeypatch.setattr(cache, '_inflight', {})
    monkeypatch.setattr(cache, '_redis_put', lambda *args: None)
    monkeypatch.setattr(cache, '_redis_get', lambda *args: None)
    monkeypatch.setattr(logs, '_stats_cache_key', lambda *args: key)
    query = Mock()

    def totals():
        entered.set()
        assert release.wait(3)
        return 10, 8

    query.with_entities.return_value.one.side_effect = totals
    query.order_by.return_value.offset.return_value.limit.return_value.all.return_value = []
    monkeypatch.setattr(logs, '_build_filters', lambda *args, **kw: (query, False))
    monkeypatch.setattr(logs, '_name_maps', lambda *args: ({}, {}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(logs.list_logs, db=Mock(), _=True)
        try:
            assert entered.wait(2)
            event = cache._inflight[key]
            original_wait = event.wait

            def follower_wait(timeout=None):
                waiting.set()
                return original_wait(timeout)

            monkeypatch.setattr(event, 'wait', follower_wait)
            second = pool.submit(logs.list_logs, db=Mock(), _=True)
            assert waiting.wait(2)
            # The previous one-second single-flight deadline rejected this follower.
            assert not release.wait(1.1)
            assert not second.done()
        finally:
            release.set()
        assert first.result(2)['stats'] == second.result(2)['stats'] == {
            'total': 10, 'success': 8, 'error': 2}
        query.with_entities.return_value.one.assert_called_once()
