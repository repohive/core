from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

import litellm
from litellm.types.llms.openai import ChatCompletionToolParam
from pydantic import BaseModel, SecretStr

type ToolSchema = ChatCompletionToolParam
type Messages = list[dict[str, Any]]
type KeyResolver = Callable[[UUID, str], Awaitable[SecretStr | None]]
type ModelResolver = Callable[[UUID], Awaitable[Sequence[str]]]


class TokenBudgetExceeded(RuntimeError):
    pass


DEFAULT_RUN_TOKEN_BUDGET = 200_000


def default_run_token_budget(model: str | None = None) -> int:
    """Return a model-aware per-run token budget."""
    if not model:
        return DEFAULT_RUN_TOKEN_BUDGET
    try:
        info = litellm.get_model_info(model)
        max_in = int(info.get("max_input_tokens") or info.get("max_tokens") or 0)
        if max_in >= 128_000:
            return max(DEFAULT_RUN_TOKEN_BUDGET, min(max_in * 2, 400_000))
        if max_in >= 32_000:
            return max(128_000, max_in * 2)
    except Exception:
        pass
    return DEFAULT_RUN_TOKEN_BUDGET


def compact_messages(messages: Messages, *, keep_tail: int = 6, max_tool_chars: int = 1200) -> Messages:
    """Compact older tool outputs while keeping system, initial user prompt, and recent turns."""
    if len(messages) <= keep_tail + 2:
        return list(messages)
    head = list(messages[:2])
    middle = messages[2:-keep_tail]
    tail = list(messages[-keep_tail:])
    compacted: Messages = []
    for msg in middle:
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > max_tool_chars:
            raw = msg["content"]
            compacted.append(
                {
                    **msg,
                    "content": raw[:max_tool_chars]
                    + f"\n... [compacted {len(raw) - max_tool_chars} chars of earlier tool output]",
                }
            )
        else:
            compacted.append(msg)
    return head + compacted + tail


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal(0)

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class LLMCallResult[T: BaseModel]:
    parsed: T | None
    raw_text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    tool_calls: tuple[ToolCall, ...] = ()
    message: dict[str, Any] = field(default_factory=dict)


