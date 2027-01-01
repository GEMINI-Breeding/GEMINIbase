"""Season curves over the REST API: fit each plot's time series, save its parameters as traits.

GET  /season_curves/library         the smoothers, curves (equation, parameters) and readouts
POST /season_curves/fit             fit every plot (and every genotype's means) in a scope;
                                    with `save`, write the parameters and readouts as plot traits
GET  /season_curves/planting_date   the planting date kept with a season (per site if set)
POST /season_curves/planting_date   keep one (season_info.planting_date / planting_dates[site])
POST /season_curves/heritability    H² of the trait on each flight next to H² of its saved curve traits

Saved traits have `trait_info.date_scope = "season"` (one value per plot for the season, like
yield), and `trait_info.season_curve` says how they were made. A re-fit with `replace` deletes
the traits an earlier fit of the same source trait made (through Trait.delete, as the API's
trait delete does) and writes them again.
"""

from __future__ import annotations

import json
import logging
import re

from datetime import date, datetime
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from litestar import Response
from litestar.controller import Controller
from litestar.handlers import get, post
from pydantic import Field
from sqlalchemy import text

from gemini.db.core.base import db_engine
from gemini.rest_api.controllers import season_curves as sc
from gemini.rest_api.controllers.plot_flags import (
    ChangedPlotsRequest,
    PlotFlagRequest,
    block_check,
    changed_plots,
    set_flag,
)
from gemini.rest_api.models import RESTAPIBase, RESTAPIError

logger = logging.getLogger(__name__)

SOURCE = "SEASON_CURVE"
MAX_PLOTS = 5000


class SeasonCurveRequest(RESTAPIBase):
    trait_name: str
    experiment_names: Optional[List[str]] = None
    season_names: Optional[List[str]] = None
    site_names: Optional[List[str]] = None
    populations: Optional[List[str]] = None
    planting_date: Optional[date] = None   # else the season's own, else the first flight
    # Management: only plots whose field design names one of these treatments (WW, WL, ...).
    treatments: Optional[List[str]] = None
    # Flights to leave out (ISO dates), e.g. dates whose plot images missed the canopy.
    exclude_dates: Optional[List[date]] = None
    smoother: str = "none"
    # Gaussian kernel, days; None: half the usual gap between flights (weekly flights: 3.5 days),
    # so neighbouring flights barely blur each other and a one-flight peak keeps its height.
    width: Optional[float] = Field(None, gt=0)
    span: float = 0.5                      # LOESS
    curve: Optional[str] = None
    onset_share: float = Field(0.5, gt=0, lt=1)
    held_out: bool = False                 # leave-one-flight-out error per plot (slower)
    save: bool = False
    replace: bool = False
    outputs: Optional[List[str]] = None    # parameter / readout keys to save; default all
    # Field measurements to draw over the curves (dated: hand counts on some days).
    reference_trait: Optional[str] = None
    reference_dataset_ids: Optional[List[str]] = None
    reference_column: Optional[str] = None
    # Time axis: days (after planting, else after the first flight) or growing degree days, accumulated
    # from planting over `daily_gdd` (date → that day's degree days, from the scope's weather).
    x_axis: str = "days"
    daily_gdd: Optional[Dict[str, float]] = None
    # How the degree days were counted, kept with saved traits.
    gdd_base: Optional[float] = None
    gdd_cap: Optional[float] = None
    weather_station: Optional[str] = None


class CompareYear(RESTAPIBase):
    """One season of a comparison: its own trait (another model's counts, a calibrated copy…), scope and axis."""
    trait_name: str
    experiment_name: str
    season_name: str
    site_name: Optional[str] = None
    population: Optional[str] = None
    planting_date: Optional[date] = None
    daily_gdd: Optional[Dict[str, float]] = None
    label: Optional[str] = None
    treatment: Optional[str] = None   # one management (WW, WL...) of the planting
    exclude_dates: Optional[List[date]] = None


class SeasonCompareRequest(RESTAPIBase):
    years: List[CompareYear] = Field(..., min_length=2, max_length=6)
    x_axis: str = "days"
    smoother: str = "none"
    width: Optional[float] = Field(None, gt=0)   # None: half the usual gap between flights
    span: float = 0.5
    curve: Optional[str] = None
    onset_share: float = Field(0.5, gt=0, lt=1)


class GddBaseRequest(RESTAPIBase):
    experiment_name: str
    season_name: str
    gdd_base: Optional[float] = None       # None: forget it (the crop's default applies)
    population: Optional[str] = None       # the base of one crop in the season


class PlantingDateRequest(RESTAPIBase):
    experiment_name: str
    season_name: str
    planting_date: Optional[date] = None   # None: forget it
    site_name: Optional[str] = None        # a date for one site of the season
    population: Optional[str] = None       # a date for one crop (at the site, or at every site)


def _season_row(experiment: str, season: str):
    with db_engine.get_session() as s:
        return s.execute(text(
            "SELECT s.id, s.season_info FROM gemini.seasons s JOIN gemini.experiments e ON e.id = s.experiment_id "
            "WHERE e.experiment_name = :e AND s.season_name = :s"), {"e": experiment, "s": season}).first()


def _crop_key(site: Optional[str], population: Optional[str]) -> str:
    """Where a planting date is kept in season_info.planting_dates: one crop at one site ("Davis|Cowpea"),
    one crop at every site ("|Cowpea"), or a whole site ("Davis", the older form)."""
    return f"{site or ''}|{population}" if population else (site or "")


def planting_date_for(experiment: str, season: str, site: Optional[str],
                      population: Optional[str] = None) -> Optional[date]:
    """The crop's own planting date, else the site's, else the season's."""
    row = _season_row(experiment, season)
    if row is None:
        return None
    info = row[1] or {}
    per = info.get("planting_dates") or {}
    v = None
    if population:
        v = per.get(_crop_key(site, population)) or per.get(_crop_key(None, population))
    v = v or (per.get(site) if site else None) or info.get("planting_date")
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def gdd_base_for(experiment: str, season: str, population: Optional[str] = None) -> Optional[float]:
    """The base temperature kept for this crop in the season, else the season's."""
    row = _season_row(experiment, season)
    if row is None:
        return None
    info = row[1] or {}
    v = (info.get("gdd_bases") or {}).get(population) if population else None
    v = v if v is not None else info.get("gdd_base")
    return float(v) if v is not None else None


