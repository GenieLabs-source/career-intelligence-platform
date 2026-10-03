from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence


class ProviderError(RuntimeError):
    """Base error for normalized AI provider failures."""


class ProviderConfigurationError(ProviderError):
    """Raised when the selected provider is missing required configuration."""


class UnknownProviderError(ProviderConfigurationError):
    """Raised when no adapter has been registered for a provider name."""


class ProviderResponseError(ProviderError):
    """Raised when a provider returns an unusable response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        response: AIResponse | None = None,
        attempts: int = 1,
        billing_status: Literal["unknown", "not_billed", "billed"] = "unknown",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.response = response
        self.attempts = attempts
        self.billing_status = billing_status


@dataclass(frozen=True)
class AIResponse:
    text: str
    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def usage_is_estimated(self) -> bool:
        """Whether any token count came from a local estimate."""

        usage_source = str(self.metadata.get("usage_source") or "").casefold()
        return bool(
            self.metadata.get("usage_estimated", False)
            or self.metadata.get("input_tokens_estimated", False)
            or self.metadata.get("output_tokens_estimated", False)
            or usage_source in {"estimated", "mixed"}
            or self.input_tokens <= 0
            or self.output_tokens <= 0
        )


def normalize_token_usage(
    *,
    input_tokens: int,
    output_tokens: int,
    messages: Sequence[Mapping[str, Any]],
    system: str,
    response_text: str,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[int, int, dict[str, Any]]:
    """Make absent usage explicit and conservatively estimate missing counts."""
    normalized_metadata = dict(metadata or {})
    _validate_token_count(input_tokens, "input_tokens")
    _validate_token_count(output_tokens, "output_tokens")
    input_tokens = int(input_tokens)
    output_tokens = int(output_tokens)
    if "estimated_cost_usd" in normalized_metadata:
        _validate_nonnegative_finite_number(
            normalized_metadata["estimated_cost_usd"],
            "estimated_cost_usd",
        )
    missing_input = input_tokens <= 0
    missing_output = output_tokens <= 0

    if missing_input:
        request_text = "\n".join(
            [system, *(content_text(message.get("content", "")) for message in messages)]
        )
        input_tokens = _estimate_text_tokens(request_text) + sum(
            _ATTACHMENT_TOKEN_ESTIMATE * attachment_count(message.get("content"))
            for message in messages
        )
    if missing_output:
        output_tokens = _estimate_text_tokens(response_text)

    if missing_input and missing_output:
        usage_source = "estimated"
    elif missing_input or missing_output:
        usage_source = "mixed"
    else:
        usage_source = str(normalized_metadata.get("usage_source") or "provider")

    previously_estimated = bool(normalized_metadata.get("usage_estimated", False))
    normalized_metadata.update({
        "usage_source": usage_source,
        "usage_estimated": previously_estimated or missing_input or missing_output,
        "input_tokens_estimated": bool(
            normalized_metadata.get("input_tokens_estimated", False) or missing_input
        ),
        "output_tokens_estimated": bool(
            normalized_metadata.get("output_tokens_estimated", False) or missing_output
        ),
    })
    return input_tokens, output_tokens, normalized_metadata


def _validate_token_count(value: Any, name: str) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or value < 0
        or not float(value).is_integer()
    ):
        raise ProviderResponseError(
            f"AI provider returned invalid {name}; expected a non-negative integer"
        )


def _validate_nonnegative_finite_number(value: Any, name: str) -> None:
    if isinstance(value, bool):
        raise ProviderResponseError(
            f"AI provider returned invalid {name}; expected a finite non-negative number"
        )
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ProviderResponseError(
            f"AI provider returned invalid {name}; expected a finite non-negative number"
        ) from exc
    if not math.isfinite(number) or number < 0.0:
        raise ProviderResponseError(
            f"AI provider returned invalid {name}; expected a finite non-negative number"
        )


def _estimate_text_tokens(text: str) -> int:
    # Four characters per token is a deliberately simple, provider-neutral estimate.
    return max(1, (len(text) + 3) // 4)


# A page image or a document page costs on the order of 1,600 input tokens on
# the providers this gateway speaks to. Counting its base64 as text would bill
# a one-page scan as if it were a novel.
_ATTACHMENT_TOKEN_ESTIMATE = 1600


def content_text(content: Any) -> str:
    """The text of a message: the string itself, or its text parts joined.

    A message's content is a string, or - when it carries an image or a
    document - a list of OpenAI-style parts ({"type": "text", ...},
    {"type": "image_url", ...}, {"type": "file", ...}).
    """
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, Mapping) and part.get("type") == "text"
        )
    return "" if content is None else str(content)


def attachment_count(content: Any) -> int:
    """How many non-text parts (images, documents) a message carries."""
    if not isinstance(content, list):
        return 0
    return sum(
        1
        for part in content
        if isinstance(part, Mapping) and part.get("type") != "text"
    )


def was_truncated(response: Any) -> bool:
    """True when the provider stopped because it ran out of output budget.

    OpenAI-compatible providers report `finish_reason='length'`; the native
    Anthropic adapter reports `stop_reason='max_tokens'`. Either means the
    answer is incomplete, which is a different failure from a malformed one.
    """
    metadata = getattr(response, "metadata", None) or {}
    return (
        str(metadata.get("finish_reason") or "").lower() == "length"
        or str(metadata.get("stop_reason") or "").lower() == "max_tokens"
    )


def extract_json(text: str) -> Any:
    """Parse JSON from plain text or a fenced/explanatory model response."""
    raw = text.strip()
    if raw.startswith("```"):
        first_newline = raw.find("\n")
        if first_newline >= 0:
            raw = raw[first_newline + 1 :]
        if raw.endswith("```"):
            raw = raw[:-3].strip()

    try:
        return json.loads(raw)
    except json.JSONDecodeError as direct_error:
        for index, character in enumerate(raw):
            if character not in "[{":
                continue
            end = _balanced_json_end(raw, index)
            if end is None:
                raise ProviderResponseError(
                    "AI provider returned invalid JSON"
                ) from direct_error
            try:
                return json.loads(raw[index:end])
            except json.JSONDecodeError:
                continue
        raise ProviderResponseError("AI provider returned invalid JSON") from direct_error


def _balanced_json_end(text: str, start: int) -> int | None:
    closing = {"{": "}", "[": "]"}
    stack = [closing[text[start]]]
    in_string = False
    escaped = False

    for index in range(start + 1, len(text)):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue

        if character == '"':
            in_string = True
        elif character in closing:
            stack.append(closing[character])
        elif character in "}]":
            if not stack or character != stack.pop():
                return None
            if not stack:
                return index + 1

    return None
