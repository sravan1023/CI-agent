"""The request boundary shared by local and remote inference."""

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from ci_agent.localization.models import ContextKind

PROMPT_VERSION = "ci-hypotheses-v1"


def unique_json_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated JSON field")
    return fields


class PromptEvidence(BaseModel):
    id: str
    kind: ContextKind
    path: str | None
    start_line: int | None
    end_line: int | None
    text: str


class HypothesisRequest(BaseModel):
    request_id: str
    failure_id: str
    category: str
    evidence: list[PromptEvidence]


@dataclass(frozen=True)
class ProviderResponse:
    payload: str
    model: str


class ProviderError(ValueError):
    def __init__(self, message: str, *, retryable: bool = False, refused: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.refused = refused


class HypothesisProvider(Protocol):
    model: str

    def generate(self, request: HypothesisRequest, timeout: float) -> ProviderResponse: ...