def _load(req: SeasonCurveRequest) -> pd.DataFrame:
    from gemini.rest_api.controllers.multivariate_analysis import MultivariateRequest, _fetch_long

    mreq = MultivariateRequest(trait_names=[req.trait_name], experiment_names=req.experiment_names,
                               season_names=req.season_names, site_names=req.site_names,
                               populations=req.populations)
    df, _ = _fetch_long(mreq)
    if df.empty:
        return df
    df = df[df["trait_value"].notna() & df["collection_date"].notna()].copy()
    df["collection_date"] = pd.to_datetime(df["collection_date"]).dt.date
    df["trait_value"] = df["trait_value"].astype(float)
    if req.exclude_dates:
        df = df[~df["collection_date"].isin(set(req.exclude_dates))].copy()
    for c in ("plot_number", "plot_row_number", "plot_column_number", "accession_name", "population"):
        df[c] = df[c].where(df[c].notna(), None)
    if req.treatments:
        from gemini.rest_api.controllers.multivariate_analysis import _plot_design_treatments

        trt = _plot_design_treatments({str(p) for p in df["plot_id"].dropna()}) if "plot_id" in df.columns else {}
        want = {str(t) for t in req.treatments}
        df = df[df["plot_id"].map(lambda p: trt.get(str(p)) in want)].copy() if trt else df.iloc[0:0]
    return df


def treatments_in_scope(experiment_name: str, season_name: Optional[str] = None,
                        site_name: Optional[str] = None, population: Optional[str] = None) -> list[str]:
    """The management treatments the scope's plots carry from their field design."""
    from gemini.api.plot import Plot
    from gemini.rest_api.controllers.multivariate_analysis import _DESIGN_TREATMENT_KEYS

    plots = Plot.search(experiment_name=experiment_name, season_name=season_name, site_name=site_name,
                        population_name=population) or []
    seen: dict[str, int] = {}
    for p in plots:
        props = ((getattr(p, "plot_geometry_info", None) or {}).get("properties") or {})
        v = next((props[k] for k in _DESIGN_TREATMENT_KEYS if props.get(k) not in (None, "")), None)
        if v is not None:
            seen[str(v).strip()] = seen.get(str(v).strip(), 0) + 1
    return sorted(seen)


def _plot_label(r) -> str:
    if r["plot_number"] not in (None, ""):
        return str(r["plot_number"])
    return f"r{r['plot_row_number']}c{r['plot_column_number']}"


def _reference(req: SeasonCurveRequest) -> tuple[dict, list[str]]:
    """Dated field values by plot key: {key: [(date, value)]}, and notes on what was left out."""
    from gemini.rest_api.controllers.trait_check import _key_id, _key_rc, _num

    by: dict[str, list] = {}
    notes: list[str] = []

    def add(pid, row, col, d, v):
        v = _num(v)
        if v is None or d is None:
            return
        for k in {_key_id(pid), _key_rc(row, col)} - {None}:
            by.setdefault(k, []).append((d, v))

    if req.reference_trait:
        from gemini.rest_api.controllers.multivariate_analysis import MultivariateRequest, _fetch_long
        mreq = MultivariateRequest(trait_names=[req.reference_trait], experiment_names=req.experiment_names,
                                   season_names=req.season_names, site_names=req.site_names, populations=req.populations)
        df, _ = _fetch_long(mreq)
        if not df.empty:
            days = set(pd.to_datetime(df["collection_date"]).dt.date.dropna())
            if len(days) <= 1:
                notes.append(f"{req.reference_trait} was recorded once (a season measurement): check the saved "
                             "curve traits against it instead")
            else:
                for _, r in df.iterrows():
                    d = pd.to_datetime(r["collection_date"]).date() if r["collection_date"] is not None else None
                    add(r["plot_number"], r["plot_row_number"], r["plot_column_number"], d, r["trait_value"])
    if req.reference_dataset_ids and req.reference_column:
        from gemini.api.reference_data import ReferenceDataset
        for i in req.reference_dataset_ids:
            ds = ReferenceDataset.get_by_id(id=i)
            if ds is None:
                notes.append(f"reference dataset {i} not found")
                continue
            if not ds.dataset_date:
                notes.append(f"{ds.name} has no date (a season measurement): check the saved curve traits against it")
                continue
            for p in ds.get_plots():
                add(p.get("plot_id"), p.get("plot_row"), p.get("plot_column"), ds.dataset_date,
                    (p.get("traits") or {}).get(req.reference_column))
    for k in by:
        by[k] = sorted(set(by[k]))
    return by, notes


def _curve_at(p: dict, curve: Optional[str], t: float) -> Optional[float]:
    """The plot's drawn curve at day t: the fit, else (no curve chosen) the smoothed or measured
    points joined. A plot the chosen curve could not fit has none."""
    if curve:
        if not (p.get("ok") and p.get("params")):
            return None
        v = float(sc.CURVES[curve].f(np.asarray([t], float), *p["params"].values())[0])
        return v if np.isfinite(v) else None
    pts = p.get("smoothed") or p.get("points")
    if not pts:
        return None
    a = np.asarray(pts, float)
    if t < a[0, 0] - 3 or t > a[-1, 0] + 3:  # no reading far outside the flights
        return None
    return float(np.interp(t, a[:, 0], a[:, 1]))


