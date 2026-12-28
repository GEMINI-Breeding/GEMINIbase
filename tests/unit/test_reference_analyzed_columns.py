"""Field Measurements: a reference sheet records which columns are also traits."""
from gemini.rest_api.controllers.reference_data import _analyzed_columns


def test_analyzed_columns_keeps_only_the_sheets_trait_columns():
    got = _analyzed_columns('["pod_count", "other", 3]', ["pod_count", "dry_pod_count"])
    assert got == {"analyzed_columns": ["pod_count"]}


def test_analyzed_columns_ignores_missing_or_bad_input():
    assert _analyzed_columns(None, ["a"]) == {}
    assert _analyzed_columns("not json", ["a"]) == {}
    assert _analyzed_columns('{"a": 1}', ["a"]) == {}
    assert _analyzed_columns('["b"]', ["a"]) == {}
