"""Bring a Bundle into this install. It only adds: an experiment, season,
site, population, accession, trait, plot or reference sheet that is already
here (by name) is left as it is, and a batch of trait records is added only
when none of it is here, so importing the same bundle twice adds nothing.
Existing trait records are never changed."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import Optional

import pandas as pd
from sqlalchemy import text

from gemini.bundles.format import GROUP_KEY, Bundle, Existing, plan, plot_key, record_groups
from gemini.db.core.base import db_engine

logger = logging.getLogger(__name__)


def _day(v) -> Optional[date]:
    return date.fromisoformat(str(v)[:10]) if v else None


def localize_datasets(b: Bundle) -> Bundle:
    """Dataset names are unique across an install. A batch whose name here
    belongs to another experiment (a copy of the experiment, or two that
    happened to share a name) is brought in under the name with the
    experiment's added, the same way every time, so a re-import still finds it."""
    if b.records.empty:
        return b
    names = sorted({n for n in b.records["dataset_name"].fillna("") if n})
    with db_engine.get_session() as s:
        taken = {r[0] for r in s.execute(text("""
            SELECT d.dataset_name FROM gemini.datasets d
            WHERE d.dataset_name = ANY(:n) AND NOT EXISTS (
                SELECT 1 FROM gemini.experiment_datasets ed JOIN gemini.experiments e ON e.id = ed.experiment_id
                WHERE ed.dataset_id = d.id AND e.experiment_name = :e)"""), {"n": names, "e": b.name})}
    if not taken:
        return b
    recs = b.records.assign(dataset_name=b.records["dataset_name"].map(
        lambda n: f"{n} · {b.name}" if n in taken else n))
    return Bundle(experiment=b.experiment, plots=b.plots, records=recs, references=b.references, manifest=b.manifest,
                  files=b.files)


def _file_prefixes(b: Bundle) -> list[str]:
    from gemini.bundles.files import destination
    return sorted({"/".join(destination(f["name"], b.name).split("/")[:5]) + "/" for f in b.files})


def existing_files(b: Bundle, storage, bucket: str) -> set:
    """The bundle's files that this install's storage holds already."""
    have: set = set()
    for prefix in _file_prefixes(b):
        have |= {o["object_name"] for o in storage.list_files_with_metadata(bucket_name=bucket, prefix=prefix)}
    return have


def existing(b: Bundle, storage=None, bucket: Optional[str] = None) -> Existing:
    have = Existing()
    if b.files and storage is not None:
        have.files = existing_files(b, storage, bucket)
    with db_engine.get_session() as s:
        row = s.execute(text("SELECT id FROM gemini.experiments WHERE experiment_name = :n"), {"n": b.name}).first()
        names = lambda sql, **p: {r[0] for r in s.execute(text(sql), p)}  # noqa: E731
        have.accessions = names("SELECT accession_name FROM gemini.accessions WHERE accession_name = ANY(:a)",
                                a=[a["accession_name"] for a in b.experiment.get("accessions") or []])
        if row is None:
            return have
        e = row[0]
        have.experiment = True
        have.seasons = names("SELECT season_name FROM gemini.seasons WHERE experiment_id = :e", e=e)
        have.sites = names("SELECT s.site_name FROM gemini.sites s JOIN gemini.experiment_sites es "
                           "ON es.site_id = s.id WHERE es.experiment_id = :e", e=e)
        have.populations = names("SELECT p.population_name FROM gemini.populations p JOIN gemini.experiment_populations ep "
                                 "ON ep.population_id = p.id WHERE ep.experiment_id = :e", e=e)
        have.traits = names("SELECT t.trait_name FROM gemini.traits t JOIN gemini.experiment_traits et "
                            "ON et.trait_id = t.id WHERE et.experiment_id = :e", e=e)
        have.plots = {plot_key(dict(r._mapping)) for r in s.execute(text(
            "SELECT se.season_name, si.site_name, p.plot_number, p.plot_row_number, p.plot_column_number "
            "FROM gemini.plots p JOIN gemini.seasons se ON se.id = p.season_id JOIN gemini.sites si ON si.id = p.site_id "
            "WHERE p.experiment_id = :e"), {"e": e})}
        have.record_groups = {
            (r[0], r[1], r[2], r[3].isoformat() if r[3] else None, r[4] or "")
            for r in s.execute(text(
                "SELECT DISTINCT trait_name, season_name, site_name, collection_date, dataset_name "
                "FROM gemini.trait_records WHERE experiment_id = :e"), {"e": e})}
        have.references = names("SELECT name FROM gemini.reference_datasets WHERE experiment = :n", n=b.name)
    return have