def _attach_reference(req: SeasonCurveRequest, plots: list, origins: dict) -> dict:
    from gemini.rest_api.controllers.trait_check import _key_id, _key_rc

    ref, notes = _reference(req)
    if not ref:
        return {"dates": [], "notes": notes or ["no dated field values matched these plots"]}
    per_date: dict[str, list] = {}
    unfitted = 0
    for p in plots:
        hits = ref.get(_key_id(p.get("plot_number"))) or ref.get(_key_rc(p.get("row"), p.get("col"))) or []
        if not hits:
            continue
        origin = origins[(p["experiment"], p["season"], p["site"], p.get("population") or "")]
        pts, res = [], []
        for d, v in hits:
            t = origin(d)
            pts.append([t, v])
            c = _curve_at(p, req.curve, t)
            if c is not None:
                res.append([t, v - c])
                per_date.setdefault(d.isoformat(), []).append((v, c))
        p["reference"] = pts
        p["reference_residuals"] = res
        unfitted += bool(req.curve and not (p.get("ok") and p.get("params")))
    if unfitted:
        notes.append(f"{unfitted} plots with field values have no fitted curve and are left out of the comparison")
    dates = []
    for d, vc in sorted(per_date.items()):
        v = np.asarray([a for a, _ in vc])
        c = np.asarray([b for _, b in vc])
        r = float(np.corrcoef(v, c)[0, 1]) if len(v) > 2 and v.std() > 0 and c.std() > 0 else None
        dates.append({"date": d, "plots": len(v), "field_minus_curve": float((v - c).mean()),
                      "mean_abs_diff": float(np.abs(v - c).mean()), "r": r,
                      "field_mean": float(v.mean()), "curve_mean": float(c.mean())})
    against = "curve" if req.curve else ("smoothed" if req.smoother != "none" else "points")
    return {"trait": req.reference_trait, "column": req.reference_column, "dates": dates, "notes": notes,
            "against": against}


def auto_width(dates) -> float:
    """Half the usual (median) gap between flights, in days; at least 1 day."""
    ds = sorted(set(dates))
    gaps = [(b - a).days for a, b in zip(ds, ds[1:]) if (b - a).days > 0]
    return max(1.0, float(np.median(gaps)) / 2) if gaps else 3.5


def fit_scope(req: SeasonCurveRequest) -> dict:
    if req.curve and req.curve not in sc.CURVES:
        raise ValueError(f"no curve called {req.curve}")
    if req.smoother not in sc.SMOOTHERS:
        raise ValueError(f"no smoothing called {req.smoother}")
    df = _load(req)
    if df.empty:
        raise ValueError("no dated records of this trait in the scope")
    kw = dict(smoother=req.smoother, width=req.width, span=req.span, curve=req.curve, onset_share=req.onset_share)
    plots, genotypes, origins = [], [], []
    origin_of: dict = {}
    env_keys = ["experiment_name", "season_name", "site_name", "_crop"]
    df = df.assign(_crop=df["population"].fillna(""))
    n_plots = 0
    gdd = None
    if req.x_axis == "gdd":
        if not req.daily_gdd:
            raise ValueError("growing degree days need the season's daily weather (daily_gdd)")
        gdd = {date.fromisoformat(k[:10]): float(v) for k, v in req.daily_gdd.items() if v is not None}
    elif req.x_axis != "days":
        raise ValueError(f"no time axis called {req.x_axis}")
    for (exp, season, site, crop), env in df.groupby(env_keys, dropna=False, sort=True):
        planting = req.planting_date or planting_date_for(exp, season, site, crop or None)
        dates = sorted(env["collection_date"].unique())
        start = planting or dates[0]
        # Smoothing width in days: as asked, else half the usual gap between this planting's flights.
        width_days = req.width if req.width else auto_width(dates)
        env_kw = {**kw, "width": width_days}
        filled = 0
        if gdd is not None:
            x = {d: sc.gdd_at(d, start, gdd)[0] for d in dates}
            filled = sc.gdd_at(dates[-1], start, gdd)[1]
            per_day = x[dates[-1]] / max((dates[-1] - start).days, 1)
            # The smoothing width is set in days: the same span of the season in degree days.
            env_kw = {**kw, "width": width_days * per_day}
            origin_of[(exp, season, site, crop)] = (lambda d, s0=start: sc.gdd_at(d, s0, gdd)[0])
        else:
            x = dict(zip(dates, sc.day_numbers(dates, planting)))
            origin_of[(exp, season, site, crop)] = (lambda d, s0=start: float((d - s0).days))
        origins.append({"experiment": exp, "season": season, "site": site, "population": crop or None,
                        "planting_date": planting.isoformat() if planting else None,
                        "x_axis": "gdd" if gdd is not None else ("dap" if planting else "first_flight"),
                        "gdd_days_filled": filled if gdd is not None else None,
                        "width_days": round(float(width_days), 2), "width_auto": not req.width,
                        "first_date": dates[0].isoformat(),
                        "last_date": dates[-1].isoformat(), "dates": [d.isoformat() for d in dates],
                        "x": [float(x[d]) for d in dates]})
        env = env.assign(plot=env.apply(_plot_label, axis=1), t=env["collection_date"].map(x))
        for (plot, pop), g in env.groupby(["plot", env["population"].fillna("")], sort=False):
            n_plots += 1
            if n_plots > MAX_PLOTS:
                raise ValueError(f"more than {MAX_PLOTS} plots: narrow the scope")
            s = g.groupby("t")["trait_value"].mean()
            r = sc.model_series(s.index.tolist(), s.tolist(), **env_kw)
            if req.held_out and r["ok"]:
                r["held_out_rmse"] = sc.held_out_rmse(s.index.tolist(), s.tolist(), **env_kw)
            first = g.iloc[0]
            plots.append({"experiment": exp, "season": season, "site": site, "population": pop or None,
                          "plot_number": first["plot_number"], "row": first["plot_row_number"],
                          "col": first["plot_column_number"], "plot": plot,
                          "accession": next((a for a in g["accession_name"] if a), None),
                          "points": [[float(a), float(b)] for a, b in s.items()], **r})
        means = env.groupby(["accession_name", "t"])["trait_value"].mean()
        for acc, s in means.groupby(level=0):
            s = s.droplevel(0)
            r = sc.model_series(s.index.tolist(), s.tolist(), **env_kw)
            genotypes.append({"experiment": exp, "season": season, "site": site, "population": crop or None,
                              "accession": acc,
                              "points": [[float(a), float(b)] for a, b in s.items()], **r})
    reference = (_attach_reference(req, plots, origin_of)
                 if req.reference_trait or (req.reference_dataset_ids and req.reference_column) else None)
    ok = [p for p in plots if p["ok"]]
    r2 = [p["quality"].get("r2") for p in ok if p["quality"].get("r2") is not None]
    flagged = [p["plot"] for p in plots if not p["ok"] or p.get("message")]
    return {"trait_name": req.trait_name, "curve": sc.CURVES[req.curve].describe() if req.curve else None,
            "smoother": req.smoother, "width": req.width, "width_auto": not req.width,
            "span": req.span, "onset_share": req.onset_share,
            "environments": origins, "plots": plots, "genotypes": genotypes, "reference": reference,
            "summary": {"plots": len(plots), "fitted": len(ok), "flagged": len(flagged),
                        "median_r2": float(np.median(r2)) if r2 else None,
                        "median_held_out_rmse": (float(np.median(h)) if (h := [p["held_out_rmse"] for p in ok
                                                 if p.get("held_out_rmse") is not None]) else None)}}


