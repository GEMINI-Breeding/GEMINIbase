"""Project bundles: export part of an experiment, and bring one in.

POST /api/bundles/export  — pack a scope into a bundle in storage (Exports/…);
                            download it with /api/files/download/<bucket>/<object>
POST /api/bundles/upload  — store an uploaded bundle (Imports/…) and plan its import
POST /api/bundles/plan    — what importing a stored bundle would add
POST /api/bundles/import  — add it (only what is not here yet)
POST /api/bundles/estimate — how many files, and how large, an export with images would carry
GET  /api/bundles/jobs/<id> — an export or import with files runs as a job: how far it is

A bundle with images is written into storage as it is made and read back
from there in ranges, so no copy is kept on the API's local disk. Upload a
large one with the chunked uploader (/api/files/upload_chunk, to Imports/…),
then ask /plan for it.
"""

from __future__ import annotations

import io
import logging
import re
from datetime import date, datetime
from typing import Annotated, List, Literal, Optional

from litestar import Response
from litestar.controller import Controller
from litestar.datastructures import UploadFile
from litestar.enums import RequestEncodingType
from litestar.handlers import get, post
from litestar.params import Body
from pydantic import BaseModel, Field

from gemini.bundles.format import BundleError, read_bundle, renamed, write_bundle
from gemini.rest_api.controllers.files import minio_storage_config, minio_storage_provider
from gemini.rest_api.models import RESTAPIBase, RESTAPIError

logger = logging.getLogger(__name__)


class BundleExportRequest(BaseModel):
    experiment: str
    seasons: List[str] = []
    sites: List[str] = []
    populations: List[str] = []
    traits: List[str] = []
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    # Plot images and frames, the results on them, and (full size only) orthomosaics.
    images: Literal["none", "preview", "full"] = "none"
    max_px: int = Field(1024, ge=256, le=8192)
    orthomosaics: bool = False


class BundleRef(BaseModel):
    """A bundle in storage, and optionally a new name to bring it in as a copy."""
    object: str
    rename_to: Optional[str] = None


class BundleUpload(RESTAPIBase):
    file: UploadFile


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "experiment"


def _stamp() -> str:
    """Time of day and a few random letters: two exports in the same second
    must not write to the same file."""
    import uuid
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"


def _bucket() -> str:
    return minio_storage_config.bucket_name


def _open(ref: BundleRef):
    from gemini.bundles.store import open_bundle
    if not ref.object.startswith(("Exports/", "Imports/")) or ".." in ref.object:
        raise BundleError("a bundle is read from Exports/ or Imports/ in storage")
    return open_bundle(minio_storage_provider, ref.object, _bucket())


def _load(ref: BundleRef):
    with _open(ref) as fh:
        b = read_bundle(fh)
    if ref.rename_to and ref.rename_to.strip() and ref.rename_to.strip() != b.name:
        b = renamed(b, ref.rename_to.strip())
    return b


def _error(e: Exception, what: str, code: int = 500) -> Response:
    return Response(content=RESTAPIError(error=str(e), error_description=what), status_code=code)


def _summary(b) -> dict:
    m = b.manifest
    # The experiment as it was exported, also when it comes in as a copy.
    return {"experiment": m.get("experiment") or b.name, "level": m.get("level"), "created_at": m.get("created_at"),
            "source": m.get("source"), "scope": m.get("scope"), "counts": m.get("counts"),
            "images": m.get("images")}


def _scope(data: BundleExportRequest):
    from gemini.bundles.export import Scope
    return Scope(**data.model_dump(exclude={"images", "max_px", "orthomosaics"}))


def _export_with_files(data: BundleExportRequest, progress) -> dict:
    from gemini.bundles.export import file_members, gather, select_files
    from gemini.bundles.store import write_streaming
    scope = _scope(data)
    progress("reading tables")
    b = gather(scope)
    progress("listing files")
    selected = select_files(minio_storage_provider, _bucket(), b, scope, data.images, data.orthomosaics)
    stamp = _stamp()
    tag = "preview" if data.images == "preview" else "full"
    obj = f"Exports/{_safe(b.name)}/{_safe(b.name)}_{stamp}_{tag}.gemi.zip"
    stats: dict = {}
    out: dict = {}
    images = {"size": data.images, "max_px": data.max_px if data.images == "preview" else None,
              "orthomosaics": data.orthomosaics and data.images == "full"}

    def write(fh):
        out["manifest"] = write_bundle(
            fh, b, scope={**scope.as_dict(), **{k: v for k, v in images.items() if v}}, source=_source(),
            files=file_members(minio_storage_provider, _bucket(), selected, data.images, data.max_px, stats, progress),
            images=images)

    progress("files", 0, len(selected))
    size = write_streaming(minio_storage_provider, obj, _bucket(), write)
    return {"object": obj, "bucket": _bucket(), "bytes": size, "counts": out["manifest"]["counts"],
            "file_name": obj.rsplit("/", 1)[-1], "images": {**images, **{k: v for k, v in stats.items()
                                                                          if k != "skipped"},
                                                         "skipped": stats.get("skipped", [])[:50],
                                                         "skipped_count": len(stats.get("skipped", []))}}


def _import_with_files(ref: BundleRef, progress) -> dict:
    from gemini.bundles.importer import import_bundle, import_files
    progress("reading the bundle")
    b = _load(ref)
    progress("adding tables")
    res = import_bundle(b)
    with _open(ref) as fh:
        res["files"] = import_files(b, fh, minio_storage_provider, _bucket(), ref.object, progress)
    res["added"]["files"] = res["files"]["added"]
    res["problems"] = res["problems"] + res["files"]["problems"][:50]
    return {"object": ref.object, "bundle": _summary(b), **res}


