"""Checking an image trait against field measurements (pure helpers).

An image trait (a model's flower count, canopy height from the surface
model) is paired with a column of a reference dataset (hand counts, a ruler
height, yield) plot by plot, and the agreement is measured.

Two kinds of pairing:

* ``same``: the reference measures the same quantity in the same units
  (drone flower count against flowers counted in the field). Besides how
  well plots are ranked, it reports the error, the bias and whether the
  scale is right (the slope of reference on image), and fits a straight
  line that turns the image trait into the reference's units. That line is
  scored on data it was not fitted on: leaving out one date at a time when
  there are several, otherwise five groups of plots.
* ``related``: a different quantity that should follow from the trait
  (a flower curve against days to flowering, pods against yield). Only
  correlations: there is no scale to get right.

Pairing in time: a reference dataset with a date is matched to the flight
nearest that date (within ``max_days``); one without a date (a season
measurement such as yield) is paired with every flight, and each flight is
reported on its own.

Plot identity follows the Analyze table's join (referenceJoin.ts): the
reference's plot_id against the plot number, else (row, column).
"""

from __future__ import annotations

import re

from datetime import date
from typing import Iterable, Literal, Optional

import numpy as np
import pandas as pd

Mode = Literal["same", "related"]


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if np.isfinite(f) else None


def _key_id(v) -> Optional[str]:
    f = _num(v)
    if f is not None:
        return f"p:{f:g}"
    s = str(v).strip() if v is not None else ""
    return f"p:{s}" if s else None


def _key_rc(r, c) -> Optional[str]:
    fr, fc = _num(r), _num(c)
    return f"rc:{fr:g},{fc:g}" if fr is not None and fc is not None else None


def pair_records(
    image: pd.DataFrame,
    trait: str,
    ref_plots: Iterable[dict],
    column: str,
    ref_date: Optional[date] = None,
    max_days: int = 3,
) -> pd.DataFrame:
    """One row per (flight date, plot) with both values.

    ``image`` is the per-plot, per-date frame (`_aggregate_per_plot` with
    per_date): plot_number, plot_row_number, plot_column_number,
    accession_name, collection_date and a column named ``trait``.
    ``ref_plots`` are reference plots: plot_id, plot_row, plot_column,
    accession, traits (a dict holding ``column``).

    Columns of the result: date, plot, accession, x (image), y (reference),
    days_apart (None for an undated reference).
    """
    index: dict[str, dict] = {}
    for p in ref_plots:
        y = _num((p.get("traits") or {}).get(column))
        if y is None:
            continue
        for k in (_key_id(p.get("plot_id")), _key_rc(p.get("plot_row"), p.get("plot_column"))):
            if k and k not in index:
                index[k] = {"y": y, "accession": p.get("accession")}

    cols = ["date", "plot", "accession", "x", "y", "days_apart"]
    if image.empty or trait not in image.columns or not index:
        return pd.DataFrame(columns=cols)

    work = image.dropna(subset=[trait, "collection_date"]).copy()
    work["_d"] = pd.to_datetime(work["collection_date"]).dt.date
    days_apart: Optional[int] = None
    if ref_date is not None:
        flights = sorted(set(work["_d"]))
        if not flights:
            return pd.DataFrame(columns=cols)
        near = min(flights, key=lambda d: (abs((d - ref_date).days), d))
        days_apart = abs((near - ref_date).days)
        if days_apart > max_days:
            return pd.DataFrame(columns=cols)
        work = work[work["_d"] == near]

    out = []
    for _, r in work.iterrows():
        hit = None
        k = _key_id(r.get("plot_number"))
        if k:
            hit = index.get(k)
        if hit is None:
            k = _key_rc(r.get("plot_row_number"), r.get("plot_column_number"))
            hit = index.get(k) if k else None
        if hit is None:
            continue
        out.append({
            "date": r["_d"].isoformat(),
            "plot": str(r.get("plot_number") if r.get("plot_number") is not None else k),
            "accession": r.get("accession_name") or hit.get("accession"),
            "x": float(r[trait]),
            "y": hit["y"],
            "days_apart": days_apart,
        })
    return pd.DataFrame(out, columns=cols)


def _corr(x: pd.Series, y: pd.Series, method: str) -> Optional[float]:
    if len(x) < 3 or x.nunique() < 2 or y.nunique() < 2:
        return None
    v = x.corr(y, method=method)
    return None if pd.isna(v) else round(float(v), 4)


