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


def test_growing_degree_days_accumulate_from_planting():
    daily = {date(2026, 5, 13): 10.0, date(2026, 5, 14): 12.0, date(2026, 5, 16): 14.0}
    total, filled = sc.gdd_at(date(2026, 5, 17), date(2026, 5, 13), daily)
    # 05-15 has no value: it counts as the mean day (12).
    assert (total, filled) == (10 + 12 + 12 + 14, 1)
    assert sc.gdd_at(date(2026, 5, 13), date(2026, 5, 13), daily) == (0.0, 0)
    assert sc.unit_for("day", "count", "gdd").startswith("growing degree days")
    assert sc.unit_for("value per day", "count", "gdd") == "count per °C·d"


def test_fit_on_a_degree_day_axis(monkeypatch):
    import pandas as pd
    from gemini.rest_api.controllers import season_curve as ctl

    plant = date(2026, 5, 13)
    days = [40, 50, 60, 70, 80, 90]
    rows = []
    for plot in range(1, 4):
        for d in days:
            y = 30 / (1 + np.exp(-0.15 * (d - 60)))
            rows.append({"experiment_name": "E", "season_name": "2026", "site_name": "S", "population": "Cowpea",
                         "plot_number": str(plot), "plot_row_number": 1, "plot_column_number": plot,
                         "accession_name": f"G{plot}", "trait_value": y,
                         "collection_date": date.fromordinal(plant.toordinal() + d)})
    monkeypatch.setattr(ctl, "_load", lambda req: pd.DataFrame(rows))
    daily = {date.fromordinal(plant.toordinal() + i).isoformat(): 12.0 for i in range(100)}
    req = ctl.SeasonCurveRequest(trait_name="pods", planting_date=plant, curve="logistic",
                                 x_axis="gdd", daily_gdd=daily)
    out = ctl.fit_scope(req)
    env = out["environments"][0]
    assert env["x_axis"] == "gdd" and env["gdd_days_filled"] == 0
    p = out["plots"][0]
    assert [round(t) for t, _ in p["points"]] == [d * 12 for d in days]
    assert p["ok"] and abs(p["params"]["midpoint"] - 60 * 12) < 12
    with pytest.raises(ValueError):
        ctl.fit_scope(ctl.SeasonCurveRequest(trait_name="pods", planting_date=plant, x_axis="gdd"))


def test_window_notes_flag_a_season_cut_off_before_the_peak():
    t = np.linspace(0, 1, 50)
    assert sc.window_notes("peak", np.exp(-((t - 2) ** 2)))[0].startswith("still rising at the last flight")
    assert sc.window_notes("peak", np.exp(-((t + 1) ** 2)))[0].startswith("already falling at the first flight")
    assert sc.window_notes("peak", np.exp(-((t - 0.1) ** 2) / 0.5))[0].startswith("already past the onset")
    assert sc.window_notes("peak", np.exp(-((t - 0.5) ** 2) / 0.01)) == []
    assert sc.window_notes("cumulative", t) == []


def test_saving_again_replaces_only_the_fitted_season(monkeypatch):
    """A re-save of 2026's curve must not delete 2025's values saved under the same name."""
    import gemini.api.dataset as dsm
    import gemini.api.experiment as exm
    import gemini.api.trait as trm
    from gemini.rest_api.controllers import season_curve as ctl

    deleted, trait_deleted = [], []

    class FakeTrait:
        trait_units = "fraction"
        trait_level_id = 0
        trait_info = {"season_curve": {"source": "cover"}}

        @classmethod
        def get(cls, trait_name):
            return cls()

        def delete(self):
            trait_deleted.append(True)
            return True

        def insert_records(self, **kw):
            return True, list(range(len(kw["trait_values"])))

    class FakeDataset:
        def __init__(self, name):
            self.name = name

        @classmethod
        def search(cls, dataset_name=None, experiment_name=None):
            return [cls(dataset_name)]

        def delete(self):
            deleted.append(self.name)
            return True

        def get_associated_experiments(self):
            return [type("E", (), {"experiment_name": "E"})()]

    class FakeExperiment:
        @classmethod
        def get(cls, experiment_name):
            return cls()

        def associate_trait(self, trait_name):
            return True

    monkeypatch.setattr(trm, "Trait", FakeTrait)
    monkeypatch.setattr(dsm, "Dataset", FakeDataset)
    monkeypatch.setattr(exm, "Experiment", FakeExperiment)
    req = ctl.SeasonCurveRequest(trait_name="cover", curve="logistic", replace=True, outputs=["midpoint"])
    result = {"environments": [{"experiment": "E", "season": "2026", "site": "S", "planting_date": "2026-05-13",
                                "last_date": "2026-09-08"}],
              "summary": {},
              "plots": [{"ok": True, "experiment": "E", "season": "2026", "site": "S", "population": "Cowpea",
                         "plot_number": "1", "row": 1, "col": 1, "accession": "G1", "quality": {"r2": 0.9},
                         "params": {"midpoint": 60.0}, "readouts": {}}]}
    out = ctl.save_fits(req, result)
    assert out["records"] == 1 and not trait_deleted
    assert deleted and all("2026/S/Cowpea" in n for n in deleted)


