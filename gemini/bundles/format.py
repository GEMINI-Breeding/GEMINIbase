"""Reading, writing and planning bundles, with no database."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import IO, Any, Iterable, Optional

import pandas as pd

FORMAT = "gemi-bundle"
VERSION = 2          # what this app reads; a bundle without files is still written as 1
LEVELS = ("tables", "images")

# One row per trait record. Names, not ids: ids differ between installs.
RECORD_COLUMNS = [
    "trait_name", "season_name", "site_name", "population_name", "collection_date", "timestamp",
    "plot_number", "plot_row_number", "plot_column_number", "accession_name", "trait_value",
    "dataset_name", "record_info",
]
# A batch of records arrives together (one dataset, one day): an import adds a
# batch only when the destination has none of it, so importing twice adds nothing.
GROUP_KEY = ["trait_name", "season_name", "site_name", "collection_date", "dataset_name"]


class BundleError(ValueError):
    """The file is not a bundle this version can read, or it is damaged."""


@dataclass
class Bundle:
    experiment: dict
    plots: list[dict] = field(default_factory=list)
    records: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=RECORD_COLUMNS))
    references: list[dict] = field(default_factory=list)
    manifest: dict = field(default_factory=dict)
    # The files it carries (files/…): name, bytes, sha256. Read on import, one at a time.
    files: list[dict] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.experiment["experiment_name"]


def _json(obj: Any) -> bytes:
    return json.dumps(obj, indent=1, default=str, ensure_ascii=False).encode()


def write_bundle(fh: IO[bytes], b: Bundle, scope: Optional[dict] = None, source: Optional[dict] = None,
                 files: Optional[Iterable[tuple[str, bytes]]] = None, images: Optional[dict] = None) -> dict:
    """Write ``b`` as a zip to ``fh``; returns the manifest. ``files`` yields
    ``(files/…, content)`` pairs, written as they come (``fh`` need not be
    seekable), and ``images`` says how they were made (size, max_px, counts)."""
    records = b.records.reindex(columns=RECORD_COLUMNS)
    if "record_info" in records:
        records = records.assign(record_info=records["record_info"].map(
            lambda v: v if isinstance(v, str) else json.dumps(v or {}, default=str)))
    members: dict[str, bytes] = {
        "experiment.json": _json(b.experiment),
        "plots.jsonl": "".join(json.dumps(p, default=str, ensure_ascii=False) + "\n" for p in b.plots).encode(),
        "records.csv": records.to_csv(index=False).encode(),
    }
    for i, ref in enumerate(b.references, 1):
        members[f"reference/{i:03d}.json"] = _json(ref)
    manifest = {
        "format": FORMAT,
        "version": 1,
        "level": "tables",
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source or {},
        "experiment": b.name,
        "scope": scope or {},
        "counts": {
            "seasons": len(b.experiment.get("seasons") or []),
            "sites": len(b.experiment.get("sites") or []),
            "populations": len(b.experiment.get("populations") or []),
            "accessions": len(b.experiment.get("accessions") or []),
            "traits": len(b.experiment.get("traits") or []),
            "plots": len(b.plots),
            "records": int(len(records)),
            "references": len(b.references),
        },
        "files": {name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                  for name, data in members.items()},
    }
    with zipfile.ZipFile(fh, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
        if files is not None:
            from gemini.bundles.files import compress_type
            n = 0
            total = 0
            for name, data in files:
                if not name.startswith("files/") or name in manifest["files"]:
                    raise ValueError(f"not a file member: {name}")
                z.writestr(name, data, compress_type=compress_type(name))
                manifest["files"][name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                n += 1
                total += len(data)
            manifest.update(version=VERSION, level="images", images={**(images or {}), "files": n, "bytes": total})
            manifest["counts"]["files"] = n
        # Last, so it can list what was streamed in before it.
        z.writestr("manifest.json", _json(manifest))
    return manifest


def read_bundle(fh: IO[bytes]) -> Bundle:
    """Read and check a bundle (format, version, every file's checksum)."""
    try:
        z = zipfile.ZipFile(fh)
    except zipfile.BadZipFile as e:
        raise BundleError(f"not a bundle (not a zip file): {e}") from e
    with z:
        names = set(z.namelist())
        if "manifest.json" not in names:
            raise BundleError("not a bundle: it has no manifest.json")
        manifest = json.loads(z.read("manifest.json"))
        if manifest.get("format") != FORMAT:
            raise BundleError(f"not a bundle (format {manifest.get('format')!r})")
        if int(manifest.get("version", 0)) > VERSION:
            raise BundleError(f"made by a newer app (bundle version {manifest.get('version')}); update this app to read it")
        data: dict[str, bytes] = {}
        files: list[dict] = []
        for name, meta in (manifest.get("files") or {}).items():
            if name not in names:
                raise BundleError(f"damaged bundle: {name} is missing")
            if name.startswith("files/"):
                files.append({"name": name, **meta})  # checked as it is imported
                continue
            raw = z.read(name)
            if hashlib.sha256(raw).hexdigest() != meta.get("sha256"):
                raise BundleError(f"damaged bundle: {name} does not match its checksum")
            data[name] = raw
    for need in ("experiment.json", "plots.jsonl", "records.csv"):
        if need not in data:
            raise BundleError(f"damaged bundle: {need} is not listed")
    # Names stay text: a season called 2026 must not come back as a number.
    text_cols = [c for c in RECORD_COLUMNS if c not in ("trait_value", "plot_row_number", "plot_column_number")]
    records = pd.read_csv(io.BytesIO(data["records.csv"]), dtype={
        **{c: str for c in text_cols}, "plot_row_number": "Int64", "plot_column_number": "Int64",
    }, keep_default_na=False, na_values={"trait_value": [""], "plot_row_number": [""], "plot_column_number": [""]})
    missing = [c for c in RECORD_COLUMNS if c not in records.columns]
    if missing:
        raise BundleError(f"damaged bundle: records.csv lacks {', '.join(missing)}")
    return Bundle(
        experiment=json.loads(data["experiment.json"]),
        plots=[json.loads(line) for line in data["plots.jsonl"].decode().splitlines() if line.strip()],
        records=records,
        references=[json.loads(data[n]) for n in sorted(n for n in data if n.startswith("reference/"))],
        manifest=manifest,
        files=files,
    )


def renamed(b: Bundle, new_name: str) -> Bundle:
    """The bundle as a copy under another experiment name (import as a copy)."""
    exp = {**b.experiment, "experiment_name": new_name}
    refs = [{**r, "experiment": new_name} if r.get("experiment") == b.name else r for r in b.references]
    return Bundle(experiment=exp, plots=b.plots, records=b.records, references=refs, manifest=b.manifest,
                  files=b.files)


def plot_key(p: dict) -> tuple:
    return (p.get("season_name"), p.get("site_name"), str(p.get("plot_number")),
            _int(p.get("plot_row_number")), _int(p.get("plot_column_number")))


def _int(v: Any) -> Optional[int]:
    try:
        return None if v is None or v == "" or pd.isna(v) else int(v)
    except (TypeError, ValueError):
        return None


def record_groups(records: pd.DataFrame) -> pd.DataFrame:
    """The record batches: GROUP_KEY with how many records each holds."""
    if records.empty:
        return pd.DataFrame(columns=GROUP_KEY + ["n"])
    keyed = records.assign(dataset_name=records["dataset_name"].fillna(""))
    return keyed.groupby(GROUP_KEY, dropna=False).size().reset_index(name="n")


@dataclass
class Existing:
    """What the destination already has, by name."""
    experiment: bool = False
    seasons: set = field(default_factory=set)
    sites: set = field(default_factory=set)
    populations: set = field(default_factory=set)
    accessions: set = field(default_factory=set)
    traits: set = field(default_factory=set)
    plots: set = field(default_factory=set)         # plot_key tuples
    record_groups: set = field(default_factory=set)  # GROUP_KEY tuples
    references: set = field(default_factory=set)     # reference names in this experiment
    files: set = field(default_factory=set)          # storage paths of the bundle's files already here


def plan(b: Bundle, have: Existing) -> dict:
    """What an import would add and what it would leave as it is."""
    exp = b.experiment

    def split(items: list, key: str, present: set) -> dict:
        names = [i[key] for i in items or []]
        new = [n for n in names if n not in present]
        return {"new": len(new), "already": len(names) - len(new), "new_names": new[:20]}

    groups = record_groups(b.records)
    present = groups.apply(lambda r: tuple(r[k] for k in GROUP_KEY) in have.record_groups, axis=1) \
        if len(groups) else pd.Series(dtype=bool)
    new_groups = groups[~present] if len(groups) else groups
    plots_new = sum(1 for p in b.plots if plot_key(p) not in have.plots)
    refs_new = [r["name"] for r in b.references if r["name"] not in have.references]
    out = {
        "experiment": {"name": b.name, "exists": have.experiment},
        "seasons": split(exp.get("seasons"), "season_name", have.seasons),
        "sites": split(exp.get("sites"), "site_name", have.sites),
        "populations": split(exp.get("populations"), "population_name", have.populations),
        "accessions": split(exp.get("accessions"), "accession_name", have.accessions),
        "traits": split(exp.get("traits"), "trait_name", have.traits),
        "plots": {"new": plots_new, "already": len(b.plots) - plots_new},
        "records": {
            "new": int(new_groups["n"].sum()) if len(new_groups) else 0,
            "already": int(groups["n"].sum() - (new_groups["n"].sum() if len(new_groups) else 0)) if len(groups) else 0,
            "batches_new": int(len(new_groups)),
            "batches_already": int(len(groups) - len(new_groups)),
        },
        "references": {"new": len(refs_new), "already": len(b.references) - len(refs_new), "new_names": refs_new[:20]},
    }
    keys = ["seasons", "sites", "populations", "accessions", "traits", "plots", "records", "references"]
    if b.files:
        from gemini.bundles.files import destination
        new = [f for f in b.files if destination(f["name"], b.name) not in have.files]
        out["files"] = {"new": len(new), "already": len(b.files) - len(new),
                        "bytes_new": int(sum(f.get("bytes") or 0 for f in new))}
        out["images"] = {k: v for k, v in (b.manifest.get("images") or {}).items() if k in ("size", "max_px")}
        keys.append("files")
    out["nothing_new"] = not any(out[k]["new"] for k in keys) and have.experiment
    return out
