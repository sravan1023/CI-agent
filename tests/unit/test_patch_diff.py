import pytest

from ci_agent.patches.diff import EditScope, PatchPolicyError, apply_candidate


PATH = "src/rule.py"
SOURCE = b"def eligible(amount):\n    return amount > 50\n"
HEADERS = b"--- a/src/rule.py\n+++ b/src/rule.py\n"
DIFF = HEADERS + b"@@ -2 +2 @@\n-    return amount > 50\n+    return amount >= 50\n"
SCOPE = EditScope(frozenset({2}), frozenset({1, 2}))


def test_patch_applies_to_exact_source_with_context_and_coordinates():
    patch = HEADERS + b"@@ -1,2 +1,2 @@\n def eligible(amount):\n-    return amount > 50\n+    return amount >= 50\n"
    result = apply_candidate(SOURCE, patch, PATH, SCOPE)
    assert result.content == SOURCE.replace(b">", b">=")
    assert (result.added, result.removed) == (1, 1)


@pytest.mark.parametrize(("patch", "diagnostic"), [
    (DIFF.replace(b"return amount > 50", b"return amount > 51"), "apply exactly"),
    (DIFF.replace(b"@@ -2 +2 @@", b"@@ -2 +1 @@"), "coordinates"),
    (DIFF + DIFF.replace(b"src/rule.py", b"src/extra.py"), "hunk|extra file"),
    (DIFF.replace(b"a/src/rule.py", b"a/../rule.py"), "confirmed source path"),
    (DIFF.replace(b"+    return amount >= 50", b"+    pytest.skip('hide failure')"), "suppression"),
    (DIFF.replace(b"+    return amount >= 50", b"+    return ("), "parse as Python"),
    (DIFF.replace(b"+    return amount >= 50", b"+    return amount >= 50\r    return True"), "control characters"),
    (DIFF.replace(b"+    return amount >= 50", b"+    return 'ghp_0123456789abcdefghijklmnopqrstuvwxyz'"), "sensitive"),
    (DIFF.replace(b"+    return", b"+\0    return"), "binary data"),
    (HEADERS + b"@@ -1 +1 @@\n-def eligible(amount):\n+def unrelated(amount):\n", "line range"),
    (HEADERS + b"@@ -1,0 +2,51 @@\n" + b"+    pass\n" * 51, "50 changed"),
])
def test_patch_rejects_out_of_scope_or_malformed_edits(patch, diagnostic):
    with pytest.raises(PatchPolicyError, match=diagnostic):
        apply_candidate(SOURCE, patch, PATH, SCOPE)


@pytest.mark.parametrize("path", ["tests/test_rule.py", "src/conftest.py", "setup.py", "pyproject.toml", "src/../rule.py"])
def test_patch_rejects_test_and_configuration_paths(path):
    with pytest.raises(PatchPolicyError, match="allowed source paths"):
        apply_candidate(SOURCE, DIFF.replace(PATH.encode(), path.encode()), path, SCOPE)


def test_patch_preserves_exact_crlf_and_end_of_file_without_newline():
    source = SOURCE.replace(b"\n", b"\r\n").rstrip(b"\r\n")
    patch = HEADERS + (
        b"@@ -1,2 +1,2 @@\n def eligible(amount):\r\n"
        b"-    return amount > 50\n\\ No newline at end of file\n"
        b"+    return amount >= 50\n\\ No newline at end of file\n"
    )
    assert apply_candidate(source, patch, PATH, SCOPE).content == source.replace(b">", b">=")
