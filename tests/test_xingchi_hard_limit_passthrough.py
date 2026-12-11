"""硬限内直接放行（2026-12-12）。

线上实测：calls=98 < 上游硬限 105，请求本应正常发出，却被网关判
step_quota_unavailable 返回 422。

根因：网关软目标（默认 90）比上游硬限严。calls=98 > 90 触发折叠，
而工具折叠默认关闭后折不动，直接 422。

修法：已在硬限内就原样放行（默认口径下）。
"""


def _user(t="go"):
    return {"role": "user", "content": [{"type": "input_text", "text": t}]}


def _pair(i):
    return [
        {"type": "function_call", "call_id": "k%d" % i, "name": "f", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "k%d" % i, "output": "y"},
    ]


def _line_shape(calls):
    """线上卡住时的真实构成：call 对 + role-only user + reasoning。"""
    items = []
    for i in range(calls):
        items += _pair(i)
    items += [_user("u%d" % i) for i in range(38)]
    items += [{"type": "reasoning", "id": "r%d" % i, "summary": []} for i in range(20)]
    return items


def test_under_hard_limit_passes_through(monkeypatch):
    """calls=98（线上卡住的形状）必须原样放行，不 422。"""
    from admin.platform.xingchi import compaction as c
    from admin.platform.xingchi import gateway as g

    monkeypatch.delenv(c.STRICT_BUDGET_ENV, raising=False)
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)
    items = _line_shape(98)
    body = {"model": "gpt-6.1-sol", "input": items}
    assert c.count_upstream_turns(items) == 98

    sent, stats = g._compact_fold(body, 100, hard_limit=100)
    assert stats.get("blocked_reason") is None
    assert sent is body or sent["input"] == items


def test_over_hard_limit_still_blocks_or_folds(monkeypatch):
    """calls 超过硬限时不能无条件放行。"""
    from admin.platform.xingchi import compaction as c
    from admin.platform.xingchi import gateway as g

    monkeypatch.delenv(c.STRICT_BUDGET_ENV, raising=False)
    monkeypatch.delenv(c.FOLD_TOOLS_ENV, raising=False)
    items = _line_shape(150)
    body = {"model": "gpt-6.1-sol", "input": items}
    sent, stats = g._compact_fold(body, 100, hard_limit=100)
    # 要么折成功，要么明确 blocked；不能原样放行超限请求
    assert stats.get("blocked_reason") or c.count_upstream_turns(sent["input"]) <= 100


def test_strict_mode_keeps_old_soft_target(monkeypatch):
    """打开 STRICT_BUDGET 后回到旧行为（软目标也要折）。"""
    from admin.platform.xingchi import compaction as c
    from admin.platform.xingchi import gateway as g

    monkeypatch.setenv(c.STRICT_BUDGET_ENV, "1")
    monkeypatch.setenv(c.FOLD_TOOLS_ENV, "1")
    items = _line_shape(98)
    body = {"model": "gpt-6.1-sol", "input": items}
    sent, _stats = g._compact_fold(body, 90, hard_limit=100)
    assert sent["input"] != items, "strict 模式下软目标 90 仍应触发折叠"
