"""Typed HTTP contracts for Gateway governance."""


from pydantic import AliasChoices, BaseModel, ConfigDict, Field

IDENTIFIER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
POLICY_NAME_PATTERN = r"^[A-Za-z][A-Za-z0-9_]{0,47}$"


class RateConfigRequest(BaseModel):
    """One ``RateConfig`` — the semantic bounds are checked by the service so the
    console gets a ``detail.reason`` instead of a pydantic location list."""

    model_config = ConfigDict(extra="forbid")

    rate: float
    period: str


class RateLimitEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dimensions: dict[str, str]
    requests: list[RateConfigRequest] | None = None
    tokens: list[RateConfigRequest] | None = None
    connections: list[RateConfigRequest] | None = None


class RateLimitCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dimension_keys: list[str] = Field(
        validation_alias=AliasChoices("dimension_keys", "dimensionKeys"),
    )
    entries: list[RateLimitEntryRequest]
    description: str | None = None


class RateLimitUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    entries: list[RateLimitEntryRequest]
    description: str | None = None
    # Immutable on AWS. Accepted here only so the service can answer 422 with a
    # reason instead of letting an ignored field pass silently.
    dimension_keys: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices("dimension_keys", "dimensionKeys"),
    )
