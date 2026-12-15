"""Read one session's slice of `codex exec --json` output.

The events Metis reads:

- `thread.started`: the conversation id (a resumed run reports the same id).
- `item.started` / `item.completed`: one item each, with an id. Tool calls
  are the item types in TOOL_ITEMS. An `agent_message` is model text. An
  item of type `error` is a warning (for example unknown model metadata),
  not a failure.
- `turn.completed`: the end of a turn, with token usage. The usage is a
  running total for the whole conversation: a resumed run reloads it from
  the session file and adds to it. The controller therefore counts only the
  growth over the last total it saw for that conversation (usage_delta).
- `turn.failed`: the turn ended in an error. A top-level `error` event
  alone is not a failure: Codex sends one per reconnect attempt.
"""

import json
from collections import Counter
from typing import Any

from harbor_metis.v1.sessions import SessionInfo, _clip, _events

# Item types that are a tool call by the model.
TOOL_ITEMS = frozenset(
    {
        "command_execution",
        "file_change",
        "mcp_tool_call",
        "web_search",
        "collab_tool_call",
        "image_generation",
    }
)

USAGE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
)


def parse_codex(lines: list[str], model: str | None = None) -> SessionInfo:
    """What one `codex exec` run did.

    `result` is set only when the turn ended (completed or failed), in the
    shape the controller reads for every engine: `subtype`, `is_error`, and
    `result`, the model's last message. `usage` is the conversation's running
    total from the last `turn.completed`. `compactions` stays 0: Codex's JSON
    output does not report them.
    """
    info = SessionInfo()
    tools: set[str] = set()
    messages: set[str] = set()
    last_text = ""
    for _, event in _events(lines):
        kind = event.get("type")
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            info.session_id = event["thread_id"] or info.session_id
        elif kind in ("item.started", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            item_id = item.get("id")
            if item_id is None:
                # Count an item without an id once, when it completes.
                if kind != "item.completed":
                    continue
                item_id = f"no-id-{len(tools) + len(messages)}"
            item_id = str(item_id)
            if item_type in TOOL_ITEMS:
                tools.add(item_id)
            elif item_type == "agent_message" and kind == "item.completed":
                messages.add(item_id)
                last_text = str(item.get("text") or "")
        elif kind == "turn.completed":
            usage = event.get("usage")
            if isinstance(usage, dict):
                info.usage = Counter({k: int(usage.get(k) or 0) for k in USAGE_KEYS})
            info.result = {"subtype": "success", "is_error": False}
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            info.result = {"subtype": "error", "is_error": True, "error": message}
    info.tool_calls = len(tools)
    info.assistant_messages = len(messages)
    if model and messages:
        info.models[model] += len(messages)
    if info.result is not None:
        info.result["result"] = last_text
    return info


def usage_delta(total: Counter, previous: Counter | None) -> Counter:
    """New usage in a conversation whose running total went from `previous`
    to `total`. A total that went down (a new conversation reusing an id)
    counts in full."""
    if not previous or any(total[k] < previous[k] for k in USAGE_KEYS):
        return Counter(total)
    return Counter({k: total[k] - previous[k] for k in USAGE_KEYS})


def estimate_codex_cost(usage: Counter, model: str | None) -> float | None:
    """Price token usage at the model's base LiteLLM rates. None if LiteLLM
    has no price for the model.

    Base rates on purpose: the usage here sums many API calls, and LiteLLM's
    long-context tiers apply to one call's size, so passing the sum to
    `cost_per_token` would price every token at the long-context rate.
    Calls above a tier's threshold are therefore priced a little low.
    """
    if not model or not any(usage.values()):
        return None
    try:
        import litellm

        for name in (model, model.split("/", 1)[-1]):
            if litellm.model_cost.get(name):
                break
        else:
            return None
        price = litellm.model_cost[name]
        inp = float(price.get("input_cost_per_token") or 0.0)
        out = float(price.get("output_cost_per_token") or 0.0)
        read = price.get("cache_read_input_token_cost")
        write = price.get("cache_creation_input_token_cost")
        read = inp if read is None else float(read)
        write = inp if write is None else float(write)
        cached = min(usage["cached_input_tokens"], usage["input_tokens"])
        written = min(usage["cache_write_input_tokens"], usage["input_tokens"] - cached)
        plain = usage["input_tokens"] - cached - written
        return (
            plain * inp + cached * read + written * write + usage["output_tokens"] * out
        )
    except Exception:
        return None


def _item_rows(item: dict[str, Any], tag: str, result_limit: int) -> list[str]:
    kind = item.get("type")
    if kind == "agent_message":
        return [f"{tag} AGENT: {_clip(str(item.get('text', '')), 3000)}"]
    if kind == "command_execution":
        rows = [f"{tag} CALL shell: {_clip(str(item.get('command', '')), 800)}"]
        out = str(item.get("aggregated_output") or "")
        code = item.get("exit_code")
        rows.append(f"{tag} RESULT (exit {code}): {_clip(out, result_limit)}")
        return rows
    if kind == "file_change":
        changes = item.get("changes") or []
        text = json.dumps(changes, ensure_ascii=False)
        return [f"{tag} CALL edit: {_clip(text, 800)}"]
    if kind in TOOL_ITEMS:
        rest = {k: v for k, v in item.items() if k not in ("id", "type", "result")}
        rows = [f"{tag} CALL {kind}: {_clip(json.dumps(rest, default=str), 800)}"]
        if item.get("result") is not None:
            text = json.dumps(item["result"], default=str, ensure_ascii=False)
            rows.append(f"{tag} RESULT: {_clip(text, result_limit)}")
        return rows
    return []


def digest_codex(lines: list[str], first_line: int, max_chars: int) -> str:
    """A compact, line-numbered view of a Codex session for the summarizer,
    built like `sessions.digest`: line numbers point into the whole stream
    file, and tool output is cut harder, then the middle goes, when it is
    too long."""
    text = ""
    for result_limit in (1500, 400, 120):
        rows: list[str] = []
        for number, event in _events(lines):
            if event.get("type") != "item.completed":
                continue
            item = event.get("item")
            if isinstance(item, dict):
                rows += _item_rows(item, f"[L{first_line + number - 1}]", result_limit)
        text = "\n".join(rows)
        if len(text) <= max_chars:
            return text
    half = max_chars // 2
    return f"{text[:half]}\n...[middle of the session cut]...\n{text[-half:]}"
