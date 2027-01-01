"""Multivariate trait-analysis endpoints.

Phase 1 ships /matrix and /correlation. Subsequent phases add /spatial,
/anova, /heritability, /pca, /gge.

Design notes captured in the plan at .claude/plans/polished-shimmying-lake.md:
- JSON in / JSON out (no NDJSON; payloads are bounded after aggregation).
- Replicates are inferred from repeated `accession_name` within (experiment,
  season, site). No schema field added.
- Aggregation is user-chosen per request — no default.
- Population filtering is applied in Python because `record_info.population`
  has no first-class column today.
- Row-count guard at 500_000 rows fetched (before pivot) returns
  `{"status": "too_large", ...}` so the UI can prompt the user to narrow.
"""

import logging
import re
from datetime import date, datetime
from typing import List, Literal, Optional

import numpy as np
import pandas as pd
import statsmodels.api as sm
import statsmodels.formula.api as smf
from litestar import Response
from litestar.controller import Controller
from litestar.handlers import get, post
from pydantic import BaseModel, Field
from scipy.spatial import ConvexHull
from scipy.stats import spearmanr

from sqlalchemy import text

from gemini.api.trait_record import TraitRecord
from gemini.db.core.base import db_engine
from gemini.rest_api.models import RESTAPIBase, RESTAPIError
from gemini.db.core.plot_number import PlotNumber, normalize_plot_number, plot_number_key

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

Aggregation = Literal["mean", "latest", "max", "min", "first", "date"]

ROW_LIMIT = 500_000


class MultivariateRequest(RESTAPIBase):
    """Shared request body for every multivariate endpoint.

    Filters use *names* (not IDs) to match the rest of the REST API.

    Two collapses can run sequentially:
    1. `aggregation` collapses multiple records on the SAME plot across
       different timestamps. Default "mean" — no-op when each plot has
       one record.
    2. `collapse_replicates`, when true, then averages across replicate
       plots that share `accession_name` within each (experiment, season,
       site). The output has one row per (accession × env).
    """

    trait_names: List[str] = Field(..., min_length=1)
    experiment_names: Optional[List[str]] = None
    season_names: Optional[List[str]] = None
    site_names: Optional[List[str]] = None
    populations: Optional[List[str]] = None
    aggregation: Aggregation = "mean"
    aggregation_date: Optional[date] = None
    collapse_replicates: bool = False
    # Heritability: fit the field design's blocks (or reps) when the plots carry them.
    design_blocks: bool = True
    # A trait measured from more than one platform (rover and drone) is kept
    # apart as "trait (Rover)", "trait (Drone)". Off by default until the
    # trait catalog lists the per-platform names the charts would ask for.
    split_platforms: bool = False
    # One row per plot per collection date (each row carries its date),
    # instead of collapsing the dates with `aggregation`. One read of the
    # records for a whole season, where a request per date read them all
    # each time.
    per_date: bool = False


class TraitMatrixRow(RESTAPIBase):
    plot_id: Optional[str] = None
    plot_number: Optional[PlotNumber] = None
    plot_row_number: Optional[int] = None
    plot_column_number: Optional[int] = None
    experiment_name: Optional[str] = None
    season_name: Optional[str] = None
    site_name: Optional[str] = None
    accession_name: Optional[str] = None
    population: Optional[str] = None
    # ISO date, set only for `per_date` requests.
    collection_date: Optional[str] = None
    values: dict  # {trait_name: float | None}


class MatrixResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_records_fetched: int
    n_rows: int
    trait_names: List[str]
    rows: List[TraitMatrixRow]
    message: Optional[str] = None


class CatalogEntry(RESTAPIBase):
    """One (experiment, season, site, population, collection date) group of
    trait records — the unit the home dashboard picks as a "trait record"."""

    experiment_name: Optional[str] = None
    season_name: Optional[str] = None
    site_name: Optional[str] = None
    population: Optional[str] = None
    collection_date: date
    trait_names: List[str]
    plot_count: int
    record_count: int


class CorrelationMatrix(RESTAPIBase):
    trait_names: List[str]
    # rows aligned to trait_names; matrix[i][j] is corr(trait_i, trait_j)
    matrix: List[List[Optional[float]]]
    # n[i][j] = number of complete pairs used for cell (i, j)
    n: List[List[int]]


class CorrelationResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_rows: int
    pearson: Optional[CorrelationMatrix] = None
    spearman: Optional[CorrelationMatrix] = None
    message: Optional[str] = None


class SpatialCell(RESTAPIBase):
    plot_row_number: int
    plot_column_number: int
    value: float
    accession_name: Optional[str] = None
    plot_number: Optional[PlotNumber] = None


class SpatialSite(RESTAPIBase):
    site_name: Optional[str] = None
    n_cells: int
    min_row: int
    max_row: int
    min_col: int
    max_col: int
    value_min: float
    value_max: float
    cells: List[SpatialCell]


class SpatialResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    trait_name: str
    n_records_fetched: int
    sites: List[SpatialSite]
    message: Optional[str] = None


class AnovaTerm(RESTAPIBase):
    term: str
    df: float
    sum_sq: float
    mean_sq: float
    F: Optional[float] = None
    p: Optional[float] = None
    eta_sq: Optional[float] = None


class AnovaPanel(RESTAPIBase):
    trait_name: str
    # For one-way panels env identifies the (experiment, season, site) triple
    # joined with " · ". For two-way it's the literal string "two-way".
    env_label: str
    kind: Literal["one_way", "two_way"]
    n_obs: int
    n_groups: int  # accessions
    replication_status: Literal["replicated", "unreplicated", "insufficient_data"]
    terms: List[AnovaTerm]
    message: Optional[str] = None


class AnovaResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_records_fetched: int
    panels: List[AnovaPanel]
    message: Optional[str] = None


class BLUP(RESTAPIBase):
    accession_name: str
    blup: float


class HeritabilityPanel(RESTAPIBase):
    trait_name: str
    env_label: str
    n_obs: int
    n_groups: int
    mean_reps: float
    var_g: Optional[float] = None
    var_e: Optional[float] = None
    h2: Optional[float] = None
    # Model intercept (REML) or arithmetic mean (moment fallback). BLUPs
    # are computed as ``grand_mean + accession_deviation`` so this is the
    # natural reference for "how far above/below average is this accession".
    grand_mean: Optional[float] = None
    convergence_status: Literal["ok", "warning", "failed", "unreplicated", "insufficient_data"]
    blups: List[BLUP] = []
    message: Optional[str] = None
    # Field-design terms fitted beside genotype (["block"] when the plots carry
    # their design's block or rep); empty for the one-way model.
    design_terms: List[str] = []


class HeritabilityResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_records_fetched: int
    panels: List[HeritabilityPanel]
    message: Optional[str] = None


class PCAScore(RESTAPIBase):
    # `id` is whatever uniquely keys the row (plot_id when per-plot,
    # accession_name when replicates were collapsed).
    id: str
    label: Optional[str] = None
    accession_name: Optional[str] = None
    population: Optional[str] = None
    experiment_name: Optional[str] = None
    site_name: Optional[str] = None
    components: List[float]  # length k


class PCALoading(RESTAPIBase):
    trait_name: str
    components: List[float]  # length k


class PCAResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_records_fetched: int
    n_components: int
    explained_variance_ratio: List[float]
    scores: List[PCAScore]
    loadings: List[PCALoading]
    trait_names: List[str]
    row_kind: Literal["plot", "accession"]
    message: Optional[str] = None
    # Traits left out for having values on too few rows, and rows left out
    # for missing one of the traits used.
    dropped_traits: List[str] = []
    n_rows_total: int = 0


class GGEPoint(RESTAPIBase):
    name: str
    pc1: float
    pc2: float


class GGEResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    trait_name: str
    n_records_fetched: int
    n_accessions: int
    n_envs: int
    explained_variance_ratio: List[float]  # PC1, PC2, …
    accession_scores: List[GGEPoint]
    env_scores: List[GGEPoint]
    polygon: List[str]  # which-won-where polygon vertices (ordered accession names)
    message: Optional[str] = None


class ManovaStat(RESTAPIBase):
    name: str  # "Wilks' lambda", "Pillai's trace", ...
    value: float
    df_num: float
    df_denom: float
    F: Optional[float] = None
    p: Optional[float] = None


class ManovaPanel(RESTAPIBase):
    env_label: str
    kind: Literal["one_way", "two_way"]
    n_obs: int
    n_groups: int
    n_traits: int
    replication_status: Literal["replicated", "unreplicated", "insufficient_data"]
    # Terms (e.g., "accession_name", "_env", "accession_name:_env"). Each
    # term carries the 4 standard MANOVA test statistics.
    terms: dict[str, List[ManovaStat]] = {}
    message: Optional[str] = None
    dropped_traits: List[str] = []


class ManovaResponse(RESTAPIBase):
    status: Literal["ok", "too_large", "insufficient_data"]
    n_records_fetched: int
    trait_names: List[str]
    panels: List[ManovaPanel]
    message: Optional[str] = None


# ---------------------------------------------------------------------------
# Shared data-fetch + aggregation helpers
# ---------------------------------------------------------------------------


# Field-design columns a plot's saved properties name its accession by.
_DESIGN_ACCESSION_KEYS = ("accession_name", "accession", "Accession", "Label", "Genotype", "genotype")


_DESIGN_BLOCK_KEYS = ("design_block", "rep", "Rep", "replicate", "replication", "Replication", "REP")


_DESIGN_TREATMENT_KEYS = ("treatment", "treat", "Treatment", "Treat", "trt", "management", "irrigation")


def _plot_design_treatments(plot_ids: set[str]) -> dict[str, str]:
    """The management of each plot (well-watered / water-limited, N rate...),
    from the field design's treatment column kept in its saved properties."""
    return _plot_props(plot_ids, _DESIGN_TREATMENT_KEYS)


def _plot_props(plot_ids: set[str], keys: tuple) -> dict[str, str]:
    if not plot_ids:
        return {}
    from sqlalchemy import select as _select

    from gemini.db.core.base import db_engine
    from gemini.db.models.plots import PlotModel

    out: dict[str, str] = {}
    ids = list(plot_ids)
    with db_engine.get_session() as session:
        for i in range(0, len(ids), 1000):
            for pid, info in session.execute(
                _select(PlotModel.id, PlotModel.plot_geometry_info).where(PlotModel.id.in_(ids[i : i + 1000]))
            ).all():
                props = (info or {}).get("properties") if isinstance(info, dict) else None
                if isinstance(props, dict):
                    v = next((props[k] for k in keys if props.get(k) not in (None, "")), None)
                    if v is not None:
                        out[str(pid)] = str(v).strip()
    return out


def _plot_design_blocks(plot_ids: set[str]) -> dict[str, str]:
    """The design block (or rep) of each plot, from the field design's columns
    kept in the plot's saved properties. The boundary editor labels its own
    grids "Block N" under `block` (with a `blockId`), so a bare `block` counts
    only on plots the editor did not draw."""
    if not plot_ids:
        return {}
    from sqlalchemy import select as _select

    from gemini.db.core.base import db_engine
    from gemini.db.models.plots import PlotModel

    out: dict[str, str] = {}
    ids = list(plot_ids)
    with db_engine.get_session() as session:
        for i in range(0, len(ids), 1000):
            chunk = ids[i : i + 1000]
            for pid, info in session.execute(
                _select(PlotModel.id, PlotModel.plot_geometry_info).where(PlotModel.id.in_(chunk))
            ).all():
                props = (info or {}).get("properties") if isinstance(info, dict) else None
                if not isinstance(props, dict):
                    continue
                keys = _DESIGN_BLOCK_KEYS + (() if "blockId" in props else ("block", "Block"))
                v = next((props[k] for k in keys if props.get(k) not in (None, "")), None)
                if v is not None:
                    out[str(pid)] = str(v).strip()
    return out


def _plot_accessions(plot_ids: set[str]) -> dict[str, str]:
    """Accession per plot, for records that carry none: the plot's linked
    accession, else the label its field design gave it (kept in the plot's
    saved properties). Trait extraction records are linked to the plot only,
    and a design's labels need not exist as accessions, so without this the
    table's Accession column stayed empty."""
    if not plot_ids:
        return {}
    from sqlalchemy import select as _select

    from gemini.db.core.base import db_engine
    from gemini.db.models.accessions import AccessionModel
    from gemini.db.models.plots import PlotModel

    out: dict[str, str] = {}
    ids = list(plot_ids)
    with db_engine.get_session() as session:
        for i in range(0, len(ids), 1000):
            chunk = ids[i : i + 1000]
            rows = session.execute(
                _select(PlotModel.id, AccessionModel.accession_name, PlotModel.plot_geometry_info)
                .outerjoin(AccessionModel, AccessionModel.id == PlotModel.accession_id)
                .where(PlotModel.id.in_(chunk))
            ).all()
            for pid, acc_name, info in rows:
                name = acc_name
                if not name and isinstance(info, dict):
                    props = info.get("properties") or {}
                    if isinstance(props, dict):
                        name = next(
                            (str(props[k]).strip() for k in _DESIGN_ACCESSION_KEYS
                             if props.get(k) not in (None, "") and str(props[k]).strip()),
                            None,
                        )
                if name:
                    out[str(pid)] = name
    return out