def _outputs(req: SeasonCurveRequest) -> list[tuple[str, str, str]]:
    """(key, kind, unit) of what is saved: the curve's parameters, then the readouts."""
    out = []
    if req.curve:
        out += [(p.key, "param", p.unit) for p in sc.CURVES[req.curve].params]
    # A curve that only rises peaks at the last flight: its peak time and end say nothing.
    skip = {"peak_time", "end"} if req.curve and sc.CURVES[req.curve].family == "cumulative" else set()
    out += [(k, "readout", v[2]) for k, v in sc.READOUTS.items() if k not in skip]
    if req.outputs:
        out = [o for o in out if o[0] in req.outputs]
    return out


def save_fits(req: SeasonCurveRequest, result: dict) -> dict:
    from gemini.api.dataset import Dataset
    from gemini.api.enums import GEMINITraitLevel
    from gemini.api.experiment import Experiment
    from gemini.api.trait import Trait

    source = Trait.get(trait_name=req.trait_name)
    units = getattr(source, "trait_units", None)
    at = datetime.now().isoformat(timespec="seconds")
    x_axis = ("gdd" if req.x_axis == "gdd"
              else "dap" if all(e["planting_date"] for e in result["environments"]) else "first_flight")
    made = {"source": req.trait_name, "curve": req.curve, "smoother": req.smoother,
            "width": req.width if req.width else {f"{e['experiment']}/{e['season']}/{e['site']}/{e.get('population') or '-'}":
                                                  e.get("width_days") for e in result["environments"]},
            "span": req.span, "onset_share": req.onset_share, "x_axis": x_axis, "at": at,
            **({"gdd": {"base": req.gdd_base, "cap": req.gdd_cap, "station": req.weather_station}}
               if x_axis == "gdd" else {}),
            "planting": {f"{e['experiment']}/{e['season']}/{e['site']}/{e.get('population') or '-'}": e["planting_date"]
                         for e in result["environments"]},
            "scope": {k: getattr(req, k) for k in ("experiment_names", "season_names", "site_names", "populations")},
            "summary": result["summary"]}
    last = {(e["experiment"], e["season"], e["site"], e.get("population") or ""): date.fromisoformat(e["last_date"])
            for e in result["environments"]}
    names, written = [], 0
    for key, kind, unit in _outputs(req):
        name = sc.trait_name_for(req.trait_name, req.curve, key)
        if x_axis == "gdd":
            name += " (GDD)"        # beside, not over, the same readout in days
        old = Trait.get(trait_name=name)
        if old is not None:
            mine = ((getattr(old, "trait_info", None) or {}).get("season_curve") or {}).get("source") == req.trait_name
            if not (req.replace and mine):
                raise FileExistsError(f"A trait named {name} exists already"
                                      + (": fit again with replace to write it anew." if mine else "."))
            # Replace only what this fit covers: other seasons and sites saved under the
            # same name (an earlier year's curve) stay.
        info = {"date_scope": "season", "season_curve": {**made, "output": key, "kind": kind}}
        if old is not None:
            # The trait now says how this fit was made; each earlier scope's settings stay
            # under fits, keyed by the scope they covered.
            prev = dict(getattr(old, "trait_info", None) or {})
            fits = dict(prev.get("season_curve_fits") or {})
            before = prev.get("season_curve") or {}
            if before:
                fits.setdefault(json.dumps(before.get("scope") or {}, sort_keys=True), before)
            fits[json.dumps(made["scope"], sort_keys=True)] = info["season_curve"]
            try:
                old.set_info({**prev, **info, "season_curve_fits": fits})
            except Exception:
                logger.warning(f"could not update how {name} was made")
        rows = [p for p in result["plots"] if p["ok"]
                and (p["params"] if kind == "param" else p["readouts"]).get(key) is not None]
        if not rows:
            continue
        traits: Dict[str, object] = {}
        df = pd.DataFrame(rows)
        groups = list(df.groupby(["experiment", "season", "site", df["population"].fillna("")], sort=True))
        if old is not None:
            # Replace what this fit covers before writing anything: the dataset names hold the
            # experiment, and dataset names are global, so one experiment's save never removes
            # another's. Older saves were named without the experiment: those are removed only
            # when they belong to this experiment alone.
            for (exp, season, site, pop), _ in groups:
                for dname, legacy in ((_dataset_name(name, exp, season, site, pop), False),
                                      (f"{SOURCE} · {name} · {season}/{site}/{pop or '-'}", True)):
                    for d in Dataset.search(dataset_name=dname, experiment_name=exp) or []:
                        if legacy:
                            owners = {getattr(e, "experiment_name", None)
                                      for e in (d.get_associated_experiments() or [])}
                            if owners - {exp}:
                                logger.warning(f"kept {dname}: it also holds {sorted(owners - {exp})}")
                                continue
                        if not d.delete():
                            raise RuntimeError(f"could not replace {name} in {season}/{site}")
        for (exp, season, site, pop), part in groups:
            if exp not in traits:
                t = Trait.get(trait_name=name)
                e = Experiment.get(experiment_name=exp)
                if t is None:
                    t = e.create_new_trait(trait_name=name, trait_units=sc.unit_for(unit, units, x_axis),
                                           trait_level=GEMINITraitLevel(getattr(source, "trait_level_id", None) or 0),
                                           trait_metrics={}, trait_info=info)
                elif e is not None:
                    e.associate_trait(trait_name=name)
                traits[exp] = t
            day = last.get((exp, season, site, pop or "")) or max(
                v for k, v in last.items() if k[:3] == (exp, season, site))
            dataset_name = _dataset_name(name, exp, season, site, pop)
            vals = [(p["params"] if kind == "param" else p["readouts"])[key] for p in part.to_dict("records")]
            ok, ids = traits[exp].insert_records(
                timestamps=[datetime.combine(day, datetime.min.time())] * len(part),
                collection_date=day,
                trait_values=[float(v) for v in vals],
                dataset_name=dataset_name,
                experiment_name=exp, season_name=season, site_name=site,
                plot_numbers=[None if v in ("", None) else str(v) for v in part["plot_number"]],
                plot_row_numbers=[None if v is None or pd.isna(v) else int(v) for v in part["row"]],
                plot_column_numbers=[None if v is None or pd.isna(v) else int(v) for v in part["col"]],
                accession_names=[v or None for v in part["accession"]],
                population_name=pop or None,
                record_info=[{"source": SOURCE, "season_curve_of": req.trait_name,
                              "r2": (p["quality"] or {}).get("r2"), "message": p.get("message")}
                             for p in part.to_dict("records")],
            )
            if not ok:
                raise RuntimeError(f"could not write {name}")
            written += len(ids)
        names.append(name)
    return {"traits": names, "records": written, "x_axis": x_axis}