def import_bundle(b: Bundle) -> dict:
    """Add what the destination lacks; returns the plan it followed and what was added."""
    from gemini.api.accession import Accession
    from gemini.api.enums import GEMINITraitLevel
    from gemini.api.experiment import Experiment
    from gemini.api.line import Line
    from gemini.api.plot import Plot
    from gemini.api.reference_data import ReferenceDataset
    from gemini.api.trait import Trait

    b = localize_datasets(b)
    have = existing(b)
    todo = plan(b, have)
    exp = b.experiment
    added = {k: 0 for k in ("seasons", "sites", "populations", "accessions", "traits", "plots", "records", "references")}
    problems: list[str] = []

    experiment = Experiment.create(
        experiment_name=b.name, experiment_info=exp.get("experiment_info") or {},
        experiment_start_date=_day(exp.get("experiment_start_date")) or date.today(),
        experiment_end_date=_day(exp.get("experiment_end_date")) or date.today())
    if experiment is None:
        raise RuntimeError(f"could not create the experiment {b.name!r}")

    for x in exp.get("seasons") or []:
        if x["season_name"] in have.seasons:
            continue
        experiment.create_new_season(season_name=x["season_name"], season_info=x.get("season_info") or {},
                                     season_start_date=_day(x.get("season_start_date")) or date.today(),
                                     season_end_date=_day(x.get("season_end_date")) or date.today())
        added["seasons"] += 1
    for x in exp.get("sites") or []:
        if x["site_name"] in have.sites:
            continue
        experiment.create_new_site(site_name=x["site_name"], site_city=x.get("site_city"), site_state=x.get("site_state"),
                                   site_country=x.get("site_country"), site_info=x.get("site_info") or {})
        added["sites"] += 1
    for x in exp.get("populations") or []:
        if x["population_name"] in have.populations:
            continue
        experiment.create_new_population(population_name=x["population_name"], population_type=x.get("population_type"),
                                         species=x.get("species"), population_info=x.get("population_info") or {})
        added["populations"] += 1

    for a in exp.get("accessions") or []:
        acc = Accession.get(accession_name=a["accession_name"])
        if acc is None:
            if a.get("line_name") and Line.get(line_name=a["line_name"]) is None:
                Line.create(line_name=a["line_name"], species=a.get("species"))
            acc = Accession.create(accession_name=a["accession_name"], line_name=a.get("line_name"),
                                   species=a.get("species"), accession_info=a.get("accession_info") or {})
            added["accessions"] += 1
        if acc is None:
            problems.append(f"accession {a['accession_name']} could not be created")
            continue
        for pop in a.get("populations") or []:
            acc.associate_population(pop)

    for t in exp.get("traits") or []:
        if t["trait_name"] in have.traits:
            # Bring a saved field check along when this install has none for the trait.
            fc = (t.get("trait_info") or {}).get("field_check")
            if fc:
                with db_engine.get_session() as s:
                    s.execute(text(
                        "UPDATE gemini.traits SET trait_info = COALESCE(trait_info, '{}'::jsonb) || "
                        "jsonb_build_object('field_check', CAST(:v AS jsonb)) "
                        "WHERE trait_name = :n AND NOT (COALESCE(trait_info, '{}'::jsonb) ? 'field_check')"),
                        {"v": json.dumps(fc), "n": t["trait_name"]})
            continue
        try:
            level = GEMINITraitLevel(int(t.get("trait_level_id") or 0))
        except ValueError:
            level = GEMINITraitLevel.Default
        experiment.create_new_trait(trait_name=t["trait_name"], trait_units=t.get("trait_units"),
                                    trait_metrics=t.get("trait_metrics") or {}, trait_level=level,
                                    trait_info=t.get("trait_info") or {})
        added["traits"] += 1

    new_plots = [p for p in b.plots if plot_key(p) not in have.plots]
    for i in range(0, len(new_plots), 2000):
        chunk = [{
            "plot_number": p["plot_number"], "plot_row_number": p.get("plot_row_number"),
            "plot_column_number": p.get("plot_column_number"), "plot_info": p.get("plot_info") or {},
            "plot_geometry_info": p.get("plot_geometry_info") or {}, "experiment_name": b.name,
            "season_name": p["season_name"], "site_name": p["site_name"],
            "accession_name": p.get("accession_name"), "population_name": p.get("population_name"),
        } for p in new_plots[i:i + 2000]]
        ok, submitted, _skipped = Plot.create_bulk(chunk)
        if not ok:
            problems.append(f"plots {i + 1}–{i + len(chunk)} could not be created")
        added["plots"] += submitted

    if len(b.records):
        recs = b.records.assign(dataset_name=b.records["dataset_name"].fillna(""))
        groups = record_groups(recs)
        traits: dict[str, Optional[Trait]] = {}
        for _, g in groups.iterrows():
            key = tuple(g[k] for k in GROUP_KEY)
            if key in have.record_groups:
                continue
            trait_name, season, site, day, dataset = key
            if trait_name not in traits:
                traits[trait_name] = Trait.get(trait_name=trait_name, experiment_name=b.name)
            trait = traits[trait_name]
            if trait is None:
                problems.append(f"trait {trait_name} is missing; its records were not added")
                continue
            rows = recs[(recs["trait_name"] == trait_name) & (recs["season_name"] == season)
                        & (recs["site_name"] == site) & (recs["collection_date"] == day)
                        & (recs["dataset_name"] == dataset)]
            # A batch is one population at a time (the insert takes one).
            pops = rows["population_name"].fillna("").map(lambda v: v or "\0")
            for pop, part in rows.groupby(pops):
                ok, ids = trait.insert_records(
                    timestamps=[datetime.fromisoformat(str(t)) for t in part["timestamp"]],
                    collection_date=_day(day),
                    trait_values=[float(v) for v in part["trait_value"]],
                    dataset_name=dataset or None,
                    experiment_name=b.name, season_name=season, site_name=site,
                    plot_numbers=[None if v in ("", None) else str(v) for v in part["plot_number"]],
                    plot_row_numbers=[None if pd.isna(v) else int(v) for v in part["plot_row_number"]],
                    plot_column_numbers=[None if pd.isna(v) else int(v) for v in part["plot_column_number"]],
                    accession_names=[v or None for v in part["accession_name"]],
                    population_name=None if pop == "\0" else pop,
                    record_info=[json.loads(v) if v else {} for v in part["record_info"]],
                )
                if ok:
                    added["records"] += len(ids)
                else:
                    problems.append(f"{len(part)} records of {trait_name} on {day} could not be added")

    for r in b.references:
        if r["name"] in have.references:
            continue
        ds = ReferenceDataset.create(name=r["name"], experiment=r.get("experiment"), location=r.get("location"),
                                     population=r.get("population"), dataset_date=_day(r.get("dataset_date")),
                                     trait_columns=r.get("trait_columns") or [],
                                     dataset_info={**(r.get("dataset_info") or {}), "imported_from_bundle": True})
        if ds is None:
            problems.append(f"reference sheet {r['name']} could not be created")
            continue
        ds.insert_plots(r.get("plots") or [])
        added["references"] += 1

    return {"plan": todo, "added": added, "problems": problems}


