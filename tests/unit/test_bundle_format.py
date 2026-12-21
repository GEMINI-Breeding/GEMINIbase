"""Project bundles: writing, reading, checking and planning (no database)."""

import io
import json
import zipfile

import pandas as pd
import pytest

from gemini.bundles.format import (
    Bundle, BundleError, Existing, GROUP_KEY, plan, read_bundle, record_groups, renamed, write_bundle,
)


def _bundle() -> Bundle:
    exp = {
        "experiment_name": "Cowpea 2026", "experiment_info": {},
        "seasons": [{"season_name": "2026"}], "sites": [{"site_name": "Davis"}],
        "populations": [{"population_name": "Cowpea"}],
        "accessions": [{"accession_name": "G01", "populations": ["Cowpea"]},
                       {"accession_name": "G02", "populations": ["Cowpea"]}],
        "traits": [{"trait_name": "flower count", "trait_units": "count",
                    "trait_info": {"field_check": {"status": "checked"}}}],
    }
    plots = [{"season_name": "2026", "site_name": "Davis", "population_name": "Cowpea", "accession_name": f"G0{i}",
              "plot_number": str(i), "plot_row_number": 1, "plot_column_number": i,
              "plot_geometry_info": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}}
             for i in (1, 2)]
    rows = []
    for day in ("2026-08-03", "2026-08-10"):
        for i in (1, 2):
            rows.append({"trait_name": "flower count", "season_name": "2026", "site_name": "Davis",
                         "population_name": "Cowpea", "collection_date": day, "timestamp": f"{day}T12:00:00",
                         "plot_number": str(i), "plot_row_number": 1, "plot_column_number": i,
                         "accession_name": f"G0{i}", "trait_value": 3.5 * i, "dataset_name": f"flowers {day}",
                         "record_info": {"model": "detector"}})
    refs = [{"name": "hand counts", "experiment": "Cowpea 2026", "location": "Davis", "population": "Cowpea",
             "dataset_date": "2026-08-10", "trait_columns": ["hand count"],
             "plots": [{"plot_id": "1", "col": "1", "row": "1", "accession": "G01", "traits": {"hand count": 7}}]}]
    return Bundle(experiment=exp, plots=plots, records=pd.DataFrame(rows), references=refs)


def _round_trip(b: Bundle) -> Bundle:
    buf = io.BytesIO()
    write_bundle(buf, b, scope={"experiment": b.name})
    buf.seek(0)
    return read_bundle(buf)


def test_round_trip_keeps_every_table():
    back = _round_trip(_bundle())
    assert back.name == "Cowpea 2026"
    assert back.manifest["counts"] == {"seasons": 1, "sites": 1, "populations": 1, "accessions": 2, "traits": 1,
                                       "plots": 2, "records": 4, "references": 1}
    assert back.plots[0]["plot_geometry_info"]["type"] == "Polygon"
    assert back.experiment["traits"][0]["trait_info"]["field_check"]["status"] == "checked"
    assert sorted(back.records["trait_value"]) == [3.5, 3.5, 7.0, 7.0]
    assert json.loads(back.records["record_info"][0]) == {"model": "detector"}
    assert back.references[0]["plots"][0]["traits"] == {"hand count": 7}


def test_damaged_member_is_refused():
    buf = io.BytesIO()
    write_bundle(buf, _bundle())
    buf.seek(0)
    out = io.BytesIO()
    with zipfile.ZipFile(buf) as src, zipfile.ZipFile(out, "w") as dst:
        for name in src.namelist():
            data = src.read(name)
            dst.writestr(name, data.replace(b"3.5", b"9.5") if name == "records.csv" else data)
    out.seek(0)
    with pytest.raises(BundleError, match="checksum"):
        read_bundle(out)


def test_not_a_bundle_and_newer_version_are_refused():
    with pytest.raises(BundleError, match="not a zip"):
        read_bundle(io.BytesIO(b"hello"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"format": "gemi-bundle", "version": 99}))
    buf.seek(0)
    with pytest.raises(BundleError, match="newer app"):
        read_bundle(buf)


def test_plan_on_an_empty_install_adds_everything():
    p = plan(_round_trip(_bundle()), Existing())
    assert p["experiment"]["exists"] is False
    assert p["plots"]["new"] == 2 and p["records"]["new"] == 4 and p["records"]["batches_new"] == 2
    assert p["references"]["new"] == 1 and not p["nothing_new"]


def test_plan_again_after_import_adds_nothing():
    b = _round_trip(_bundle())
    groups = {tuple(r[k] for k in GROUP_KEY) for _, r in record_groups(b.records).iterrows()}
    have = Existing(experiment=True, seasons={"2026"}, sites={"Davis"}, populations={"Cowpea"},
                    accessions={"G01", "G02"}, traits={"flower count"},
                    plots={("2026", "Davis", "1", 1, 1), ("2026", "Davis", "2", 1, 2)},
                    record_groups=groups, references={"hand counts"})
    p = plan(b, have)
    assert p["nothing_new"]
    assert p["records"] == {"new": 0, "already": 4, "batches_new": 0, "batches_already": 2}


def test_plan_adds_only_the_missing_day():
    b = _round_trip(_bundle())
    have = Existing(experiment=True, traits={"flower count"},
                    record_groups={("flower count", "2026", "Davis", "2026-08-03", "flowers 2026-08-03")})
    p = plan(b, have)
    assert p["records"]["new"] == 2 and p["records"]["already"] == 2


def test_rename_moves_the_experiment_and_its_reference_sheets():
    b = renamed(_round_trip(_bundle()), "Cowpea 2026 (laptop)")
    assert b.name == "Cowpea 2026 (laptop)"
    assert b.references[0]["experiment"] == "Cowpea 2026 (laptop)"