def _dataset_name(name: str, exp: str, season: str, site: str, pop: str) -> str:
    """One saved fit's dataset. Dataset names are unique across all experiments (and a
    dataset's delete removes its records by name), so the experiment is part of it."""
    return f"{SOURCE} · {name} · {exp} · {season}/{site}/{pop or '-'}"


def _plain(v):
    """Plain JSON values: numpy scalars to Python, NaN and infinities to null."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        f = float(v)
        return f if np.isfinite(f) else None
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if v is pd.NaT:
        return None
    return v


class SeasonHeritabilityRequest(RESTAPIBase):
    trait_name: str
    experiment_names: Optional[List[str]] = None
    season_names: Optional[List[str]] = None
    site_names: Optional[List[str]] = None
    populations: Optional[List[str]] = None


def heritability_compare(req: SeasonHeritabilityRequest) -> dict:
    """H² of the trait on each flight next to H² of every trait saved from its curves."""
    from gemini.rest_api.controllers.multivariate_analysis import (
        MultivariateRequest, _aggregate_per_plot, _build_heritability_panels, _fetch_long)

    scope = {k: getattr(req, k) for k in ("experiment_names", "season_names", "site_names", "populations")}

    def panels(names: list[str], **kw) -> list:
        mreq = MultivariateRequest(trait_names=names, collapse_replicates=False, **scope, **kw)
        df, _ = _fetch_long(mreq)
        if df.empty:
            return []
        return _build_heritability_panels(_aggregate_per_plot(df, mreq), names)

    def row(p) -> dict:
        d = p.model_dump() if hasattr(p, "model_dump") else dict(p)
        return {k: d.get(k) for k in ("trait_name", "env_label", "h2", "var_g", "var_e", "mean_reps", "n_groups",
                                      "convergence_status", "message")}

    base = MultivariateRequest(trait_names=[req.trait_name], **scope)
    df, _ = _fetch_long(base)
    flights = []
    if not df.empty:
        days = sorted({d for d in pd.to_datetime(df["collection_date"]).dt.date.dropna()})
        for day in days:
            mreq = base.model_copy(update={"aggregation": "date", "aggregation_date": day,
                                           "collapse_replicates": False})
            for p in _build_heritability_panels(_aggregate_per_plot(df, mreq), [req.trait_name]):
                flights.append({"date": day.isoformat(), **row(p)})
    with db_engine.get_session() as s:
        saved = [r[0] for r in s.execute(text(
            "SELECT trait_name FROM gemini.traits WHERE trait_info->'season_curve'->>'source' = :n "
            "ORDER BY trait_name"), {"n": req.trait_name}).all()]
    params = []
    if saved:
        info = {}
        with db_engine.get_session() as s:
            for n, i in s.execute(text("SELECT trait_name, trait_info->'season_curve' FROM gemini.traits "
                                       "WHERE trait_name = ANY(:n)"), {"n": saved}).all():
                info[n] = i or {}
        for p in panels(saved):
            r = row(p)
            sc_info = info.get(r["trait_name"], {})
            params.append({**r, "curve": sc_info.get("curve"), "output": sc_info.get("output"),
                           "kind": sc_info.get("kind"), "smoother": sc_info.get("smoother")})
    h = [f["h2"] for f in flights if f.get("h2") is not None]
    return {"trait_name": req.trait_name, "flights": flights, "parameters": params,
            "flights_summary": {"n": len(h), "min": min(h) if h else None, "max": max(h) if h else None,
                                "median": float(np.median(h)) if h else None}}


def _rank_pairs(means: dict) -> list[dict]:
    """Spearman ρ of genotype means between every two seasons, on the genotypes both grew."""
    from scipy.stats import spearmanr
    labels, out = list(means), []
    for i, a in enumerate(labels):
        for b in labels[i + 1:]:
            shared = sorted(set(means[a]) & set(means[b]))
            rho = p = None
            if len(shared) >= 4:
                r = spearmanr([means[a][g] for g in shared], [means[b][g] for g in shared])
                rho, p = float(r.statistic), float(r.pvalue)
            out.append({"a": a, "b": b, "n": len(shared), "rho": rho, "p": p})
    return out


def _g_by_year(rows: pd.DataFrame, factor: str = "Season") -> dict:
    """value ~ genotype + planting + genotype × planting (Type II), on the genotypes grown in more
    than one planting. `factor` names what the plantings differ in (Season, Site, Treatment...)."""
    word = factor.lower()
    import statsmodels.api as sm
    import statsmodels.formula.api as smf
    seen = rows.groupby("g")["year"].nunique()
    df = rows[rows["g"].isin(seen[seen > 1].index)]
    if df["year"].nunique() < 2 or df["g"].nunique() < 3:
        return {"terms": [], "message": f"Too few genotypes grown in more than one {word} to split genotype from {word}."}
    replicated = (df.groupby(["g", "year"]).size() > 1).any()
    formula = "y ~ C(g) + C(year)" + (" + C(g):C(year)" if replicated else "")
    try:
        tbl = sm.stats.anova_lm(smf.ols(formula, data=df).fit(), typ=2)
    except Exception as e:  # singular designs
        return {"terms": [], "message": f"Could not fit: {e}"}
    total = float(tbl["sum_sq"].sum())
    names = {"C(g)": "Genotype", "C(year)": factor, "C(g):C(year)": f"Genotype × {word}", "Residual": "Residual"}
    terms = [{"term": names.get(k, k), "df": float(r["df"]),
              "F": None if pd.isna(r.get("F")) else float(r["F"]),
              "p": None if pd.isna(r.get("PR(>F)")) else float(r["PR(>F)"]),
              "eta2": float(r["sum_sq"]) / total if total else None} for k, r in tbl.iterrows()]
    return {"terms": terms, "n": int(len(df)), "genotypes": int(df["g"].nunique()),
            "factor": factor,
            "message": None if replicated else f"No genotype has more than one plot in a {word}: genotype × {word} is left out."}


def compare_seasons(req: SeasonCompareRequest) -> dict:
    """Fit each season on its own trait and time axis, then put their curve numbers side by side."""
    years, fits = [], []
    # What tells the plantings apart names the interaction: season, site, crop or treatment.
    parts = {"Season": [y.season_name for y in req.years], "Site": [y.site_name or "" for y in req.years],
             "Crop": [y.population or "" for y in req.years], "Treatment": [y.treatment or "" for y in req.years],
             "Experiment": [y.experiment_name for y in req.years]}
    differ = [k for k, v in parts.items() if len(set(v)) > 1]
    factor = differ[0] if len(differ) == 1 else "Environment"
    for i, y in enumerate(req.years):
        label = y.label or " · ".join(parts[k][i] for k in (differ or ["Season"]) if parts[k][i]) or y.season_name
        if label in [v["label"] for v in years]:
            label = f"{label} · {i + 1}"
        fits.append(fit_scope(SeasonCurveRequest(
            trait_name=y.trait_name, experiment_names=[y.experiment_name], season_names=[y.season_name],
            site_names=[y.site_name] if y.site_name else None, populations=[y.population] if y.population else None,
            treatments=[y.treatment] if y.treatment else None, exclude_dates=y.exclude_dates,
            planting_date=y.planting_date, smoother=req.smoother, width=req.width, span=req.span, curve=req.curve,
            onset_share=req.onset_share, x_axis=req.x_axis, daily_gdd=y.daily_gdd)))
        years.append({"label": label, "trait_name": y.trait_name, "experiment": y.experiment_name,
                      "season": y.season_name, "site": y.site_name, "treatment": y.treatment,
                      "population": y.population, "excluded_dates": [d.isoformat() for d in (y.exclude_dates or [])],
                      "environment": fits[-1]["environments"][0],
                      "summary": fits[-1]["summary"]})
    keys = []
    if req.curve:
        c = sc.CURVES[req.curve]
        keys += [(p.key, "param", p.label, p.unit) for p in c.params]
    skip = {"peak_time", "end"} if req.curve and sc.CURVES[req.curve].family == "cumulative" else set()
    keys += [(k, "readout", v[0], v[2]) for k, v in sc.READOUTS.items() if k not in skip]
    outputs = []
    for key, kind, label, unit in keys:
        rows = [{"year": yr["label"], "g": p["accession"], "y": float(v)}
                for yr, f in zip(years, fits) for p in f["plots"]
                if p["ok"] and p.get("accession") and (v := (p["params"] if kind == "param" else p["readouts"]).get(key)) is not None
                and np.isfinite(v)]
        if not rows:
            continue
        df = pd.DataFrame(rows)
        means = {lbl: part.groupby("g")["y"].mean().to_dict() for lbl, part in df.groupby("year", sort=False)}
        outputs.append({"key": key, "kind": kind, "label": label, "unit": unit,
                        "per_year": [{"label": lbl, "mean": float(part["y"].mean()), "sd": float(part["y"].std()),
                                      "plots": int(len(part)), "genotypes": int(part["g"].nunique())}
                                     for lbl, part in df.groupby("year", sort=False)],
                        "ranks": _rank_pairs(means), "anova": _g_by_year(df, factor)})
    by_year = [{g["accession"]: g for g in f["genotypes"]} for f in fits]
    shared = sorted(set.intersection(*(set(b) for b in by_year))) if by_year else []
    genotypes = {acc: {yr["label"]: {k: b[acc].get(k) for k in ("points", "curve", "smoothed", "ok", "message")}
                       for yr, b in zip(years, by_year)} for acc in shared}
    return {"x_axis": req.x_axis, "curve": sc.CURVES[req.curve].describe() if req.curve else None,
            "years": years, "factor": factor, "outputs": outputs, "shared_genotypes": shared, "genotypes": genotypes}


class CheckPlotsRequest(RESTAPIBase):
    """The plots behind one point of a season curve: one planting, one flight date."""
    trait_name: str
    experiment_name: str
    season_name: str
    date: date
    site_name: Optional[str] = None
    population: Optional[str] = None
    treatment: Optional[str] = None
    accession: Optional[str] = None
    plots: Optional[List[str]] = None     # these plots instead of the genotype's
    sample: int = Field(24, ge=0, le=80)   # plot images checked for bare ground


_PLOT_FILE = re.compile(r"plot_(.+?)_accession_")
BARE_ROW_SHARE = 0.05     # a row of the image with less vegetation than this is bare
BARE_PLOT_SHARE = 0.25    # a plot with more bare rows than this is "mostly bare"


def _model_label(trait_name: str) -> Optional[str]:
    m = re.search(r"\(([^()]+)\)\s*$", trait_name)
    return m.group(1).strip() if m else None


def _counting_job(label: Optional[str], day: date, site: Optional[str], population: Optional[str]):
    """The newest finished counting run of this model on this date (its images and detections)."""
    if not label:
        return None
    with db_engine.get_session() as s:
        rows = s.execute(text(
            "SELECT parameters, result FROM gemini.jobs WHERE job_type = 'LOCATE_PLANTS' AND status = 'COMPLETED' "
            "AND parameters->>'count_label' = :l AND parameters->>'images_prefix' LIKE :d "
            "ORDER BY completed_at DESC NULLS LAST, created_at DESC LIMIT 20"),
            {"l": label, "d": f"%/{day.isoformat()}/%"}).all()
    for params, result in rows:
        prefix = (params or {}).get("images_prefix") or ""
        if site and f"/{site}/" not in prefix:
            continue
        if population and f"/{population}/" not in prefix:
            continue
        out = (params or {}).get("output_predictions_path") or (result or {}).get("output_predictions_path")
        return {"images_prefix": prefix, "predictions_path": out}
    return None


def _bare_share(raw: bytes) -> Optional[float]:
    """Share of an image's rows (across the plot) that are bare ground: ExG above 20 counts as plant."""
    from io import BytesIO

    from PIL import Image

    try:
        im = Image.open(BytesIO(raw)).convert("RGB")
    except Exception:
        return None
    w, h = im.size
    # Rows run across the plot's short side, so the share reads along the plot.
    im = im.resize((200, 400)) if h >= w else im.rotate(90, expand=True).resize((200, 400))
    a = np.asarray(im, dtype=np.int16)
    exg = 2 * a[..., 1] - a[..., 0] - a[..., 2]
    rows = (exg > 20).mean(axis=1)
    return float((rows < BARE_ROW_SHARE).mean())


