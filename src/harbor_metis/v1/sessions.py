"""Read one session's slice of Claude Code's stream-json output."""

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any


@dataclass
class SessionInfo:
    """What one session did, read from its stream lines."""

    session_id: str | None = None
    tool_calls: int = 0
    assistant_messages: int = 0
    # Assistant messages handled by each model (a safety fallback shows here).
    models: Counter = field(default_factory=Counter)
    compactions: int = 0
    # Running cost total of this session id, as Claude Code reports it.
    cost_usd: float | None = None
    # The terminal `result` event, if the session reached one.
    result: dict[str, Any] | None = None

    # Token usage summed over the session's messages, for a cost estimate
    # when the session never reached a `result` event (stopped by the clock).
    usage: Counter = field(default_factory=Counter)

    @property
    def hit_turn_limit(self) -> bool:
        return str((self.result or {}).get("subtype", "")) == "error_max_turns"

    @property
    def errored(self) -> bool:
        """An error end. Reaching a turn limit is a normal stop, not an error."""
        r = self.result or {}
        subtype = str(r.get("subtype", ""))
        if subtype == "error_max_turns":
            return False
        return bool(r.get("is_error")) or subtype.startswith("error")


def _events(lines: list[str]):
    for number, line in enumerate(lines, start=1):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield number, event


USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def estimate_cost(usage: Counter, model: str | None) -> float | None:
    """Price summed token usage with LiteLLM's table. None if it cannot."""
    if not model or not any(usage.values()):
        return None
    try:
        import litellm

        cached, created = (
            usage["cache_read_input_tokens"],
            usage["cache_creation_input_tokens"],
        )
        prompt, completion = litellm.cost_per_token(
            model=model,
            prompt_tokens=usage["input_tokens"] + cached + created,
            completion_tokens=usage["output_tokens"],
            cache_read_input_tokens=cached,
            cache_creation_input_tokens=created,
        )
        return float(prompt + completion)
    except Exception:
        return None


def parse_session(lines: list[str]) -> SessionInfo:
    info = SessionInfo()
    seen: set[str] = set()
    last_usage: dict[str, dict[str, Any]] = {}
    for _, event in _events(lines):
        sid = event.get("session_id") or event.get("sessionId")
        if isinstance(sid, str) and sid:
            info.session_id = sid
        kind = event.get("type")
        if kind == "assistant":
            message = event.get("message") or {}
            mid = message.get("id")
            if mid not in seen:  # streaming repeats a message id per content block
                seen.add(mid)
                info.assistant_messages += 1
                if message.get("model"):
                    info.models[message["model"]] += 1
            if isinstance(message.get("usage"), dict):
                last_usage[str(mid)] = message["usage"]  # streaming updates it
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    info.tool_calls += 1
        elif kind == "system" and "compact" in str(event.get("subtype", "")):
            info.compactions += 1
        elif kind == "result":
            info.result = event
            try:
                info.cost_usd = float(event.get("total_cost_usd"))
            except (TypeError, ValueError):
                pass
    for usage in last_usage.values():
        for key in USAGE_KEYS:
            info.usage[key] += int(usage.get(key) or 0)
    return info


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]} ...[{len(text) - limit} chars cut]... {text[-half:]}"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content)


def digest(lines: list[str], first_line: int, max_chars: int) -> str:
    """A compact, line-numbered view of a session for the summarizer.

    Line numbers are positions in the whole stream file (`first_line` is this
    session's first line there), so the journal can point back to them. When
    the digest is too long, tool output is cut harder, then the middle goes.
    """
    for result_limit in (1500, 400, 120):
        rows: list[str] = []
        for number, event in _events(lines):
            tag = f"[L{first_line + number - 1}]"
            kind = event.get("type")
            content = (event.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "text":
                    rows.append(f"{tag} AGENT: {_clip(block.get('text', ''), 3000)}")
                elif kind == "assistant" and block.get("type") == "tool_use":
                    args = json.dumps(block.get("input", {}), ensure_ascii=False)
                    rows.append(f"{tag} CALL {block.get('name')}: {_clip(args, 800)}")
                elif kind == "user" and block.get("type") == "tool_result":
                    text = _result_text(block.get("content"))
                    rows.append(f"{tag} RESULT: {_clip(text, result_limit)}")
        text = "\n".join(rows)
        if len(text) <= max_chars:
            return text
    half = max_chars // 2
    return f"{text[:half]}\n...[middle of the session cut]...\n{text[-half:]}"