def _fetch_long(req: MultivariateRequest) -> tuple[pd.DataFrame, int]:
    """Pull the long-form trait-record frame and the raw fetched-count.

    Applies the population filter in Python (no indexed JSON path today).
    """

    # "Vegetation_Fraction (Rover)": one platform's part of a trait measured
    # from several (the catalog lists those parts, not the pooled trait).
    asked = list(req.trait_names or [])
    parts = {n: split_trait_platform(n) for n in asked}
    wants_part = any(v is not None for v in parts.values())
    fetch_names = sorted({(v[0] if v else n) for n, v in parts.items()}) if asked else req.trait_names
    records = TraitRecord.filter(
        trait_names=fetch_names,
        experiment_names=req.experiment_names,
        season_names=req.season_names,
        site_names=req.site_names,
    )

    rows: list[dict] = []
    n_fetched = 0
    for r in records:
        n_fetched += 1
        if n_fetched > ROW_LIMIT:
            # Bail early — don't materialize huge frames.
            return pd.DataFrame(), n_fetched

        # Prefer the population_name column (alembic 0009). It is the only
        # place machine-written records carry population: EXTRACT_TRAITS and
        # LOCATE_PLANTS put just {"source": ...} in record_info, so reading
        # record_info alone made a population filter silently drop every
        # one of them. record_info.population is kept as a fallback for CSV
        # imports that predate the column.
        pop = getattr(r, "population_name", None) or None
        if pop is None and r.record_info:
            pop_val = r.record_info.get("population")
            if pop_val is not None:
                pop = str(pop_val)

        if req.populations and pop not in req.populations:
            continue

        rows.append({
            "plot_id": str(r.plot_id) if r.plot_id else None,
            "plot_number": r.plot_number,
            "plot_row_number": r.plot_row_number,
            "plot_column_number": r.plot_column_number,
            "experiment_name": r.experiment_name,
            "season_name": r.season_name,
            "site_name": r.site_name,
            "accession_name": r.accession_name,
            "population": pop,
            "trait_name": r.trait_name,
            "trait_value": r.trait_value,
            "timestamp": r.timestamp,
            "collection_date": r.collection_date,
            "platform": platform_of(r.record_info, getattr(r, "dataset_name", None)),
        })

    missing = {row["plot_id"] for row in rows if not row["accession_name"] and row["plot_id"]}
    if missing:
        try:
            by_plot = _plot_accessions(missing)
        except Exception as e:  # the table still shows, without these names
            logger.warning(f"plot accession lookup failed: {e}")
            by_plot = {}
        for row in rows:
            if not row["accession_name"] and row["plot_id"] in by_plot:
                row["accession_name"] = by_plot[row["plot_id"]]

    df = pd.DataFrame(rows)
    if not df.empty:
        # Plot-dates the user left out (e.g. a plot cut back on that date) are not analysed.
        try:
            from gemini.rest_api.controllers.plot_flags import drop_left_out

            df = drop_left_out(df)
        except Exception as e:
            logger.warning(f"left-out plots could not be applied: {e}")
    if req.split_platforms and not wants_part and not df.empty:
        df, req.trait_names = split_platforms(df, list(req.trait_names))
    elif asked and not df.empty:
        # Each asked name: a platform's part of its trait, or the trait as a whole.
        pieces = []
        for n, v in parts.items():
            if v:
                sel = (df["trait_name"] == v[0]) & (df["platform"] == v[1])
            else:
                sel = df["trait_name"] == n
                # A trait measured from several platforms: its plain name is the
                # records with none of them (as the catalog lists it), never the
                # platforms pooled. With nothing left, say which names to ask for.
                fams = sorted(df.loc[sel & df["platform"].isin(_FAMILIES), "platform"].unique())
                if len(fams) > 1:
                    sel = sel & ~df["platform"].isin(_FAMILIES)
                    if not sel.any():
                        raise ValueError(f"{n} was measured from {' and '.join(fams)}: ask for one of "
                                         + ", ".join(f"'{n} ({f})'" for f in fams))
            pieces.append(df[sel].assign(trait_name=n))
        df = pd.concat(pieces, ignore_index=True) if pieces else df.iloc[0:0]
    return df, n_fetched


# Platform names as uploaded, by the platform family they belong to.
_PLATFORM_ALIASES = {
    "rover": "Rover", "amiga": "Rover", "amiga robot": "Rover", "amiga_robot": "Rover",
    "drone": "Drone", "uav": "Drone", "dji": "Drone", "m3m": "Drone",
    "handheld": "Handheld", "monopod": "Handheld", "phone": "Handheld", "iphone": "Handheld",
}
_FLIGHT_RE = re.compile(r"\b\d{4}-\d{2}-\d{2} ([^/·]+?)/")


def platform_family(name: Optional[str]) -> Optional[str]:
    """Drone, Rover or Handheld for an uploaded platform name; else the name."""
    if not name:
        return None
    n = str(name).strip()
    return _PLATFORM_ALIASES.get(n.lower(), n)


def platform_of(info: Optional[dict], dataset_name: Optional[str]) -> Optional[str]:
    """The platform a record was measured from: record_info.platform, else the
    flight in its dataset's name (\"… 2025-08-08 Rover/RGB …\"); None for
    field sheets and others with neither."""
    p = (info or {}).get("platform") if isinstance(info, dict) else None
    if not p and dataset_name:
        m = _FLIGHT_RE.search(dataset_name)
        p = m.group(1).strip() if m else None
    return platform_family(p)


_FAMILIES = ("Drone", "Rover", "Handheld")
_PART_RE = re.compile(r"^(.*) \((Drone|Rover|Handheld)\)$")


def split_trait_platform(name: str) -> Optional[tuple[str, str]]:
    """("Vegetation_Fraction", "Rover") for "Vegetation_Fraction (Rover)";
    None for a plain name."""
    m = _PART_RE.match(name or "")
    return (m.group(1), m.group(2)) if m else None


def split_platforms(df: pd.DataFrame, trait_names: list[str]) -> tuple[pd.DataFrame, list[str]]:
    """A trait with records from more than one platform becomes one trait per
    platform ("Vegetation_Fraction (Rover)"); records with no platform stay
    under the plain name. Returns the frame and the trait list to use."""
    if "platform" not in df.columns:
        return df, trait_names
    known = df["platform"].isin(_FAMILIES)
    kinds = df[known].groupby("trait_name")["platform"].nunique()
    mixed = set(kinds[kinds > 1].index)
    if not mixed:
        return df, trait_names
    df = df.copy()
    hit = df["trait_name"].isin(mixed) & known
    df.loc[hit, "trait_name"] = df.loc[hit, "trait_name"] + " (" + df.loc[hit, "platform"] + ")"
    out: list[str] = []
    for t in trait_names:
        if t in mixed:
            out += sorted(df.loc[df["trait_name"].str.startswith(t + " ("), "trait_name"].unique())
            if ((df["trait_name"] == t)).any():
                out.append(t)
        else:
            out.append(t)
    return df, out


def _trait_date_scopes(names: list[str]) -> dict[str, str]:
    """Each trait's date scope from traits.trait_info.date_scope, set at
    upload: "season" (measured once: yield, seed weight), "nearest" (dated
    hand measurements shown at the closest flight); others are "date"."""
    if not names:
        return {}
    try:
        with db_engine.get_session() as session:
            rows = session.execute(
                text(
                    "SELECT trait_name, trait_info->>'date_scope' FROM gemini.traits "
                    "WHERE trait_name = ANY(:names)"
                ),
                {"names": list(names)},
            ).all()
    except Exception as e:  # an older database: every trait on its date
        logger.warning(f"trait date scopes unavailable: {e}")
        return {}
    return {n: s for n, s in rows if s in ("season", "nearest")}


def _on_date(work: pd.DataFrame, day: date) -> pd.DataFrame:
    """Rows that belong to one date: those recorded on it, every row of a
    season-wide trait, and rows of a "nearest" trait whose closest flight
    (a date of the date-scoped traits) is that date."""
    cd = pd.to_datetime(work["collection_date"]).dt.date
    scopes = _trait_date_scopes(sorted(work["trait_name"].dropna().unique()))
    scope = work["trait_name"].map(lambda t: scopes.get(t, "date"))
    keep = (scope == "date") & (cd == day)
    keep |= scope == "season"
    near = scope == "nearest"
    if near.any():
        flights = sorted({d for d in cd[scope == "date"].dropna()})
        if flights:
            def closest(d):
                return min(flights, key=lambda f: (abs((f - d).days), f)) if d else None
            keep |= near & (cd.map(closest) == day)
    return work[keep]


def _aggregate_per_plot(df: pd.DataFrame, req: MultivariateRequest) -> pd.DataFrame:
    """Collapse multiple measurements per (plot, trait) into one value.

    Returns a wide DataFrame keyed by (plot_id, experiment_name, season_name,
    site_name, accession_name, population, plot_number, plot_row_number,
    plot_column_number) with one column per trait_name.
    """

    if df.empty:
        return df

    key_cols = [
        "plot_id",
        "plot_number",
        "plot_row_number",
        "plot_column_number",
        "experiment_name",
        "season_name",
        "site_name",
        "accession_name",
        "population",
    ]

    work = df.copy()

    if req.per_date:
        # Each date its own row; only same-day duplicates are averaged.
        work["collection_date"] = (
            pd.to_datetime(work["collection_date"]).dt.date.astype("string")
        )
        work = work[work["collection_date"].notna()]
        key_cols = key_cols + ["collection_date"]
        agg_fn = "mean"
        sort_col = None
    elif req.aggregation == "date":
        if req.aggregation_date is None:
            raise ValueError("aggregation_date is required when aggregation == 'date'")
        # The date's records, plus season-wide traits and those snapped to
        # their closest flight (_on_date).
        work = _on_date(work, req.aggregation_date)
        # After filtering to one date, take the mean for any remaining dups.
        agg_fn = "mean"
        sort_col = None
    elif req.aggregation == "mean":
        agg_fn = "mean"
        sort_col = None
    elif req.aggregation == "max":
        agg_fn = "max"
        sort_col = None
    elif req.aggregation == "min":
        agg_fn = "min"
        sort_col = None
    elif req.aggregation == "latest":
        agg_fn = None
        sort_col = ("timestamp", False)  # descending → first() picks latest
    elif req.aggregation == "first":
        agg_fn = None
        sort_col = ("timestamp", True)
    else:
        raise ValueError(f"Unknown aggregation: {req.aggregation}")

    if sort_col is not None:
        work = work.sort_values(sort_col[0], ascending=sort_col[1])
        collapsed = (
            work.groupby(key_cols + ["trait_name"], dropna=False)["trait_value"]
            .first()
            .reset_index()
        )
    else:
        collapsed = (
            work.groupby(key_cols + ["trait_name"], dropna=False)["trait_value"]
            .agg(agg_fn)
            .reset_index()
        )

    # pivot_table builds its row index from every key column. If a key column
    # is entirely null (e.g. plot_id missing for trait-only imports), an
    # all-NaN MultiIndex collapses to a single row that pivot_table then
    # drops, returning empty. Restrict the index to columns that carry info
    # for this query — usually accession_name + the env keys.
    index_cols = [c for c in key_cols if collapsed[c].notna().any()]
    if not index_cols:
        # No grouping key left — every record is "the same plot". Fall back
        # to a synthetic row index so the pivot keeps the values.
        collapsed["_row"] = range(len(collapsed))
        index_cols = ["_row"]
    wide = collapsed.pivot_table(
        index=index_cols,
        columns="trait_name",
        values="trait_value",
        aggfunc="first",
    ).reset_index()

    # Re-attach the dropped-null key columns as NaN so downstream callers
    # see a stable schema.
    for c in key_cols:
        if c not in wide.columns:
            wide[c] = None
    if req.per_date and "collection_date" in wide.columns:
        # Plot identifiers mix numbers and text (KW1): natural order.
        wide = wide.sort_values(
            ["collection_date", "plot_number"], na_position="last",
            key=lambda c: c.map(plot_number_key) if c.name == "plot_number" else c,
        ).reset_index(drop=True)
    if "_row" in wide.columns:
        wide.drop(columns=["_row"], inplace=True)

    wide.columns.name = None

    if req.collapse_replicates:
        wide = _collapse_replicates(wide, [
            t for t in req.trait_names if t in wide.columns
        ])

    return wide