def check_plots(req: CheckPlotsRequest) -> dict:
    """Plot images (and the model's detections) behind one point, plus a bare-ground check of the planting."""
    from gemini.rest_api.controllers.files import minio_storage_provider as store

    df = _load(SeasonCurveRequest(trait_name=req.trait_name, experiment_names=[req.experiment_name],
                                  season_names=[req.season_name],
                                  site_names=[req.site_name] if req.site_name else None,
                                  populations=[req.population] if req.population else None,
                                  treatments=[req.treatment] if req.treatment else None))
    notes: list[str] = []
    if not df.empty:
        df = df[df["collection_date"] == req.date]
    if df.empty:
        return {"date": req.date.isoformat(), "plots": [], "bare": None, "images_prefix": None,
                "notes": ["no values of this trait on this date for this planting"]}
    df = df.assign(plot=df.apply(_plot_label, axis=1))
    job = _counting_job(_model_label(req.trait_name), req.date, req.site_name, req.population)
    images: dict[str, str] = {}
    if job:
        for name in store.list_files(bucket_name="gemini", prefix=job["images_prefix"], recursive=False):
            m = _PLOT_FILE.search(name.rsplit("/", 1)[-1])
            if m and name.lower().endswith((".png", ".jpg", ".jpeg")):
                images.setdefault(m.group(1), name)
    else:
        notes.append("no counting run of this trait's model found for this date: images and detections are not shown")
    preds: dict = {}
    if job and job.get("predictions_path"):
        try:
            r = store.download_file_stream(object_name=job["predictions_path"], bucket_name="gemini")
            preds = json.loads(r.read())
            r.close()
        except Exception:
            notes.append("the detections file of that run could not be read")

    def row(r):
        p = str(r["plot"])
        pr = preds.get(p) or {}
        return {"plot": p, "accession": r.get("accession_name"), "value": float(r["trait_value"]),
                "image_path": f"gemini/{images[p]}" if p in images else None,
                "predictions": pr.get("predictions") or [] if isinstance(pr, dict) else []}

    if req.plots:
        mine = df[df["plot"].astype(str).isin({str(p) for p in req.plots})]
    elif req.accession:
        mine = df[df["accession_name"] == req.accession]
    else:
        mine = df
    plots = [row(r) for _, r in mine.sort_values("plot").iterrows()]
    bare = None
    if images and req.sample:
        # One image per plot, spread over the whole planting. Check plots (labels that are not
        # numbers, e.g. KD7) are left out: they may be cut back during the season.
        uniq = sorted({str(p) for p in df["plot"] if str(p) in images})
        pool = sorted((p for p in uniq if p.isdigit()), key=int)
        checks_left_out = len(uniq) - len(pool)
        idx = np.unique(np.linspace(0, len(pool) - 1, min(req.sample, len(pool))).round().astype(int)) if pool else []
        sampled = [pool[i] for i in idx]
        mostly = []
        for p in sampled:
            try:
                r = store.download_file_stream(object_name=images[p], bucket_name="gemini")
                share = _bare_share(r.read())
                r.close()
            except Exception:
                share = None
            if share is not None and share > BARE_PLOT_SHARE:
                mostly.append(p)
        bare = {"sampled": len(sampled), "mostly_bare": mostly, "check_plots_left_out": checks_left_out}
    return {"date": req.date.isoformat(), "plots": plots, "bare": bare,
            "images_prefix": job["images_prefix"] if job else None, "notes": notes}


