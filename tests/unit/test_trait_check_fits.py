"""Fit choices of the field check (trait_check.fit_choices and friends)."""

import numpy as np
import pandas as pd

from gemini.rest_api.controllers.trait_check import (
    date_table, fit_choices, fit_coefficients, genotype_share, predict,
)


def _pairs(slopes, n_geno=8, reps=2, bias=None, noise=0.5, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for d, b in slopes.items():
        for g in range(n_geno):
            for r in range(reps):
                x = float(rng.uniform(5, 50))
                y = b * x + (bias or {}).get(g, 0.0) + float(rng.normal(0, noise))
                rows.append({"date": d, "plot": f"{g}-{r}", "accession": f"G{g}", "x": x, "y": y})
    return pd.DataFrame(rows)


def test_dates_that_disagree_recommend_a_line_per_date():
    p = _pairs({"2026-07-13": 1.0, "2026-09-01": 0.3})
    out = fit_choices(p, "annotated")
    by = {f["key"]: f for f in out["fits"]}
    assert out["dates_disagree"]
    assert out["recommended"] == "per_date"
    assert by["per_date"]["scores"]["new_genotypes"] > by["one_line"]["scores"]["new_genotypes"]
    # A line per date cannot be scored on dates it has no line for.
    assert by["per_date"]["scores"]["new_dates"] is None
    flags = {r["date"]: r.get("flag") for r in out["date_table"]}
    assert set(flags) == {"2026-07-13", "2026-09-01"}


def test_annotations_never_offer_a_genotype_shift():
    p = _pairs({"2026-07-13": 1.0}, bias={0: 10, 1: -10})
    by = {f["key"]: f for f in fit_choices(p, "annotated")["fits"]}
    assert not by["per_genotype"]["allowed"]
    assert "visible" in by["per_genotype"]["reason"]


def test_field_reference_shows_genotype_bias_and_allows_a_shift():
    bias = {g: (g - 3.5) * 4 for g in range(8)}
    p = _pairs({"2025-08-08": 1.5}, bias=bias)
    out = fit_choices(p, "field")
    by = {f["key"]: f for f in out["fits"]}
    assert out["genotype_share"]["share"] > 0.5
    assert by["per_genotype"]["allowed"]
    assert by["per_genotype"]["scores"]["other_plots"] > by["one_line"]["scores"]["other_plots"]
    # Never chosen for the person: it changes rankings.
    assert out["recommended"] != "per_genotype"
    assert not by["per_date"]["allowed"]  # one date


def test_a_genotype_shift_is_shrunk_by_its_number_of_plots():
    p = _pairs({"2025-08-08": 1.0}, reps=1, bias={0: 20}, noise=0.01)
    one = fit_coefficients(p, "per_genotype")["per_genotype"]["G0"]
    p2 = _pairs({"2025-08-08": 1.0}, reps=2, bias={0: 20}, noise=0.01)
    two = fit_coefficients(p2, "per_genotype")["per_genotype"]["G0"]
    assert 0 < one < two < 20


def test_per_date_predicts_checked_dates_only():
    p = _pairs({"2026-07-13": 1.0, "2026-08-31": 2.0})
    coef = fit_coefficients(p, "per_date")
    assert predict(coef, 10.0, "2026-07-13") is not None
    assert predict(coef, 10.0, "2026-10-01") is None
    # Pulled toward the overall line: between the two dates' own slopes.
    assert 1.0 < coef["per_date"]["2026-07-13"][1] < coef["per_date"]["2026-08-31"][1] < 2.0


def test_ratio_goes_through_zero():
    p = _pairs({"2026-07-13": 0.8})
    coef = fit_coefficients(p, "ratio")
    assert coef["intercept"] == 0.0 and abs(coef["slope"] - 0.8) < 0.05


def test_a_date_far_off_the_others_is_flagged():
    p = _pairs({"2026-07-13": 1.0, "2026-08-10": 1.0, "2026-08-31": 1.0, "2026-09-01": 0.25})
    rows = {r["date"]: r for r in date_table(p)}
    assert rows["2026-09-01"].get("flag") == "disagrees"
    assert rows["2026-07-13"].get("flag") is None


def test_genotype_share_needs_repeated_genotypes():
    p = _pairs({"2026-07-13": 1.0}, reps=1)
    assert genotype_share(p)["share"] is None
