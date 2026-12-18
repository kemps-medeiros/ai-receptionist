"""The conversation loop on the Messages API.

The loop is written by hand because every tool call has to go through tools.call, where the policy
gate and the audit log are. Nothing here decides what is allowed.
"""

import json
import math
import os
from collections.abc import Iterator
from dataclasses import dataclass

import anthropic

from receptionist import prompt, tools

OPUS, HAIKU = "claude-opus-5-5", "claude-haiku-5-5"
MODELS = (OPUS, HAIKU)
# Chosen by measurement (D-08, T5-03): neither model reached the 2.0 s voice latency target, so the one
# with the best worst-run accuracy won: Opus 5.5 20/20 and 5/5, Haiku 5.5 20/20 and 4/5.
DEFAULT_MODEL = OPUS

# US$ per million tokens: input, cache write (5 minutes), cache read, output.
# The last two are where the API can send a request that Opus 5.5 declines.
PRICES = {
    OPUS: (4.00, 5.00, 0.20, 20.00),
    HAIKU: (0.10, 0.125, 0.01, 0.50),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00),
    "claude-opus-4-8": (5.00, 6.25, 0.50, 25.00),
}

MAX_TOKENS = 4096  # Per call, thinking included. Answers are a few sentences.
MAX_CALLS_PER_TURN = 8  # A turn normally takes one to three.

HANDOFF = "I'm sorry, I can't finish this one myself. I've asked a member of staff to call you back."


def model_from_env() -> str:
    model = os.environ.get("RECEPTIONIST_MODEL") or DEFAULT_MODEL
    if model not in MODELS:
        raise ValueError(f"set RECEPTIONIST_MODEL to one of: {', '.join(MODELS)}")
    return model


@dataclass
class Usage:
    """Tokens and cost of one session."""

    input: int = 0  # Not cached
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0
    cost_usd: float = 0.0  # At list price. NaN if a model without a known price answered.

    def add(self, message) -> None:
        # After a fallback, message.usage covers only the model that answered. The iterations cover
        # every attempt.
        for attempt in message.usage.iterations or [message.usage]:
            tokens = (
                attempt.input_tokens,
                attempt.cache_creation_input_tokens or 0,
                attempt.cache_read_input_tokens or 0,
                attempt.output_tokens,
            )
            self.input += tokens[0]
            self.cache_write += tokens[1]
            self.cache_read += tokens[2]
            self.output += tokens[3]
            prices = PRICES.get(getattr(attempt, "model", None) or message.model, (math.nan,) * 4)
            self.cost_usd += sum(n * price for n, price in zip(tokens, prices)) / 1_000_000


@dataclass(frozen=True)
class ToolUse:
    """Yielded by Agent.reply when the model calls tools, before they run. The voice says its wait phrase."""

    names: tuple[str, ...]


