"""Request and response models for the public HTTP API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: Version of the JSON shapes documented in ``docs/integration.md``. It changes
#: only when a field is removed, renamed or changes meaning.
SCHEMA_VERSION = 1


class ChatMessage(BaseModel):
    """One message in a conversation."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=200_000)


class ChatRequest(BaseModel):
    """Body of ``POST /v1/chat``.

    The provider is chosen by the gateway operator. ``model`` is optional: when
    omitted the operator's configured model is used, so the same request works
    against any backend. A named model must be one the operator has listed and
    one the calling key is allowed to use.
    """

    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    max_tokens: int | None = Field(default=None, ge=1, le=64_000)
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@/-]*$",
        description="Model to use instead of the gateway's default, if permitted.",
    )
    cache: bool = Field(default=True, description="Set false to bypass the response cache.")


class Usage(BaseModel):
    """Token counts reported by the provider for one call."""

    input_tokens: int = 0
    output_tokens: int = 0


class ChatResponse(BaseModel):
    """Body returned by ``POST /v1/chat``."""

    id: str
    provider: str
    model: str
    content: str
    finish_reason: str
    usage: Usage
    cached: bool = False
    schema_version: int = SCHEMA_VERSION


class ModelUsage(BaseModel):
    """Usage totals for one provider/model pair."""

    provider: str
    model: str
    requests: int
    cache_hits: int
    input_tokens: int
    output_tokens: int
    estimated_cost: float | None = Field(
        default=None, description="Present only when the model has a configured price."
    )


class BudgetStatus(BaseModel):
    """Where a client stands against its token budget for the current month."""

    monthly_tokens: int
    used_tokens: int
    resets_at: str = Field(description="Start of the next UTC calendar month (ISO 8601).")


class UsageResponse(BaseModel):
    """Body returned by ``GET /v1/usage`` for the calling key."""

    client: str
    requests: int
    cache_hits: int
    input_tokens: int
    output_tokens: int
    by_model: list[ModelUsage]
    since: str | None = Field(
        default=None, description="Start of the reporting window, when one was requested."
    )
    estimated_cost: float | None = Field(
        default=None,
        description=(
            "Present only when GATEWAY_PRICES is set. Sums the models that have a"
            " price; models listed in unpriced_models add nothing."
        ),
    )
    unpriced_models: list[str] | None = Field(
        default=None, description="Models with usage but no configured price."
    )
    budget: BudgetStatus | None = Field(
        default=None, description="Present only when the key has a monthly budget."
    )
    schema_version: int = SCHEMA_VERSION
