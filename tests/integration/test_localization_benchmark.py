from benchmarks.scenarios.localization import score


def test_development_scenarios(tmp_path):
    results = score(tmp_path)
    assert results["total"] == 4
    assert results["top_1_hits"] == results["top_3_hits"] == 4, results
    assert results["top_1_misses"] == results["top_3_misses"] == []
