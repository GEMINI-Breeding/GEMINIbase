"""Project bundles: export part of an experiment, and bring one in.

POST /api/bundles/export  — pack a scope into a bundle in storage (Exports/…);
                            download it with /api/files/download/<bucket>/<object>
POST /api/bundles/upload  — store an uploaded bundle (Imports/…) and plan its import
POST /api/bundles/plan    — what importing a stored bundle would add
POST /api/bundles/import  — add it (only what is not here yet)
"""

from __future__ import annotations

import io
import logging
import re
from datetime import date, datetime
from typing import Annotated, List, Optional

from litestar import Response
from litestar.controller import Controller
from litestar.datastructures import UploadFile
from litestar.enums import RequestEncodingType
from litestar.handlers import post
from litestar.params import Body
from pydantic import BaseModel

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


class BundleRef(BaseModel):
    """A bundle in storage, and optionally a new name to bring it in as a copy."""
    object: str
    rename_to: Optional[str] = None


class BundleUpload(RESTAPIBase):
    file: UploadFile


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "experiment"


def _bucket() -> str:
    return minio_storage_config.bucket_name


def _load(ref: BundleRef):
    if not ref.object.startswith(("Exports/", "Imports/")) or ".." in ref.object:
        raise BundleError("a bundle is read from Exports/ or Imports/ in storage")
    buf = io.BytesIO()
    resp = minio_storage_provider.download_file_stream(ref.object, bucket_name=_bucket())
    try:
        for chunk in resp.stream(1 << 20):
            buf.write(chunk)
    finally:
        resp.close()
        resp.release_conn()
    buf.seek(0)
    b = read_bundle(buf)
    if ref.rename_to and ref.rename_to.strip() and ref.rename_to.strip() != b.name:
        b = renamed(b, ref.rename_to.strip())
    return b


def _error(e: Exception, what: str, code: int = 500) -> Response:
    return Response(content=RESTAPIError(error=str(e), error_description=what), status_code=code)


def _summary(b) -> dict:
    m = b.manifest
    # The experiment as it was exported, also when it comes in as a copy.
    return {"experiment": m.get("experiment") or b.name, "level": m.get("level"), "created_at": m.get("created_at"),
            "source": m.get("source"), "scope": m.get("scope"), "counts": m.get("counts")}


class BundleController(Controller):

    @post(path="/export", sync_to_thread=True, status_code=200)
    def export(self, data: Annotated[BundleExportRequest, Body]) -> dict:
        from gemini.bundles.export import Scope, gather
        try:
            scope = Scope(**data.model_dump())
            b = gather(scope)
            buf = io.BytesIO()
            manifest = write_bundle(buf, b, scope=scope.as_dict(), source=_source())
            size = buf.tell()
            buf.seek(0)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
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
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            obj = f"Imports/{_safe(b.name)}_{stamp}.gemi.zip"
            minio_storage_provider.upload_file(obj, data_stream=io.BytesIO(raw), content_type="application/zip",
                                               bucket_name=_bucket())
            local = localize_datasets(b)
            return {"object": obj, "bundle": _summary(b), "plan": plan(local, existing(local))}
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
            return {"object": data.object, "bundle": _summary(b), "plan": plan(b, existing(b))}
        except BundleError as e:
            return _error(e, "Not a bundle this app can read", 400)
        except Exception as e:
            logger.exception("bundle plan failed")
            return _error(e, "Could not read the bundle")

    @post(path="/import", sync_to_thread=True, status_code=200)
    def import_(self, data: Annotated[BundleRef, Body]) -> dict:
        from gemini.bundles.importer import import_bundle
        try:
            b = _load(data)
            return {"object": data.object, "bundle": _summary(b), **import_bundle(b)}
        except BundleError as e:
            return _error(e, "Not a bundle this app can read", 400)
        except Exception as e:
            logger.exception("bundle import failed")
            return _error(e, "The import failed")


def _source() -> dict:
    """Where a bundle came from: the backend's revision, never a host or a path."""
    import os
    return {"app": "GEMINIbase", "revision": os.environ.get("GEMINI_REVISION") or None}
