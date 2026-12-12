"""成段丢弃：保持 user/tool 比例均衡（2026-12-12）。

只删 call 对会造成比例失衡 —— 线上实测把 1445 个 call 砍到 100、却保留全部
582 条 user 消息，模型看到几百条「用户要求了什么」却几乎没有对应的工具
执行，直接失忆，回「我无法操作代码 / goal」。

成段丢按 user 分轮，从最早丢整轮，剩余部分 user 与 tool 数量匹配。
"""
import pytest

from admin.platform.xingchi import compaction as c


def _user(t="u"):
    return {"role": "user", "content": [{"type": "input_text", "text": t}]}


def _pair(i):
    return [
        {"type": "function_call", "call_id": "k%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "k%d" % i, "output": "y"},
    ]


def _reason(i):
    return {"type": "reasoning", "id": "r%d" % i, "summary": [],
            "encrypted_content": "gAAAAA%d" % i}


def _session(rounds, calls_per_round=5, reasons_per_round=2):
    """构造 N 轮，每轮 1 user + 若干 call 对 + 若干 reasoning。"""
    items = []
    cid = 0
    for r in range(rounds):
        items.append(_user("round %d" % r))
        for _ in range(calls_per_round):
            items += _pair(cid)
            cid += 1
        for k in range(reasons_per_round):
            items.append(_reason(r * 100 + k))
    return items


def test_upstream_load_counts_reasoning_plus_calls():
    items = _session(2)
    assert c._upstream_turn_load(items) == c.count_tool_calls(items) + 4


def test_upstream_load_ignores_user_and_output():
    assert c._upstream_turn_load([_user()]) == 0
    assert c._upstream_turn_load([{"type": "function_call_output",
                                   "call_id": "x", "output": "y"}]) == 0
    assert c._upstream_turn_load([{"type": "message", "role": "assistant",
                                   "content": []}]) == 0


def test_segments_drop_keeps_user_tool_ratio():
    """核心：丢弃后 user 与 tool 数量仍匹配，不出现「几百条用户 + 少量工具」。"""
    items = _session(300)
    out, dropped = c.drop_oldest_segments(items, 100)
    assert dropped > 0
    assert c._upstream_turn_load(out) <= 100
    users = sum(1 for it in out if isinstance(it, dict)
                and c._role_of(it) == "user" and not c._type_of(it))
    calls = c.count_tool_calls(out)
    # 每轮 5 个 call：user 数应约等于 calls/5，不会出现几十倍失衡
    assert users > 0
    assert calls / users <= 6, "user/tool 比例失衡：%d user vs %d call" % (users, calls)


def test_segments_never_drop_last_round():
    """最后一轮（当前请求）永远保留。"""
    items = _session(50)
    out, _ = c.drop_oldest_segments(items, 10)
    assert out[-1] == items[-1] or any(
        it == items[-1] for it in out)
    # 最后一个 user 必须在
    last_user = next(it for it in reversed(items)
                     if isinstance(it, dict) and c._role_of(it) == "user")
    assert last_user in out


def test_segments_noop_when_under_limit():
    items = _session(3)
    out, dropped = c.drop_oldest_segments(items, 100)
    assert dropped == 0
    assert out == items


def test_segments_single_round_never_dropped():
    """只有一轮时不能丢，否则模型看不到当前请求。"""
    items = [_user("only")] + [x for i in range(50) for x in _pair(i)]
    out, dropped = c.drop_oldest_segments(items, 10)
    assert dropped == 0
    assert out == items


def test_segments_preserve_pairing():
    """成段丢不会留下悬空 output。"""
    items = _session(200)
    out, _ = c.drop_oldest_segments(items, 100)
    call_ids = {it.get("call_id") for it in out
                if isinstance(it, dict) and c._type_of(it) == "function_call"}
    for it in out:
        if isinstance(it, dict) and c._type_of(it) == "function_call_output":
            assert it.get("call_id") in call_ids
