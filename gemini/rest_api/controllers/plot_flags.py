"""Plots that changed a lot between two dates, a block check of plot placement, and the user's
decisions on flagged plots ("expected", e.g. cut back, or "left out" of analyses).

Decisions are kept per experiment and season in storage (Processed/{season}/{experiment}/plot_flags.json).
A plot-date marked "left out" is dropped from every analysis that reads trait records through
multivariate_analysis._fetch_long (curves, heritability, Compare plantings, Explore). Nothing is deleted:
clearing the decision brings the values back.
"""
from __future__ import annotations

import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import date, datetime, timezone
from typing import Literal, Optional

import numpy as np
import pandas as pd
from pydantic import Field

from gemini.rest_api.models import RESTAPIBase

logger = logging.getLogger(__name__)

CHANGE_Z = 3.0              # flagged: change more than this many robust spreads from the field's usual change
BLOCK_NEIGHBOR_SHARE = 0.6  # block warning: this share of plots looks more like a neighbor than itself
MIN_CHANGE_SHARE = 0.10     # ... and by at least this share of the field's typical value (a closed canopy barely moves)
_KEEP_LEFT_OUT: ContextVar[bool] = ContextVar("keep_left_out", default=False)  # the check itself sees every value
MIN_BLOCK = 8                # plots needed in a block to judge it


def _flags_path(experiment: str, season: str) -> str:
    return f"Processed/{season}/{experiment}/plot_flags.json"


def load_flags(experiment: str, season: str) -> list[dict]:
    from gemini.rest_api.controllers.files import minio_storage_provider as store

    path = _flags_path(experiment, season)
    try:
        if not store.file_exists(object_name=path, bucket_name="gemini"):
            return []
        r = store.download_file_stream(object_name=path, bucket_name="gemini")
        data = json.loads(r.read())
        r.close()
        return list(data.get("flags") or [])
    except Exception as e:
        logger.warning(f"plot flags for {experiment}/{season} could not be read: {e}")
        return []


def _save_flags(experiment: str, season: str, flags: list[dict]) -> None:
    from gemini.rest_api.controllers.files import minio_storage_provider as store

    body = json.dumps({"flags": flags}, indent=1).encode()
    store.upload_file(object_name=_flags_path(experiment, season), data_stream=io.BytesIO(body),
                      content_type="application/json", bucket_name="gemini")


def _key(site, population, plot, day) -> tuple:
    return (str(site or ""), str(population or ""), str(plot), str(day))


def plot_label(plot_number, row, col) -> str:
    if plot_number not in (None, "") and not (isinstance(plot_number, float) and np.isnan(plot_number)):
        return str(int(plot_number)) if isinstance(plot_number, float) else str(plot_number)
    return f"r{row}c{col}"


class PlotFlagRequest(RESTAPIBase):
    experiment_name: str
    season_name: str
    site_name: Optional[str] = None
    population: Optional[str] = None
    plot: str
    date: date
    decision: Literal["expected", "left_out", "clear"]
    reason: Optional[str] = Field(None, max_length=200)