def _collapse_replicates(
    wide: pd.DataFrame,
    trait_cols: List[str],
) -> pd.DataFrame:
    """Average replicate plots that share accession_name within each env.

    The output has one row per (accession × experiment × season × site).
    Spatial columns (plot_id / plot_number / row / column) are nulled
    because they're not meaningful for a per-accession mean.

    If no rows have accession_name (e.g. trait CSV without an accession
    column), the collapse can't form groups — return the input unchanged so
    downstream analyses just see per-plot rows. This makes the toggle a
    silent no-op for data shapes that don't support genotype-level grouping.
    """
    if wide.empty:
        return wide

    if not wide["accession_name"].notna().any():
        return wide

    work = wide[wide["accession_name"].notna()].copy()

    env_cols = ["experiment_name", "season_name", "site_name"]
    grp_cols = ["accession_name"] + env_cols

    aggregations = {c: "mean" for c in trait_cols}
    # Keep population if present (single value per accession is typical;
    # ties just pick the first).
    if "population" in work.columns:
        aggregations["population"] = "first"

    collapsed = work.groupby(grp_cols, dropna=False).agg(aggregations).reset_index()

    # Spatial / plot identity is meaningless after collapse — null it out so
    # downstream code (e.g. SpatialHeatmap) doesn't mistakenly try to grid it.
    for c in ["plot_id", "plot_number", "plot_row_number", "plot_column_number"]:
        if c not in collapsed.columns:
            collapsed[c] = None
        else:
            collapsed[c] = None

    return collapsed


def _wide_to_rows(wide: pd.DataFrame, trait_names: List[str]) -> List[TraitMatrixRow]:
    if wide.empty:
        return []
    out: list[TraitMatrixRow] = []
    for _, r in wide.iterrows():
        values: dict[str, Optional[float]] = {}
        for t in trait_names:
            v = r.get(t)
            if v is None or (isinstance(v, float) and np.isnan(v)):
                values[t] = None
            else:
                values[t] = float(v)
        out.append(TraitMatrixRow(
            plot_id=r.get("plot_id"),
            plot_number=normalize_plot_number(r.get("plot_number")),
            plot_row_number=_to_int(r.get("plot_row_number")),
            plot_column_number=_to_int(r.get("plot_column_number")),
            experiment_name=r.get("experiment_name"),
            season_name=r.get("season_name"),
            site_name=r.get("site_name"),
            accession_name=r.get("accession_name"),
            population=r.get("population"),
            collection_date=(
                str(r.get("collection_date"))
                if r.get("collection_date") is not None
                and not (isinstance(r.get("collection_date"), float) and np.isnan(r.get("collection_date")))
                else None
            ),
            values=values,
        ))
    return out


def _to_int(v) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, float) and np.isnan(v):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _build_spatial_sites(wide: pd.DataFrame, trait_name: str) -> List[SpatialSite]:
    """Group the aggregated wide frame into per-site SpatialSite payloads.

    Drops rows that lack plot_row_number / plot_column_number — those can't
    be placed on a field grid. If no rows survive, returns [].
    """

    if wide.empty or trait_name not in wide.columns:
        return []

    grid = wide.dropna(subset=["plot_row_number", "plot_column_number", trait_name])
    if grid.empty:
        return []

    sites: list[SpatialSite] = []
    for site_name, sub in grid.groupby("site_name", dropna=False):
        rows_arr = sub["plot_row_number"].astype(int)
        cols_arr = sub["plot_column_number"].astype(int)
        vals = sub[trait_name].astype(float)
        cells = [
            SpatialCell(
                plot_row_number=int(r),
                plot_column_number=int(c),
                value=float(v),
                accession_name=acc if isinstance(acc, str) else None,
                plot_number=normalize_plot_number(pn),
            )
            for r, c, v, acc, pn in zip(
                rows_arr,
                cols_arr,
                vals,
                sub["accession_name"],
                sub["plot_number"],
            )
        ]
        sites.append(SpatialSite(
            site_name=site_name if isinstance(site_name, str) else None,
            n_cells=len(cells),
            min_row=int(rows_arr.min()),
            max_row=int(rows_arr.max()),
            min_col=int(cols_arr.min()),
            max_col=int(cols_arr.max()),
            value_min=float(vals.min()),
            value_max=float(vals.max()),
            cells=cells,
        ))

    return sites


def _env_label(row) -> str:
    parts = [
        str(row.get("experiment_name") or ""),
        str(row.get("season_name") or ""),
        str(row.get("site_name") or ""),
        # The plot's management (WW / WL, N rate...) when its design names one.
        str(row.get("_treatment") or "") if isinstance(row.get("_treatment"), str) else "",
    ]
    return " · ".join(p for p in parts if p) or "(no env)"


def _replication_status(group: pd.DataFrame) -> str:
    """Per-env replication: accession has >1 plot in this env."""
    if group.empty:
        return "insufficient_data"
    counts = group.groupby("accession_name", dropna=False).size()
    counts = counts[counts.index.notna()]
    if counts.empty or (counts > 1).sum() == 0:
        return "unreplicated"
    return "replicated"


def _terms_from_anova_table(tbl: pd.DataFrame, ss_total: float) -> List[AnovaTerm]:
    """Convert a statsmodels ANOVA table into AnovaTerm rows + eta² of total."""
    out: list[AnovaTerm] = []
    for term, row in tbl.iterrows():
        df_val = float(row.get("df", 0.0))
        sum_sq = float(row.get("sum_sq", 0.0))
        mean_sq = sum_sq / df_val if df_val > 0 else 0.0
        F_val = row.get("F")
        p_val = row.get("PR(>F)")
        F_out = None if F_val is None or (isinstance(F_val, float) and np.isnan(F_val)) else float(F_val)
        p_out = None if p_val is None or (isinstance(p_val, float) and np.isnan(p_val)) else float(p_val)
        eta = sum_sq / ss_total if ss_total > 0 else None
        out.append(AnovaTerm(
            term=str(term),
            df=df_val,
            sum_sq=sum_sq,
            mean_sq=mean_sq,
            F=F_out,
            p=p_out,
            eta_sq=eta,
        ))
    return out


def _one_way_panel(trait_name: str, env_label: str, sub: pd.DataFrame) -> AnovaPanel:
    """trait_value ~ C(accession_name) per env."""
    work = sub[["accession_name", trait_name]].dropna()
    work = work[work["accession_name"].notna()]
    n_obs = int(len(work))
    n_groups = int(work["accession_name"].nunique())
    rep = _replication_status(sub)

    if n_obs < 2 or n_groups < 2:
        return AnovaPanel(
            trait_name=trait_name,
            env_label=env_label,
            kind="one_way",
            n_obs=n_obs,
            n_groups=n_groups,
            replication_status="insufficient_data",
            terms=[],
            message="Need at least 2 accessions with values to run ANOVA.",
        )
    if rep == "unreplicated":
        return AnovaPanel(
            trait_name=trait_name,
            env_label=env_label,
            kind="one_way",
            n_obs=n_obs,
            n_groups=n_groups,
            replication_status="unreplicated",
            terms=[],
            message="No accession has more than one plot in this env — F is undefined.",
        )

    # Rename column to a syntactically-safe placeholder for the formula.
    df = work.rename(columns={trait_name: "_y"})
    model = smf.ols("_y ~ C(accession_name)", data=df).fit()
    tbl = sm.stats.anova_lm(model, typ=1)
    ss_total = float(tbl["sum_sq"].sum())
    return AnovaPanel(
        trait_name=trait_name,
        env_label=env_label,
        kind="one_way",
        n_obs=n_obs,
        n_groups=n_groups,
        replication_status="replicated",
        terms=_terms_from_anova_table(tbl, ss_total),
    )


def _two_way_panel(trait_name: str, wide: pd.DataFrame) -> Optional[AnovaPanel]:
    """trait_value ~ C(accession_name) + C(env) + C(accession_name):C(env), Type II.

    Returns None if data doesn't support a two-way design (single env after
    dropping NaN, or every cell has only one observation so interaction df=0).
    """
    work = wide[["accession_name", trait_name]].copy()
    work["_env"] = wide.apply(_env_label, axis=1)
    work = work.dropna(subset=["accession_name", trait_name])
    if work.empty:
        return None

    n_envs = work["_env"].nunique()
    if n_envs < 2:
        return None

    df = work.rename(columns={trait_name: "_y"})
    # For an interaction term we need at least one (accession, env) cell with
    # >1 obs; otherwise df_resid is 0 and statsmodels returns NaN F.
    cell_counts = df.groupby(["accession_name", "_env"]).size()
    has_replicated_cell = (cell_counts > 1).any()
    if has_replicated_cell:
        formula = "_y ~ C(accession_name) + C(_env) + C(accession_name):C(_env)"
    else:
        # Fall back to additive model: still informative for accession +
        # environment main effects, just no interaction term.
        formula = "_y ~ C(accession_name) + C(_env)"
    try:
        model = smf.ols(formula, data=df).fit()
        tbl = sm.stats.anova_lm(model, typ=2)
    except Exception:
        return None
    ss_total = float(tbl["sum_sq"].sum())
    return AnovaPanel(
        trait_name=trait_name,
        env_label="two-way",
        kind="two_way",
        n_obs=int(len(df)),
        n_groups=int(df["accession_name"].nunique()),
        replication_status="replicated" if has_replicated_cell else "unreplicated",
        terms=_terms_from_anova_table(tbl, ss_total),
        message=None if has_replicated_cell else (
            "No (accession × env) cell has more than one plot — "
            "interaction term dropped; main effects only."
        ),
    )


def _h2_moment_estimator(
    work: pd.DataFrame, trait_name: str
) -> tuple[float, float, float, dict[str, float]]:
    """ANOVA / method-of-moments variance components.

    Used as a closed-form fallback when REML hits the σ²_g ≈ 0 boundary
    (statsmodels' optimizer then divides by a singular covariance — see
    https://github.com/statsmodels/statsmodels/issues/9018). For balanced
    one-way random-effects designs this estimator is unbiased and standard.
    For unbalanced it's slightly biased but close enough for the H² reading,
    which is qualitative anyway.

    Returns (σ²_g, σ²_e, mean_reps, BLUP-per-accession) where σ²_g is
    floored at zero.
    """
    y_col = "_y"
    df = work.rename(columns={trait_name: y_col}).copy()
    groups = df.groupby("accession_name")[y_col]
    n_i = groups.size()
    mean_i = groups.mean()
    grand_mean = float(df[y_col].mean())
    n_groups = len(n_i)
    n_total = int(n_i.sum())

    # SS_between (Type-I) and SS_within from a one-way decomposition.
    ss_between = float(((mean_i - grand_mean) ** 2 * n_i).sum())
    within_dev = df.apply(
        lambda row: row[y_col] - mean_i[row["accession_name"]], axis=1
    )
    ss_within = float((within_dev**2).sum())

    df_between = max(n_groups - 1, 1)
    df_within = max(n_total - n_groups, 1)

    ms_between = ss_between / df_between
    ms_within = ss_within / df_within

    # Effective per-group sample size for unbalanced designs (Searle 1971).
    n_bar = (
        float(n_total - (n_i**2).sum() / n_total) / (n_groups - 1)
        if n_groups > 1
        else float(n_i.mean())
    )

    var_e = ms_within
    var_g_raw = (ms_between - ms_within) / max(n_bar, 1e-12)
    var_g = max(0.0, var_g_raw)

    # James-Stein–style BLUP: shrink each accession mean toward the grand
    # mean by the genotype's information weight. When var_g = 0, every
    # accession shrinks all the way to the grand mean.
    blup_map: dict[str, float] = {}
    if var_g == 0:
        for acc in mean_i.index:
            blup_map[str(acc)] = grand_mean
    else:
        for acc, ni in n_i.items():
            weight = (ni * var_g) / (ni * var_g + var_e) if (ni * var_g + var_e) > 0 else 0
            blup_map[str(acc)] = grand_mean + weight * (mean_i[acc] - grand_mean)

    return var_g, var_e, float(n_i.mean()), blup_map


