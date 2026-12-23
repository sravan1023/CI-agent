"""Deterministic offline example for the shipping development fixture."""

from ci_agent.ai.provider import HypothesisRequest, ProviderResponse
from ci_agent.investigation.models import DraftHypothesis, DraftResponse, Prediction


class ScriptedProvider:
    model = "shipping-fixture-v1"

    def generate(self, request: HypothesisRequest, timeout: float) -> ProviderResponse:
        by_kind = {}
        for item in request.evidence:
            if item.kind == "diff" and (
                item.path != "src/shipping.py" or "-    return cents >= 5000" not in item.text
                or "+    return cents > 5000" not in item.text
            ):
                continue
            if item.kind == "test" and (
                item.path != "tests/test_shipping.py" or "assert qualifies_for_free_shipping(5000)" not in item.text
            ):
                continue
            if item.kind == "requirement" and "5,000 cents or more" not in item.text:
                continue
            by_kind.setdefault(item.kind, item.id)
        if not {"failure", "diff", "test", "requirement"} <= by_kind.keys():
            return ProviderResponse(DraftResponse(
                request_id=request.request_id, hypotheses=[],
                abstention="The scripted provider needs the shipping assertion, its test, the requirement, and the comparison diff.",
            ).model_dump_json(), self.model)
        condition = "Restore only the inclusive comparison and rerun the exact-threshold test in the same environment."
        passes = "The exact-threshold test passes."
        fails = "The same assertion still fails after the comparison is restored."
        hypotheses = [
            DraftHypothesis(
                mechanism="The shipping comparison excludes orders of exactly 5,000 cents.",
                location_evidence_id=by_kind["diff"],
                supporting_evidence_ids=[by_kind[key] for key in ("diff", "failure", "requirement")],
                conflicting_evidence_ids=[],
                prediction=Prediction(
                    condition=condition, expected_observation=passes, falsifying_observation=fails,
                ),
            ),
            DraftHypothesis(
                mechanism="A changed test expectation independently rejects the intended shipping behavior at exactly 5,000 cents.",
                location_evidence_id=by_kind["test"], supporting_evidence_ids=[by_kind["failure"]],
                conflicting_evidence_ids=[by_kind["test"], by_kind["requirement"], by_kind["diff"]],
                prediction=Prediction(
                    condition=condition,
                    expected_observation=fails, falsifying_observation=passes,
                ),
            ),
        ]
        return ProviderResponse(DraftResponse(
            request_id=request.request_id, hypotheses=hypotheses, abstention=None,
        ).model_dump_json(), self.model)