def set_flag(req: PlotFlagRequest) -> dict:
    flags = load_flags(req.experiment_name, req.season_name)
    k = _key(req.site_name, req.population, req.plot, req.date.isoformat())
    flags = [f for f in flags if _key(f.get("site"), f.get("population"), f.get("plot"), f.get("date")) != k]
    if req.decision != "clear":
        flags.append({"site": req.site_name, "population": req.population, "plot": str(req.plot),
                      "date": req.date.isoformat(), "decision": req.decision, "reason": req.reason,
                      "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    _save_flags(req.experiment_name, req.season_name, flags)
    return {"flags": flags}


def drop_left_out(df: pd.DataFrame) -> pd.DataFrame:
    """Rows of plot-dates the user left out are removed (used by every trait read for analysis)."""
    if _KEEP_LEFT_OUT.get() or df.empty or "experiment_name" not in df.columns or "season_name" not in df.columns:
        return df
    drop: set[tuple] = set()
    for exp, season in df[["experiment_name", "season_name"]].drop_duplicates().itertuples(index=False):
        if exp is None or season is None:
            continue
        for f in load_flags(str(exp), str(season)):
            if f.get("decision") == "left_out":
                drop.add((str(exp), str(season)) + _key(f.get("site"), f.get("population"), f.get("plot"), f.get("date")))
    if not drop:
        return df

    def gone(r) -> bool:
        day = pd.to_datetime(r["collection_date"]).date().isoformat() if r["collection_date"] is not None else ""
        lab = plot_label(r["plot_number"], r["plot_row_number"], r["plot_column_number"])
        return (str(r["experiment_name"]), str(r["season_name"])) + _key(r["site_name"], r["population"], lab, day) in drop

    mask = df.apply(gone, axis=1)
    return df[~mask].copy() if mask.any() else df


class ChangedPlotsRequest(RESTAPIBase):
    experiment_name: str
    season_name: str
    date: date
    site_name: Optional[str] = None
    population: Optional[str] = None
    trait_name: str = "Vegetation_Fraction"
    z: float = Field(CHANGE_Z, gt=0)
    min_share: float = Field(MIN_CHANGE_SHARE, ge=0)


def _scope_frame(experiment, season, site, population, trait) -> pd.DataFrame:
    from gemini.rest_api.controllers.season_curve import SeasonCurveRequest, _load

    token = _KEEP_LEFT_OUT.set(True)   # a plot left out must still be listed, to be undone
    try:
        df = _load(SeasonCurveRequest(trait_name=trait, experiment_names=[experiment], season_names=[season],
                                      site_names=[site] if site else None,
                                      populations=[population] if population else None))
    finally:
        _KEEP_LEFT_OUT.reset(token)
    if df.empty:
        return df
    return df.assign(plot=[plot_label(a, b, c) for a, b, c in
                           zip(df["plot_number"], df["plot_row_number"], df["plot_column_number"])])


def plot_images(experiment: str, site: Optional[str], population: Optional[str], day: date) -> dict[str, str]:
    """{plot: object name} of the date's plot images (RGB preferred over other sensors)."""
    import re

    from gemini.rest_api.controllers.files import minio_storage_provider as store

    parts = [f"Processed/{day.year}", experiment] + ([site] if site else []) + ([population] if population else [])
    prefix = "/".join(parts) + "/"
    rx = re.compile(r"/PlotImages/plot_(.+?)_accession_")
    best: dict[str, tuple[int, str]] = {}
    try:
        names = store.list_files(bucket_name="gemini", prefix=prefix, recursive=True)
    except Exception:
        return {}
    for n in names:
        if f"/{day.isoformat()}/" not in n or not n.lower().endswith((".png", ".jpg", ".jpeg")):
            continue
        m = rx.search(n)
        if not m:
            continue
        rank = 0 if "/RGB/" in n else 1
        if m.group(1) not in best or rank < best[m.group(1)][0]:
            best[m.group(1)] = (rank, n)
    return {p: n for p, (_, n) in best.items()}


def changed_plots(req: ChangedPlotsRequest) -> dict:
    df = _scope_frame(req.experiment_name, req.season_name, req.site_name, req.population, req.trait_name)
    out = {"date": req.date.isoformat(), "previous_date": None, "trait": req.trait_name, "plots": [],
           "n_compared": 0, "usual_change": None, "spread": None, "notes": []}
    if df.empty or req.date not in set(df["collection_date"]):
        out["notes"].append(f"no {req.trait_name} on {req.date.isoformat()} for this scope")
        return out
    earlier = sorted(d for d in set(df["collection_date"]) if d < req.date)
    if not earlier:
        out["notes"].append("no earlier date to compare with")
        return out
    prev = earlier[-1]
    out["previous_date"] = prev.isoformat()
    a = df[df["collection_date"] == prev].groupby("plot")["trait_value"].mean()
    b = df[df["collection_date"] == req.date].groupby("plot")["trait_value"].mean()
    both = a.index.intersection(b.index)
    if len(both) < 5:
        out["notes"].append("too few plots measured on both dates")
        return out
    ch = (b[both] - a[both]).astype(float)
    med = float(ch.median())
    spread = float(1.4826 * (ch - med).abs().median()) or float(ch.std() or 0) or 1e-9
    out.update(n_compared=int(len(both)), usual_change=[float(ch.quantile(.1)), float(ch.quantile(.9))],
               median_change=med, spread=spread,
               scale=100.0 if float(df["trait_value"].abs().max()) <= 1.0 else 1.0)
    z = (ch - med) / spread
    floor = req.min_share * abs(float(a[both].median()))
    out["min_change"] = floor
    flagged = z[(z.abs() > req.z) & ((ch - med).abs() >= floor)].sort_values(key=lambda s: -s.abs())
    acc = df.drop_duplicates("plot").set_index("plot")["accession_name"]
    decisions = {(f.get("plot"), f.get("date")): f for f in load_flags(req.experiment_name, req.season_name)
                 if (f.get("site") or None) == (req.site_name or None) and (f.get("population") or None) == (req.population or None)}
    imgs_a = plot_images(req.experiment_name, req.site_name, req.population, prev) if len(flagged) else {}
    imgs_b = plot_images(req.experiment_name, req.site_name, req.population, req.date) if len(flagged) else {}
    for p, zz in flagged.items():
        d = decisions.get((str(p), req.date.isoformat())) or {}
        out["plots"].append({"plot": str(p), "accession": acc.get(p), "before": float(a[p]), "after": float(b[p]),
                             "change": float(ch[p]), "z": float(zz), "check_plot": not str(p).isdigit(),
                             "image_before": f"gemini/{imgs_a[p]}" if p in imgs_a else None,
                             "image_after": f"gemini/{imgs_b[p]}" if p in imgs_b else None,
                             "decision": d.get("decision"), "reason": d.get("reason")})
    return out


def _pattern(raw: bytes) -> Optional[np.ndarray]:
    """A small, normalized greenness pattern of a plot image (long side vertical)."""
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        return None
    if im.width > im.height:
        im = im.rotate(90, expand=True)
    a = np.asarray(im.resize((12, 36)), dtype=np.float32) / 255
    g = (2 * a[..., 1] - a[..., 0] - a[..., 2]) / (a.sum(2) + 1e-6)
    s = g.std()
    return (g - g.mean()) / s if s > 1e-6 else None


def _patterns(names: dict[str, str]) -> dict[str, np.ndarray]:
    from gemini.rest_api.controllers.files import minio_storage_provider as store

    def one(item):
        p, n = item
        try:
            r = store.download_file_stream(object_name=n, bucket_name="gemini")
            raw = r.read()
            r.close()
            return p, _pattern(raw)
        except Exception:
            return p, None

    with ThreadPoolExecutor(8) as ex:
        return {p: g for p, g in ex.map(one, names.items()) if g is not None}


def block_check(req: ChangedPlotsRequest) -> dict:
    """Per block (design treatment, else all plots): how many plots look more like a neighbor's image
    on the previous date than like their own. A large share means the boxes may sit one bed off."""
    from gemini.rest_api.controllers.multivariate_analysis import _plot_design_treatments

    df = _scope_frame(req.experiment_name, req.season_name, req.site_name, req.population, req.trait_name)
    out = {"date": req.date.isoformat(), "previous_date": None, "blocks": [], "notes": []}
    if df.empty:
        out["notes"].append("no plots in this scope")
        return out
    earlier = sorted(d for d in set(df["collection_date"]) if d < req.date)
    if not earlier:
        out["notes"].append("no earlier date to compare with")
        return out
    prev = earlier[-1]
    out["previous_date"] = prev.isoformat()
    cur = _patterns(plot_images(req.experiment_name, req.site_name, req.population, req.date))
    old = _patterns(plot_images(req.experiment_name, req.site_name, req.population, prev))
    if not cur or not old:
        out["notes"].append("plot images are missing on one of the two dates")
        return out
    cells = df.drop_duplicates("plot")[["plot", "plot_id", "plot_row_number", "plot_column_number"]]
    pos = {r.plot: (r.plot_row_number, r.plot_column_number) for r in cells.itertuples() if r.plot_row_number is not None}
    at = {v: k for k, v in pos.items()}
    try:
        trt = _plot_design_treatments({str(p) for p in cells["plot_id"].dropna()})
    except Exception:
        trt = {}
    block_of = {r.plot: trt.get(str(r.plot_id)) or "All plots" for r in cells.itertuples()}
    tally: dict[str, list] = {}
    for p, g in cur.items():
        if p not in old or p not in pos:
            continue
        row, col = pos[p]
        nb = [at.get((row, col + k)) for k in (-1, 1)]
        nb = [q for q in nb if q in old]
        if not nb:
            continue
        own = float((g * old[p]).mean())
        better = max(float((g * old[q]).mean()) for q in nb) > own
        t = tally.setdefault(block_of.get(p, "All plots"), [0, 0, []])
        t[1] += 1
        if better:
            t[0] += 1
            t[2].append(p)
    for name, (n_nb, n, plots) in sorted(tally.items()):
        share = n_nb / n if n else 0.0
        out["blocks"].append({"block": name, "compared": n, "neighbor_better": n_nb, "share": round(share, 3),
                              "warn": n >= MIN_BLOCK and share >= BLOCK_NEIGHBOR_SHARE, "plots": plots})
    return out
