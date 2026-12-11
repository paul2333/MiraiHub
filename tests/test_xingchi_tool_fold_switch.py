"""工具链默认不折（2026-12-12）。

折掉 function_call / function_call_output 后，模型读不到自己的
tool_use / tool_result，会回「当前无法执行本轮编译 / 我无法访问本地执行环境」
—— 请求是 200、模型也在正常回话，但它以为这一轮什么都没执行过。

生产默认关闭工具折叠（XINGCHI_FOLD_TOOLS 未设或为假），宁可让请求明确
blocked，也不要让模型带着失忆的历史继续干活。
"""
import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g


def _msg(role, text="x"):
    return {"type": "message", "role": role,
            "content": [{"type": "input_text", "text": text}]}


def _pair(i):
    return [
        {"type": "function_call", "call_id": "c%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c%d" % i, "output": "y"},
    ]


def _session(rounds):
    items = [_msg("user", "start")]
    for i in range(rounds):
        items += _pair(i)
        items += [_msg("assistant", "step %d" % i) for _ in range(4)]
    return items


def test_switch_defaults_to_off(monkeypatch):
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)
    assert c.FOLD_TOOLS_ENV == "XINGCHI_FOLD_TOOLS"
    assert c.fold_tools_enabled() is False


def test_switch_accepts_on_values(monkeypatch):
    for value in ("1", "true", "yes", "on"):
        monkeypatch.setenv(c.FOLD_TOOLS_ENV, value)
        assert c.fold_tools_enabled() is True


def test_switch_rejects_off_values(monkeypatch):
    for value in ("0", "false", "off", "no", ""):
        monkeypatch.setenv(c.FOLD_TOOLS_ENV, value)
        assert c.fold_tools_enabled() is False


def test_default_keeps_every_native_tool_call(monkeypatch):
    """默认关：200 轮工具必须全部保持原生形状。"""
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)
    body = {"model": "gpt-6.1-sol", "input": _session(200)}
    sent, _stats = g._compact_fold(body, 100, hard_limit=100)
    out = sent.get("input") or []
    calls = [it for it in out if isinstance(it, dict) and it.get("type") == "function_call"]
    outputs = [it for it in out if isinstance(it, dict)
               and it.get("type") == "function_call_output"]
    assert len(calls) == 200
    assert len(outputs) == 200


def test_switch_on_folds_tools(monkeypatch):
    """显式打开才允许折工具（历史变文本换请求不被拒）。"""
    monkeypatch.setenv(c.FOLD_TOOLS_ENV, "1")
    body = {"model": "gpt-6.1-sol", "input": _session(200)}
    sent, _stats = g._compact_fold(body, 100, hard_limit=100)
    out = sent.get("input") or []
    calls = [it for it in out if isinstance(it, dict) and it.get("type") == "function_call"]
    assert len(calls) < 200


def test_default_blocks_rather_than_losing_tools(monkeypatch):
    """纯工具历史折不动时宁可 blocked，也不牺牲工具链。"""
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)
    items = [_msg("user", "start")]
    for i in range(200):
        items += _pair(i)
    body = {"model": "gpt-6.1-sol", "input": items}
    _sent, stats = g._compact_fold(body, 100, hard_limit=100)
    out = _sent.get("input") or []
    calls = [it for it in out if isinstance(it, dict) and it.get("type") == "function_call"]
    if stats.get("blocked_reason"):
        assert len(calls) == 200, "blocked 时不得丢工具"
    else:
        assert len(calls) == 200, "未 blocked 时同样不得丢工具"
