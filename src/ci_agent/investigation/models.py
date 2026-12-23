"""Provider-independent hypothesis records and response contract."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from ci_agent.redaction import clean

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=110)]


def _single_line(value):
    return " ".join(clean(value).split()) if isinstance(value, str) else value


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Prediction(StrictRecord):
    condition: ShortText
    expected_observation: ShortText
    falsifying_observation: ShortText

    @field_validator("condition", "expected_observation", "falsifying_observation", mode="before")
    @classmethod
    def sanitize(cls, value):
        return _single_line(value)


class DraftHypothesis(StrictRecord):
    mechanism: ShortText
    location_evidence_id: Identifier | None
    supporting_evidence_ids: Annotated[list[Identifier], Field(min_length=1, max_length=8)]
    conflicting_evidence_ids: Annotated[list[Identifier], Field(max_length=8)]
    prediction: Prediction

    @field_validator("mechanism", mode="before")
    @classmethod
    def sanitize(cls, value):
        return _single_line(value)


class DraftResponse(StrictRecord):
    request_id: Identifier
    hypotheses: Annotated[list[DraftHypothesis], Field(max_length=3)]
    abstention: ShortText | None

    @field_validator("abstention", mode="before")
    @classmethod
    def sanitize(cls, value):
        return _single_line(value)


class HypothesisLocation(BaseModel):
    path: str
    start_line: int | None = None
    end_line: int | None = None
    evidence_id: str


class Hypothesis(BaseModel):
    id: str
    failure_id: str
    mechanism: str
    location: HypothesisLocation | None
    supporting_evidence_ids: list[str]
    conflicting_evidence_ids: list[str]
    prediction: Prediction


class FailureHypotheses(BaseModel):
    failure_id: str
    status: Literal["generated", "abstained", "blocked", "unavailable"]
    revision: str | None = None
    request_id: str | None = None
    model: str | None = None
    attempts: int = 0
    input_evidence_ids: list[str] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)


class HypothesisReport(BaseModel):
    schema_version: Literal[1] = 1
    provider: Literal["scripted", "openai"]
    prompt_version: str
    failures: list[FailureHypotheses]