def _h2_panel(trait_name: str, env_label: str, sub: pd.DataFrame) -> HeritabilityPanel:
    """Per-env broad-sense H² via MixedLM REML.

    Model: trait_value ~ 1 + (1|accession). Variance components:
      σ²_g — between-accession variance (genotype effect)
      σ²_e — residual / within-accession variance
    H² = σ²_g / (σ²_g + σ²_e / mean_reps)

    The mean_reps weighting yields the "operational" H² appropriate for
    the actual replication in this env (Holland 2003). Unbalanced is OK.

    When REML hits the σ²_g ≈ 0 boundary it can throw `LinAlgError:
    Singular matrix` from `np.linalg.inv` inside the gradient — this is a
    statsmodels quirk, not a real failure of the analysis. We fall back to
    method-of-moments (closed-form ANOVA estimator) so we report H² = 0
    cleanly rather than "fit failed".
    """
    import warnings

    cols = ["accession_name", trait_name] + (["_block"] if "_block" in sub.columns else [])
    work = sub[cols].dropna(subset=["accession_name", trait_name])
    work = work[work["accession_name"].notna()]
    n_obs = int(len(work))
    n_groups = int(work["accession_name"].nunique())

    if n_obs < 2 or n_groups < 2:
        return HeritabilityPanel(
            trait_name=trait_name,
            env_label=env_label,
            n_obs=n_obs,
            n_groups=n_groups,
            mean_reps=0.0,
            convergence_status="insufficient_data",
            message="Need at least 2 accessions with values to estimate H².",
        )

    rep_counts = work.groupby("accession_name").size()
    mean_reps = float(rep_counts.mean())
    if (rep_counts > 1).sum() == 0:
        return HeritabilityPanel(
            trait_name=trait_name,
            env_label=env_label,
            n_obs=n_obs,
            n_groups=n_groups,
            mean_reps=mean_reps,
            convergence_status="unreplicated",
            message="No accession has more than one plot — H² is undefined without replicates.",
        )

    df = work.rename(columns={trait_name: "_y"}).copy()
    # Fit on standardized values (scale-free: a 0-1 fraction and a count of
    # hundreds converge alike), then convert the variances and BLUPs back.
    y_mean = float(df["_y"].mean())
    y_sd = float(df["_y"].std()) or 1.0
    df["_y"] = (df["_y"] - y_mean) / y_sd

    convergence_status: Literal["ok", "warning", "failed", "unreplicated", "insufficient_data"] = "ok"
    fallback_note: Optional[str] = None
    var_g = var_e = None
    grand_mean: Optional[float] = None
    blups: list[BLUP] = []

    # Note partial replication so users can interpret the result.
    n_singletons = int((rep_counts == 1).sum())
    if n_singletons > 0:
        fallback_note = (
            f"{n_singletons} of {n_groups} accessions are singletons "
            "(1 plot only); they contribute no within-accession info."
        )

    # The field design's blocks (or reps) as a fixed term, when the plots carry
    # them and genotypes repeat across blocks: block-to-block differences then
    # leave the residual instead of diluting H².
    design_terms: list[str] = []
    formula = "_y ~ 1"
    if "_block" in df.columns:
        blk = df["_block"].dropna()
        across = df.dropna(subset=["_block"]).groupby("accession_name")["_block"].nunique()
        if blk.nunique() >= 2 and len(blk) == len(df) and (across >= 2).mean() >= 0.5:
            formula = "_y ~ C(_block)"
            design_terms = ["block"]

    def _fit(method: str):
        # Each fit keeps its own warnings: only the chosen fit's count.
        with warnings.catch_warnings(record=True) as own:
            warnings.simplefilter("always")
            model = sm.MixedLM.from_formula(formula, groups="accession_name", data=df)
            res = model.fit(reml=True, method=method)
        res._gemi_warnings = list(own)
        return res

    def _var_g(res) -> float:
        cov = res.cov_re
        try:
            return float(cov.iloc[0, 0])
        except (AttributeError, TypeError):
            try:
                return float(cov[0, 0])
            except (TypeError, IndexError):
                return float(cov)

    try:
        # L-BFGS can stop on the σ²_g = 0 boundary when the optimum is inside
        # it (2026 canopy temperature: 0 where the ANOVA estimate is 0.16), or
        # fail outright (singular matrix). Try the others then, keeping the
        # best likelihood; only when all fail does the moment estimate stand in.
        result = None
        first_error: Optional[Exception] = None
        for method in ("lbfgs", "powell", "nm"):
            try:
                other = _fit(method)
            except Exception as e:  # noqa: BLE001
                first_error = first_error or e
                continue
            if result is None or (np.isfinite(other.llf) and other.llf > result.llf + 1e-6):
                result = other
            if (
                method == "lbfgs"
                and getattr(result, "converged", True)
                and _var_g(result) > 1e-8 * max(float(result.scale), 1e-12)
            ):
                break
        if result is None:
            raise first_error or ValueError("no fit")
        caught = getattr(result, "_gemi_warnings", [])
        if not getattr(result, "converged", True):
            convergence_status = "warning"
        elif any(
            issubclass(w.category, (Warning,))
            and ("converge" in str(w.message).lower() or "singular" in str(w.message).lower())
            for w in caught
        ):
            convergence_status = "warning"

        # cov_re is a 1×1 (or scalar) matrix of the random-effect variance.
        var_g_raw = _var_g(result)
        var_e_raw = float(result.scale)
        var_g = max(0.0, var_g_raw) * y_sd**2
        var_e = max(0.0, var_e_raw) * y_sd**2

        # BLUPs: posterior accession means.
        re_dict = result.random_effects  # {accession: pd.Series([deviation])}
        # With block terms the reference is the average block, not block 1.
        intercept = (
            float(np.mean(result.model.exog @ result.fe_params.values))
            if design_terms
            else float(result.fe_params.iloc[0])
        )
        grand_mean = y_mean + y_sd * intercept
        for acc, dev_series in re_dict.items():
            try:
                dev = float(dev_series.iloc[0])
            except AttributeError:
                dev = float(dev_series[0])
            blups.append(BLUP(accession_name=str(acc), blup=grand_mean + y_sd * dev))
        blups.sort(key=lambda b: b.accession_name)
    except (np.linalg.LinAlgError, ValueError, Exception) as e:
        # REML failed — typically the σ²_g ≈ 0 boundary case. Fall back to
        # method-of-moments so we report H² = 0 cleanly instead of failed.
        try:
            mom = work
            if design_terms:
                # Take block means out first, so the simpler estimate keeps the blocks.
                mom = work.copy()
                mom[trait_name] = (
                    mom[trait_name]
                    - mom.groupby("_block")[trait_name].transform("mean")
                    + mom[trait_name].mean()
                )
            var_g, var_e, _mean_reps, blup_map = _h2_moment_estimator(
                mom, trait_name
            )
            # Same reference the moment estimator centers its BLUPs on
            # (arithmetic mean of the trait values in this env).
            grand_mean = float(work[trait_name].mean())
            blups = [
                BLUP(accession_name=str(a), blup=v)
                for a, v in sorted(blup_map.items())
            ]
            convergence_status = "warning"
            if var_g == 0:
                fallback_reason = (
                    f"REML failed ({type(e).__name__}); used method-of-moments fallback. "
                    "Estimated σ²_g hit the zero boundary — genotype variance is not "
                    "distinguishable from residual variance in this env."
                )
            else:
                fallback_reason = (
                    f"REML failed ({type(e).__name__}); used method-of-moments fallback. "
                    "H² estimate is approximate."
                )
            fallback_note = (
                f"{fallback_reason}\n{fallback_note}" if fallback_note else fallback_reason
            )
        except Exception as fallback_err:
            return HeritabilityPanel(
                trait_name=trait_name,
                env_label=env_label,
                n_obs=n_obs,
                n_groups=n_groups,
                mean_reps=mean_reps,
                convergence_status="failed",
                message=f"REML fit failed: {e}; fallback failed: {fallback_err}",
            )

    denom = (var_g or 0.0) + ((var_e or 0.0) / mean_reps if mean_reps > 0 else 0.0)
    h2 = float(var_g / denom) if denom > 0 else 0.0

    return HeritabilityPanel(
        trait_name=trait_name,
        env_label=env_label,
        n_obs=n_obs,
        n_groups=n_groups,
        mean_reps=mean_reps,
        var_g=var_g,
        var_e=var_e,
        h2=h2,
        grand_mean=grand_mean,
        convergence_status=convergence_status,
        blups=blups,
        message=fallback_note,
        design_terms=design_terms,
    )


def _build_heritability_panels(
    wide: pd.DataFrame,
    trait_names: List[str],
) -> List[HeritabilityPanel]:
    panels: list[HeritabilityPanel] = []
    if wide.empty:
        return panels
    work = wide.copy()
    work["_env"] = work.apply(_env_label, axis=1)
    for trait in trait_names:
        if trait not in work.columns:
            continue
        for env_lbl, sub in work.groupby("_env", dropna=False):
            panels.append(_h2_panel(trait, env_lbl, sub))
    return panels


def _build_anova_panels(wide: pd.DataFrame, trait_names: List[str]) -> List[AnovaPanel]:
    panels: list[AnovaPanel] = []
    if wide.empty:
        return panels

    work = wide.copy()
    work["_env"] = work.apply(_env_label, axis=1)

    for trait in trait_names:
        if trait not in work.columns:
            continue
        # One panel per (trait, env).
        for env_lbl, sub in work.groupby("_env", dropna=False):
            panels.append(_one_way_panel(trait, env_lbl, sub))
        # Cross-env two-way if multiple envs are present.
        two_way = _two_way_panel(trait, work)
        if two_way is not None:
            panels.append(two_way)
    return panels


def _usable_traits(
    frame: pd.DataFrame, trait_names: List[str], min_cover: float = 0.5
) -> tuple[List[str], List[str]]:
    """Traits with values on at least ``min_cover`` of the rows that have any.

    Methods that need complete rows (PCA, MANOVA) lose every row to one
    sparse trait, such as a trait measured in another crop or only on a few
    plots. Returns (kept, dropped).
    """
    present = [t for t in trait_names if t in frame.columns and frame[t].notna().any()]
    if not present:
        return [], list(trait_names)
    rows = frame[present].notna().any(axis=1)
    n = int(rows.sum())
    kept = [t for t in present if frame.loc[rows, t].notna().sum() >= min_cover * n]
    return kept, [t for t in trait_names if t not in kept]


def _run_pca(
    wide: pd.DataFrame,
    trait_names: List[str],
    row_kind: Literal["plot", "accession"],
) -> PCAResponse:
    """Standardize the wide trait matrix and run SVD-based PCA.

    Drops rows with any NaN across the requested traits (PCA requires a
    complete matrix). Returns at most min(5, n_traits, n_rank) components.
    """
    available, dropped = _usable_traits(wide, trait_names)
    if len(available) < 3:
        return PCAResponse(
            dropped_traits=dropped,
            status="insufficient_data",
            n_records_fetched=0,
            n_components=0,
            explained_variance_ratio=[],
            scores=[],
            loadings=[],
            trait_names=available,
            row_kind=row_kind,
            message="PCA needs at least 3 traits with values.",
        )

    n_total = int(wide[available].notna().any(axis=1).sum())
    work = wide.dropna(subset=available).copy()
    n_rows = len(work)
    if n_rows < 3:
        return PCAResponse(
            dropped_traits=dropped,
            n_rows_total=n_total,
            status="insufficient_data",
            n_records_fetched=0,
            n_components=0,
            explained_variance_ratio=[],
            scores=[],
            loadings=[],
            trait_names=available,
            row_kind=row_kind,
            message="PCA needs at least 3 complete rows after dropping NaN.",
        )

    X = work[available].to_numpy(dtype=float)
    # Z-score: per-column mean 0, std 1. Constant columns get std=1 to avoid
    # nan output, which leaves them as zeros after centering.
    mu = X.mean(axis=0)
    sigma = X.std(axis=0, ddof=0)
    sigma_safe = np.where(sigma > 0, sigma, 1.0)
    Z = (X - mu) / sigma_safe

    # SVD: Z = U S Vt. Scores = U*S, loadings = V (columns) scaled by S/sqrt(n-1)
    # for a covariance biplot. We return the principal-component coordinates
    # (U*S) for scores and the rescaled right singular vectors for loadings.
    U, S, Vt = np.linalg.svd(Z, full_matrices=False)
    # Explained variance per component = S^2 / (n-1); total var = sum.
    eigvals = (S**2) / max(n_rows - 1, 1)
    total_var = eigvals.sum()
    evr = (eigvals / total_var).tolist() if total_var > 0 else [0.0] * len(S)

    n_components = min(5, len(S))
    scores_mat = (U[:, :n_components] * S[:n_components]).tolist()
    # Loading vectors: columns of V (rows of Vt), each scaled by sqrt(eigval)
    # so arrows are comparable to score units in the biplot.
    loadings_mat = (Vt[:n_components, :].T * np.sqrt(eigvals[:n_components])).tolist()

    pca_scores: list[PCAScore] = []
    for i, (_, r) in enumerate(work.reset_index(drop=True).iterrows()):
        if row_kind == "accession":
            row_id = str(r.get("accession_name") or f"row{i}")
            label = row_id
        else:
            row_id = str(r.get("plot_id") or f"row{i}")
            label = str(r.get("accession_name") or row_id)
        pca_scores.append(PCAScore(
            id=row_id,
            label=label,
            accession_name=(
                str(r["accession_name"])
                if pd.notna(r.get("accession_name"))
                else None
            ),
            population=(
                str(r["population"])
                if pd.notna(r.get("population"))
                else None
            ),
            experiment_name=(
                str(r["experiment_name"])
                if pd.notna(r.get("experiment_name"))
                else None
            ),
            site_name=(
                str(r["site_name"])
                if pd.notna(r.get("site_name"))
                else None
            ),
            components=[float(v) for v in scores_mat[i]],
        ))

    pca_loadings = [
        PCALoading(
            trait_name=t,
            components=[float(v) for v in loadings_mat[i]],
        )
        for i, t in enumerate(available)
    ]

    return PCAResponse(
        status="ok",
        n_records_fetched=0,  # caller patches this
        n_components=n_components,
        explained_variance_ratio=[float(v) for v in evr[:n_components]],
        scores=pca_scores,
        loadings=pca_loadings,
        trait_names=available,
        row_kind=row_kind,
        dropped_traits=dropped,
        n_rows_total=n_total,
    )


