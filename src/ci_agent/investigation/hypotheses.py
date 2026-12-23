"""Generate and validate competing explanations for one failure at a time."""

import json
import os
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from uuid import uuid4

from ci_agent.ai.openai import OpenAIProvider
from ci_agent.ai.provider import (
    PROMPT_VERSION, HypothesisProvider, HypothesisRequest, PromptEvidence, ProviderError, unique_json_fields,
)
from ci_agent.ai.scripted import ScriptedProvider
from ci_agent.investigation.models import DraftResponse, FailureHypotheses, Hypothesis, HypothesisLocation, HypothesisReport
from ci_agent.localization.models import EvidenceReference, FailureLocalization
from ci_agent.models import Analysis, FailureRecord
from ci_agent.redaction import clean

ProviderName = Literal["scripted", "openai"]
MAX_ATTEMPTS = 2
MAX_CALLS = 6
CALL_TIMEOUT = 12.0
TOTAL_TIMEOUT = 45.0
MAX_DRAFT_CHARS = 12000
_EVIDENCE_WEIGHT = {"failure": 1, "test": 2, "requirement": 2, "source": 2, "diff": 3, "configuration": 2}


def repository_allowed(repo: Path | None, setting: str) -> bool:
    if repo is None or not setting or len(setting) > 8192:
        return False
    try:
        allowed = json.loads(setting)
        if not isinstance(allowed, list) or not all(isinstance(item, str) and Path(item).is_absolute() for item in allowed):
            return False
        return (repo / ".git").exists() and any(Path(item).resolve() == repo for item in allowed)
    except (ValueError, OSError, RuntimeError):
        return False


def _request(
    failure: FailureRecord, localized: FailureLocalization,
) -> tuple[HypothesisRequest, dict[str, EvidenceReference]]:
    request_id = uuid4().hex
    refs = {ref.id: ref for ref in localized.evidence}
    included = {}
    items = []
    remaining = 6000
    for item in localized.context.items[:12]:
        ref = refs.get(item.evidence_id)
        if ref is None or remaining <= 0:
            continue
        text = clean(item.text).strip()[:min(1000, remaining)]
        if not text or "PRIVATE KEY-----" in text:
            continue
        identifier = f"{request_id}:{ref.id}"
        if identifier in included:
            continue
        included[identifier] = ref
        path = clean(ref.path) if ref.path else None
        items.append(PromptEvidence(
            id=identifier, kind=item.kind, path=path if path and len(path) <= 500 else None,
            start_line=ref.start_line, end_line=ref.end_line, text=text,
        ))
        remaining -= len(text)
    return HypothesisRequest(request_id=request_id, failure_id=failure.id, category=failure.category, evidence=items), included