class Agent:
    """One session with one customer. Call close() when it ends, so the next one can remember it."""

    def __init__(self, client: anthropic.Anthropic, model: str, ctx: tools.Context):
        self.usage = Usage()
        self._client = client
        self._ctx = ctx
        self._history: list[dict] = []
        self._request = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "low"},
            "tools": tools.schemas(),
            "tool_choice": {"type": "auto"},
            # Tools come before the system prompt in the cached prefix, so this covers both.
            "system": [
                {
                    "type": "text",
                    "text": prompt.system_prompt(ctx.policy),
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
        if model == OPUS:  # If Opus declines, the API retries on another model. Haiku has no such option.
            self._request |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}

    def reply(self, text: str) -> Iterator[str | ToolUse]:
        """Answer the customer, in pieces of text as the model writes them, and a ToolUse before tools run.

        Read it to the end: the answer is saved only then. API errors are raised, and the next call
        can go on from there.
        """
        if self._history:
            self._add("user", text)
        else:
            self._start(text)
        message = yield from self._stream()
        calls = 1
        while message.stop_reason == "tool_use" and calls < MAX_CALLS_PER_TURN:
            content = _to_send_back(message.content)
            yield ToolUse(tuple(block.name for block in content if block.type == "tool_use"))
            # Run first, add later: a tool call without its result would make the history invalid.
            results = [self._run(block) for block in content if block.type == "tool_use"]
            self._add("assistant", content)
            self._add("user", results)
            if _has_text(message):
                yield " "
            message = yield from self._stream()
            calls += 1

        if message.stop_reason == "end_turn" and _has_text(message):
            self._add("assistant", _to_send_back(message.content))
            return
        # Declined, cut off, empty or still calling tools. Drop that message and pass it to staff.
        self._request_human(message)
        self._add("assistant", HANDOFF)
        yield f" {HANDOFF}" if _has_text(message) else HANDOFF

    def staff_decided(self, decision: dict) -> None:
        """Add a decision from the bus, which the customer has just been told about, between two answers.

        In the history the stored call runs again, has its real result, and the customer gets the message.
        The model believes tool results. It ignored the decision when only the message was there.
        """
        if not self._history:
            self._start()
        call_id = f"toolu_staff_{decision['approval_id']}"
        call = {"type": "tool_use", "id": call_id, "name": decision["tool"], "input": decision["input"]}
        self._add("assistant", [call])
        self._add("user", [_tool_result(call_id, {"staff_decision": decision["decision"], **decision["result"]})])
        self._add("assistant", decision["message"])

    def close(self) -> str | None:
        """End the session and save its summary, which the customer's next session starts with.

        The end is saved first. If the API then fails, the error is raised and close() can be called
        again. Without a conversation or a usable answer, there is no summary and it returns None.
        """
        now = self._ctx.clock.now().isoformat()
        with self._ctx.conn:
            self._ctx.conn.execute(
                "UPDATE sessions SET ended_at = coalesce(ended_at, ?) WHERE id = ?", (now, self._ctx.session_id)
            )
        if not self._history:
            return None
        # The same request as in the conversation, so that the cached prefix is used. Only the tools
        # are off, because nothing can be done for the customer any more.
        request = self._request | {"tool_choice": {"type": "none"}}
        messages = [*self._history, {"role": "user", "content": prompt.SUMMARY_REQUEST}]
        with self._client.beta.messages.stream(**request, messages=messages) as stream:
            message = stream.get_final_message()
        self.usage.add(message)
        if message.stop_reason != "end_turn" or not _has_text(message):
            return None
        summary = "".join(block.text for block in message.content if block.type == "text").strip()
        with self._ctx.conn:
            self._ctx.conn.execute(
                "UPDATE sessions SET summary = ? WHERE id = ?", (summary, self._ctx.session_id)
            )
        return summary

    def _start(self, *texts: str) -> None:
        # The customer's record goes here and not in the system prompt, which has to stay the same in
        # every session to be cached.
        context = prompt.call_context(self._ctx)
        self._add("user", [{"type": "text", "text": text} for text in (context, *texts)])

    def _stream(self) -> Iterator[str]:
        """One API call. Yields its text and returns the whole message."""
        with self._client.beta.messages.stream(**self._request, messages=self._history) as stream:
            yield from stream.text_stream
            message = stream.get_final_message()
        self.usage.add(message)
        return message

    def _run(self, block) -> dict:
        return _tool_result(block.id, tools.call(self._ctx, block.name, block.input))

    def _request_human(self, message) -> None:
        reason = message.stop_reason
        if reason == "refusal" and message.stop_details and message.stop_details.category:
            reason += f", {message.stop_details.category}"
        details = f"The AI receptionist could not finish its answer ({reason}). Call the customer back."
        tools.call(self._ctx, "request_human", {"reason": "other", "details": details})

    def _add(self, role: str, content: str | list) -> None:
        """Add to the history and to `messages`, where content is always JSON, even for plain text."""
        self._history.append({"role": role, "content": content})
        text = json.dumps(content, ensure_ascii=False, default=lambda block: block.to_dict(mode="json"))
        with self._ctx.conn:
            self._ctx.conn.execute(
                "INSERT INTO messages (session_id, role, content, ts) VALUES (?, ?, ?, ?)",
                (self._ctx.session_id, role, text, self._ctx.clock.now().isoformat()),
            )


def _tool_result(call_id: str, result: dict) -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": json.dumps(result, ensure_ascii=False),
        "is_error": result["status"] == "failed",
    }


def _has_text(message) -> bool:
    return any(block.type == "text" and block.text.strip() for block in message.content)


def _to_send_back(content: list) -> list:
    """The whole content, thinking included, as the API requires.

    The exception is a fallback in the middle of an answer. Of what the first model wrote before
    it, only the text goes back, and its tool calls must not run.
    """
    switch = max((i for i, block in enumerate(content) if block.type == "fallback"), default=0)
    return [block for i, block in enumerate(content) if i >= switch or block.type in ("text", "fallback")]