def _run_gge(
    wide: pd.DataFrame,
    trait_name: str,
) -> GGEResponse:
    """Genotype Main effect + Genotype-by-Environment interaction (GGE).

    Builds an accession × env matrix of trait means, environment-centers
    (subtracts column means — Yan & Tinker 2006 convention), runs SVD, and
    returns the first two principal components as a biplot.

    Polygon: convex hull of the genotype score cloud — vertex accessions
    are the "winners" in some direction of environment space.
    """

    if trait_name not in wide.columns:
        return GGEResponse(
            status="insufficient_data",
            trait_name=trait_name,
            n_records_fetched=0,
            n_accessions=0,
            n_envs=0,
            explained_variance_ratio=[],
            accession_scores=[],
            env_scores=[],
            polygon=[],
            message=f"Trait {trait_name!r} not present after aggregation.",
        )

    work = wide[[trait_name, "accession_name", "experiment_name", "season_name", "site_name"]].copy()
    work = work[work["accession_name"].notna() & work[trait_name].notna()]
    if work.empty:
        return GGEResponse(
            status="insufficient_data",
            trait_name=trait_name,
            n_records_fetched=0,
            n_accessions=0,
            n_envs=0,
            explained_variance_ratio=[],
            accession_scores=[],
            env_scores=[],
            polygon=[],
            message="No records with accession_name after aggregation.",
        )

    # Environment = (experiment, season, site) tuple.
    work["_env"] = work.apply(_env_label, axis=1)
    mat = (
        work.groupby(["accession_name", "_env"])[trait_name]
        .mean()
        .unstack("_env")
    )
    # Keep only accessions / envs with no missing cell so SVD is well-defined.
    mat = mat.dropna(axis=0, how="any").dropna(axis=1, how="any")
    n_acc, n_env = mat.shape

    if n_env < 3:
        return GGEResponse(
            status="insufficient_data",
            trait_name=trait_name,
            n_records_fetched=0,
            n_accessions=n_acc,
            n_envs=n_env,
            explained_variance_ratio=[],
            accession_scores=[],
            env_scores=[],
            polygon=[],
            message="GGE biplot needs at least 3 environments with complete data.",
        )
    if n_acc < 3:
        return GGEResponse(
            status="insufficient_data",
            trait_name=trait_name,
            n_records_fetched=0,
            n_accessions=n_acc,
            n_envs=n_env,
            explained_variance_ratio=[],
            accession_scores=[],
            env_scores=[],
            polygon=[],
            message="GGE biplot needs at least 3 accessions present in every selected env.",
        )

    # Environment-centering: subtract each env's mean. The resulting matrix
    # contains G + GE (the "GGE" the biplot visualizes).
    centered = mat.subtract(mat.mean(axis=0), axis=1).to_numpy(dtype=float)

    U, S, Vt = np.linalg.svd(centered, full_matrices=False)
    eigvals = (S**2) / max(n_acc - 1, 1)
    total = eigvals.sum()
    evr = (eigvals / total).tolist() if total > 0 else [0.0] * len(S)

    # Symmetric scaling — both genotype and env scores get a √S factor each,
    # which is the standard GGE biplot convention (preserves inner-product
    # interpretation of cells).
    scale = np.sqrt(S)
    g_scores = U * scale  # (n_acc, k)
    e_scores = (Vt.T * scale)  # (n_env, k)

    accession_scores = [
        GGEPoint(name=str(a), pc1=float(g_scores[i, 0]), pc2=float(g_scores[i, 1]))
        for i, a in enumerate(mat.index)
    ]
    env_scores = [
        GGEPoint(name=str(e), pc1=float(e_scores[i, 0]), pc2=float(e_scores[i, 1]))
        for i, e in enumerate(mat.columns)
    ]

    # Which-won-where polygon: convex hull of genotype PC1×PC2 scores.
    polygon: list[str] = []
    pts = g_scores[:, :2]
    if len(pts) >= 3:
        try:
            hull = ConvexHull(pts)
            polygon = [str(mat.index[i]) for i in hull.vertices]
        except Exception:
            polygon = []

    return GGEResponse(
        status="ok",
        trait_name=trait_name,
        n_records_fetched=0,  # caller patches
        n_accessions=n_acc,
        n_envs=n_env,
        explained_variance_ratio=[float(v) for v in evr],
        accession_scores=accession_scores,
        env_scores=env_scores,
        polygon=polygon,
    )


def _manova_terms_from_results(
    results, skip_terms: List[str] = None
) -> dict[str, List[ManovaStat]]:
    """Turn statsmodels MultivariateTestResults into our wire shape.

    `results.results` is a dict keyed by term (e.g. 'Intercept', 'g') with
    each value carrying a 'stat' DataFrame of the 4 test statistics. We
    skip the Intercept (uninteresting for our use case).
    """
    skip = set(skip_terms or []) | {"Intercept"}
    out: dict[str, List[ManovaStat]] = {}
    for term, payload in results.results.items():
        if term in skip:
            continue
        stat_df: pd.DataFrame = payload["stat"]
        rows: list[ManovaStat] = []
        for stat_name, row in stat_df.iterrows():
            try:
                value = float(row["Value"])
            except (TypeError, ValueError):
                continue
            df_num = float(row["Num DF"])
            df_denom = float(row["Den DF"])
            F_raw = row["F Value"]
            p_raw = row["Pr > F"]
            F_val = None if pd.isna(F_raw) else float(F_raw)
            p_val = None if pd.isna(p_raw) else float(p_raw)
            rows.append(ManovaStat(
                name=str(stat_name),
                value=value,
                df_num=df_num,
                df_denom=df_denom,
                F=F_val,
                p=p_val,
            ))
        if rows:
            out[term] = rows
    return out


def _one_way_manova_panel(
    env_label: str,
    sub: pd.DataFrame,
    trait_names: List[str],
) -> ManovaPanel:
    """Per-env MANOVA on (trait_1, ..., trait_k) ~ C(accession_name)."""
    from statsmodels.multivariate.manova import MANOVA

    trait_names, dropped = _usable_traits(sub, trait_names)
    if len(trait_names) < 2:
        return ManovaPanel(
            env_label=env_label,
            kind="one_way",
            n_obs=0,
            n_groups=0,
            n_traits=len(trait_names),
            replication_status="insufficient_data",
            message="Fewer than 2 of the chosen traits have values here.",
            dropped_traits=dropped,
        )
    work = sub[["accession_name", *trait_names]].dropna()
    work = work[work["accession_name"].notna()]
    n_obs = int(len(work))
    n_groups = int(work["accession_name"].nunique())
    n_traits = len(trait_names)

    if n_obs < n_traits + 2 or n_groups < 2:
        return ManovaPanel(
            env_label=env_label,
            kind="one_way",
            n_obs=n_obs,
            n_groups=n_groups,
            n_traits=n_traits,
            replication_status="insufficient_data",
            message=(
                f"Need at least {n_traits + 2} observations and 2 accessions "
                "to run MANOVA."
            ),
            dropped_traits=dropped,
        )

    rep_counts = work.groupby("accession_name").size()
    if (rep_counts > 1).sum() == 0:
        return ManovaPanel(
            env_label=env_label,
            kind="one_way",
            n_obs=n_obs,
            n_groups=n_groups,
            n_traits=n_traits,
            replication_status="unreplicated",
            message="No accession has more than one plot — MANOVA is undefined.",
        )

    # Rename trait columns to syntactically safe placeholders for the formula.
    rename = {t: f"_y{i}" for i, t in enumerate(trait_names)}
    df = work.rename(columns=rename)
    lhs = " + ".join(rename.values())
    try:
        model = MANOVA.from_formula(f"{lhs} ~ C(accession_name)", data=df)
        results = model.mv_test()
        terms = _manova_terms_from_results(results)
    except Exception as e:
        return ManovaPanel(
            env_label=env_label,
            kind="one_way",
            n_obs=n_obs,
            n_groups=n_groups,
            n_traits=n_traits,
            replication_status="insufficient_data",
            message=f"MANOVA fit failed: {e}",
        )

    return ManovaPanel(
        env_label=env_label,
        kind="one_way",
        n_obs=n_obs,
        n_groups=n_groups,
        n_traits=n_traits,
        replication_status="replicated",
        terms=terms,
        dropped_traits=dropped,
    )


def _two_way_manova_panel(
    wide: pd.DataFrame,
    trait_names: List[str],
) -> Optional[ManovaPanel]:
    """(trait_1, ..., trait_k) ~ C(accession_name) + C(_env) + interaction.

    Returns None if there's only a single env after dropping NaN.
    """
    from statsmodels.multivariate.manova import MANOVA

    work = wide[["accession_name", *trait_names]].copy()
    work["_env"] = wide.apply(_env_label, axis=1)
    work = work.dropna(subset=["accession_name", *trait_names])
    if work.empty or work["_env"].nunique() < 2:
        return None

    rename = {t: f"_y{i}" for i, t in enumerate(trait_names)}
    df = work.rename(columns=rename)
    lhs = " + ".join(rename.values())

    # Try interaction model; fall back to additive when no cell has >1 obs.
    cell_counts = df.groupby(["accession_name", "_env"]).size()
    has_replicated_cell = (cell_counts > 1).any()
    if has_replicated_cell:
        formula = (
            f"{lhs} ~ C(accession_name) + C(_env) + C(accession_name):C(_env)"
        )
    else:
        formula = f"{lhs} ~ C(accession_name) + C(_env)"
    try:
        model = MANOVA.from_formula(formula, data=df)
        results = model.mv_test()
        terms = _manova_terms_from_results(results)
    except Exception:
        return None

    return ManovaPanel(
        env_label="two-way",
        kind="two_way",
        n_obs=int(len(df)),
        n_groups=int(df["accession_name"].nunique()),
        n_traits=len(trait_names),
        replication_status="replicated" if has_replicated_cell else "unreplicated",
        terms=terms,
        message=None if has_replicated_cell else (
            "No (accession × env) cell has more than one plot — "
            "interaction term dropped; main effects only."
        ),
    )


def _build_manova_panels(
    wide: pd.DataFrame,
    trait_names: List[str],
) -> List[ManovaPanel]:
    panels: list[ManovaPanel] = []
    if wide.empty:
        return panels
    # Keep only traits with values on most rows (complete rows are needed).
    available, _ = _usable_traits(wide, trait_names)
    if len(available) < 2:
        return panels

    work = wide.copy()
    work["_env"] = work.apply(_env_label, axis=1)
    for env_lbl, sub in work.groupby("_env", dropna=False):
        panels.append(_one_way_manova_panel(env_lbl, sub, available))
    two_way = _two_way_manova_panel(work, available)
    if two_way is not None:
        panels.append(two_way)
    return panels


