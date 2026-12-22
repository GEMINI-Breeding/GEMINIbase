"""Season curves: smoothing, the curve library's fits, readouts."""

from datetime import date

import numpy as np
import pytest

from gemini.rest_api.controllers import season_curves as sc

DAYS = np.array([0, 7, 14, 21, 28, 35, 42, 49, 56, 63, 70, 84], float)


def test_gaussian_kernel_is_a_weighted_mean():
    t = np.array([0.0, 1.0, 100.0])
    y = np.array([0.0, 10.0, 50.0])
    out = sc.gaussian_kernel(t, y, 1.0)
    w = np.exp(-0.5)
    assert out[0] == pytest.approx((0 + 10 * w) / (1 + w))
    assert out[2] == pytest.approx(50.0)  # far from the others: itself


def test_increasing_pools_violators():
    assert sc.increasing(np.arange(4.0), np.array([1, 3, 2, 4.0])).tolist() == [1, 2.5, 2.5, 4]


@pytest.mark.parametrize("key,true", [
    ("logistic", [80, 0.15, 35]),
    ("gompertz", [80, 0.12, 30]),
    ("weibull", [80, 5, 30, 2.5]),
    ("linear_plateau", [60, 2.0, 10]),
    ("weibull_pulse", [40, 35, 25, 3.0]),
    ("gaussian_peak", [40, 40, 10]),
    ("beta", [40, 5, 35, 80]),
    ("double_logistic", [70, 0.2, 20, 0.2, 65]),
])
def test_each_curve_recovers_itself(key, true):
    c = sc.CURVES[key]
    y = c.f(DAYS, *true)
    fit = sc.fit_curve(c, DAYS, y)
    assert fit is not None
    assert fit["rmse"] < 0.02 * max(y.max(), 1), (key, fit)
    # the same curve, whatever the parameters it landed on
    np.testing.assert_allclose(c.f(DAYS, *fit["params"].values()), y, atol=0.02 * y.max())


def test_logistic_midpoint_and_onset_agree():
    c = sc.CURVES["logistic"]
    y = c.f(DAYS, 80, 0.15, 35) + np.random.default_rng(1).normal(0, 1.5, len(DAYS))
    r = sc.model_series(DAYS, y, curve="logistic")
    assert r["ok"]
    assert r["params"]["midpoint"] == pytest.approx(35, abs=2)
    # onset at half of the peak: for a logistic that levels off inside the flights, ≈ midpoint
    assert r["readouts"]["onset"] == pytest.approx(35, abs=3)
    assert r["readouts"]["max_rate_time"] == pytest.approx(35, abs=3)
    assert r["quality"]["r2"] > 0.95


def test_readouts_without_a_curve():
    t = np.array([0, 10, 20, 30, 40.0])
    y = np.array([0, 10, 40, 20, 0.0])
    r = sc.readouts(t, y, 0.5)
    assert r["peak"] == 40 and r["peak_time"] == 20
    assert r["onset"] == pytest.approx(13.333, abs=1e-3)  # 20 reached between 10 and 20
    assert r["end"] == 30 or r["end"] == pytest.approx(30.0)
    assert r["max_rate"] == pytest.approx(3.0)
    assert r["auc"] == pytest.approx(700.0)


def test_too_few_dates_is_said_not_fitted():
    r = sc.model_series([0, 7, 14], [1, 2, 3], curve="weibull")
    assert not r["ok"] and "too few dates" in r["message"]
    assert sc.model_series([0, 7], [1, 2])["message"] == "fewer than three measured dates"


def test_poor_fit_is_flagged():
    t = np.arange(0, 84, 7.0)
    y = np.where(np.arange(len(t)) % 2 == 0, 10.0, 60.0)  # zig-zag: no S fits it
    r = sc.model_series(t, y, curve="logistic")
    assert r["ok"] and "poorly" in (r["message"] or "")


def test_held_out_rmse_is_small_on_a_clean_curve():
    c = sc.CURVES["logistic"]
    y = c.f(DAYS, 80, 0.15, 35)
    assert sc.held_out_rmse(DAYS, y, curve="logistic") < 2.0


def test_days_after_planting():
    d = [date(2026, 6, 15), date(2026, 6, 22)]
    assert sc.day_numbers(d, date(2026, 5, 13)) == [33.0, 40.0]
    assert sc.day_numbers(d, None) == [0.0, 7.0]


def test_names_and_units():
    assert sc.trait_name_for("pod count (m)", "logistic", "midpoint") == "pod count (m) · Logistic · Midpoint"
    assert sc.trait_name_for("pod count (m)", None, "peak_time") == "pod count (m) · season · Peak time"
    assert sc.unit_for("day", "count", "dap") == "days after planting"
    assert sc.unit_for("value per day", "count", "dap") == "count per day"


def test_library_describes_every_curve():
    lib = sc.library()
    keys = [c["key"] for c in lib["curves"]]
    assert {"logistic", "weibull", "weibull_pulse", "beta", "double_logistic"} <= set(keys)
    assert all(c["equation"] and c["params"] for c in lib["curves"])


def test_a_rise_between_two_flights_is_flagged_not_given_a_rate():
    t = np.array([0, 7, 14, 21, 28, 35, 42, 43.0])
    y = np.array([0, 0, 0, 80, 80, 80, 80, 80.0])  # all of the rise between day 14 and 21
    r = sc.model_series(t, y, curve="logistic")
    assert r["params"]["rate"] <= 8 / 7 + 1e-9
    assert "faster than the flights can show" in (r["message"] or "")
