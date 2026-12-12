"""超限时丢弃最早的 call/output 对（2026-12-12）。

线上实测：calls=98 放行、calls=101 就 422 step_quota_unavailable。
会话每轮重放全量历史，call 数只增不减，迟早撞上硬限。

折叠把工具链折成文本会让模型失忆（「我无法执行本轮编译」）；
直接 422 则任务卡死。丢弃最早的整对 call+output：工具链结构完整
（配对不破），模型能继续用工具，只是丢失早期上下文。
"""
import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g


def _user(t="go"):
    return {"role": "user", "content": [{"type": "input_text", "text": t}]}


def _pair(i):
    return [
        {"type": "function_call", "call_id": "k%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "k%d" % i, "output": "y"},
    ]


def _shape(calls):
    items = []
    for i in range(calls):
        items += _pair(i)
    items += [_user("u%d" % i) for i in range(38)]
    items += [{"type": "reasoning", "id": "r%d" % i, "summary": []} for i in range(20)]
    return items


@pytest.fixture(autouse=True)
def _prod_mode(monkeypatch):
    """生产默认口径：非 strict、工具不折。"""
    monkeypatch.delenv(c.STRICT_BUDGET_ENV, raising=False)
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)


def test_drop_keeps_pairing():
    items = _shape(150)
    out, dropped = c.drop_oldest_call_pairs(items, 100)
    assert dropped > 0
    assert c.count_upstream_turns(out) <= 100
    call_ids = {it.get("call_id") for it in out
                if isinstance(it, dict) and it.get("type") == "function_call"}
    for it in out:
        if isinstance(it, dict) and it.get("type") == "function_call_output":
            assert it.get("call_id") in call_ids, "output 悬空：配对被破坏"


def test_drop_is_noop_under_limit():
    items = _shape(50)
    out, dropped = c.drop_oldest_call_pairs(items, 100)
    assert dropped == 0
    assert out == items


def test_over_limit_now_passes():
    """calls=150 不再 422：丢弃最早的 call 对后放行。"""
    body = {"model": "gpt-6.1-sol", "input": _shape(150)}
    sent, stats = g._compact_fold(body, 100, hard_limit=100)
    assert stats.get("blocked_reason") is None
    out_calls = c.count_upstream_turns(sent["input"])
    assert out_calls <= 100
    # 工具链仍完整：所有 output 都有对应 call
    call_ids = {it.get("call_id") for it in sent["input"]
                if isinstance(it, dict) and it.get("type") == "function_call"}
    for it in sent["input"]:
        if isinstance(it, dict) and it.get("type") == "function_call_output":
            assert it.get("call_id") in call_ids


def test_strict_mode_still_blocks():
    """打开 STRICT_BUDGET 回到旧行为：超限直接 blocked。"""
    import os
    os.environ[c.STRICT_BUDGET_ENV] = "1"
    try:
        body = {"model": "gpt-6.1-sol", "input": _shape(150)}
        _sent, stats = g._compact_fold(body, 100, hard_limit=100)
        assert stats.get("blocked_reason")
    finally:
        os.environ.pop(c.STRICT_BUDGET_ENV, None)
