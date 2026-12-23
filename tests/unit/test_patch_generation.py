import json
from types import SimpleNamespace

import pytest

from ci_agent.patches.diff import PatchPolicyError
from ci_agent.investigation.case import FailureDecision
from ci_agent.patches.generate import _decode, propose_patch
from ci_agent.patches.models import PatchRequest
from ci_agent.patches.provider import OpenAIPatchProvider


@pytest.fixture
def request_data():
    return PatchRequest(
        request_id="patch-request", failure_id="failure-1", base_revision="a" * 40,
        path="src/shipping.py", start_line=2, end_line=2, editable_lines=[2], insertion_after=[1, 2],
        excerpt_start=1, source="def free_shipping(cents):\n    return cents > 5000\n",
        verified_restoration="def free_shipping(cents):\n    return cents >= 5000\n",
        mechanism="The threshold comparison excludes the boundary.", expected_behavior="Include $50 orders.",
        evidence_ids=["run-1", "run-3", "run-4"],
    )


def draft(request_data, **overrides):
    return {
        "request_id": request_data.request_id, "base_revision": request_data.base_revision,
        "diff": "--- a/src/shipping.py\n+++ b/src/shipping.py\n@@ -2 +2 @@\n"
                "-    return cents > 5000\n+    return cents >= 5000\n",
        "rationale": "Restore inclusive shipping.", "evidence_ids": ["run-3"], **overrides,
    }


@pytest.mark.parametrize(("overrides", "message"), [
    ({"base_revision": "b" * 40}, "stale revision"),
    ({"request_id": "other-request"}, "different request"),
    ({"evidence_ids": ["run-2"]}, "cite distinct evidence"),
    ({"evidence_ids": ["run-3", "run-3"]}, "cite distinct evidence"),
])
def test_patch_response_must_match_current_request_and_verdict(request_data, overrides, message):
    with pytest.raises(PatchPolicyError, match=message):
        _decode(json.dumps(draft(request_data, **overrides)), request_data)


def test_confirmed_external_failure_has_no_source_patch(tmp_path):
    failure = FailureDecision(
        failure_id="failure-1", test_id=None, signature="profile-failure", diagnosis="confirmed",
        reason="A required external service was unavailable.",
    )
    record = SimpleNamespace(plan=SimpleNamespace(id="investigation-1"), assessment=SimpleNamespace(failures=[failure]))
    store = SimpleNamespace(investigation=lambda: record)
    result = propose_patch(store, tmp_path, "failure-1", provider_name="openai", model="test-model")
    assert result.status == "ineligible" and result.candidate is None


def test_openai_patch_provider_uses_strict_structured_output(request_data):
    expected = draft(request_data)

    def transport(body, key, timeout):
        payload = json.loads(body)
        assert (key, timeout) == ("test-key", 3)
        assert payload["store"] is False and "tools" not in payload
        assert json.loads(payload["input"][1]["content"]) == request_data.model_dump()
        response_format = payload["text"]["format"]
        assert response_format["name"] == "ci_candidate_patch" and response_format["strict"] is True
        assert set(response_format["schema"]["required"]) == set(expected)
        return json.dumps({
            "status": "completed", "output": [{
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": json.dumps(expected)}],
            }],
        }).encode()

    result = OpenAIPatchProvider("test-key", "test-model", transport).generate(request_data, 3)
    assert _decode(result.payload, request_data).model_dump() == expected
