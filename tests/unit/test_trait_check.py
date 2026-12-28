"""Pure-helper tests for checking an image trait against field measurements."""

from datetime import date

import numpy as np
import pandas as pd
import pytest

from gemini.rest_api.controllers.trait_check import check, pair_records


def _image(dates, plots, f):
    rows = []
    for d in dates:
        for p, acc in plots:
            rows.append({
                "plot_number": p, "plot_row_number": None, "plot_column_number": None,
                "accession_name": acc, "collection_date": d, "count": f(d, p),
            })
    return pd.DataFrame(rows)


PLOTS = [(i, f"G{i % 4}") for i in range(1, 13)]


def test_dated_reference_pairs_with_the_nearest_flight_only():
    img = _image(["2026-08-10", "2026-08-17"], PLOTS, lambda d, p: float(p))
    ref = [{"plot_id": str(p), "traits": {"hand": 2.0 * p}} for p, _ in PLOTS]
    pairs = pair_records(img, "count", ref, "hand", ref_date=date(2026, 8, 18))
    assert set(pairs["date"]) == {"2026-08-17"}
    assert pairs["days_apart"].iloc[0] == 1
    assert len(pairs) == 12


def test_dated_reference_too_far_from_any_flight_pairs_nothing():
    img = _image(["2026-08-10"], PLOTS, lambda d, p: float(p))
    ref = [{"plot_id": str(p), "traits": {"hand": 1.0}} for p, _ in PLOTS]
    assert pair_records(img, "count", ref, "hand", ref_date=date(2026, 8, 20)).empty


def test_undated_reference_pairs_with_every_flight():
    img = _image(["2026-07-13", "2026-08-17"], PLOTS, lambda d, p: float(p))
    ref = [{"plot_id": p, "traits": {"yield": 10.0 * p}} for p, _ in PLOTS]
    pairs = pair_records(img, "count", ref, "yield")
    assert len(pairs) == 24
    assert pairs["days_apart"].isna().all()


def test_row_column_join_when_plot_ids_differ():
    img = pd.DataFrame([{
        "plot_number": 99, "plot_row_number": 2, "plot_column_number": 3,
        "accession_name": "A", "collection_date": "2026-08-17", "count": 5.0,
    }])
    ref = [{"plot_id": "x1", "plot_row": "2", "plot_column": "3", "traits": {"hand": 4}}]
    pairs = pair_records(img, "count", ref, "hand")
    assert pairs["y"].tolist() == [4.0]


def test_same_quantity_reports_scale_bias_and_calibration():
    # The image counts half of what is in the field, plus a little noise.
    rng = np.random.default_rng(0)
    dates = ["2026-08-10", "2026-08-17", "2026-08-24"]
    truth = {(d, p): 5.0 + 3 * p + 2 * i for i, d in enumerate(dates) for p, _ in PLOTS}
    rows = [{"date": d, "plot": str(p), "accession": a, "x": truth[(d, p)] / 2 + rng.normal(0, .3),
             "y": truth[(d, p)], "days_apart": 0} for d in dates for p, a in PLOTS]
    out = check(pd.DataFrame(rows), "same")
    assert out["status"] == "ok"
    o = out["overall"]
    assert o["spearman"] > 0.95
    assert o["bias"] < 0  # the image undercounts
    assert abs(o["slope"] - 2) < 0.2  # the scale is off by two
    cal = out["calibration"]
    assert cal["held_out"]["held_out_by"] == "date"
    assert cal["held_out"]["rmse"] < 1.5
    assert len(out["dates"]) == 3


def test_related_quantity_reports_correlations_only():
    rows = [{"date": "2026-07-13", "plot": str(p), "accession": a, "x": float(p),
             "y": 80.0 - p, "days_apart": None} for p, a in PLOTS]
    out = check(pd.DataFrame(rows), "related")
    o = out["overall"]
    assert o["spearman"] == -1.0
    assert "bias" not in o and "calibration" not in out
    assert o["n_genotypes"] == 4


def test_single_date_calibration_holds_out_groups_of_plots():
    rows = [{"date": "2026-08-17", "plot": str(p), "accession": a, "x": float(p),
             "y": 2.0 * p + 1, "days_apart": 0} for p, a in PLOTS]
    out = check(pd.DataFrame(rows), "same")
    assert out["calibration"]["held_out"]["held_out_by"] == "plots"
    assert out["calibration"]["held_out"]["rmse"] < 1e-6


def test_no_pairs():
    empty = pd.DataFrame(columns=["date", "plot", "accession", "x", "y", "days_apart"])
    assert check(empty, "same")["status"] == "no_pairs"


