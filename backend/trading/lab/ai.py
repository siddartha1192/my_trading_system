"""Talks to Claude. This is the only part of the system that sends anything to an AI service.

What it sends is the user's own description or script, our instructions, the code and the
figures of the last test. It never sees accounts, keys, orders or balances.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import anthropic
from sqlalchemy.orm import Session

from trading.core.crypto import decrypt, encrypt
from trading.lab.models import AiSettings

_CONTEXT = "ai_settings.key"
_LONGEST_ANSWER = 32_000
# A request that a safety check declines by mistake is given to another model.
_BETAS = ["server-side-fallback-2026-07-01"]

type Turn = dict[str, Any]


class AiFailed(Exception):
    """Safe to show to the user."""


class AiBusy(AiFailed):
    """It may work in a moment."""


@dataclass(frozen=True)
class Model:
    id: str
    name: str


@dataclass(frozen=True)
class Answer:
    data: dict[str, Any]
    content: Any  # to be sent back unchanged with the next request
    tokens_in: int
    tokens_out: int


class Ai(Protocol):
    def ask(self, system: str, turns: list[Turn], schema: dict[str, Any]) -> Answer: ...


def _explained(exc: anthropic.AnthropicError) -> AiFailed:
    """What went wrong, for someone who does not know the API."""
    match exc:
        case anthropic.AuthenticationError():
            return AiFailed("The AI key was not accepted. Enter it again under AI settings")
        case anthropic.PermissionDeniedError():
            return AiFailed("This AI key is not allowed to use the chosen model")
        case anthropic.NotFoundError():
            return AiFailed("The chosen AI model is not available any more. Choose another")
        case anthropic.RateLimitError():
            return AiBusy("The AI service is limiting requests right now")
        case anthropic.BadRequestError():
            return AiFailed(f"The AI service did not accept the request: {exc.message[:300]}")
        case anthropic.APIStatusError():
            if exc.status_code >= 500 or exc.type in ("overloaded_error", "api_error"):
                return AiBusy("The AI service has a problem right now")
            return AiFailed(f"The AI service answered with an error: {exc.message[:300]}")
        case anthropic.APIConnectionError():
            return AiBusy("The AI service could not be reached")
    return AiFailed("The AI service could not be used")


class Claude:
    def __init__(self, key: str, model: str, client: anthropic.Anthropic | None = None) -> None:
        self._client = client or anthropic.Anthropic(api_key=key, max_retries=3)
        self._model = model

    def models(self) -> list[Model]:
        """The models that can do this work, newest first."""
        try:
            found = [
                item
                for item in self._client.models.list()
                if item.lifecycle == "active"
                and item.capabilities is not None
                and item.capabilities.structured_outputs.supported
                and (item.max_tokens or 0) >= _LONGEST_ANSWER
            ]
        except anthropic.AnthropicError as exc:
            raise _explained(exc) from exc
        found.sort(key=lambda item: item.created_at, reverse=True)
        return [Model(item.id, item.display_name) for item in found]

    def ask(self, system: str, turns: list[Turn], schema: dict[str, Any]) -> Answer:
        try:
            return self._ask(system, turns, schema, fallback=True)
        except anthropic.BadRequestError as exc:
            if "fallback" not in exc.message.lower():
                raise _explained(exc) from exc
        except anthropic.AnthropicError as exc:
            raise _explained(exc) from exc
        try:  # not every model has one
            return self._ask(system, turns, schema, fallback=False)
        except anthropic.AnthropicError as exc:
            raise _explained(exc) from exc

    def _ask(
        self, system: str, turns: list[Turn], schema: dict[str, Any], *, fallback: bool
    ) -> Answer:
        more: dict[str, Any] = {"fallbacks": "default", "betas": _BETAS} if fallback else {}
        with self._client.beta.messages.stream(
            model=self._model,
            max_tokens=_LONGEST_ANSWER,
            # The instructions are the same every time, so they are kept ready for an hour.
            system=[
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                }
            ],
            messages=turns,  # type: ignore[arg-type]
            output_config={"format": {"type": "json_schema", "schema": schema}, "effort": "high"},
            **more,
        ) as stream:
            message = stream.get_final_message()
        match message.stop_reason:
            case "end_turn":
                pass
            case "refusal":
                raise AiFailed("The AI declined this request. Try describing it differently")
            case "max_tokens" | "model_context_window_exceeded":
                raise AiFailed("The strategy is too long for one answer. Try a simpler version")
            case _:
                raise AiBusy("The AI gave an answer that could not be used")
        text = next((b.text for b in reversed(message.content) if b.type == "text"), "")
        try:
            data = json.loads(text)
        except ValueError:
            raise AiBusy("The AI gave an answer that could not be read") from None
        usage = message.usage
        read = usage.input_tokens + (usage.cache_read_input_tokens or 0)
        read += usage.cache_creation_input_tokens or 0
        return Answer(data, message.content, read, usage.output_tokens)


def save_key(session: Session, key: str, model: Model, by: str) -> None:
    row = session.get(AiSettings, 1) or AiSettings(id=1)
    row.key_encrypted = encrypt(key, context=_CONTEXT)
    row.model, row.model_name, row.saved_by = model.id, model.name, by
    session.add(row)


def saved_key(session: Session) -> str | None:
    row = session.get(AiSettings, 1)
    return decrypt(row.key_encrypted, context=_CONTEXT) if row else None


def connect(session: Session) -> Claude | None:
    row = session.get(AiSettings, 1)
    if row is None:
        return None
    return Claude(decrypt(row.key_encrypted, context=_CONTEXT), row.model)


type MakeClaude = Callable[[str, str], Claude]