def _pearson_with_n(values: pd.DataFrame, trait_names: List[str]) -> CorrelationMatrix:
    n = len(trait_names)
    matrix: list[list[Optional[float]]] = [[None] * n for _ in range(n)]
    counts: list[list[int]] = [[0] * n for _ in range(n)]
    for i, ti in enumerate(trait_names):
        col_i = values[ti].dropna()
        counts[i][i] = int(len(col_i))
        if len(col_i) >= 1:
            matrix[i][i] = 1.0
        for j in range(i + 1, len(trait_names)):
            tj = trait_names[j]
            pair = values[[ti, tj]].dropna()
            counts[i][j] = counts[j][i] = int(len(pair))
            if len(pair) >= 2 and pair[ti].std(ddof=0) > 0 and pair[tj].std(ddof=0) > 0:
                rho = float(pair[ti].corr(pair[tj], method="pearson"))
                matrix[i][j] = matrix[j][i] = rho
    return CorrelationMatrix(trait_names=trait_names, matrix=matrix, n=counts)


def _spearman_with_n(values: pd.DataFrame, trait_names: List[str]) -> CorrelationMatrix:
    n = len(trait_names)
    matrix: list[list[Optional[float]]] = [[None] * n for _ in range(n)]
    counts: list[list[int]] = [[0] * n for _ in range(n)]
    for i, ti in enumerate(trait_names):
        col_i = values[ti].dropna()
        counts[i][i] = int(len(col_i))
        if len(col_i) >= 1:
            matrix[i][i] = 1.0
        for j in range(i + 1, len(trait_names)):
            tj = trait_names[j]
            pair = values[[ti, tj]].dropna()
            counts[i][j] = counts[j][i] = int(len(pair))
            if len(pair) >= 2:
                rho, _ = spearmanr(pair[ti], pair[tj])
                if rho is not None and not np.isnan(rho):
                    matrix[i][j] = matrix[j][i] = float(rho)
    return CorrelationMatrix(trait_names=trait_names, matrix=matrix, n=counts)


# Grouped over the heap IMMV, touching only name / date columns: reading
# most UUID columns from the columnar trait_records crashes Postgres.
# Population mirrors _fetch_long: the column first, record_info as the
# fallback for CSV imports that predate it. Records without a collection
# date are left out — the matrix endpoint's per-date mode can't fetch them.
_CATALOG_SQL = text(
    """
    SELECT experiment_name,
           season_name,
           site_name,
           COALESCE(population_name, record_info->>'population') AS population,
           collection_date,
           array_agg(DISTINCT trait_name ORDER BY trait_name) AS trait_names,
           array_agg(DISTINCT trait_name || chr(31) || COALESCE(
               NULLIF(record_info->>'platform', ''),
               substring(dataset_name from '[0-9]{4}-[0-9]{2}-[0-9]{2} ([^/·]+?)/'), '')) AS trait_platforms,
           count(DISTINCT (plot_number, plot_row_number, plot_column_number))
               AS plot_count,
           count(*) AS record_count
      FROM gemini.trait_records_immv
     WHERE collection_date IS NOT NULL
     GROUP BY 1, 2, 3, 4, 5
     ORDER BY collection_date DESC, 1, 2, 3, 4
    """
)


# Per trait: its record sources and whether any record came from a sheet.
# Over the heap IMMV (name and JSON columns only), like the catalog.
_TRAIT_SOURCES_SQL = text(
    """
    SELECT trait_name,
           array_remove(array_agg(DISTINCT record_info->>'source'), NULL) AS sources,
           bool_or(record_info ? 'sheet' OR record_info ? 'source_column') AS from_sheet
      FROM gemini.trait_records_immv
     GROUP BY trait_name
    """
)
_STATUS_CACHE: dict = {"at": 0.0, "value": None}


def catalog_trait_names(pairs_by_row: list[list[str]], plain_by_row: list[list[str]]) -> list[list[str]]:
    """Each catalog row's trait names, with a trait measured from more than
    one platform (anywhere in the catalog) listed once per platform, e.g.
    "Vegetation_Fraction (Drone)", instead of pooled. Records with no
    platform (field sheets) keep the plain name."""
    fams: dict[str, set] = {}
    parsed: list[list[tuple[str, Optional[str]]]] = []
    for pairs in pairs_by_row:
        row = []
        for x in pairs:
            t, _, p = str(x).partition(chr(31))
            f = platform_family(p) if p else None
            # Only the three families split a trait (an unaliased name such as
            # "M300" could not be asked for again); other names stay plain.
            f = f if f in _FAMILIES else None
            row.append((t, f))
            if f:
                fams.setdefault(t, set()).add(f)
        parsed.append(row)
    mixed = {t for t, f in fams.items() if len(f) > 1}
    out = []
    for row, plain in zip(parsed, plain_by_row):
        if not row:
            out.append([t for t in plain if t])
            continue
        names = {f"{t} ({f})" if t in mixed and f else t for t, f in row if t}
        out.append(sorted(names))
    return out


def _trait_status() -> list[dict]:
    import json
    import time

    from gemini.rest_api.controllers.trait_check import trait_origin

    if _STATUS_CACHE["value"] is not None and time.time() - _STATUS_CACHE["at"] < 30:
        return _STATUS_CACHE["value"]
    with db_engine.get_session() as session:
        found = {r["trait_name"]: r for r in session.execute(_TRAIT_SOURCES_SQL).mappings().all()}
        traits = session.execute(text("SELECT trait_name, trait_info FROM gemini.traits")).mappings().all()
    out = []
    for t in traits:
        info = t["trait_info"]
        if isinstance(info, str):
            try:
                info = json.loads(info)
            except ValueError:
                info = {}
        info = info or {}
        r = found.get(t["trait_name"])
        sources = list(r["sources"] or []) if r else []
        out.append({
            "trait_name": t["trait_name"],
            "origin": trait_origin(info, sources, bool(r and r["from_sheet"])),
            "has_records": r is not None,
            "field_check": info.get("field_check"),
            "calibrated_from": info.get("calibrated_from"),
            "calibration": info.get("calibration"),
        })
    _STATUS_CACHE.update(at=time.time(), value=out)
    return out


# Below this held-out R², a calibrated copy is refused unless forced.
MIN_CALIBRATION_R2 = 0.3


class _Conflict(Exception):
    pass


def _drop_dates(pairs: pd.DataFrame, excluded: Optional[List[str]]) -> pd.DataFrame:
    """The pairs without the flight dates the person left out."""
    if not excluded or pairs.empty:
        return pairs
    keep = ~pairs["date"].astype(str).str[:10].isin({str(d)[:10] for d in excluded})
    return pairs[keep].reset_index(drop=True)


def _add_fits(out: dict, pairs: pd.DataFrame, data) -> None:
    """For the same quantity: the fit choices, their held-out scores and the
    per-date table (trait_check.fit_choices)."""
    from gemini.rest_api.controllers.trait_check import fit_choices
    if data.mode == "same" and len(pairs) >= 3:
        out["fit_choices"] = fit_choices(pairs, data.reference_kind)


def _save_calibrated_copy(req, name: Optional[str], cal: dict, ref: dict, ref_name: str, result: dict,
                          fit: Optional[dict] = None) -> dict:
    """Write the copy (see MultiVariateAnalysisController.calibrated_copy)."""
    import json

    from gemini.api.enums import GEMINITraitLevel
    from gemini.api.experiment import Experiment
    from gemini.api.trait import Trait
    from gemini.rest_api.controllers.trait_check import CALIBRATED_SOURCE, calibrated_name, calibrated_values

    new = (name or "").strip() or calibrated_name(req.trait_name, ref_name)
    if Trait.get(trait_name=new) is not None:
        raise _Conflict(f"A trait named {new} exists already: give the copy another name.")
    records = TraitRecord.filter(trait_names=[req.trait_name], experiment_names=req.experiment_names,
                                 season_names=req.season_names, site_names=req.site_names)
    rows = []
    for r in records:
        pop = getattr(r, "population_name", None) or (r.record_info or {}).get("population")
        if req.populations and pop not in req.populations:
            continue
        if r.trait_value is None:
            continue
        rows.append({"experiment": r.experiment_name, "season": r.season_name, "site": r.site_name,
                     "population": pop, "date": r.collection_date, "timestamp": r.timestamp,
                     "plot_number": r.plot_number, "row": r.plot_row_number, "col": r.plot_column_number,
                     "accession": r.accession_name, "value": float(r.trait_value), "info": r.record_info or {}})
    if not rows:
        raise ValueError("no records of the trait in this scope")
    df = pd.DataFrame(rows)
    if fit and fit.get("key") not in (None, "one_line"):
        from gemini.rest_api.controllers.trait_check import predict
        coef = {"intercept": float(fit["intercept"]), "slope": float(fit["slope"])}
        if fit.get("per_date"):
            coef["per_date"] = fit["per_date"]
        if fit.get("per_genotype") is not None:
            coef["per_genotype"] = fit["per_genotype"]
        vals = [predict(coef, float(v), str(d)[:10], a) for v, d, a in zip(df["value"], df["date"], df["accession"])]
        df["calibrated"] = pd.Series(vals, index=df.index, dtype=float)
        # A line per date covers the checked dates only.
        df = df[df["calibrated"].notna()].copy()
        if df.empty:
            raise ValueError("no records on the checked dates")
        if df["value"].min() >= 0 and (cal.get("field_min") is None or cal["field_min"] >= 0):
            df["calibrated"] = df["calibrated"].clip(lower=0)
    else:
        df["calibrated"] = calibrated_values(df["value"], float(cal["intercept"]), float(cal["slope"]),
                                             cal.get("field_min"))
    source = Trait.get(trait_name=req.trait_name)
    units = None
    if ref.get("trait"):
        rt = Trait.get(trait_name=ref["trait"])
        units = getattr(rt, "trait_units", None) if rt else None
    calibration = {
        "intercept": cal["intercept"], "slope": cal["slope"], "held_out": cal.get("held_out"),
        "fit": (fit or {}).get("key", "one_line"),
        "fit_scores": (fit or {}).get("scores"),
        "per_date": (fit or {}).get("per_date"),
        "per_genotype": (fit or {}).get("per_genotype"),
        "reference_kind": getattr(req, "reference_kind", None),
        "excluded_dates": getattr(req, "excluded_dates", None) or [],
        "reference": {k: ref.get(k) for k in ("dataset", "dataset_id", "dataset_ids", "column", "trait", "date", "dates")},
        "n_pairs": result.get("n_pairs"), "at": datetime.now().isoformat(timespec="seconds"),
        "scope": {k: getattr(req, k) for k in ("experiment_names", "season_names", "site_names", "populations")},
    }
    info = {"calibrated_from": req.trait_name, "calibration": calibration,
            "field_check": {"status": "calibrated", "at": calibration["at"],
                            "summary": {"calibrated_from": req.trait_name, "reference": calibration["reference"],
                                        "held_out": cal.get("held_out")}}}
    added = 0
    traits: dict = {}
    for (exp, season, site, pop, day), part in df.groupby(["experiment", "season", "site", "population", "date"],
                                                         dropna=False, sort=True):
        if exp not in traits:
            e = Experiment.get(experiment_name=exp)
            t = Trait.get(trait_name=new)
            if t is None:
                t = e.create_new_trait(trait_name=new, trait_units=units or getattr(source, "trait_units", None),
                                       trait_level=GEMINITraitLevel(getattr(source, "trait_level_id", None) or 0),
                                       trait_metrics={}, trait_info=info)
            elif e is not None:
                e.associate_trait(trait_name=new)
            traits[exp] = t
        t = traits[exp]
        ok, ids = t.insert_records(
            timestamps=[ts if ts is not None else datetime.combine(day, datetime.min.time()) for ts in part["timestamp"]],
            collection_date=day,
            trait_values=[float(v) for v in part["calibrated"]],
            dataset_name=f"{CALIBRATED_SOURCE} · {new} · {exp} · {season}/{site}/{pop or '-'} · {day}",
            experiment_name=exp, season_name=season, site_name=site,
            plot_numbers=[None if v in ("", None) else str(v) for v in part["plot_number"]],
            plot_row_numbers=[None if pd.isna(v) else int(v) for v in part["row"]],
            plot_column_numbers=[None if pd.isna(v) else int(v) for v in part["col"]],
            accession_names=[v or None for v in part["accession"]],
            population_name=None if pop is None or (isinstance(pop, float) and pd.isna(pop)) else pop,
            record_info=[{**{k: v for k, v in i.items() if k != "source"}, "source": CALIBRATED_SOURCE,
                          "calibrated_from": req.trait_name, "raw_value": raw}
                         for i, raw in zip(part["info"], part["value"])],
        )
        if not ok:
            raise RuntimeError(f"could not add the calibrated records of {day}")
        added += len(ids)
    status = {"status": "calibrated", "summary": {"copy": new, "reference": calibration["reference"],
                                                  "intercept": cal["intercept"], "slope": cal["slope"],
                                                  "held_out": cal.get("held_out"), "overall": result.get("overall")},
              "at": calibration["at"]}
    with db_engine.get_session() as session:
        session.execute(text("UPDATE gemini.traits SET trait_info = COALESCE(trait_info, '{}'::jsonb) || "
                             "jsonb_build_object('field_check', CAST(:v AS jsonb)) WHERE trait_name = :n"),
                        {"v": json.dumps(status), "n": req.trait_name})
        session.commit()
    _STATUS_CACHE["value"] = None
    return {"trait_name": new, "calibrated_from": req.trait_name, "records": added,
            "intercept": cal["intercept"], "slope": cal["slope"], "held_out": cal.get("held_out"),
            "units": units or getattr(source, "trait_units", None)}