def _normalized(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


def _validated(
    payload: str, request: HypothesisRequest, included: dict[str, EvidenceReference],
) -> tuple[list[Hypothesis], str | None]:
    if not isinstance(payload, str) or len(payload) > MAX_DRAFT_CHARS:
        raise ProviderError("The hypothesis response exceeded the size limit.", retryable=True)
    try:
        draft = DraftResponse.model_validate(json.loads(payload, object_pairs_hook=unique_json_fields))
    except (ValueError, RecursionError):
        raise ProviderError("The provider returned an invalid hypothesis response.", retryable=True) from None
    if draft.request_id != request.request_id:
        raise ProviderError("The response belongs to a different hypothesis request.", retryable=True)
    if bool(draft.hypotheses) == bool(draft.abstention):
        raise ProviderError("The response must contain hypotheses or an abstention.", retryable=True)
    if draft.abstention:
        return [], draft.abstention

    weights = {item.id: _EVIDENCE_WEIGHT[item.kind] for item in request.evidence}
    located = {item.id for item in request.evidence if item.path}
    seen_mechanisms = set()
    seen_predictions = set()
    validated = []
    for proposal in draft.hypotheses:
        supporting, conflicting = proposal.supporting_evidence_ids, proposal.conflicting_evidence_ids
        citations = [*supporting, *conflicting]
        if len(citations) != len(set(citations)):
            raise ProviderError("The response repeats a citation or gives it conflicting roles.", retryable=True)
        if any(identifier not in included for identifier in citations):
            raise ProviderError("The response cited evidence outside this failure's input.", retryable=True)
        location = None
        if proposal.location_evidence_id is not None:
            anchor = included.get(proposal.location_evidence_id)
            if anchor is None or proposal.location_evidence_id not in located:
                raise ProviderError("The response cited an invalid location.", retryable=True)
            location = HypothesisLocation(
                path=anchor.path, start_line=anchor.start_line, end_line=anchor.end_line, evidence_id=anchor.id,
            )
        mechanism = _normalized(proposal.mechanism)
        prediction = proposal.prediction
        condition = _normalized(prediction.condition)
        expected = _normalized(prediction.expected_observation)
        falsifier = _normalized(prediction.falsifying_observation)
        if not all((mechanism, condition, expected, falsifier)) or expected == falsifier:
            raise ProviderError("A hypothesis needs a distinct prediction and falsifier.", retryable=True)
        if mechanism in seen_mechanisms or (condition, expected) in seen_predictions:
            raise ProviderError("The response returned duplicate explanations or predictions.", retryable=True)
        seen_mechanisms.add(mechanism)
        seen_predictions.add((condition, expected))
        fit = sum(weights[identifier] for identifier in supporting) - sum(weights[identifier] for identifier in conflicting)
        validated.append((fit, mechanism, proposal, location))
    validated.sort(key=lambda item: (-item[0], item[3] is None, item[1]))
    return [
        Hypothesis(
            id=f"{request.failure_id}-h{index}", failure_id=request.failure_id, mechanism=proposal.mechanism,
            location=location, supporting_evidence_ids=[included[key].id for key in proposal.supporting_evidence_ids],
            conflicting_evidence_ids=[included[key].id for key in proposal.conflicting_evidence_ids],
            prediction=proposal.prediction,
        )
        for index, (_, _, proposal, location) in enumerate(validated, 1)
    ], None


def generate_hypotheses(
    analysis: Analysis, provider_name: ProviderName, provider: HypothesisProvider | None,
    blocked_reason: str | None = None,
) -> HypothesisReport:
    """Analyze each localized failure with an already configured provider."""
    localization = analysis.localization
    localized = {item.failure_id: item for item in localization.failures} if localization else {}
    report = HypothesisReport(provider=provider_name, prompt_version=PROMPT_VERSION, failures=[])
    calls = 0
    deadline = time.monotonic() + TOTAL_TIMEOUT
    for failure in analysis.failures:
        result = FailureHypotheses(
            failure_id=failure.id, status="blocked", revision=localization.revision if localization else None,
            model=provider.model if provider else None,
        )
        report.failures.append(result)
        entry = localized.get(failure.id)
        if blocked_reason:
            result.diagnostics.append(blocked_reason)
        elif provider is None:
            result.diagnostics.append("No hypothesis provider is configured.")
        elif entry is None:
            result.diagnostics.append("Load repository context for this failure before generating hypotheses.")
        elif entry.status in {"revision_conflict", "revision_unavailable"} or localization.exploratory:
            result.diagnostics.append("Select a tested revision with consistent evidence before generating hypotheses.")
        else:
            request, included = _request(failure, entry)
            if not request.evidence:
                result.status = "abstained"
                result.diagnostics.append("The bounded context has no evidence to cite.")
                continue
            for _ in range(MAX_ATTEMPTS):
                remaining = deadline - time.monotonic()
                if calls >= MAX_CALLS or remaining <= 0:
                    result.diagnostics.append("The hypothesis request budget was exhausted.")
                    break
                result.request_id = request.request_id
                result.input_evidence_ids = [ref.id for ref in included.values()]
                result.attempts += 1
                calls += 1
                try:
                    response = provider.generate(request, min(remaining, CALL_TIMEOUT))
                    result.model = clean(response.model)
                    result.hypotheses, abstention = _validated(response.payload, request, included)
                    result.status = "abstained" if abstention else "generated"
                    if abstention:
                        result.diagnostics.append(abstention)
                    break
                except ProviderError as error:
                    result.status = "abstained" if error.refused else "unavailable"
                    result.diagnostics.append(str(error))
                    if not error.retryable:
                        break
    return report


def run_hypotheses(
    analysis: Analysis, provider: ProviderName, model: str | None = None, *,
    settings: Mapping[str, str] | None = None,
) -> HypothesisReport:
    """Apply operator policy before constructing a remote provider."""
    if provider == "scripted":
        return generate_hypotheses(analysis, provider, ScriptedProvider())
    if provider != "openai":
        raise ValueError("Unknown hypothesis provider.")
    env = os.environ if settings is None else settings
    if not repository_allowed(analysis._repo_path, env.get("CI_AGENT_REMOTE_REPOS", "")):
        return generate_hypotheses(
            analysis, provider, None, "Remote inference is disabled for this repository by local policy.",
        )
    try:
        adapter = OpenAIProvider(env.get("OPENAI_API_KEY", ""), model or "")
    except ProviderError as error:
        return generate_hypotheses(analysis, provider, None, str(error))
    return generate_hypotheses(analysis, provider, adapter)
