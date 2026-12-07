"""Empty completions use synthetic protocol fixtures, never provider accounts."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import http.client
import json
import socket
from types import SimpleNamespace

import pytest

from tests.helpers.xingchi_protocol import load_gateway
from tests.test_xingchi_sse_terminal import Source, collect, errors, objects, wire


@pytest.fixture(scope="module")
def g():
    return load_gateway()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("XINGCHI_EMPTY_COMPLETION_MODE", raising=False)
    real_connect = socket.socket.connect

    def local_connect(sock, address):
        if not isinstance(address, tuple) or address[0] not in {"127.0.0.1", "::1"}:
            raise AssertionError("external connection in an offline protocol test")
        return real_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("unexpected network"))


def completed(**extra):
    return {"type": "response.completed", "response": {
        "id": "synthetic", "status": "completed", "output": [], **extra}}


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("setting", [None, "observe", "invalid", ""])
def test_default_observes_without_changing_success(g, monkeypatch, caplog, mode, setting):
    if setting is not None:
        monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", setting)
    raw = wire(completed())
    out, state, _, closed = collect(g, Source([raw]), mode)
    assert state.get("empty_completion") is True
    assert state["terminal_received"] and state["status"] == "completed"
    assert not state.get("error_kind") and not errors(out)
    assert closed == [1]
    assert sum("empty completion" in record.message for record in caplog.records) == 1
    if mode == "responses":
        assert out == raw
    else:
        assert any(c.get("finish_reason") == "stop" for o in objects(out) for c in o.get("choices", []))


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("size", [1, 17, 65536])
@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"\r\r", b""])
def test_reject_never_emits_a_completed_fragment(g, monkeypatch, mode, size, ending):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", " ReJeCt ")
    raw = wire(completed(usage={"input_tokens": 0, "output_tokens": 0}), ending)
    source = Source([raw[i:i + size] for i in range(0, len(raw), size)])
    out, state, _, closed = collect(g, source, mode)
    assert [e["code"] for e in errors(out)] == ["upstream_empty_response"]
    assert b"response.completed" not in out
    assert not [c for o in objects(out) for c in o.get("choices", []) if c.get("finish_reason")]
    assert state["empty_completion_rejected"] and state["status"] == "failed"
    assert source.closes == 1 and closed == [1]
    if mode == "chat":
        assert out.count(b"data: [DONE]") == 1
    else:
        assert len(objects(out)) == 1


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("split", [0, 19])
def test_reject_terminal_in_incomplete_read_once(g, monkeypatch, mode, split):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    raw = wire(completed())
    source = Source(([raw[:split]] if split else []) + [http.client.IncompleteRead(raw[split:])])
    out, state, _, closed = collect(g, source, mode)
    assert [e["code"] for e in errors(out)] == ["upstream_empty_response"]
    assert b"response.completed" not in out and closed == [1] and source.closes == 1
    assert state["empty_completion_rejected"]


@pytest.mark.parametrize("as_json", [False, True])
def test_nonstream_and_precertified_state_reject_once(g, monkeypatch, as_json):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    event = completed()
    raw = json.dumps(event["response"]).encode() if as_json else wire(event)
    state, usage = {}, {}
    drained = g._drain(Source([raw]), response_state=state, usage_sink=usage)
    result = g._aggregate(drained, {}, "responses", "synthetic", usage, response_state=state)
    assert result.status_code == 502
    assert json.loads(result.body)["error"]["code"] == "upstream_empty_response"
    assert state["status"] == "failed"


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_direct_aggregation_rejects(g, monkeypatch, mode):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    result = g._aggregate(wire(completed()), {}, mode, "synthetic")
    assert result.status_code == 502
    assert json.loads(result.body)["error"]["code"] == "upstream_empty_response"


@pytest.mark.parametrize("prefix", [
    {"type": "response.output_text.delta", "delta": " "},
    {"type": "response.refusal.delta", "delta": "declined"},
    {"type": "response.reasoning_text.delta", "delta": "thought"},
    {"type": "response.reasoning_summary_text.delta", "delta": "summary"},
    {"type": "response.output_item.added", "item": {"type": "function_call", "call_id": "c"}},
    {"type": "response.output_item.done", "item": {"type": "image_generation_call", "result": "synthetic"}},
    {"type": "response.future_output", "payload": "native"},
])
def test_native_delta_or_item_evidence_is_not_empty(g, monkeypatch, prefix):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    before = deepcopy(prefix)
    raw = wire(prefix) + wire(completed())
    out, state, _, _ = collect(g, Source([raw]))
    assert out == raw and not state.get("empty_completion")
    assert prefix == before


@pytest.mark.parametrize("output", [
    [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}],
    [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "declined"}]}],
    [{"type": "reasoning", "summary": [{"type": "summary_text", "text": "thought"}]}],
    [{"type": "reasoning", "encrypted_content": "opaque"}],
    [{"type": "custom_tool_call", "call_id": "c", "input": ""}],
    [{"type": "image_generation_call", "result": "synthetic"}],
    [{"type": "future_native_item", "opaque": "native"}],
    [{"type": "message", "content": [{"type": "output_audio", "data": "native"}]}],
])
def test_native_terminal_output_is_protected(g, monkeypatch, output):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    raw = wire(completed(output=output))
    out, state, _, _ = collect(g, Source([raw]))
    assert out == raw and not state.get("empty_completion")


@pytest.mark.parametrize("usage", [
    {"input_tokens": 1}, {"output_tokens": 1}, {"total_tokens": 7},
    {"output_tokens_details": {"reasoning_tokens": 2}},
    {"input_tokens": -1}, {"output_tokens": "0"}, {"total_tokens": True},
    {"total_tokens": 0.5}, [0],
])
def test_nonzero_or_unverifiable_usage_is_not_rejected(g, monkeypatch, usage):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    # Malformed usage is outside the existing accounting adapter's contract.
    assert not g.is_empty_completion(completed(usage=usage)["response"], {})


@pytest.mark.parametrize("usage", [{"input_tokens": 1}, {"output_tokens": 1}, {"total_tokens": 7}])
def test_nonzero_usage_keeps_native_success(g, monkeypatch, usage):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    raw = wire(completed(usage=usage))
    out, state, _, _ = collect(g, Source([raw]))
    assert out == raw and not state.get("empty_completion")


def test_first_rejected_terminal_drops_later_success(g, monkeypatch):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    source = Source([wire(completed()) + wire(completed(usage={"total_tokens": 1})),
                     AssertionError("read after rejected terminal")])
    out, _, _, _ = collect(g, source)
    assert [e["code"] for e in errors(out)] == ["upstream_empty_response"]
    assert source.reads == 1 and b"response.completed" not in out


def test_rejected_completion_observation_is_failure(g, monkeypatch):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    records = []
    monkeypatch.setattr(g.observe, "record", lambda kind, value: records.append((kind, value)))
    trace = g.observe.RequestTrace("synthetic", mode="responses", stream=False)
    trace.feed_response(wire(completed()))
    trace.finish("http_error", http_status=502, error_kind="upstream_empty_response")
    result = records[-1][1]
    assert not result["completed"] and result["status"] == "failed"
    assert result["error_kind"] == "upstream_empty_response"


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_empty_message_and_reasoning_snapshots_are_diagnosed(g, monkeypatch, mode):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ""}]},
              {"type": "reasoning", "summary": []}]
    out, state, _, _ = collect(g, Source([wire(completed(output=output))]), mode)
    assert [e["code"] for e in errors(out)] == ["upstream_empty_response"]
    assert state["empty_completion"]


def test_strict_native_forwards_heartbeats_without_waiting_for_an_event(g, monkeypatch):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    heartbeat = b": heartbeat\r\n\r\n"
    source = Source([heartbeat, wire(completed())])

    async def run():
        relay = g._relay(source, mode="responses", model="synthetic")
        try:
            assert await anext(relay) == heartbeat
            assert source.reads == 1
            rest = b"".join([chunk async for chunk in relay])
            assert [e["code"] for e in errors(rest)] == ["upstream_empty_response"]
        finally:
            await relay.aclose()

    asyncio.run(run())
    assert source.closes == 1


@pytest.mark.parametrize("ending", [b"\n\n", b"\r\n\r\n", b"\r\r", b""])
def test_strict_native_keeps_accepted_wire_across_chunks(g, monkeypatch, ending):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    raw = wire({"type": "response.output_text.delta", "delta": "answer"}) + wire(completed(), ending)
    out, state, _, _ = collect(g, Source([raw[i:i + 7] for i in range(0, len(raw), 7)]))
    assert out == raw + (b"\n\n" if not ending else b"")
    assert not state.get("empty_completion") and state["status"] == "completed"


def test_reject_does_not_recertify_or_update_usage_in_aggregation(g, monkeypatch):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")

    class Sink(dict):
        updates = 0

        def update(self, *a, **k):
            self.updates += 1
            super().update(*a, **k)

    state, sink = {}, Sink()
    raw = g._drain(Source([wire(completed(usage={"total_tokens": 0}))]), response_state=state, usage_sink=sink)
    assert sink.updates == 1
    monkeypatch.setattr(g, "_capture_response_event", lambda *a, **k: pytest.fail("recertification"))
    for mode in ("responses", "chat"):
        result = g._aggregate(raw, {}, mode, "synthetic", sink, response_state=state)
        assert result.status_code == 502 and sink.updates == 1


def test_usage_scan_is_bounded(g):
    usage = {"reasoning_tokens": 0}
    for _ in range(100):
        usage = {"future_details": usage}
    assert not g.is_empty_completion(completed(usage=usage)["response"], {})


@pytest.mark.parametrize("mode", ["responses", "chat"])
def test_cancel_in_reject_mode_keeps_client_closed(g, monkeypatch, mode):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    source, state = Source([asyncio.CancelledError()]), {}
    with pytest.raises(asyncio.CancelledError):
        collect(g, source, mode, state)
    assert state["client_closed"] and not state.get("empty_completion") and source.closes == 1


@pytest.mark.parametrize("mode", ["responses", "chat"])
@pytest.mark.parametrize("stream,disconnect", [(False, False), (True, False), (True, True)])
def test_forward_rejects_without_reopen_and_releases_and_bills_once(g, monkeypatch, mode, stream, disconnect):
    monkeypatch.setenv("XINGCHI_EMPTY_COMPLETION_MODE", "reject")
    actions, bills, commits, records = [], [], [], []
    monkeypatch.setattr(g.observe, "record", lambda kind, value: records.append((kind, value)))
    trace = g.observe.RequestTrace("synthetic", mode=mode, stream=stream)
    source = Source([wire(completed()), AssertionError("read after terminal")])
    monkeypatch.setattr(g, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    for name, fn in {
        "pick": lambda *a, **k: SimpleNamespace(id=7),
        "hold": lambda *a: actions.append("hold"),
        "release": lambda *a: actions.append("release"),
        "export_record": lambda *a: {"key": "synthetic", "round_used": 0},
        "mark_used": lambda *a: None,
        "sticky_commit": lambda *a, **k: commits.append(1),
        "inflight_of": lambda *a: 1, "account_inflight_limit": lambda: 1,
    }.items():
        monkeypatch.setattr(g.xaccounts, name, fn)

    async def opened(_key, body):
        actions.append("open")
        return source, body

    monkeypatch.setattr(g, "_open_upstream", opened)
    monkeypatch.setattr(g, "_bill", lambda *a, **k: bills.append(k))
    monkeypatch.setattr(g.observe, "start", lambda *a, **k: trace)
    body = {"model": "synthetic", "stream": stream}
    body.update(input="synthetic task") if mode == "responses" else body.update(
        messages=[{"role": "user", "content": "synthetic task"}])

    async def run():
        out = await g._forward(SimpleNamespace(headers={}, client=None), "/v1/" + mode,
                               body, mode=mode)
        if disconnect:
            from starlette.requests import ClientDisconnect

            async def receive():
                raise AssertionError("unexpected receive for ASGI 2.4")

            async def send(message):
                if message["type"] == "http.response.body" and errors(message.get("body", b"")):
                    raise OSError("synthetic client disconnect during rejected completion")

            with pytest.raises(ClientDisconnect):
                await out({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        elif stream:
            raw = b"".join([part async for part in out.body_iterator])
            assert [e["code"] for e in errors(raw)] == ["upstream_empty_response"]
        else:
            assert out.status_code == 502
            assert json.loads(out.body)["error"]["code"] == "upstream_empty_response"

    asyncio.run(run())
    assert actions.count("open") == actions.count("release") == 1
    assert source.closes == 1 and len(bills) == 1 and commits == []
    assert bills[0]["error"] == "upstream_empty_response"
    responses = [value for kind, value in records if kind == "response"]
    assert len(responses) == 1 and responses[0]["completed"] is False
    assert responses[0]["status"] == "failed" and responses[0]["error_kind"] == "upstream_empty_response"
