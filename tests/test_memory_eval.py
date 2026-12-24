"""Memory evaluation remains deterministic and independent of external APIs."""

from evals import memory


def test_memory_suite_covers_lifecycle_consistency_and_authorization():
    result = memory.evaluate()
    assert result["summary"]["total"] == 36
    assert result["summary"]["passed"] == 36
    assert result["summary"]["categories"] == {
        "authorization": {"total": 6, "passed": 6},
        "consistency": {"total": 12, "passed": 12},
        "lifecycle": {"total": 12, "passed": 12},
        "recall_scope": {"total": 6, "passed": 6},
    }