def test_compare_seasons_with_a_different_trait_each_year(monkeypatch):
    import pandas as pd
    from gemini.rest_api.controllers import season_curve as ctl

    plant = {"2025": date(2025, 5, 23), "2026": date(2026, 5, 28)}
    names = {"2025": "pods (model A)", "2026": "pods (model B)"}
    rows = []
    for season, shift in (("2025", 0), ("2026", 8)):
        for gi in range(6):
            for rep in range(2):
                plot = f"{gi}{rep}"
                for d in (30, 40, 50, 60, 70, 80, 90):
                    y = (20 + 5 * gi) / (1 + np.exp(-0.15 * (d - 55 - shift - 2 * gi))) + rep
                    rows.append({"experiment_name": "E", "season_name": season, "site_name": "S",
                                 "population": "Cowpea", "plot_number": plot, "plot_row_number": 1,
                                 "plot_column_number": int(plot), "accession_name": f"G{gi}",
                                 "trait_value": y, "trait": names[season],
                                 "collection_date": date.fromordinal(plant[season].toordinal() + d)})
    full = pd.DataFrame(rows)

    def load(req):
        return full[(full["trait"] == req.trait_name) & full["season_name"].isin(req.season_names)]

    monkeypatch.setattr(ctl, "_load", load)
    req = ctl.SeasonCompareRequest(curve="logistic", years=[
        ctl.CompareYear(trait_name=names[s], experiment_name="E", season_name=s, planting_date=plant[s])
        for s in ("2025", "2026")])
    out = ctl.compare_seasons(req)
    assert [y["label"] for y in out["years"]] == ["2025", "2026"]
    assert len(out["shared_genotypes"]) == 6 and set(out["genotypes"]["G0"]) == {"2025", "2026"}
    mid = next(o for o in out["outputs"] if o["key"] == "midpoint")
    assert mid["per_year"][1]["mean"] - mid["per_year"][0]["mean"] > 5          # 2026 later
    assert mid["ranks"][0]["rho"] > 0.9                                          # same order both years
    terms = {t["term"]: t for t in mid["anova"]["terms"]}
    assert {"Genotype", "Season", "Genotype × season"} <= set(terms)


def test_planting_date_is_kept_per_crop(monkeypatch):
    from gemini.rest_api.controllers import season_curve as ctl

    info = {"planting_date": "2026-05-01",
            "planting_dates": {"Davis": "2026-05-05", "Davis|Cowpea": "2026-05-13", "|Sorghum": "2026-05-20"}}
    monkeypatch.setattr(ctl, "_season_row", lambda e, s: ("id", info))
    assert ctl.planting_date_for("E", "2026", "Davis", "Cowpea") == date(2026, 5, 13)     # crop at the site
    assert ctl.planting_date_for("E", "2026", "Davis", "Sorghum") == date(2026, 5, 20)    # crop, any site
    assert ctl.planting_date_for("E", "2026", "Davis", "Lima") == date(2026, 5, 5)        # the site's
    assert ctl.planting_date_for("E", "2026", "Woodland", None) == date(2026, 5, 1)       # the season's
    assert ctl._crop_key("Davis", "Cowpea") == "Davis|Cowpea" and ctl._crop_key(None, "Cowpea") == "|Cowpea"


def test_two_crops_at_one_site_count_from_their_own_planting(monkeypatch):
    import pandas as pd
    from gemini.rest_api.controllers import season_curve as ctl

    plant = {"Cowpea": date(2026, 5, 13), "Sorghum": date(2026, 6, 2)}
    rows = []
    for crop, p0 in plant.items():
        for plot in range(1, 4):
            for d in (30, 45, 60, 75, 90):
                rows.append({"experiment_name": "E", "season_name": "2026", "site_name": "S", "population": crop,
                             "plot_number": f"{crop[0]}{plot}", "plot_row_number": 1, "plot_column_number": plot,
                             "accession_name": f"{crop}{plot}", "trait_value": float(d),
                             "collection_date": date.fromordinal(p0.toordinal() + d)})
    monkeypatch.setattr(ctl, "_load", lambda req: pd.DataFrame(rows))
    monkeypatch.setattr(ctl, "planting_date_for", lambda e, s, site, pop=None: plant.get(pop))
    out = ctl.fit_scope(ctl.SeasonCurveRequest(trait_name="x"))
    envs = {e["population"]: e for e in out["environments"]}
    assert envs["Cowpea"]["planting_date"] == "2026-05-13" and envs["Sorghum"]["planting_date"] == "2026-06-02"
    for p in out["plots"]:
        assert [round(t) for t, _ in p["points"]] == [30, 45, 60, 75, 90]