class SeasonCurveController(Controller):

    @get(path="/library", sync_to_thread=True)
    def get_library(self) -> Response:
        return Response(content=sc.library(), status_code=200)

    @post(path="/fit", sync_to_thread=True)
    def fit(self, data: SeasonCurveRequest) -> Response:
        try:
            out = fit_scope(data)
            if data.save:
                out["saved"] = save_fits(data, out)
            return Response(content=_plain(out), status_code=200)
        except FileExistsError as e:
            return Response(content=RESTAPIError(error="exists", error_description=str(e)), status_code=409)
        except ValueError as e:
            return Response(content=RESTAPIError(error="bad_request", error_description=str(e)), status_code=400)
        except Exception as e:
            logger.exception("season curve fit failed")
            return Response(content=RESTAPIError(error="fit_failed", error_description=str(e)), status_code=500)

    @post(path="/changed_plots", sync_to_thread=True)
    def changed_plots_route(self, data: ChangedPlotsRequest) -> Response:
        try:
            return Response(content=_plain(changed_plots(data)), status_code=200)
        except Exception as e:
            logger.exception("changed plots failed")
            return Response(content=RESTAPIError(error="changed_plots_failed", error_description=str(e)), status_code=500)

    @post(path="/block_check", sync_to_thread=True)
    def block_check_route(self, data: ChangedPlotsRequest) -> Response:
        try:
            return Response(content=_plain(block_check(data)), status_code=200)
        except Exception as e:
            logger.exception("block check failed")
            return Response(content=RESTAPIError(error="block_check_failed", error_description=str(e)), status_code=500)

    @post(path="/plot_flags", sync_to_thread=True)
    def plot_flag_route(self, data: PlotFlagRequest) -> Response:
        try:
            return Response(content=_plain(set_flag(data)), status_code=200)
        except Exception as e:
            logger.exception("plot flag failed")
            return Response(content=RESTAPIError(error="plot_flag_failed", error_description=str(e)), status_code=500)

    @post(path="/check_plots", sync_to_thread=True)
    def check_plots_route(self, data: CheckPlotsRequest) -> Response:
        try:
            return Response(content=_plain(check_plots(data)), status_code=200)
        except ValueError as e:
            return Response(content=RESTAPIError(error="bad_request", error_description=str(e)), status_code=400)
        except Exception as e:
            logger.exception("plot check failed")
            return Response(content=RESTAPIError(error="check_failed", error_description=str(e)), status_code=500)

    @post(path="/compare", sync_to_thread=True)
    def compare(self, data: SeasonCompareRequest) -> Response:
        try:
            return Response(content=_plain(compare_seasons(data)), status_code=200)
        except ValueError as e:
            return Response(content=RESTAPIError(error="bad_request", error_description=str(e)), status_code=400)
        except Exception as e:
            logger.exception("season comparison failed")
            return Response(content=RESTAPIError(error="compare_failed", error_description=str(e)), status_code=500)

    @post(path="/gdd_base", sync_to_thread=True)
    def set_gdd_base(self, data: GddBaseRequest) -> Response:
        row = _season_row(data.experiment_name, data.season_name)
        if row is None:
            return Response(content=RESTAPIError(error="no_such_season", error_description="no such season"),
                            status_code=404)
        info = dict(row[1] or {})
        if data.population:
            per = dict(info.get("gdd_bases") or {})
            if data.gdd_base is None:
                per.pop(data.population, None)
            else:
                per[data.population] = float(data.gdd_base)
            info["gdd_bases"] = per
        elif data.gdd_base is None:
            info.pop("gdd_base", None)
        else:
            info["gdd_base"] = float(data.gdd_base)
        with db_engine.get_session() as s:
            s.execute(text("UPDATE gemini.seasons SET season_info = CAST(:v AS jsonb), updated_at = now() "
                           "WHERE id = :id"), {"v": json.dumps(info), "id": row[0]})
            s.commit()
        kept = (info.get("gdd_bases") or {}).get(data.population) if data.population else info.get("gdd_base")
        return Response(content={"gdd_base": kept}, status_code=200)

    @post(path="/heritability", sync_to_thread=True)
    def heritability(self, data: SeasonHeritabilityRequest) -> Response:
        try:
            return Response(content=_plain(heritability_compare(data)), status_code=200)
        except ValueError as e:
            return Response(content=RESTAPIError(error="bad_request", error_description=str(e)), status_code=400)
        except Exception as e:
            logger.exception("season curve heritability failed")
            return Response(content=RESTAPIError(error="heritability_failed", error_description=str(e)),
                            status_code=500)

    @get(path="/treatments", sync_to_thread=True)
    def treatments(self, experiment_name: str, season_name: Optional[str] = None,
                   site_name: Optional[str] = None, population: Optional[str] = None) -> Response:
        """The management treatments (from the field design) that the scope's plots carry."""
        try:
            return Response(content={"treatments": treatments_in_scope(experiment_name, season_name, site_name, population)},
                            status_code=200)
        except Exception as e:
            return Response(content={"error": str(e)}, status_code=500)

    @get(path="/planting_date", sync_to_thread=True)
    def get_planting_date(self, experiment_name: str, season_name: str, site_name: Optional[str] = None,
                          population: Optional[str] = None) -> Response:
        row = _season_row(experiment_name, season_name)
        if row is None:
            return Response(content=RESTAPIError(error="no_such_season", error_description="no such season"),
                            status_code=404)
        info = row[1] or {}
        return Response(content={"planting_date": info.get("planting_date"),
                                 "planting_dates": info.get("planting_dates") or {},
                                 "for_site": planting_date_for(experiment_name, season_name, site_name, population),
                                 "gdd_base": gdd_base_for(experiment_name, season_name, population)},
                        status_code=200)

    @post(path="/planting_date", sync_to_thread=True)
    def set_planting_date(self, data: PlantingDateRequest) -> Response:
        row = _season_row(data.experiment_name, data.season_name)
        if row is None:
            return Response(content=RESTAPIError(error="no_such_season", error_description="no such season"),
                            status_code=404)
        info = dict(row[1] or {})
        v = data.planting_date.isoformat() if data.planting_date else None
        if data.site_name or data.population:
            key = _crop_key(data.site_name, data.population)
            per = dict(info.get("planting_dates") or {})
            if v:
                per[key] = v
            else:
                per.pop(key, None)
            info["planting_dates"] = per
        elif v:
            info["planting_date"] = v
        else:
            info.pop("planting_date", None)
        with db_engine.get_session() as s:
            s.execute(text("UPDATE gemini.seasons SET season_info = CAST(:v AS jsonb), updated_at = now() "
                           "WHERE id = :id"), {"v": json.dumps(info), "id": row[0]})
            s.commit()
        return Response(content={"planting_date": info.get("planting_date"),
                                 "planting_dates": info.get("planting_dates") or {}}, status_code=200)
