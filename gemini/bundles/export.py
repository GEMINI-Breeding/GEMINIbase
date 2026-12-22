"""Gather part of an experiment from the database into a Bundle (reads only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import pandas as pd
from sqlalchemy import text

from gemini.bundles.format import RECORD_COLUMNS, Bundle
from gemini.db.core.base import db_engine


@dataclass
class Scope:
    experiment: str
    seasons: list[str] = field(default_factory=list)      # empty: all
    sites: list[str] = field(default_factory=list)
    populations: list[str] = field(default_factory=list)
    traits: list[str] = field(default_factory=list)
    date_from: Optional[date] = None
    date_to: Optional[date] = None

    def as_dict(self) -> dict:
        return {k: (str(v) if isinstance(v, date) else v) for k, v in self.__dict__.items() if v}


def _rows(session, sql: str, **params) -> list[dict]:
    return [dict(r._mapping) for r in session.execute(text(sql), params)]


def _iso(v) -> Optional[str]:
    return v.isoformat() if hasattr(v, "isoformat") else (None if v is None else str(v))


def gather(scope: Scope) -> Bundle:
    with db_engine.get_session() as s:
        exp = _rows(s, "SELECT id, experiment_name, experiment_info, experiment_start_date, experiment_end_date "
                       "FROM gemini.experiments WHERE experiment_name = :n", n=scope.experiment)
        if not exp:
            raise LookupError(f"no experiment named {scope.experiment!r}")
        e = exp[0]
        eid = e["id"]
        seasons = _rows(s, "SELECT season_name, season_info, season_start_date, season_end_date "
                           "FROM gemini.seasons WHERE experiment_id = :e ORDER BY season_name", e=eid)
        sites = _rows(s, "SELECT s.site_name, s.site_city, s.site_state, s.site_country, s.site_info "
                         "FROM gemini.sites s JOIN gemini.experiment_sites es ON es.site_id = s.id "
                         "WHERE es.experiment_id = :e ORDER BY s.site_name", e=eid)
        pops = _rows(s, "SELECT p.id, p.population_name, p.population_type, p.species, p.population_info "
                        "FROM gemini.populations p JOIN gemini.experiment_populations ep ON ep.population_id = p.id "
                        "WHERE ep.experiment_id = :e ORDER BY p.population_name", e=eid)
        if scope.seasons:
            seasons = [x for x in seasons if x["season_name"] in scope.seasons]
        if scope.sites:
            sites = [x for x in sites if x["site_name"] in scope.sites]
        if scope.populations:
            pops = [x for x in pops if x["population_name"] in scope.populations]
        season_names = [x["season_name"] for x in seasons]
        site_names = [x["site_name"] for x in sites]
        pop_names = [x["population_name"] for x in pops]

        plots = _rows(s, """
            SELECT se.season_name, si.site_name, po.population_name, a.accession_name,
                   p.plot_number, p.plot_row_number, p.plot_column_number, p.plot_info, p.plot_geometry_info
            FROM gemini.plots p
            JOIN gemini.seasons se ON se.id = p.season_id
            JOIN gemini.sites si ON si.id = p.site_id
            LEFT JOIN gemini.populations po ON po.id = p.population_id
            LEFT JOIN gemini.accessions a ON a.id = p.accession_id
            WHERE p.experiment_id = :e AND se.season_name = ANY(:se) AND si.site_name = ANY(:si)
            ORDER BY se.season_name, si.site_name, p.plot_row_number, p.plot_column_number""",
                      e=eid, se=season_names, si=site_names)
        if scope.populations:
            plots = [p for p in plots if p["population_name"] in pop_names]

        where = ["experiment_id = :e", "season_name = ANY(:se)", "site_name = ANY(:si)"]
        params: dict = {"e": eid, "se": season_names, "si": site_names}
        if scope.populations:
            where.append("population_name = ANY(:po)")
            params["po"] = pop_names
        if scope.traits:
            where.append("trait_name = ANY(:tr)")
            params["tr"] = scope.traits
        if scope.date_from:
            where.append("collection_date >= :d0")
            params["d0"] = scope.date_from
        if scope.date_to:
            where.append("collection_date <= :d1")
            params["d1"] = scope.date_to
        records = pd.DataFrame(_rows(s, f"""
            SELECT trait_name, season_name, site_name, population_name, collection_date, timestamp,
                   plot_number, plot_row_number, plot_column_number, accession_name, trait_value,
                   dataset_name, record_info
            FROM gemini.trait_records WHERE {' AND '.join(where)}
            ORDER BY trait_name, collection_date, plot_number""", **params), columns=RECORD_COLUMNS)

        trait_names = sorted(set(records["trait_name"])) if len(records) else []
        if scope.traits:
            trait_names = sorted(set(trait_names) | set(scope.traits))
        traits = _rows(s, "SELECT t.trait_name, t.trait_units, t.trait_level_id, t.trait_metrics, t.trait_info "
                          "FROM gemini.traits t JOIN gemini.experiment_traits et ON et.trait_id = t.id "
                          "WHERE et.experiment_id = :e AND t.trait_name = ANY(:t) ORDER BY t.trait_name",
                       e=eid, t=trait_names)

        acc_names = sorted({p["accession_name"] for p in plots if p["accession_name"]}
                           | set(records["accession_name"].dropna()))
        accessions = _rows(s, """
            SELECT a.accession_name, l.line_name, a.species, a.accession_info,
                   COALESCE(array_agg(DISTINCT po.population_name) FILTER (WHERE po.id IS NOT NULL), '{}') AS populations
            FROM gemini.accessions a
            LEFT JOIN gemini.lines l ON l.id = a.line_id
            LEFT JOIN gemini.population_accessions pa ON pa.accession_id = a.id
            LEFT JOIN gemini.populations po ON po.id = pa.population_id AND po.population_name = ANY(:po)
            WHERE a.accession_name = ANY(:a)
            GROUP BY a.accession_name, l.line_name, a.species, a.accession_info
            ORDER BY a.accession_name""", a=acc_names, po=pop_names)

        ref_where = ["experiment = :n"]
        ref_params: dict = {"n": scope.experiment}
        if scope.sites:
            ref_where.append("(location IS NULL OR location = ANY(:si))")
            ref_params["si"] = site_names
        if scope.populations:
            ref_where.append("(population IS NULL OR population = ANY(:po))")
            ref_params["po"] = pop_names
        refs = _rows(s, f"SELECT id, name, experiment, location, population, dataset_date, trait_columns, dataset_info "
                        f"FROM gemini.reference_datasets WHERE {' AND '.join(ref_where)} ORDER BY name, created_at",
                     **ref_params)
        for r in refs:
            r["plots"] = _rows(s, "SELECT plot_id, plot_column AS col, plot_row AS row, accession, traits "
                                  "FROM gemini.reference_plots WHERE dataset_id = :d ORDER BY plot_id, plot_row, plot_column",
                               d=r.pop("id"))
            r["dataset_date"] = _iso(r["dataset_date"])
            # Where the original file lived on the other install means nothing here.
            r["dataset_info"] = {k: v for k, v in (r.get("dataset_info") or {}).items() if k != "original_object"}

    for p in pops:
        p.pop("id", None)
    for x in seasons:
        x["season_start_date"], x["season_end_date"] = _iso(x["season_start_date"]), _iso(x["season_end_date"])
    if len(records):
        records["collection_date"] = records["collection_date"].map(_iso)
        records["timestamp"] = records["timestamp"].map(_iso)
        records["plot_number"] = records["plot_number"].map(lambda v: None if v is None else str(v))
    for p in plots:
        p["plot_number"] = None if p["plot_number"] is None else str(p["plot_number"])
    return Bundle(
        experiment={
            "experiment_name": e["experiment_name"],
            "experiment_info": e["experiment_info"] or {},
            "experiment_start_date": _iso(e["experiment_start_date"]),
            "experiment_end_date": _iso(e["experiment_end_date"]),
            "seasons": seasons, "sites": sites, "populations": pops,
            "accessions": [{**a, "populations": list(a["populations"] or [])} for a in accessions],
            "traits": traits,
        },
        plots=plots,
        records=records,
        references=refs,
    )


# --- files --------------------------------------------------------------

def select_files(storage, bucket: str, b: Bundle, scope: Scope, images: str, orthomosaics: bool) -> list[dict]:
    """The files in storage the bundle carries: for each season, site and
    population of ``b``, the flights in the date range. Each entry: object,
    member (its name in the bundle), kind and size."""
    from concurrent.futures import ThreadPoolExecutor

    from gemini.bundles.files import data_twins, is_date, kind, member_name, wanted

    if images == "none":
        return []
    exp = b.experiment
    pops = [p["population_name"] for p in exp.get("populations") or []]
    roots = [(s["season_name"], si["site_name"], p)
             for s in exp.get("seasons") or [] for si in exp.get("sites") or [] for p in pops]
    d0 = scope.date_from.isoformat() if scope.date_from else None
    d1 = scope.date_to.isoformat() if scope.date_to else None

    def under(root: tuple) -> list[dict]:
        season, site, pop = root
        base = f"Processed/{season}/{b.name}/{site}/{pop}/"
        folders, files = storage.list_folder(base, bucket_name=bucket)
        listings = [files]
        for f in folders:
            name = f[len(base):].rstrip("/")
            if is_date(name) and ((d0 and name < d0) or (d1 and name > d1)):
                continue
            listings.append(storage.list_files_with_metadata(bucket_name=bucket, prefix=f))
        out = []
        for listing in listings:
            for o in listing:
                rel = o["object_name"][len(base):]
                if wanted(rel, images, orthomosaics):
                    out.append({"object": o["object_name"], "size": int(o.get("size") or 0), "kind": kind(rel),
                                "member": member_name("Processed", season, site, pop, rel)})
        if images == "preview":
            twins = data_twins([f["object"] for f in out if f["kind"] == "plot"])
            out = [f for f in out if f["object"] not in twins]
        return out

    with ThreadPoolExecutor(8) as pool:
        found = [f for part in pool.map(under, roots) for f in part]
    order = {"plot": 0, "result": 1, "ortho": 2}
    return sorted(found, key=lambda f: (order[f["kind"]], f["member"]))


def file_members(storage, bucket: str, selected: list[dict], images: str, max_px: int, stats: dict, progress=None):
    """``(member, content)`` for each selected file, read eight at a time.
    Smaller copies when ``images`` is ``preview``; results' boxes scaled to
    match. Fills ``stats``; files that cannot be read or made smaller are
    left out and listed in its ``skipped``."""
    from concurrent.futures import ThreadPoolExecutor

    from gemini.bundles.files import scale_results, shrink

    scales: dict[str, float] = {}
    stats.update(shrunk=0, unchanged=0, skipped=[], results_scaled=0, bytes_read=0)

    def fetch(f: dict):
        try:
            resp = storage.download_file_stream(f["object"], bucket_name=bucket)
            try:
                raw = resp.read()
            finally:
                resp.close()
                resp.release_conn()
        except Exception as e:  # noqa: BLE001
            return f, None, f"could not be read ({e})"
        if images == "preview" and f["kind"] == "plot":
            s = shrink(f["object"], raw, max_px)
            if s.data is None:
                return f, None, "could not be made smaller", len(raw)
            return f, (s.data, s.scale), None, len(raw)
        return f, (raw, 1.0), None, len(raw)

    done = 0
    with ThreadPoolExecutor(8) as pool:
        for i in range(0, len(selected), 64):
            for res in pool.map(fetch, selected[i:i + 64]):
                f, got, err = res[0], res[1], res[2]
                done += 1
                if got is None:
                    stats["skipped"].append(f"{f['object']}: {err}")
                    continue
                stats["bytes_read"] += res[3]
                data, scale = got
                if f["kind"] == "plot" and images == "preview":
                    stats["shrunk" if scale != 1.0 else "unchanged"] += 1
                    if scale != 1.0:
                        scales[f["object"]] = scale
                elif f["kind"] == "result" and scales and f["object"].lower().endswith(".json"):
                    data, n = scale_results(data, scales)
                    stats["results_scaled"] += n
                yield f["member"], data
            if progress:
                progress("files", done, len(selected), bytes_read=stats["bytes_read"])