def test_compare_two_treatments_in_one_season(monkeypatch):
    import pandas as pd
    from gemini.rest_api.controllers import season_curve as ctl

    plant = date(2026, 5, 28)
    rows = []
    for trt, scale in (("WW", 1.0), ("WL", 0.6)):
        for gi in range(6):
            for rep in range(2):
                for d in (30, 40, 50, 60, 70, 80, 90):
                    # under water limits the order of genotypes flips: G × treatment
                    size = (20 + 5 * gi) if trt == "WW" else (45 - 5 * gi)
                    y = scale * size / (1 + np.exp(-0.15 * (d - 55))) + rep
                    rows.append({"experiment_name": "E", "season_name": "2026", "site_name": "S",
                                 "population": "Sorghum", "plot_number": f"{trt}{gi}{rep}", "plot_row_number": 1,
                                 "plot_column_number": gi, "accession_name": f"G{gi}", "trait_value": y,
                                 "trt": trt, "collection_date": date.fromordinal(plant.toordinal() + d)})
    full = pd.DataFrame(rows)
    monkeypatch.setattr(ctl, "_load", lambda req: full[full["trt"].isin(req.treatments or ["WW", "WL"])])
    out = ctl.compare_seasons(ctl.SeasonCompareRequest(curve="logistic", years=[
        ctl.CompareYear(trait_name="t", experiment_name="E", season_name="2026", treatment=t, planting_date=plant)
        for t in ("WW", "WL")]))
    assert out["factor"] == "Treatment"
    assert [y["label"] for y in out["years"]] == ["WW", "WL"]
    k = next(o for o in out["outputs"] if o["key"] == "peak")
    assert k["ranks"][0]["rho"] < -0.9                                           # order flips
    assert "Genotype × treatment" in {t["term"] for t in k["anova"]["terms"]}


def test_saving_one_experiment_keeps_another_experiments_values(monkeypatch):
    """Dataset names are global: E's re-save must not delete F's curve values of the same season and site,
    and the new dataset names carry the experiment."""
    import gemini.api.dataset as dsm
    import gemini.api.experiment as exm
    import gemini.api.trait as trm
    from gemini.rest_api.controllers import season_curve as ctl

    deleted, written = [], []

    class FakeTrait:
        trait_units = "fraction"
        trait_level_id = 0
        trait_info = {"season_curve": {"source": "cover"}}

        @classmethod
        def get(cls, trait_name):
            return cls()

        def insert_records(self, **kw):
            written.append(kw["dataset_name"])
            return True, list(range(len(kw["trait_values"])))

    class FakeDataset:
        def __init__(self, name):
            self.name = name

        @classmethod
        def search(cls, dataset_name=None, experiment_name=None):
            return [cls(dataset_name)]

        def delete(self):
            deleted.append(self.name)
            return True

        def get_associated_experiments(self):
            # an older save, named without the experiment, holds both E's and F's records
            return [type("X", (), {"experiment_name": n})() for n in ("E", "F")]

    class FakeExperiment:
        @classmethod
        def get(cls, experiment_name):
            return cls()

        def associate_trait(self, trait_name):
            return True

    monkeypatch.setattr(trm, "Trait", FakeTrait)
    monkeypatch.setattr(dsm, "Dataset", FakeDataset)
    monkeypatch.setattr(exm, "Experiment", FakeExperiment)
    req = ctl.SeasonCurveRequest(trait_name="cover", curve="logistic", replace=True, outputs=["midpoint"])
    result = {"environments": [{"experiment": "E", "season": "2025", "site": "Davis", "planting_date": "2025-05-23",
                                "last_date": "2025-09-16"}],
              "summary": {},
              "plots": [{"ok": True, "experiment": "E", "season": "2025", "site": "Davis", "population": "Cowpea",
                         "plot_number": "1", "row": 1, "col": 1, "accession": "G1", "quality": {"r2": 0.9},
                         "params": {"midpoint": 60.0}, "readouts": {}}]}
    ctl.save_fits(req, result)
    assert written and all(" · E · 2025/Davis/Cowpea" in n for n in written)
    # only E's own (new-style) dataset is replaced; the shared older one is kept
    assert deleted and all(" · E · " in n for n in deleted)


