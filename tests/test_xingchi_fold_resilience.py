"""折叠链的两处健壮性修复（2026-12-11）。

现象：Claude Desktop 收到
    400 当前会话模型已回复 100 轮，达到上限
线上日志显示折叠链在兜底阶段自己崩了：

    fold_items → blocked("protected_turns_exceed_limit")
      → recover_rejected() → fold_items() → _bounded_archive_selection
        → cost() → row_cost[i]  KeyError

于是请求带着超限轮次发给上游。

修法：
1. 成本表容忍越界/缺失索引（initial 与 states 来源不同，可能对不上）；
2. compaction 折不到上限时，回退老的 services.history.pack —— 它把较早历史
   渲染成一条 user 消息，条目数归零，100 轮上限彻底无关。
"""
import pytest

from admin.platform.xingchi import compaction as c
from admin.platform.xingchi import gateway as g


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _allow_tool_folding(monkeypatch):
    """本文件钉的是「用尽安全容量」的旧契约：显式打开 XINGCHI_FOLD_TOOLS。

    生产默认关闭（折工具 = 模型失忆），关闭时的行为由
    test_xingchi_fold_resilience.py 覆盖。
    """
    monkeypatch.setenv("XINGCHI_FOLD_TOOLS", "1")
    monkeypatch.setenv("XINGCHI_STRICT_BUDGET", "1")




def _msg(role, text):
    return {"type": "message", "role": role,
            "content": [{"type": "input_text", "text": text}]}


def _tool_pair(i):
    return [
        {"type": "function_call", "call_id": "c%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "c%d" % i, "output": "r%d" % i},
    ]


def test_archive_selection_tolerates_missing_index():
    """initial 里出现 items 之外的索引时，成本表不能崩（原 KeyError 现场）。"""
    items = [_msg("user", "hi"), _msg("assistant", "ok")]
    units = [{"items": [0], "weight": 1, "state": "s", "malformed": False,
              "first": 0, "calls": 0}]
    # initial 里塞一个越界索引：修复前 cost() 会在 row_cost[i] 上抛 KeyError
    out = c._bounded_archive_selection(
        items, units, minimum=0, maximum=5, initial={99},
        states={0: "s"}, line_chars=0, digest_chars=0)
    assert out is None or isinstance(out, list)


def test_archive_selection_tolerates_index_missing_from_states():
    """initial 有 items 内、但 states 没覆盖的索引：也不能崩。"""
    items = [_msg("user", "hi"), _msg("assistant", "ok")]
    units = [{"items": [0], "weight": 1, "state": "s", "malformed": False,
              "first": 0, "calls": 0}]
    out = c._bounded_archive_selection(
        items, units, minimum=0, maximum=5, initial={1},
        states={0: "s"}, line_chars=0, digest_chars=0)
    assert out is None or isinstance(out, list)