class BundleController(Controller):

    @post(path="/export", sync_to_thread=True, status_code=200)
    def export(self, data: Annotated[BundleExportRequest, Body]) -> dict:
        from gemini.bundles import jobs
        from gemini.bundles.export import gather
        if data.images != "none":
            return {"job": jobs.start("export", lambda progress: _export_with_files(data, progress))}
        try:
            scope = _scope(data)
            b = gather(scope)
            buf = io.BytesIO()
            manifest = write_bundle(buf, b, scope=scope.as_dict(), source=_source())
            size = buf.tell()
            buf.seek(0)
            stamp = _stamp()
            obj = f"Exports/{_safe(b.name)}/{_safe(b.name)}_{stamp}.gemi.zip"
            minio_storage_provider.upload_file(obj, data_stream=buf, content_type="application/zip",
                                               bucket_name=_bucket())
            return {"object": obj, "bucket": _bucket(), "bytes": size, "counts": manifest["counts"],
                    "file_name": obj.rsplit("/", 1)[-1]}
        except LookupError as e:
            return _error(e, "Nothing to export", 404)
        except Exception as e:
            logger.exception("bundle export failed")
            return _error(e, "The export failed")

    @post(path="/upload", sync_to_thread=True, status_code=200)
    def upload(self, data: Annotated[BundleUpload, Body(media_type=RequestEncodingType.MULTI_PART)]) -> dict:
        from gemini.bundles.importer import existing, localize_datasets
        from gemini.bundles.format import plan
        try:
            raw = data.file.file.read()
            b = read_bundle(io.BytesIO(raw))
            stamp = _stamp()
            obj = f"Imports/{_safe(b.name)}_{stamp}.gemi.zip"
            minio_storage_provider.upload_file(obj, data_stream=io.BytesIO(raw), content_type="application/zip",
                                               bucket_name=_bucket())
            local = localize_datasets(b)
            return {"object": obj, "bundle": _summary(b),
                    "plan": plan(local, existing(local, minio_storage_provider, _bucket()))}
        except BundleError as e:
            return _error(e, "Not a bundle this app can read", 400)
        except Exception as e:
            logger.exception("bundle upload failed")
            return _error(e, "The upload failed")

    @post(path="/plan", sync_to_thread=True, status_code=200)
    def plan(self, data: Annotated[BundleRef, Body]) -> dict:
        from gemini.bundles.importer import existing, localize_datasets
        from gemini.bundles.format import plan
        try:
            b = localize_datasets(_load(data))
            return {"object": data.object, "bundle": _summary(b),
                    "plan": plan(b, existing(b, minio_storage_provider, _bucket()))}
        except BundleError as e:
            return _error(e, "Not a bundle this app can read", 400)
        except Exception as e:
            logger.exception("bundle plan failed")
            return _error(e, "Could not read the bundle")

    @post(path="/import", sync_to_thread=True, status_code=200)
    def import_(self, data: Annotated[BundleRef, Body]) -> dict:
        from gemini.bundles import jobs
        from gemini.bundles.importer import import_bundle
        try:
            b = _load(data)
            if b.files:
                return {"job": jobs.start("import", lambda progress: _import_with_files(data, progress))}
            return {"object": data.object, "bundle": _summary(b), **import_bundle(b)}
        except BundleError as e:
            return _error(e, "Not a bundle this app can read", 400)
        except Exception as e:
            logger.exception("bundle import failed")
            return _error(e, "The import failed")

    @post(path="/estimate", sync_to_thread=True, status_code=200)
    def estimate(self, data: Annotated[BundleExportRequest, Body]) -> dict:
        """What there is to carry, before exporting: files and their full
        size by kind (plot, result, ortho, and preview_plot: the plot files a
        preview carries, at their full size; its copies are much smaller)."""
        from gemini.bundles.export import gather, select_files
        try:
            scope = _scope(data)
            b = gather(scope)
            # Everything there is, by kind, so each choice can be priced.
            sel = select_files(minio_storage_provider, _bucket(), b, scope, "full", True)
            kinds: dict = {}
            for f in sel:
                k = kinds.setdefault(f["kind"], {"files": 0, "bytes": 0})
                k["files"] += 1
                k["bytes"] += f["size"]
            from gemini.bundles.files import data_twins
            twins = data_twins([f["object"] for f in sel if f["kind"] == "plot"])
            view = [f for f in sel if f["kind"] == "plot" and f["object"] not in twins]
            # Smaller copies carry a picture, not its temperatures beside it.
            kinds["preview_plot"] = {"files": len(view), "bytes": sum(f["size"] for f in view)}
            return {"files": len(sel), "bytes": sum(f["size"] for f in sel), "by_kind": kinds}
        except LookupError as e:
            return _error(e, "Nothing to export", 404)
        except Exception as e:
            logger.exception("bundle estimate failed")
            return _error(e, "Could not estimate the export")

    @get(path="/jobs/{job_id:str}", sync_to_thread=False)
    def job(self, job_id: str) -> dict:
        from gemini.bundles import jobs
        j = jobs.status(job_id)
        if j is None:
            return _error(LookupError(job_id), "No such job (the API may have restarted)", 404)
        return j


def _source() -> dict:
    """Where a bundle came from: the backend's revision, never a host or a path."""
    import os
    return {"app": "GEMINIbase", "revision": os.environ.get("GEMINI_REVISION") or None}
