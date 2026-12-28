"""Request and response models for the public HTTP API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    """One message in a conversation."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=200_000)


class ChatRequest(BaseModel):
    """Body of ``POST /v1/chat``.

    The provider and model are chosen by the gateway operator, not the caller,
    so the same request works against any backend.
    """

    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    max_tokens: int | None = Field(default=None, ge=1, le=64_000)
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


class ModelUsage(BaseModel):
    """Usage totals for one provider/model pair."""

    provider: str
    model: str
    requests: int
    cache_hits: int
    input_tokens: int
    output_tokens: int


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
    budget: BudgetStatus | None = Field(
        default=None, description="Present only when the key has a monthly budget."
    )