def _catalog() -> List[CatalogEntry]:
    with db_engine.get_session() as session:
        rows = session.execute(_CATALOG_SQL).mappings().all()
    names_by_row = catalog_trait_names([r.get("trait_platforms") or [] for r in rows],
                                       [r["trait_names"] or [] for r in rows])
    return [
        CatalogEntry(
            experiment_name=r["experiment_name"],
            season_name=r["season_name"],
            site_name=r["site_name"],
            population=r["population"] or None,
            collection_date=r["collection_date"],
            trait_names=names_by_row[i],
            plot_count=int(r["plot_count"]),
            record_count=int(r["record_count"]),
        )
        for i, r in enumerate(rows)
    ]


# ---------------------------------------------------------------------------
# Controller
# ---------------------------------------------------------------------------


class MultiVariateAnalysisController(Controller):

    @get(path="/catalog", sync_to_thread=True)
    def catalog(self) -> Response:
        """Every (experiment, season, site, population, date) with trait
        records, newest first, with its traits and plot count."""
        try:
            return Response(content=_catalog(), status_code=200)
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to list trait-record groups.",
                ),
                status_code=500,
            )

    @post(path="/matrix", sync_to_thread=True)
    def matrix(self, data: MultivariateRequest) -> Response:
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=MatrixResponse(
                        status="too_large",
                        n_records_fetched=n_fetched,
                        n_rows=0,
                        trait_names=data.trait_names,
                        rows=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            if df.empty:
                return Response(
                    content=MatrixResponse(
                        status="insufficient_data",
                        n_records_fetched=n_fetched,
                        n_rows=0,
                        trait_names=data.trait_names,
                        rows=[],
                        message="No records match the selected filters.",
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            rows = _wide_to_rows(wide, data.trait_names)
            return Response(
                content=MatrixResponse(
                    status="ok",
                    n_records_fetched=n_fetched,
                    n_rows=len(rows),
                    trait_names=data.trait_names,
                    rows=rows,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to build trait matrix.",
                ),
                status_code=500,
            )

    @post(path="/correlation", sync_to_thread=True)
    def correlation(self, data: MultivariateRequest) -> Response:
        if len(data.trait_names) < 2:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description="Correlation needs at least 2 trait_names.",
                ),
                status_code=400,
            )
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=CorrelationResponse(
                        status="too_large",
                        n_rows=0,
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            if wide.empty or len(wide) < 2:
                return Response(
                    content=CorrelationResponse(
                        status="insufficient_data",
                        n_rows=len(wide),
                        message="Need at least 2 plots after aggregation to compute correlation.",
                    ),
                    status_code=200,
                )

            value_cols = [c for c in data.trait_names if c in wide.columns]
            for missing in set(data.trait_names) - set(value_cols):
                wide[missing] = np.nan
            values = wide[data.trait_names]

            pearson = _pearson_with_n(values, data.trait_names)
            spearman = _spearman_with_n(values, data.trait_names)

            return Response(
                content=CorrelationResponse(
                    status="ok",
                    n_rows=int(len(wide)),
                    pearson=pearson,
                    spearman=spearman,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute correlation.",
                ),
                status_code=500,
            )

    @post(path="/spatial", sync_to_thread=True)
    def spatial(self, data: MultivariateRequest) -> Response:
        # Spatial is single-trait by definition — each map renders one trait
        # across a field grid. The shared MultivariateRequest takes a list,
        # but we only honor the first entry.
        if len(data.trait_names) != 1:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description="Spatial needs exactly 1 trait_name.",
                ),
                status_code=400,
            )
        trait_name = data.trait_names[0]
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=SpatialResponse(
                        status="too_large",
                        trait_name=trait_name,
                        n_records_fetched=n_fetched,
                        sites=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            sites = _build_spatial_sites(wide, trait_name)
            if not sites:
                return Response(
                    content=SpatialResponse(
                        status="insufficient_data",
                        trait_name=trait_name,
                        n_records_fetched=n_fetched,
                        sites=[],
                        message=(
                            "No plots with plot_row_number and plot_column_number "
                            "in the selected filters — spatial map needs gridded plots."
                        ),
                    ),
                    status_code=200,
                )

            return Response(
                content=SpatialResponse(
                    status="ok",
                    trait_name=trait_name,
                    n_records_fetched=n_fetched,
                    sites=sites,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to build spatial map.",
                ),
                status_code=500,
            )

    @post(path="/anova", sync_to_thread=True)
    def anova(self, data: MultivariateRequest) -> Response:
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=AnovaResponse(
                        status="too_large",
                        n_records_fetched=n_fetched,
                        panels=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            panels = _build_anova_panels(wide, data.trait_names)
            if not panels:
                return Response(
                    content=AnovaResponse(
                        status="insufficient_data",
                        n_records_fetched=n_fetched,
                        panels=[],
                        message="Not enough data to run ANOVA on any selected trait.",
                    ),
                    status_code=200,
                )

            return Response(
                content=AnovaResponse(
                    status="ok",
                    n_records_fetched=n_fetched,
                    panels=panels,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute ANOVA.",
                ),
                status_code=500,
            )

    @post(path="/heritability", sync_to_thread=True)
    def heritability(self, data: MultivariateRequest) -> Response:
        # Like ANOVA, never collapse replicates — H² depends on
        # within-genotype variation.
        data = data.model_copy(update={"collapse_replicates": False})
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=HeritabilityResponse(
                        status="too_large",
                        n_records_fetched=n_fetched,
                        panels=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            if not wide.empty and "plot_id" in wide.columns:
                try:
                    blocks = _plot_design_blocks({str(p) for p in wide["plot_id"].dropna()})
                except Exception:
                    blocks = {}
                if blocks and data.design_blocks:
                    wide = wide.assign(_block=wide["plot_id"].map(lambda p: blocks.get(str(p))))
                try:
                    treats = _plot_design_treatments({str(p) for p in wide["plot_id"].dropna()})
                except Exception:
                    treats = {}
                if treats:
                    # Each treatment is its own panel (its own H²); blocks are then within it.
                    wide = wide.assign(_treatment=wide["plot_id"].map(lambda p: treats.get(str(p))))
            panels = _build_heritability_panels(wide, data.trait_names)
            if not panels:
                return Response(
                    content=HeritabilityResponse(
                        status="insufficient_data",
                        n_records_fetched=n_fetched,
                        panels=[],
                        message="Not enough data to estimate heritability on any selected trait.",
                    ),
                    status_code=200,
                )

            return Response(
                content=HeritabilityResponse(
                    status="ok",
                    n_records_fetched=n_fetched,
                    panels=panels,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute heritability.",
                ),
                status_code=500,
            )

    @post(path="/pca", sync_to_thread=True)
    def pca(self, data: MultivariateRequest) -> Response:
        if len(data.trait_names) < 3:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description="PCA needs at least 3 trait_names.",
                ),
                status_code=400,
            )
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=PCAResponse(
                        status="too_large",
                        n_records_fetched=n_fetched,
                        n_components=0,
                        explained_variance_ratio=[],
                        scores=[],
                        loadings=[],
                        trait_names=data.trait_names,
                        row_kind=(
                            "accession" if data.collapse_replicates else "plot"
                        ),
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            row_kind = "accession" if data.collapse_replicates else "plot"
            resp = _run_pca(wide, data.trait_names, row_kind)
            resp.n_records_fetched = n_fetched
            return Response(content=resp, status_code=200)
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute PCA.",
                ),
                status_code=500,
            )

    @post(path="/gge", sync_to_thread=True)
    def gge(self, data: MultivariateRequest) -> Response:
        if len(data.trait_names) != 1:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description="GGE biplot needs exactly 1 trait_name.",
                ),
                status_code=400,
            )
        trait_name = data.trait_names[0]
        # GGE always works on per-genotype × per-env means; force the
        # replicate collapse regardless of what the request asked for.
        data = data.model_copy(update={"collapse_replicates": True})
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=GGEResponse(
                        status="too_large",
                        trait_name=trait_name,
                        n_records_fetched=n_fetched,
                        n_accessions=0,
                        n_envs=0,
                        explained_variance_ratio=[],
                        accession_scores=[],
                        env_scores=[],
                        polygon=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            resp = _run_gge(wide, trait_name)
            resp.n_records_fetched = n_fetched
            return Response(content=resp, status_code=200)
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute GGE biplot.",
                ),
                status_code=500,
            )

    @post(path="/manova", sync_to_thread=True)
    def manova(self, data: MultivariateRequest) -> Response:
        if len(data.trait_names) < 2:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description="MANOVA needs at least 2 trait_names.",
                ),
                status_code=400,
            )
        # MANOVA measures within-genotype multivariate variance; force-disable
        # replicate collapse regardless of caller's flag.
        data = data.model_copy(update={"collapse_replicates": False})
        try:
            df, n_fetched = _fetch_long(data)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=ManovaResponse(
                        status="too_large",
                        n_records_fetched=n_fetched,
                        trait_names=data.trait_names,
                        panels=[],
                        message=(
                            f"Fetched > {ROW_LIMIT:,} records before aggregation. "
                            "Narrow filters and retry."
                        ),
                    ),
                    status_code=200,
                )

            wide = _aggregate_per_plot(df, data)
            panels = _build_manova_panels(wide, data.trait_names)
            if not panels:
                return Response(
                    content=ManovaResponse(
                        status="insufficient_data",
                        n_records_fetched=n_fetched,
                        trait_names=data.trait_names,
                        panels=[],
                        message="Not enough data to run MANOVA.",
                    ),
                    status_code=200,
                )
            return Response(
                content=ManovaResponse(
                    status="ok",
                    n_records_fetched=n_fetched,
                    trait_names=data.trait_names,
                    panels=panels,
                ),
                status_code=200,
            )
        except ValueError as ve:
            return Response(
                content=RESTAPIError(
                    error="invalid_request",
                    error_description=str(ve),
                ),
                status_code=400,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to compute MANOVA.",
                ),
                status_code=500,
            )

    # ------------------------------------------------------------------
    # An image trait against field measurements (trait_check.py)
    # ------------------------------------------------------------------

    @post(path="/trait_check", sync_to_thread=True)
    def trait_check(self, data: "TraitCheckRequest") -> Response:
        """Pair an image trait with a reference column plot by plot and
        measure how well they agree (see trait_check.check)."""
        from gemini.api.reference_data import ReferenceDataset
        from gemini.rest_api.controllers.trait_check import check, pair_records

        try:
            if data.reference_trait:
                return self._trait_check_against_trait(data)
            ids = [i for i in (data.reference_dataset_ids or []) if i] or (
                [data.reference_dataset_id] if data.reference_dataset_id else [])
            if not ids or not data.reference_column:
                return Response(
                    content=RESTAPIError(
                        error="invalid_request",
                        error_description="Name a reference: reference_dataset_id and reference_column, or reference_trait.",
                    ),
                    status_code=400,
                )
            sets = [ReferenceDataset.get_by_id(id=i) for i in ids]
            ds = sets[0] if sets and all(x is not None for x in sets) else None
            if ds is None:
                return Response(
                    content=RESTAPIError(
                        error="not_found",
                        error_description="The reference dataset was not found.",
                    ),
                    status_code=404,
                )
            bad = next((x for x in sets if data.reference_column not in (x.trait_columns or [])), None)
            if bad is not None:
                ds = bad
                return Response(
                    content=RESTAPIError(
                        error="invalid_request",
                        error_description=(
                            f"'{data.reference_column}' is not a column of "
                            f"{ds.name}: {', '.join(ds.trait_columns or [])}."
                        ),
                    ),
                    status_code=400,
                )
            req = MultivariateRequest(
                trait_names=[data.trait_name],
                experiment_names=data.experiment_names,
                season_names=data.season_names,
                site_names=data.site_names,
                populations=data.populations,
                per_date=True,
            )
            df, n_fetched = _fetch_long(req)
            if n_fetched > ROW_LIMIT:
                return Response(
                    content=RESTAPIError(
                        error="too_large",
                        error_description="Too many records: narrow the filters.",
                    ),
                    status_code=400,
                )
            wide = _aggregate_per_plot(df, req) if not df.empty else df
            parts = [pair_records(
                wide,
                data.trait_name,
                x.get_plots(),
                data.reference_column,
                # A whole-season value (yield, days to flowering) pairs with
                # every flight, whatever date its sheet carries.
                ref_date=None if data.season_value else x.dataset_date,
                max_days=data.max_days,
            ) for x in sets]
            parts = [q for q in parts if not q.empty] or parts[:1]
            pairs = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["date", "plot"], keep="first")
            pairs = _drop_dates(pairs, data.excluded_dates)
            out = check(pairs, data.mode)
            _add_fits(out, pairs, data)
            out.update({
                "trait_name": data.trait_name,
                "reference": {
                    "dataset_id": str(ds.id),
                    "dataset": ds.name,
                    "column": data.reference_column,
                    "date": ds.dataset_date.isoformat() if ds.dataset_date and not data.season_value else None,
                    "dataset_ids": [str(x.id) for x in sets],
                    "dates": sorted(x.dataset_date.isoformat() for x in sets if x.dataset_date),
                },
                "excluded_dates": data.excluded_dates or [],
                "pairs": pairs.head(5000).to_dict(orient="records"),
            })
            return Response(content=out, status_code=200)
        except Exception as e:
            logger.exception("trait_check failed")
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to check the trait against the reference.",
                ),
                status_code=500,
            )

    def _trait_check_against_trait(self, data: "TraitCheckRequest") -> Response:
        from gemini.rest_api.controllers.trait_check import check, pair_records, reference_from_trait

        ref = data.reference_trait
        if ref == data.trait_name:
            return Response(
                content=RESTAPIError(error="invalid_request", error_description="Pick a different trait as the reference."),
                status_code=400,
            )
        req = MultivariateRequest(
            trait_names=[data.trait_name, ref],
            experiment_names=data.experiment_names,
            season_names=data.season_names,
            site_names=data.site_names,
            populations=data.populations,
            per_date=True,
        )
        df, n_fetched = _fetch_long(req)
        if n_fetched > ROW_LIMIT:
            return Response(
                content=RESTAPIError(error="too_large", error_description="Too many records: narrow the filters."),
                status_code=400,
            )
        wide = _aggregate_per_plot(df, req) if not df.empty else df
        image = wide.drop(columns=[ref]) if ref in wide.columns else wide
        groups = reference_from_trait(wide, ref)
        parts = [pair_records(image, data.trait_name, plots, ref, ref_date=d, max_days=data.max_days)
                 for d, plots in groups]
        parts = [p for p in parts if not p.empty]
        pairs = pd.concat(parts, ignore_index=True) if parts else pair_records(image, data.trait_name, [], ref)
        pairs = _drop_dates(pairs, data.excluded_dates)
        out = check(pairs, data.mode)
        _add_fits(out, pairs, data)
        dates = [d for d, _ in groups]
        out.update({
            "trait_name": data.trait_name,
            "reference": {
                "dataset_id": None,
                "dataset": "trait in the app",
                "column": ref,
                "trait": ref,
                # Recorded once: a season measurement (pairs with every flight).
                "date": None if dates in ([], [None]) else ", ".join(str(d) for d in dates[:6]),
                "dates": [str(d) for d in dates if d],
            },
            "pairs": pairs.head(5000).to_dict(orient="records"),
        })
        return Response(content=out, status_code=200)

    @get(path="/trait_status", sync_to_thread=True)
    def trait_status(self) -> Response:
        """Each trait's origin (images, field, calibrated, unknown) and saved
        field-check state, for the badges wherever traits are picked."""
        try:
            return Response(content=_trait_status(), status_code=200)
        except Exception as e:
            logger.exception("trait_status failed")
            return Response(content=RESTAPIError(error=str(e), error_description="Failed to read the traits' status."),
                            status_code=500)

    @post(path="/model_label", sync_to_thread=True)
    def model_label(self, data: "ModelLabelRequest") -> Response:
        """A readable name for a model, shown wherever its traits are listed
        ("flower count (Cowpea flower (classifier))" reads as "flower count
        (Flower detector + classifier)"). Stored in each of the model's traits'
        trait_info.model_label; the trait names, their records and CSV columns
        keep the stored name. An empty label goes back to the stored one."""
        from sqlalchemy import text
        from gemini.db.core.base import db_engine
        from gemini.rest_api.controllers.trait_check import split_model
        try:
            model = data.model.strip()
            label = (data.label or "").strip()
            with db_engine.get_session() as session:
                rows = session.execute(text("SELECT id, trait_name FROM gemini.traits")).all()
                ids = [str(r[0]) for r in rows if (split_model(r[1] or "") or ("", None))[1] == model]
                if not ids:
                    return Response(content=RESTAPIError(
                        error="no_such_model",
                        error_description=f"No trait was measured by a model named {model!r}."),
                        status_code=404)
                for i in ids:
                    if label and label != model:
                        session.execute(text(
                            "UPDATE gemini.traits SET trait_info = COALESCE(trait_info, '{}'::jsonb) || "
                            "jsonb_build_object('model_label', CAST(:v AS text)) WHERE id = CAST(:i AS uuid)"),
                            {"v": label, "i": i})
                    else:
                        session.execute(text(
                            "UPDATE gemini.traits SET trait_info = trait_info - 'model_label' "
                            "WHERE id = CAST(:i AS uuid)"), {"i": i})
            _STATUS_CACHE["value"] = None
            return Response(content={"model": model, "label": label or None, "traits": len(ids)}, status_code=200)
        except Exception as e:
            logger.exception("model_label failed")
            return Response(content=RESTAPIError(error=str(e), error_description="Failed to rename the model."),
                            status_code=500)

    @post(path="/trait_check/calibrated_copy", sync_to_thread=True)
    def calibrated_copy(self, data: "CalibratedCopyRequest") -> Response:
        """A new trait holding the calibration line applied to every record of
        the trait in scope; the trait itself is marked "calibrated". Only adds
        records: the original's are left as they are."""
        try:
            req = data.check.model_copy(update={"mode": "same"})
            # The route handler's own function (the decorated name is a handler object).
            res = type(self).trait_check.fn(self, req)
            out = res.content if isinstance(res.content, dict) else None
            if res.status_code != 200 or out is None:
                return res
            cal = out.get("calibration")
            if out.get("status") != "ok" or not cal:
                return Response(content=RESTAPIError(
                    error="no_calibration",
                    error_description="Too few plots pair with the field measurement to fit a calibration."),
                    status_code=400)
            fit = None
            if data.fit and data.fit != "one_line":
                from gemini.rest_api.controllers.trait_check import fit_coefficients
                choice = next((f for f in (out.get("fit_choices") or {}).get("fits", []) if f["key"] == data.fit), None)
                if choice is None or not choice.get("allowed"):
                    return Response(content=RESTAPIError(
                        error="fit_not_allowed",
                        error_description=(choice or {}).get("reason") or "That fit is not available for this comparison."),
                        status_code=400)
                pairs = pd.DataFrame(out.get("pairs") or [])
                coef = fit_coefficients(pairs, data.fit) or {}
                fit = {"key": data.fit, "scores": choice.get("scores"), **coef}
                sc = choice.get("scores") or {}
                r2 = sc.get("other_plots") if data.fit == "per_genotype" else sc.get("new_genotypes")
            else:
                held = cal.get("held_out") or {}
                r2 = held.get("r2")
            if not data.force and (r2 is None or r2 < MIN_CALIBRATION_R2):
                return Response(content=RESTAPIError(
                    error="poor_calibration",
                    error_description=(
                        "The calibration line predicts the field values poorly on the plots and dates it was not fitted on"
                        + (f" (held-out R² {r2:.2f})" if r2 is not None else "")
                        + ": a calibrated copy would look like field values without being them. "
                          "Check that the reference measures the same thing.")),
                    status_code=400)
            ref = out.get("reference") or {}
            ref_name = str(ref.get("trait") or ref.get("column") or "field data")
            return Response(content=_save_calibrated_copy(req, data.name, cal, ref, ref_name, out, fit), status_code=200)
        except _Conflict as e:
            return Response(content=RESTAPIError(error="exists", error_description=str(e)), status_code=409)
        except Exception as e:
            logger.exception("calibrated_copy failed")
            return Response(content=RESTAPIError(error=str(e), error_description="Failed to save the calibrated copy."),
                            status_code=500)

    @post(path="/trait_check/status", sync_to_thread=True)
    def trait_check_status(self, data: "TraitCheckStatus") -> Response:
        """Save a trait's field-check state in traits.trait_info.field_check
        (the traits table, never the records)."""
        import json

        try:
            value = {
                "status": data.status,
                "summary": data.summary or {},
                "at": datetime.now().isoformat(timespec="seconds"),
            }
            with db_engine.get_session() as session:
                n = session.execute(
                    text(
                        "UPDATE gemini.traits SET trait_info = "
                        "COALESCE(trait_info, '{}'::jsonb) || "
                        "jsonb_build_object('field_check', CAST(:v AS jsonb)) "
                        "WHERE trait_name = :name"
                    ),
                    {"v": json.dumps(value), "name": data.trait_name},
                ).rowcount
                session.commit()
            if not n:
                return Response(
                    content=RESTAPIError(
                        error="not_found",
                        error_description=f"No trait named {data.trait_name}.",
                    ),
                    status_code=404,
                )
            _STATUS_CACHE["value"] = None
            return Response(content={"trait_name": data.trait_name, **value}, status_code=200)
        except Exception as e:
            logger.exception("trait_check_status failed")
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="Failed to save the trait's check.",
                ),
                status_code=500,
            )


