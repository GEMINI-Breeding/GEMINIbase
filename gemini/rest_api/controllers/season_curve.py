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
    smoother: str = "none"
    width: float = 7.0                     # Gaussian kernel, days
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


class PlantingDateRequest(RESTAPIBase):
    experiment_name: str
    season_name: str
    planting_date: Optional[date] = None   # None: forget it
    site_name: Optional[str] = None        # a date for one site of the season


def _season_row(experiment: str, season: str):
    with db_engine.get_session() as s:
        return s.execute(text(
            "SELECT s.id, s.season_info FROM gemini.seasons s JOIN gemini.experiments e ON e.id = s.experiment_id "
            "WHERE e.experiment_name = :e AND s.season_name = :s"), {"e": experiment, "s": season}).first()


def planting_date_for(experiment: str, season: str, site: Optional[str]) -> Optional[date]:
    row = _season_row(experiment, season)
    if row is None:
        return None
    info = row[1] or {}
    v = (info.get("planting_dates") or {}).get(site) if site else None
    v = v or info.get("planting_date")
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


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
    for c in ("plot_number", "plot_row_number", "plot_column_number", "accession_name", "population"):
        df[c] = df[c].where(df[c].notna(), None)
    return df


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
        origin = origins[(p["experiment"], p["season"], p["site"])]
        pts, res = [], []
        for d, v in hits:
            t = float((d - origin).days)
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
    env_keys = ["experiment_name", "season_name", "site_name"]
    n_plots = 0
    for (exp, season, site), env in df.groupby(env_keys, dropna=False, sort=True):
        planting = req.planting_date or planting_date_for(exp, season, site)
        dates = sorted(env["collection_date"].unique())
        origin_of[(exp, season, site)] = planting or dates[0]
        x = dict(zip(dates, sc.day_numbers(dates, planting)))
        origins.append({"experiment": exp, "season": season, "site": site,
                        "planting_date": planting.isoformat() if planting else None,
                        "x_axis": "dap" if planting else "first_flight", "first_date": dates[0].isoformat(),
                        "last_date": dates[-1].isoformat(), "dates": [d.isoformat() for d in dates]})
        env = env.assign(plot=env.apply(_plot_label, axis=1), t=env["collection_date"].map(x))
        for (plot, pop), g in env.groupby(["plot", env["population"].fillna("")], sort=False):
            n_plots += 1
            if n_plots > MAX_PLOTS:
                raise ValueError(f"more than {MAX_PLOTS} plots: narrow the scope")
            s = g.groupby("t")["trait_value"].mean()
            r = sc.model_series(s.index.tolist(), s.tolist(), **kw)
            if req.held_out and r["ok"]:
                r["held_out_rmse"] = sc.held_out_rmse(s.index.tolist(), s.tolist(), **kw)
            first = g.iloc[0]
            plots.append({"experiment": exp, "season": season, "site": site, "population": pop or None,
                          "plot_number": first["plot_number"], "row": first["plot_row_number"],
                          "col": first["plot_column_number"], "plot": plot,
                          "accession": next((a for a in g["accession_name"] if a), None),
                          "points": [[float(a), float(b)] for a, b in s.items()], **r})
        means = env.groupby(["accession_name", "t"])["trait_value"].mean()
        for acc, s in means.groupby(level=0):
            s = s.droplevel(0)
            r = sc.model_series(s.index.tolist(), s.tolist(), **kw)
            genotypes.append({"experiment": exp, "season": season, "site": site, "accession": acc,
                              "points": [[float(a), float(b)] for a, b in s.items()], **r})
    reference = (_attach_reference(req, plots, origin_of)
                 if req.reference_trait or (req.reference_dataset_ids and req.reference_column) else None)
    ok = [p for p in plots if p["ok"]]
    r2 = [p["quality"].get("r2") for p in ok if p["quality"].get("r2") is not None]
    flagged = [p["plot"] for p in plots if not p["ok"] or p.get("message")]
    return {"trait_name": req.trait_name, "curve": sc.CURVES[req.curve].describe() if req.curve else None,
            "smoother": req.smoother, "width": req.width, "span": req.span, "onset_share": req.onset_share,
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
    from gemini.api.enums import GEMINITraitLevel
    from gemini.api.experiment import Experiment
    from gemini.api.trait import Trait

    source = Trait.get(trait_name=req.trait_name)
    units = getattr(source, "trait_units", None)
    at = datetime.now().isoformat(timespec="seconds")
    x_axis = "dap" if all(e["planting_date"] for e in result["environments"]) else "first_flight"
    made = {"source": req.trait_name, "curve": req.curve, "smoother": req.smoother, "width": req.width,
            "span": req.span, "onset_share": req.onset_share, "x_axis": x_axis, "at": at,
            "planting": {f"{e['experiment']}/{e['season']}/{e['site']}": e["planting_date"]
                         for e in result["environments"]},
            "scope": {k: getattr(req, k) for k in ("experiment_names", "season_names", "site_names", "populations")},
            "summary": result["summary"]}
    last = {(e["experiment"], e["season"], e["site"]): date.fromisoformat(e["last_date"])
            for e in result["environments"]}
    names, written = [], 0
    for key, kind, unit in _outputs(req):
        name = sc.trait_name_for(req.trait_name, req.curve, key)
        old = Trait.get(trait_name=name)
        if old is not None:
            mine = ((getattr(old, "trait_info", None) or {}).get("season_curve") or {}).get("source") == req.trait_name
            if not (req.replace and mine):
                raise FileExistsError(f"A trait named {name} exists already"
                                      + (": fit again with replace to write it anew." if mine else "."))
            if not old.delete():
                raise RuntimeError(f"could not replace {name}")
        info = {"date_scope": "season", "season_curve": {**made, "output": key, "kind": kind}}
        rows = [p for p in result["plots"] if p["ok"]
                and (p["params"] if kind == "param" else p["readouts"]).get(key) is not None]
        if not rows:
            continue
        traits: Dict[str, object] = {}
        df = pd.DataFrame(rows)
        for (exp, season, site, pop), part in df.groupby(["experiment", "season", "site",
                                                          df["population"].fillna("")], sort=True):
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
            day = last[(exp, season, site)]
            vals = [(p["params"] if kind == "param" else p["readouts"])[key] for p in part.to_dict("records")]
            ok, ids = traits[exp].insert_records(
                timestamps=[datetime.combine(day, datetime.min.time())] * len(part),
                collection_date=day,
                trait_values=[float(v) for v in vals],
                dataset_name=f"{SOURCE} · {name} · {season}/{site}/{pop or '-'}",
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

    @get(path="/planting_date", sync_to_thread=True)
    def get_planting_date(self, experiment_name: str, season_name: str, site_name: Optional[str] = None) -> Response:
        row = _season_row(experiment_name, season_name)
        if row is None:
            return Response(content=RESTAPIError(error="no_such_season", error_description="no such season"),
                            status_code=404)
        info = row[1] or {}
        return Response(content={"planting_date": info.get("planting_date"),
                                 "planting_dates": info.get("planting_dates") or {},
                                 "for_site": planting_date_for(experiment_name, season_name, site_name)},
                        status_code=200)

    @post(path="/planting_date", sync_to_thread=True)
    def set_planting_date(self, data: PlantingDateRequest) -> Response:
        row = _season_row(data.experiment_name, data.season_name)
        if row is None:
            return Response(content=RESTAPIError(error="no_such_season", error_description="no such season"),
                            status_code=404)
        info = dict(row[1] or {})
        v = data.planting_date.isoformat() if data.planting_date else None
        if data.site_name:
            per = dict(info.get("planting_dates") or {})
            if v:
                per[data.site_name] = v
            else:
                per.pop(data.site_name, None)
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