def test_undated_reference_names_the_date_that_ranks_plots_best():
    # Early flights rank plots against the reference, late ones scramble them:
    # pooled they blur, so the best date leads.
    rng = np.random.default_rng(0)
    rows = []
    for d, noise in (("2026-07-06", 0.0), ("2026-08-10", 50.0), ("2026-09-08", 50.0)):
        for p, a in PLOTS:
            rows.append({"date": d, "plot": str(p), "accession": a, "x": p + rng.normal(0, noise),
                         "y": float(p), "days_apart": None})
    out = check(pd.DataFrame(rows), "related")
    assert out["best_date"]["date"] == "2026-07-06"
    assert out["best_date"]["spearman"] == 1.0


def test_single_date_has_no_best_date():
    rows = [{"date": "2026-08-17", "plot": str(p), "accession": a, "x": float(p),
             "y": 2.0 * p, "days_apart": 0} for p, a in PLOTS]
    assert "best_date" not in check(pd.DataFrame(rows), "same")


def test_trait_recorded_once_is_a_season_reference_for_every_flight():
    from gemini.rest_api.controllers.trait_check import reference_from_trait
    rows = []
    for d in ("2026-07-06", "2026-08-10"):
        for p, a in PLOTS:
            rows.append({"plot_number": p, "plot_row_number": None, "plot_column_number": None,
                         "accession_name": a, "collection_date": d, "flowers": float(p), "FT DAP": None})
    for p, a in PLOTS:  # uploaded at harvest
        rows.append({"plot_number": p, "plot_row_number": None, "plot_column_number": None,
                     "accession_name": a, "collection_date": "2026-12-05", "flowers": None, "FT DAP": 60.0 + p})
    wide = pd.DataFrame(rows)
    groups = reference_from_trait(wide, "FT DAP")
    assert len(groups) == 1 and groups[0][0] is None and len(groups[0][1]) == len(PLOTS)
    pairs = pair_records(wide.drop(columns=["FT DAP"]), "flowers", groups[0][1], "FT DAP")
    assert sorted(set(pairs["date"])) == ["2026-07-06", "2026-08-10"]
    assert check(pairs, "related")["overall"]["spearman"] == 1.0


def test_trait_recorded_on_several_dates_pairs_date_by_date():
    from gemini.rest_api.controllers.trait_check import reference_from_trait
    rows = [{"plot_number": p, "plot_row_number": None, "plot_column_number": None, "accession_name": a,
             "collection_date": d, "hand": float(p)} for d in ("2026-08-10", "2026-08-31") for p, a in PLOTS]
    groups = reference_from_trait(pd.DataFrame(rows), "hand")
    assert [str(d) for d, _ in groups] == ["2026-08-10", "2026-08-31"]
    assert reference_from_trait(pd.DataFrame(rows), "missing") == []


# --- origin and calibrated copies ----------------------------------------

from gemini.rest_api.controllers.trait_check import calibrated_name, calibrated_values, trait_origin


@pytest.mark.parametrize("info,sources,sheet,want", [
    ({}, ["LOCATE_PLANTS"], False, "images"),
    ({}, ["EXTRACT_TRAITS", "PLOT_FRAMES"], False, "images"),
    ({}, [], True, "field"),
    ({"date_scope": "season"}, [], False, "field"),
    ({"date_scope": "season"}, ["LOCATE_PLANTS"], False, "field"),
    ({"calibrated_from": "pod count"}, ["CALIBRATED"], False, "calibrated"),
    ({}, ["CALIBRATED"], False, "calibrated"),
    ({}, [], False, "unknown"),
    (None, None, False, "unknown"),
])
def test_trait_origin(info, sources, sheet, want):
    assert trait_origin(info, sources, sheet) == want


def test_calibrated_copy_name_and_values():
    assert calibrated_name("pod count (v2)", "Yield") == "pod count (v2) · calibrated to Yield"
    out = calibrated_values(pd.Series([0, 10, 20]), 1.5, 2.0)
    assert out.tolist() == [1.5, 21.5, 41.5]
    # never-negative traits stay non-negative; signed ones (temperatures) do not
    assert calibrated_values(pd.Series([0, 10]), -1.2, 2.0).tolist() == [0.0, 18.8]
    # fitted to field values that go below 0 (canopy minus air): not floored
    assert calibrated_values(pd.Series([0, 10]), -1.2, 2.0, field_min=-3.0).tolist() == [-1.2, 18.8]
    assert calibrated_values(pd.Series([-2.0, 3.0]), -1.0, 1.0).tolist() == [-3.0, 2.0]


@pytest.mark.parametrize("name,expected", [
    ("flower count (Cowpea flower (classifier))", ("flower count", "Cowpea flower (classifier)")),
    ("pod count (gdino-pod)", ("pod count", "gdino-pod")),
    ("yield (bu/ac)", None),
    ("canopy cover", None),
    ("(odd)", None),
])
def test_split_model(name, expected):
    from gemini.rest_api.controllers.trait_check import split_model
    assert split_model(name) == expected