class TraitCheckRequest(RESTAPIBase):
    """An image trait (by name, in a scope) against one column of a
    reference dataset. ``mode``: "same" quantity (error, scale and a
    calibration) or "related" (correlations only)."""

    trait_name: str
    # The reference: a column of a reference dataset, or another trait in
    # the app (field data uploaded as trait records) named by reference_trait.
    reference_dataset_id: Optional[str] = None
    # The same column of several reference datasets (one sheet per date),
    # pooled: needed for a line per date and the per-date table.
    reference_dataset_ids: Optional[List[str]] = None
    reference_column: Optional[str] = None
    reference_trait: Optional[str] = None
    mode: Literal["same", "related"] = "related"
    # "annotated": objects marked in the images (only what is visible);
    # "field": measured in the field. Decides which fits are offered.
    reference_kind: Optional[Literal["annotated", "field"]] = None
    # Flight dates left out of the comparison and the fit (recorded with a copy).
    excluded_dates: Optional[List[str]] = None
    experiment_names: Optional[List[str]] = None
    season_names: Optional[List[str]] = None
    site_names: Optional[List[str]] = None
    populations: Optional[List[str]] = None
    # A dated reference pairs with the nearest flight within this many days.
    max_days: int = 3
    # The column holds one value per plot for the season (yield, days to
    # flowering): ignore the sheet's date and pair it with every flight.
    season_value: bool = False


class TraitCheckStatus(RESTAPIBase):
    """A trait's field-check state: "checked" (compared with field data),
    "calibrated" (a calibrated copy exists), or "acknowledged" (used
    without field data, knowingly)."""

    trait_name: str
    status: Literal["checked", "calibrated", "acknowledged"]
    summary: Optional[dict] = None


class CalibratedCopyRequest(RESTAPIBase):
    """Save a calibrated copy: the field check run again in "same" mode, and
    its calibration line applied to every record of the trait in scope, as a
    new trait (``name``, or "<trait> · calibrated to <reference>")."""

    check: TraitCheckRequest
    name: Optional[str] = None
    # Which fit to apply (trait_check.FIT_KEYS); default one line.
    fit: Optional[Literal["one_line", "ratio", "per_date", "per_genotype"]] = None
    # Save even when the line predicts poorly on what it was not fitted on.
    force: bool = False


class ModelLabelRequest(RESTAPIBase):
    """Rename a model for display: ``model`` is the name in its traits'
    parentheses, ``label`` the readable name (empty to undo)."""

    model: str
    label: Optional[str] = None
