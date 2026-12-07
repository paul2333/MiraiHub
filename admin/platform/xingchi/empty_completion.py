"""Conservative empty-completion diagnostics; this module never retries a request."""
from __future__ import annotations


def _empty_text_part(part) -> bool:
    if not isinstance(part, dict):
        return False
    kind = part.get("type")
    field = "refusal" if kind == "refusal" else "text"
    if kind not in {"output_text", "text", "summary_text", "reasoning_text", "refusal"}:
        return False
    if part.get(field) != "":
        return False
    return all(key in {"type", field} or value is None or value == []
               for key, value in part.items())


def _empty_output_item(item) -> bool:
    if not isinstance(item, dict):
        return False
    kind = item.get("type")
    if kind == "message":
        if item.get("role", "assistant") != "assistant":
            return False
        fields = ("content",)
        allowed = {"type", "id", "role", "status", "content"}
    elif kind == "reasoning":
        if item.get("encrypted_content") not in (None, ""):
            return False
        fields = ("summary", "content")
        allowed = {"type", "id", "status", "summary", "content", "encrypted_content"}
    else:
        # Tools, media, and future native item types are output too.
        return False
    if any(key not in allowed for key in item):
        return False
    for field in fields:
        parts = item.get(field, [])
        if not isinstance(parts, list) or not all(_empty_text_part(part) for part in parts):
            return False
    return True


def _empty_usage(usage) -> bool:
    if usage is None:
        return True
    if not isinstance(usage, dict):
        return False
    # Malformed, negative, fractional, or future values cannot prove zero usage.
    pending, visited = [usage], 0
    while pending:
        visited += 1
        if visited > 64:
            return False
        for value in pending.pop().values():
            if isinstance(value, dict):
                pending.append(value)
            elif type(value) is not int or value != 0:
                return False
    return True


def note_output(event: dict, state: dict) -> None:
    """Retain only a boolean; never copy response text into diagnostic state."""
    if state.get("completion_has_output"):
        return
    kind = event.get("type", "")
    if kind in {"response.output_item.added", "response.output_item.done"}:
        has_output = not _empty_output_item(event.get("item"))
    elif kind in {"response.content_part.added", "response.content_part.done",
                  "response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}:
        has_output = not _empty_text_part(event.get("part"))
    elif kind in {"response.output_text.delta", "response.refusal.delta",
                  "response.reasoning_text.delta", "response.reasoning_summary_text.delta"}:
        has_output = event.get("delta") != ""
    elif kind in {"response.output_text.done", "response.refusal.done",
                  "response.reasoning_text.done", "response.reasoning_summary_text.done"}:
        has_output = event.get("refusal" if kind == "response.refusal.done" else "text") != ""
    else:
        has_output = (kind.startswith("response.") and kind not in {
            "response.created", "response.queued", "response.in_progress",
            "response.completed", "response.incomplete", "response.failed", "response.cancelled",
        })
    if has_output:
        state["completion_has_output"] = True


def is_empty_completion(response: dict, state: dict) -> bool:
    if response.get("status") != "completed" or state.get("completion_has_output"):
        return False
    output = response.get("output")
    return (isinstance(output, list) and all(_empty_output_item(item) for item in output)
            and _empty_usage(response.get("usage")))
