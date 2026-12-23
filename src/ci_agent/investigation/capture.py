"""Keep the original failures and hypotheses with their experiment plan."""

from ci_agent.investigation.case import CaseSummary, FailureSubject
from ci_agent.investigation.plan_models import ExperimentPlan
from ci_agent.models import Analysis


def capture_case(analysis: Analysis, plan: ExperimentPlan) -> CaseSummary:
    locations = {item.failure_id: item for item in analysis.localization.failures} if analysis.localization else {}
    hypotheses = {
        item.failure_id: item.hypotheses for item in analysis.hypotheses.failures
    } if analysis.hypotheses else {}
    mappings = {}
    if analysis.repository:
        mappings = {
            item.failure_id: item.path for item in analysis.repository.mappings
            if item.kind == "test" and item.path and not item.issue
        }
    subjects = []
    for failure in analysis.failures:
        localized = locations.get(failure.id)
        test = failure.test_id
        if test and failure.id in mappings:
            test = mappings[failure.id] + "::" + test.partition("::")[2]
        subjects.append(FailureSubject(
            id=failure.id, signature=failure.signature, test_id=test, category=failure.category,
            suspects=[item.path for item in localized.suspects] if localized else [],
            evidence=localized.evidence if localized else [],
            hypotheses=hypotheses.get(failure.id, []),
        ))
    return CaseSummary(job=analysis.job, revision=plan.investigated_revision, failures=subjects)