def import_files(b: Bundle, zfh, storage, bucket: str, bundle_object: str, progress=None) -> dict:
    """Put the bundle's files in storage under the experiment's name here,
    each checked against its checksum; files already here are left as they
    are. Smaller copies get a note beside them saying what they are."""
    import hashlib
    import io
    import zipfile
    from concurrent.futures import ThreadPoolExecutor

    from gemini.bundles.files import PREVIEW_MARKER, destination, marker, rewrite_paths

    source = b.manifest.get("experiment") or b.name
    seasons = [x["season_name"] for x in b.experiment.get("seasons") or []]
    info = b.manifest.get("images") or {}
    preview = info.get("size") == "preview"
    have = existing_files(b, storage, bucket)
    todo = [f for f in b.files if destination(f["name"], b.name) not in have]
    out = {"added": 0, "already": len(b.files) - len(todo), "bytes": 0, "problems": []}
    sensor_dirs: set = set()

    def put(item):
        dest, data = item
        storage.upload_file(dest, data_stream=io.BytesIO(data), bucket_name=bucket)
        return len(data)

    with zipfile.ZipFile(zfh) as z, ThreadPoolExecutor(8) as pool:
        for i in range(0, len(todo), 64):
            batch = []
            for f in todo[i:i + 64]:
                data = z.read(f["name"])
                if hashlib.sha256(data).hexdigest() != f.get("sha256"):
                    out["problems"].append(f"{f['name']} does not match its checksum; not added")
                    continue
                dest = destination(f["name"], b.name)
                batch.append((dest, rewrite_paths(dest, data, seasons, source, b.name)))
                parts = dest.split("/")
                if preview and ("PlotFrames" in parts or "PlotImages" in parts):
                    sensor_dirs.add("/".join(parts[:8]) + "/")
            for n in pool.map(put, batch):
                out["added"] += 1
                out["bytes"] += n
            if progress:
                progress("files", i + len(todo[i:i + 64]), len(todo), bytes=out["bytes"])
    for d in sorted(sensor_dirs):
        storage.upload_file(d + PREVIEW_MARKER, data_stream=io.BytesIO(
            marker(bundle_object, int(info.get("max_px") or 0), b.manifest.get("created_at"))),
            content_type="application/json", bucket_name=bucket)
    out["preview_folders"] = len(sensor_dirs)
    return out