def test_environments_give_each_flight_its_place_on_the_axis(monkeypatch):
    import pandas as pd
    from gemini.rest_api.controllers import season_curve as ctl

    plant = date(2026, 5, 13)
    rows = [{"experiment_name": "E", "season_name": "2026", "site_name": "S", "population": "Cowpea",
             "plot_number": "1", "plot_row_number": 1, "plot_column_number": 1, "accession_name": "G1",
             "trait_value": float(d), "collection_date": date.fromordinal(plant.toordinal() + d)}
            for d in (40, 50, 60, 70)]
    monkeypatch.setattr(ctl, "_load", lambda req: pd.DataFrame(rows))
    env = ctl.fit_scope(ctl.SeasonCurveRequest(trait_name="pods", planting_date=plant))["environments"][0]
    assert env["x"] == [40.0, 50.0, 60.0, 70.0] and len(env["dates"]) == 4


def test_check_plots_shows_the_genotype_and_flags_bare_plot_images(monkeypatch):
    import io
    import json as _json

    import pandas as pd
    from PIL import Image

    from gemini.rest_api.controllers import files as files_ctl
    from gemini.rest_api.controllers import season_curve as ctl

    day = date(2026, 9, 1)
    rows = [{"experiment_name": "E", "season_name": "2026", "site_name": "Davis", "population": "Sorghum",
             "plot_number": str(p), "plot_row_number": 1, "plot_column_number": p,
             "accession_name": "SC56" if p < 3 else "BTx623", "trait_value": float(p),
             "collection_date": day} for p in (1, 2, 3, 4)]
    monkeypatch.setattr(ctl, "_load", lambda req: pd.DataFrame(rows))
    prefix = "Processed/2026/E/Davis/Sorghum/2026-09-01/Drone/RGB/PlotImages/"
    monkeypatch.setattr(ctl, "_counting_job", lambda *a: {"images_prefix": prefix,
                                                         "predictions_path": "x/predictions/p.json"})

    def png(green_rows):
        a = np.full((400, 200, 3), (120, 100, 80), np.uint8)   # soil
        a[:green_rows] = (40, 160, 40)
        b = io.BytesIO()
        Image.fromarray(a).save(b, format="PNG")
        return b.getvalue()

    blobs = {f"{prefix}plot_{p}_accession_G.png": png(400 if p != 2 else 100) for p in (1, 2, 3, 4)}
    blobs["x/predictions/p.json"] = _json.dumps(
        {"1": {"predictions": [{"class": "panicle", "confidence": 0.9, "x": 5, "y": 5, "width": 2, "height": 2}]}}).encode()

    class R:
        def __init__(self, b):
            self.b = b

        def read(self):
            return self.b

        def close(self):
            pass

    class Store:
        def list_files(self, bucket_name, prefix, recursive=True):
            return [k for k in blobs if k.startswith(prefix)]

        def download_file_stream(self, object_name, bucket_name=None):
            return R(blobs[object_name])

    monkeypatch.setattr(files_ctl, "minio_storage_provider", Store())
    out = ctl.check_plots(ctl.CheckPlotsRequest(trait_name="panicle count (Sorghum panicle detection)",
                                                experiment_name="E", season_name="2026", date=day,
                                                accession="SC56"))
    assert [p["plot"] for p in out["plots"]] == ["1", "2"]
    assert out["plots"][0]["image_path"].startswith("gemini/Processed/") and len(out["plots"][0]["predictions"]) == 1
    assert out["bare"] == {"sampled": 4, "mostly_bare": ["2"], "check_plots_left_out": 0}
    assert ctl._model_label("panicle count (Sorghum panicle detection)") == "Sorghum panicle detection"


def test_auto_width_is_half_the_usual_flight_gap():
    from datetime import date, timedelta

    from gemini.rest_api.controllers.season_curve import auto_width

    weekly = [date(2026, 7, 6) + timedelta(days=7 * k) for k in range(8)]
    assert auto_width(weekly) == 3.5
    # a missing flight and a back-to-back pair do not move the usual gap much
    uneven = weekly[:2] + weekly[3:] + [weekly[-1] + timedelta(days=1)]
    assert auto_width(uneven) == 3.5
    assert auto_width([date(2026, 7, 6), date(2026, 7, 7)]) == 1.0
    assert auto_width([date(2026, 7, 6)]) == 3.5
