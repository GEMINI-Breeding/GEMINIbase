"""Plots that changed a lot, the block check of placement, and left-out plot-dates."""
import io
import json
from datetime import date

import numpy as np
import pandas as pd

from gemini.rest_api.controllers import plot_flags as pf


def _frame(changes: dict, n=30):
    """Two dates of vegetation fraction on n plots (a 3 x 10 grid), with given changes per plot."""
    rows = []
    rng = np.random.default_rng(0)
    for i in range(1, n + 1):
        before = 0.5 + 0.01 * (i % 5)
        after = before + 0.04 + rng.normal(0, 0.01) + changes.get(str(i), 0.0)
        for d, v in ((date(2026, 8, 24), before), (date(2026, 8, 28), after)):
            rows.append({"plot_id": f"id{i}", "plot_number": i, "plot_row_number": (i - 1) // 10 + 1,
                         "plot_column_number": (i - 1) % 10 + 1, "experiment_name": "E", "season_name": "2026",
                         "site_name": "Davis", "population": "Sorghum", "accession_name": f"G{i % 7}",
                         "trait_value": v, "collection_date": d})
    df = pd.DataFrame(rows)
    return df.assign(plot=df["plot_number"].astype(str))


def test_flags_the_plots_that_changed_far_more_than_the_rest(monkeypatch):
    monkeypatch.setattr(pf, "_scope_frame", lambda *a: _frame({"7": -0.45, "12": -0.3}))
    monkeypatch.setattr(pf, "plot_images", lambda *a: {"7": "x/PlotImages/plot_7_accession_G0.png"})
    monkeypatch.setattr(pf, "load_flags", lambda e, s: [{"site": "Davis", "population": "Sorghum", "plot": "12",
                                                         "date": "2026-08-28", "decision": "expected", "reason": "cut"}])
    out = pf.changed_plots(pf.ChangedPlotsRequest(experiment_name="E", season_name="2026", date=date(2026, 8, 28),
                                                  site_name="Davis", population="Sorghum"))
    assert out["previous_date"] == "2026-08-24"
    assert [p["plot"] for p in out["plots"]] == ["7", "12"]   # largest change first
    assert out["plots"][0]["image_after"] == "gemini/x/PlotImages/plot_7_accession_G0.png"
    assert out["plots"][1]["decision"] == "expected" and out["plots"][1]["reason"] == "cut"
    assert out["n_compared"] == 30 and out["scale"] == 100.0


def test_no_earlier_date_is_said(monkeypatch):
    df = _frame({})
    monkeypatch.setattr(pf, "_scope_frame", lambda *a: df[df["collection_date"] == date(2026, 8, 24)])
    out = pf.changed_plots(pf.ChangedPlotsRequest(experiment_name="E", season_name="2026", date=date(2026, 8, 24)))
    assert out["plots"] == [] and "no earlier date" in out["notes"][0]


def test_left_out_plot_dates_are_dropped_from_analysis(monkeypatch):
    monkeypatch.setattr(pf, "load_flags", lambda e, s: [
        {"site": "Davis", "population": "Sorghum", "plot": "3", "date": "2026-08-28", "decision": "left_out"},
        {"site": "Davis", "population": "Sorghum", "plot": "4", "date": "2026-08-28", "decision": "expected"}])
    df = _frame({}).drop(columns="plot")
    out = pf.drop_left_out(df)
    assert len(out) == len(df) - 1
    assert not ((out["plot_number"] == 3) & (out["collection_date"] == date(2026, 8, 28))).any()
    assert ((out["plot_number"] == 3) & (out["collection_date"] == date(2026, 8, 24))).any()


def test_set_flag_replaces_and_clears(monkeypatch):
    store = {}
    monkeypatch.setattr(pf, "load_flags", lambda e, s: list(store.get((e, s), [])))
    monkeypatch.setattr(pf, "_save_flags", lambda e, s, f: store.__setitem__((e, s), f))
    base = dict(experiment_name="E", season_name="2026", site_name="Davis", population="Sorghum", plot="5",
                date=date(2026, 8, 28))
    pf.set_flag(pf.PlotFlagRequest(**base, decision="expected", reason="cut"))
    pf.set_flag(pf.PlotFlagRequest(**base, decision="left_out"))
    assert [f["decision"] for f in store[("E", "2026")]] == ["left_out"]
    pf.set_flag(pf.PlotFlagRequest(**base, decision="clear"))
    assert store[("E", "2026")] == []


def _png(pattern: np.ndarray) -> bytes:
    from PIL import Image

    g = (pattern > 0).astype(np.uint8)
    rgb = np.zeros(pattern.shape + (3,), np.uint8)
    rgb[..., 1] = 60 + 150 * g
    rgb[..., 0] = 120 - 60 * g
    rgb[..., 2] = 80 - 40 * g
    buf = io.BytesIO()
    Image.fromarray(rgb).resize((60, 180), Image.NEAREST).save(buf, "PNG")
    return buf.getvalue()


def test_block_check_warns_when_boxes_sit_one_bed_over(monkeypatch):
    rng = np.random.default_rng(1)
    base = {str(i): rng.normal(size=(36, 12)) for i in range(1, 31)}
    df = _frame({})
    # "Before": every plot's own pattern. "After": plots 11-20 (row 2) show their east neighbor's.
    after = {}
    for i in range(1, 31):
        j = i + 1 if 11 <= i <= 19 else i
        after[str(i)] = base[str(j)] + rng.normal(0, .2, size=(36, 12))
    pats = {date(2026, 8, 24): {p: pf._pattern(_png(a)) for p, a in base.items()},
            date(2026, 8, 28): {p: pf._pattern(_png(a)) for p, a in after.items()}}
    monkeypatch.setattr(pf, "_scope_frame", lambda *a: df)
    monkeypatch.setattr(pf, "plot_images", lambda e, s, p, d: {"day": d})
    monkeypatch.setattr(pf, "_patterns", lambda names: pats[names["day"]])
    import gemini.rest_api.controllers.multivariate_analysis as mv

    monkeypatch.setattr(mv, "_plot_design_treatments",
                        lambda ids: {f"id{i}": ("WL" if 11 <= i <= 20 else "WW") for i in range(1, 31)})
    out = pf.block_check(pf.ChangedPlotsRequest(experiment_name="E", season_name="2026", date=date(2026, 8, 28)))
    by = {b["block"]: b for b in out["blocks"]}
    assert by["WL"]["warn"] and not by["WW"]["warn"]
    assert json.dumps(out)  # plain JSON


def test_the_check_itself_still_sees_left_out_values(monkeypatch):
    monkeypatch.setattr(pf, "load_flags", lambda e, s: [
        {"site": "Davis", "population": "Sorghum", "plot": "3", "date": "2026-08-28", "decision": "left_out"}])
    df = _frame({}).drop(columns="plot")
    token = pf._KEEP_LEFT_OUT.set(True)
    try:
        assert len(pf.drop_left_out(df)) == len(df)
    finally:
        pf._KEEP_LEFT_OUT.reset(token)
    assert len(pf.drop_left_out(df)) == len(df) - 1