class LLMRouter:
    def __init__(
        self,
        models: Sequence[str],
        *,
        key_resolver: KeyResolver | None = None,
        model_resolver: ModelResolver | None = None,
        require_resolver: bool = False,
        prices_per_million: dict[str, tuple[Decimal, Decimal]] | None = None,
        completion: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        if not models:
            raise ValueError("At least one deployment-approved model is required")
        self.models = tuple(models)
        self.resolve_key = key_resolver
        self.resolve_models = model_resolver
        self.require_resolver = require_resolver
        self.prices = prices_per_million or {}
        self._completion = completion or litellm.acompletion

    async def complete[T: BaseModel](
        self,
        tenant_id: UUID,
        messages: Messages,
        schema: type[T],
        *,
        byok: bool = False,
        preferred_model: str | None = None,
        token_budget: int = DEFAULT_RUN_TOKEN_BUDGET,
        max_output: int = 4096,
        tools: list[ToolSchema] | None = None,
        usage: Usage | None = None,
    ) -> LLMCallResult[T]:
        meter = usage if usage is not None else Usage()
        start_in, start_out, start_cost = (
            meter.prompt_tokens,
            meter.completion_tokens,
            meter.cost_usd,
        )
        schema_json = json.dumps(schema.model_json_schema(), separators=(",", ":"))
        history = [
            *messages,
            {
                "role": "system",
                "content": f"Return your final answer as JSON matching {schema_json}",
            },
        ]
        configured_models = self.models
        if self.resolve_models is not None:
            resolved = tuple(m for m in await self.resolve_models(tenant_id) if m)
            if resolved:
                configured_models = resolved
        if preferred_model and preferred_model not in configured_models:
            raise ValueError("Policy model is not configured in the router")
        models = tuple(dict.fromkeys([preferred_model or configured_models[0], *configured_models]))
        must_resolve_key = byok or self.require_resolver
        last_error: Exception | None = None
        resolved_any_key = False
        for model in models:
            key = None
            if must_resolve_key:
                if self.resolve_key is None:
                    raise ValueError("BYOK resolver required")
                provider = litellm.get_llm_provider(model)[1]
                key = await self.resolve_key(tenant_id, provider)
                if key is None or not key.get_secret_value():
                    continue
                resolved_any_key = True
            for attempt in range(2):
                prompt = litellm.token_counter(model=model, messages=history, tools=tools)
                remaining = token_budget - (
                    meter.prompt_tokens - start_in + meter.completion_tokens - start_out
                )
                output = min(max_output, remaining - prompt)
                if output < 1:
                    # Try compacting older tool outputs before failing the run
                    compacted = compact_messages(history, keep_tail=4, max_tool_chars=400)
                    if compacted != history:
                        history = compacted
                        prompt = litellm.token_counter(model=model, messages=history, tools=tools)
                        output = min(max_output, remaining - prompt)
                if output < 1:
                    raise TokenBudgetExceeded(
                        f"Insufficient tokens for the next completion (prompt={prompt}, remaining={remaining}, budget={token_budget})"
                    )
                kwargs = (
                    {"tools": tools}
                    if tools and not attempt
                    else {"response_format": {"type": "json_object"}}
                )
                if attempt and litellm.supports_response_schema(model=model):
                    kwargs = {
                        "response_format": {
                            "type": "json_schema",
                            "json_schema": {
                                "name": schema.__name__,
                                "schema": schema.model_json_schema(),
                            },
                        }
                    }
                try:
                    response = await self._completion(
                        model=model,
                        messages=history,
                        max_tokens=output,
                        api_key=key.get_secret_value() if key else None,
                        num_retries=0,
                        **kwargs,
                    )
                except Exception as exc:
                    last_error = exc
                    break
                if not isinstance(response, litellm.ModelResponse):
                    raise TypeError("Expected a non-streaming LiteLLM response")
                body = response.model_dump(exclude_none=True)
                inp, out = body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"]
                meter.prompt_tokens += inp
                meter.completion_tokens += out
                if model in self.prices:
                    a, b = self.prices[model]
                    meter.cost_usd += (a * inp + b * out) / 1_000_000
                else:
                    meter.cost_usd += Decimal(
                        str(litellm.completion_cost(completion_response=response, model=model))
                    )
                if meter.tokens - start_in - start_out > token_budget:
                    raise TokenBudgetExceeded("Provider usage exceeded remaining budget")
                msg = body["choices"][0]["message"]
                raw = msg.get("content") or ""
                try:
                    calls = tuple(
                        ToolCall(
                            c["id"], c["function"]["name"], json.loads(c["function"]["arguments"])
                        )
                        for c in msg.get("tool_calls", [])
                    )
                    if calls and (
                        not tools or any(not isinstance(c.arguments, dict) for c in calls)
                    ):
                        raise ValueError("Invalid tool arguments")
                    parsed = None if calls else schema.model_validate_json(raw)
                except (KeyError, TypeError, ValueError) as exc:
                    last_error = exc
                    history = [
                        *history,
                        {
                            "role": "system",
                            "content": f"Invalid structured answer. Regenerate valid JSON using this schema: {schema_json}",
                        },
                    ]
                    continue
                return LLMCallResult(
                    parsed,
                    raw,
                    model,
                    meter.prompt_tokens - start_in,
                    meter.completion_tokens - start_out,
                    meter.cost_usd - start_cost,
                    calls,
                    {k: msg[k] for k in ("role", "content", "tool_calls") if k in msg},
                )
        if must_resolve_key and not resolved_any_key and last_error is None:
            raise RuntimeError(
                "No LLM provider API key is configured for this workspace. "
                "Add an OpenAI, Anthropic, or OpenRouter key in Dashboard -> Settings -> LLM."
            )
        raise RuntimeError("No configured model returned a valid response") from last_error