def _fit(x: np.ndarray, y: np.ndarray) -> Optional[tuple[float, float]]:
    """Least-squares intercept and slope of y on x."""
    if len(x) < 2 or np.ptp(x) == 0:
        return None
    b, a = np.polyfit(x, y, 1)
    return float(a), float(b)


def _err(x: np.ndarray, y: np.ndarray) -> dict:
    d = x - y
    return {
        "bias": round(float(d.mean()), 4),
        "mae": round(float(np.abs(d).mean()), 4),
        "rmse": round(float(np.sqrt((d**2).mean())), 4),
    }


def _r2(pred: np.ndarray, y: np.ndarray) -> Optional[float]:
    ss = float(((y - y.mean()) ** 2).sum())
    return None if ss == 0 else round(1 - float(((y - pred) ** 2).sum()) / ss, 4)


def _block(df: pd.DataFrame, mode: Mode) -> dict:
    """Agreement of one set of pairs: plots, genotype means, and (same
    quantity) error and scale."""
    out: dict = {
        "n_plots": int(len(df)),
        "spearman": _corr(df["x"], df["y"], "spearman"),
        "pearson": _corr(df["x"], df["y"], "pearson"),
    }
    g = df.dropna(subset=["accession"]).groupby("accession")[["x", "y"]].mean()
    out["n_genotypes"] = int(len(g))
    out["genotype_spearman"] = _corr(g["x"], g["y"], "spearman") if len(g) else None
    out["genotype_pearson"] = _corr(g["x"], g["y"], "pearson") if len(g) else None
    if mode == "same" and len(df):
        x, y = df["x"].to_numpy(float), df["y"].to_numpy(float)
        out.update(_err(x, y))
        out["mean_image"] = round(float(x.mean()), 4)
        out["mean_reference"] = round(float(y.mean()), 4)
        f = _fit(x, y)
        if f:
            out["intercept"], out["slope"] = round(f[0], 4), round(f[1], 4)
    return out


def _cross_validated(df: pd.DataFrame) -> Optional[dict]:
    """The straight-line calibration scored on what it was not fitted on:
    one date left out at a time when there are several dates, otherwise
    five groups of plots."""
    dates = sorted(df["date"].unique())
    if len(dates) >= 2:
        groups = [df["date"] == d for d in dates]
        how = "date"
    else:
        order = np.argsort(df["plot"].astype(str).to_numpy(), kind="stable")
        fold = np.empty(len(df), dtype=int)
        fold[order] = np.arange(len(df)) % 5
        groups = [pd.Series(fold == k, index=df.index) for k in range(5)]
        how = "plots"
    pred = pd.Series(np.nan, index=df.index)
    for test in groups:
        train = df[~test]
        f = _fit(train["x"].to_numpy(float), train["y"].to_numpy(float))
        if f is None or not test.any():
            continue
        pred[test] = f[0] + f[1] * df.loc[test, "x"]
    ok = pred.notna()
    if ok.sum() < 3:
        return None
    y = df.loc[ok, "y"].to_numpy(float)
    p = pred[ok].to_numpy(float)
    return {
        "held_out_by": how,
        "n": int(ok.sum()),
        **_err(p, y),
        "r2": _r2(p, y),
    }


def check(pairs: pd.DataFrame, mode: Mode) -> dict:
    """Agreement overall and per flight date; for the same quantity, the
    calibration line and its held-out error."""
    if pairs.empty:
        return {"status": "no_pairs", "mode": mode, "n_pairs": 0, "dates": []}
    out: dict = {
        "status": "ok",
        "mode": mode,
        "n_pairs": int(len(pairs)),
        "days_apart": (
            None if pairs["days_apart"].isna().all() else int(pairs["days_apart"].max())
        ),
        "overall": _block(pairs, mode),
        "dates": [
            {"date": d, **_block(sub, mode)}
            for d, sub in sorted(pairs.groupby("date"), key=lambda kv: kv[0])
        ],
    }
    # A reference measured once (flowering time, yield) pairs with every
    # flight, and pooling those dates mixes early and late flights that
    # relate to it in opposite ways. The date that ranks plots most like the
    # reference is then the useful headline.
    ranked = [b for b in out["dates"] if b.get("spearman") is not None and b["n_plots"] >= 5]
    if len(out["dates"]) > 1 and ranked:
        out["best_date"] = max(ranked, key=lambda b: (abs(b["spearman"]), b["n_plots"]))
    if mode == "same":
        f = _fit(pairs["x"].to_numpy(float), pairs["y"].to_numpy(float))
        if f:
            out["calibration"] = {
                "intercept": round(f[0], 6),
                "slope": round(f[1], 6),
                "held_out": _cross_validated(pairs),
                # Whether the field measurement is ever below 0 (a temperature difference
                # can be; a count cannot): the calibrated copy is floored at 0 only if not.
                "field_min": float(pairs["y"].min()),
            }
    return out


def reference_from_trait(wide: pd.DataFrame, ref_trait: str) -> list[tuple[Optional[date], list[dict]]]:
    """A trait already in the app (field data uploaded as trait records) as
    reference plots, by date: [(date, plots)]. A trait recorded on a single
    date is a once-per-season measurement (days to flowering, yield, often
    dated by the upload): its date is None, so it pairs with every flight.
    Measured on several dates, each date pairs with its nearest flight."""
    if wide.empty or ref_trait not in wide.columns:
        return []
    rows = wide.dropna(subset=[ref_trait]).copy()
    if rows.empty:
        return []
    rows["_d"] = pd.to_datetime(rows["collection_date"]).dt.date
    days = sorted(set(rows["_d"]))

    def plots(sub: pd.DataFrame) -> list[dict]:
        return [{
            "plot_id": None if pd.isna(r.get("plot_number")) else str(r.get("plot_number")),
            "plot_row": r.get("plot_row_number"),
            "plot_column": r.get("plot_column_number"),
            "accession": r.get("accession_name"),
            "traits": {ref_trait: r[ref_trait]},
        } for _, r in sub.iterrows()]

    if len(days) == 1:
        return [(None, plots(rows))]
    return [(d, plots(rows[rows["_d"] == d])) for d in days]


# --- where a trait comes from, and calibrated copies ---------------------

# Record sources written by the pipelines that measure from images (record_info.source).
IMAGE_SOURCES = ("LOCATE_PLANTS", "EXTRACT_TRAITS", "PLOT_FRAMES", "CANOPY_AIR", "AGENT", "INFERENCE")
CALIBRATED_SOURCE = "CALIBRATED"


def trait_origin(trait_info: Optional[dict], sources: Optional[list], from_sheet: bool) -> str:
    """Where a trait's values come from: "calibrated" (a calibrated copy),
    "images" (measured from images by a pipeline or model), "field" (a field
    sheet or hand measurement), or "unknown". ``sources`` are the distinct
    record_info.source values of its records; ``from_sheet`` whether any of
    its records came from an uploaded sheet."""
    info = trait_info or {}
    if info.get("calibrated_from") or CALIBRATED_SOURCE in (sources or []):
        return "calibrated"
    if from_sheet or info.get("date_scope"):
        return "field"
    if sources:
        return "images"
    return "unknown"


def calibrated_name(trait: str, reference: str) -> str:
    return f"{trait} · calibrated to {reference}"


def calibrated_values(values: pd.Series, intercept: float, slope: float,
                      field_min: Optional[float] = None) -> pd.Series:
    """The calibration line applied: what the field measurement would read.
    A trait that is never negative (counts, cover, height, yield) stays so: a line with
    a negative intercept would otherwise turn a detector's 0 into, say, -1.2 flowers.
    Never negative means both the image values and the field values it was fitted to
    (`field_min`, when known): canopy minus air temperature can be below 0 in the field."""
    v = values.astype(float)
    out = intercept + slope * v
    if len(v.dropna()) and v.min() >= 0 and (field_min is None or field_min >= 0):
        out = out.clip(lower=0)
    return out


_UNIT = re.compile(r"^[a-z\u00b0%]{0,4}/[a-z0-9]{1,4}$", re.I)


def split_model(name: str) -> Optional[tuple[str, str]]:
    """``(base, model)`` for a model's trait, "flower count (Cowpea flower
    (classifier))" -> ("flower count", "Cowpea flower (classifier)"); None for
    other traits and for a unit in parentheses ("yield (bu/ac)"). The same
    rule as the app's splitTrait."""
    if not name.endswith(")"):
        return None
    depth = 0
    for i in range(len(name) - 1, -1, -1):
        if name[i] == ")":
            depth += 1
        elif name[i] == "(":
            depth -= 1
            if depth == 0:
                base, model = name[:i].strip(), name[i + 1:-1].strip()
                return (base, model) if base and model and not _UNIT.match(model) else None
    return None
