import io
import re
import hashlib
import logging
import shutil
import tempfile
import threading
import time
from datetime import timedelta

from litestar import Request, Response
from litestar.exceptions import HTTPException
from litestar.handlers import get, post, patch, delete
from litestar.params import Body, Parameter
from litestar.controller import Controller
from litestar.response import Stream
from litestar.enums import RequestEncodingType

from urllib3.response import HTTPResponse
from mimetypes import guess_type

from gemini.rest_api.models import (
    RESTAPIError,
    FileMetadata,
    PaginatedFileList,
    UploadFolder,
    UploadFileRequest,
    ChunkUploadRequest,
    ChunkStatusResponse,
    AbortUploadRequest,
    FileRegisterRequest,
    FileRegisterBatchRequest,
    FileUnregisterRequest,
    PresignedUrlResponse,
    ImageGpsEntry,
    ImageGpsResponse,
)

from gemini.manager import GEMINIManager, GEMINIComponentType
from gemini.storage.providers.minio_storage import MinioStorageProvider
from gemini.storage.config.storage_config import MinioStorageConfig

from typing import Annotated, List, Optional

# In-memory session state for in-flight S3 multipart uploads. One entry per
# file_identifier, populated when the first chunk arrives and torn down on
# completion or abort.
#
#   {
#     file_identifier: {
#       "upload_id":   str,                 # opaque MinIO multipart id
#       "bucket_name": str,
#       "object_name": str,
#       "parts":       dict[int, str],      # part_number (1-indexed) -> etag
#       "total":       int,                 # expected total_chunks
#       "touched":     float,               # time.monotonic() of last chunk
#     }
#   }
#
# A session is bound to its destination: a chunk or resume check for the
# same file_identifier but another object/bucket/total never joins it (see
# `_session_for_chunk`). Sessions idle for _CHUNK_SESSION_TTL_SECONDS are
# aborted by `_sweep_stale_sessions`, so an upload abandoned by a closed tab
# doesn't hold MinIO parts until the next API restart.
#
# Single-process safe (Uvicorn runs --workers=1). If we ever scale horizontally
# this needs to move to Redis.
logger = logging.getLogger(__name__)

_chunk_uploads: dict[str, dict] = {}

# Guard for the create_multipart_upload + session-dict write that
# happens on the FIRST chunk for a given file_identifier. Without
# this, parallel chunks (the frontend fires up to 4 simultaneously
# from `uploadFileChunked`) each find the dict empty, each call
# `create_multipart_upload` separately, and each overwrite the
# session entry — leaving N orphaned multipart uploads and a session
# whose `upload_id` only matches one batch of parts. The finalize
# check `len(parts) == total` then never trips, the multipart never
# completes, and the user sees `NoSuchKey` when the downstream job
# tries to read the assembled object. Per-file lock (one-shot
# initialization is the only contention point) is cheap; we do NOT
# hold the lock across the actual `upload_part` MinIO call.
_chunk_uploads_lock = threading.Lock()
_chunk_uploads_per_id_locks: dict[str, threading.Lock] = {}


_CHUNK_SESSION_TTL_SECONDS = 24 * 3600


def _abort_session(session: dict) -> None:
    """Best-effort abort of a session's MinIO multipart upload."""
    try:
        minio_storage_provider.abort_multipart_upload(
            object_name=session["object_name"],
            upload_id=session["upload_id"],
            bucket_name=session["bucket_name"],
        )
    except Exception:
        pass


def _drop_session(file_id: str) -> None:
    """Forget a session and abort its multipart upload."""
    session = _chunk_uploads.pop(file_id, None)
    with _chunk_uploads_lock:
        _chunk_uploads_per_id_locks.pop(file_id, None)
    if session is not None:
        _abort_session(session)


def _sweep_stale_sessions() -> None:
    """Abort sessions no chunk has touched for the TTL."""
    now = time.monotonic()
    stale = [
        fid
        for fid, sess in list(_chunk_uploads.items())
        if now - sess.get("touched", now) > _CHUNK_SESSION_TTL_SECONDS
    ]
    for fid in stale:
        _drop_session(fid)


def _session_matches(session: dict, object_name: str, bucket_name: str) -> bool:
    return (
        session["object_name"] == object_name
        and session["bucket_name"] == bucket_name
    )


def _lock_for_file(file_id: str) -> threading.Lock:
    """Get-or-create the per-file_identifier lock. Acquiring the
    outer `_chunk_uploads_lock` only happens during init; once the
    per-file lock exists it's reused for every chunk of that file."""
    with _chunk_uploads_lock:
        lock = _chunk_uploads_per_id_locks.get(file_id)
        if lock is None:
            lock = threading.Lock()
            _chunk_uploads_per_id_locks[file_id] = lock
        return lock


def _record_experiment_file(
    experiment_id: str,
    bucket: str,
    object_name: str,
    dataset_id: str | None = None,
) -> None:
    """Insert (or no-op-update) the experiment_files row for a finalised
    chunked upload. Idempotent on (bucket, object_name) so a retried
    completion request can't 23505 the upload.

    ``dataset_id`` is the optional per-upload-batch grouping. When set,
    ``Dataset.delete()`` sweeps just these rows + their MinIO objects;
    when NULL, the row is "experiment-owned, dataset-orphaned" and
    only the experiment cascade reaches it.
    """
    import logging

    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from gemini.db.core.base import db_engine
    from gemini.db.models.experiment_files import ExperimentFileModel
    from gemini.db.models.experiments import ExperimentModel

    logger = logging.getLogger(__name__)
    try:
        with db_engine.get_session() as session:
            # Validate the experiment exists. Without this, a typo'd /
            # spoofed experiment_id silently produces an orphan row that
            # the cascade can't reach. Better to log + skip than insert
            # garbage.
            exists = session.execute(
                select(ExperimentModel.id).where(
                    ExperimentModel.id == experiment_id
                )
            ).scalar_one_or_none()
            if exists is None:
                logger.warning(
                    "experiment_files: refusing to record %s for unknown "
                    "experiment_id %s", object_name, experiment_id,
                )
                return
            values: dict = {
                "experiment_id": experiment_id,
                "bucket": bucket,
                "object_name": object_name,
            }
            if dataset_id:
                values["dataset_id"] = dataset_id
            stmt = pg_insert(ExperimentFileModel.__table__).values(**values).on_conflict_do_nothing(
                constraint="experiment_files_unique_object",
            )
            session.execute(stmt)
    except Exception as exc:
        logger.warning(
            "experiment_files: failed to record (%s, %s): %s",
            bucket, object_name, exc,
        )


def _record_experiment_files_batch(
    experiment_id: str,
    dataset_id: str | None,
    entries: list[tuple[str, str]],
) -> int:
    """Bulk-insert ``experiment_files`` rows for a worker's batch
    of newly-written MinIO objects. One DB round trip; conflicts on
    ``(bucket, object_name)`` are silently ignored (same idempotency
    contract as the single-row path).

    Returns the number of rows actually inserted (helpful for the
    worker's debug logging).
    """
    import logging

    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from gemini.db.core.base import db_engine
    from gemini.db.models.experiment_files import ExperimentFileModel
    from gemini.db.models.experiments import ExperimentModel

    logger = logging.getLogger(__name__)
    if not entries:
        return 0
    try:
        with db_engine.get_session() as session:
            # One existence check for the experiment instead of N.
            exists = session.execute(
                select(ExperimentModel.id).where(
                    ExperimentModel.id == experiment_id
                )
            ).scalar_one_or_none()
            if exists is None:
                logger.warning(
                    "experiment_files: refusing batch of %d for unknown "
                    "experiment_id %s", len(entries), experiment_id,
                )
                return 0
            values_list: list[dict] = []
            for bucket, object_name in entries:
                row: dict = {
                    "experiment_id": experiment_id,
                    "bucket": bucket,
                    "object_name": object_name,
                }
                if dataset_id:
                    row["dataset_id"] = dataset_id
                values_list.append(row)
            stmt = pg_insert(ExperimentFileModel.__table__).values(values_list).on_conflict_do_nothing(
                constraint="experiment_files_unique_object",
            )
            result = session.execute(stmt)
            # SQLAlchemy returns the count of attempted rows from
            # ``rowcount`` on Postgres; on-conflict rows do not bump it.
            return result.rowcount or 0
    except Exception as exc:
        logger.warning(
            "experiment_files: failed batch (%d rows) for experiment %s: %s",
            len(entries), experiment_id, exc,
        )
        return 0


def _unregister_experiment_file(bucket: str, object_name: str) -> bool:
    """Drop the experiment_files row for an externally-removed MinIO
    object (currently used by the amiga worker's .bin cleanup step).
    Returns True if a row was deleted, False if there was no match.
    """
    import logging

    from gemini.db.core.base import db_engine
    from gemini.db.models.experiment_files import ExperimentFileModel

    logger = logging.getLogger(__name__)
    try:
        with db_engine.get_session() as session:
            result = (
                session.query(ExperimentFileModel)
                .filter(
                    ExperimentFileModel.bucket == bucket,
                    ExperimentFileModel.object_name == object_name,
                )
                .delete(synchronize_session=False)
            )
            return bool(result)
    except Exception as exc:
        logger.warning(
            "experiment_files: failed to unregister (%s, %s): %s",
            bucket, object_name, exc,
        )
        return False

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def _is_image_object(object_name: str) -> bool:
    """True if the basename ends in a known image extension."""
    name = object_name.lower()
    return any(name.endswith(ext) for ext in IMAGE_EXTENSIONS)


def _rational_to_float(v) -> float | None:
    """Convert Pillow's IFDRational / tuple-of-rationals to a float.

    EXIF GPS coordinates come back as either an IFDRational (which behaves
    like a fraction) or a 3-tuple (degrees, minutes, seconds), each of
    which is itself an IFDRational.
    """
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _gps_dms_to_decimal(dms, ref) -> float | None:
    """Convert EXIF GPS (degrees, minutes, seconds) + N/S/E/W ref to decimal."""
    if not dms or len(dms) != 3:
        return None
    d = _rational_to_float(dms[0])
    m = _rational_to_float(dms[1])
    s = _rational_to_float(dms[2])
    if d is None or m is None or s is None:
        return None
    decimal = d + m / 60.0 + s / 3600.0
    if ref in ("S", "W", b"S", b"W"):
        decimal = -decimal
    return decimal


# EXIF (including GPS) sits in the first few KB of a JPEG and in the first
# IFD of a typical TIFF; never pull a whole multi-GB orthomosaic for it.
EXIF_HEAD_BYTES = 256 * 1024

# Thumbnails decode the full raster, so refuse sources bigger than this
# rather than risk the single API process being OOM-killed.
THUMBNAIL_MAX_SOURCE_BYTES = 256 * 1024 * 1024


# A TIFF's IFDs can sit anywhere: past the head, read the whole file only
# when it's small (a drone frame, not an orthomosaic).
_EXIF_TIFF_FULL_READ_MAX_BYTES = 64 * 1024 * 1024


def _read_image_gps(bucket: str, object_name: str) -> dict:
    """GPS from the head of an image in MinIO; ``{}`` when it has none.

    Reads only the first ``EXIF_HEAD_BYTES`` (EXIF sits at the start of a
    JPEG); a small TIFF whose tags lie further in is read whole. Raises if
    MinIO can't be read, so callers can tell "no GPS" (worth caching) from a
    transient failure (not worth caching).
    """
    resp = minio_storage_provider.client.get_object(
        bucket_name=bucket, object_name=object_name, offset=0, length=EXIF_HEAD_BYTES,
    )
    try:
        head = resp.read()
    finally:
        resp.close()
        resp.release_conn()
    gps = _extract_image_gps(head)
    if gps is not None or len(head) < EXIF_HEAD_BYTES or not object_name.lower().endswith((".tif", ".tiff")):
        return gps or {}
    size = minio_storage_provider.get_file_metadata(object_name=object_name, bucket_name=bucket)["size"]
    if size > _EXIF_TIFF_FULL_READ_MAX_BYTES:
        return {}
    stream = minio_storage_provider.download_file_stream(object_name=object_name, bucket_name=bucket)
    try:
        return _extract_image_gps(stream.read()) or {}
    finally:
        stream.close()
        stream.release_conn()


def _extract_image_gps(blob: bytes) -> dict | None:
    """Extract {lat, lon, alt} from an image's EXIF GPS tags.

    Returns ``None`` when the image has no GPS tags or when EXIF can't be
    parsed (corrupt file, unsupported format, etc.). Mirrors the
    frontend `exifr.gps()` behavior including the GPSAltitudeRef sign
    flip for below-sea-level altitudes.
    """
    try:
        from PIL import Image as PILImage
        from PIL.ExifTags import GPSTAGS
        import io

        with PILImage.open(io.BytesIO(blob)) as img:
            exif = img.getexif()
            # GPSInfo is tag 34853; .get_ifd() returns its sub-IFD as a
            # dict keyed by GPS tag IDs (GPSLatitude=2, GPSLongitude=4,
            # GPSAltitude=6, ...).
            gps_ifd = exif.get_ifd(34853)
        if not gps_ifd:
            return None
        gps = {GPSTAGS.get(k, k): v for k, v in gps_ifd.items()}
        lat = _gps_dms_to_decimal(gps.get("GPSLatitude"), gps.get("GPSLatitudeRef"))
        lon = _gps_dms_to_decimal(gps.get("GPSLongitude"), gps.get("GPSLongitudeRef"))
        if lat is None or lon is None:
            return None
        alt = _rational_to_float(gps.get("GPSAltitude")) or 0.0
        # GPSAltitudeRef: 0 = above sea level, 1 = below.
        ref = gps.get("GPSAltitudeRef")
        if ref in (1, b"\x01"):
            alt = -alt
        return {"lat": lat, "lon": lon, "alt": alt}
    except Exception:
        return None


def _synced_positions(bucket: str, images_prefix: str) -> dict:
    """{image basename: {lat, lon, alt}} from the image folder's synced
    track (…/Metadata/msgs_synced.csv beside …/Images/), if there is one.

    That file is written by Data Sync, by the Amiga extractor, or uploaded
    as Synced Metadata; like main's data sync, it outranks each image's own
    EXIF GPS.
    """
    import csv
    import io

    idx = images_prefix.rfind("Images/")
    if idx < 0:
        return {}
    track = images_prefix[:idx] + "Metadata/msgs_synced.csv"
    try:
        if not minio_storage_provider.file_exists(object_name=track, bucket_name=bucket):
            return {}
        stream = minio_storage_provider.download_file_stream(object_name=track, bucket_name=bucket)
        text = stream.read().decode("utf-8", errors="replace")
    except Exception:
        return {}
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return {}
    cols = {c.strip().lower(): c for c in rows[0].keys() if c}
    pick = lambda *names: next((cols[n] for n in names if n in cols), None)  # noqa: E731
    img = next((c for k, c in cols.items() if "top" in k and "file" in k), None) or pick(
        "image", "image_path", "filename", "file", "name", "path")
    lat, lon = pick("lat", "latitude"), pick("lon", "lng", "longitude")
    alt = pick("alt", "altitude", "height", "elevation")
    if not (img and lat and lon):
        return {}
    out = {}
    for r in rows:
        try:
            pos = {"lat": float(r[lat]), "lon": float(r[lon])}
        except (TypeError, ValueError):
            continue
        try:
            pos["alt"] = float(r[alt]) if alt else 0.0
        except (TypeError, ValueError):
            pos["alt"] = 0.0
        out[str(r[img]).replace("\\", "/").rsplit("/", 1)[-1]] = pos
    return out


def _update_experiment_file_metadata(
    bucket: str,
    object_name: str,
    patch: dict,
) -> None:
    """Merge ``patch`` into the metadata_json column of the matching row.

    No-ops if the row doesn't exist (worker-written files, single-shot
    uploads without an experiment_id, etc.). Uses ``||`` (JSONB merge)
    so we don't clobber other keys some future feature might add.
    """
    import logging

    from sqlalchemy import update
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy import cast

    from gemini.db.core.base import db_engine
    from gemini.db.models.experiment_files import ExperimentFileModel

    logger = logging.getLogger(__name__)
    try:
        with db_engine.get_session() as session:
            stmt = (
                update(ExperimentFileModel)
                .where(
                    ExperimentFileModel.bucket == bucket,
                    ExperimentFileModel.object_name == object_name,
                )
                .values(
                    metadata_json=ExperimentFileModel.metadata_json.op("||")(
                        cast(patch, JSONB)
                    )
                )
            )
            session.execute(stmt)
    except Exception as exc:
        logger.warning(
            "experiment_files: failed to merge metadata for (%s, %s): %s",
            bucket, object_name, exc,
        )


manager = GEMINIManager()
minio_storage_settings = manager.get_component_settings(GEMINIComponentType.STORAGE)
minio_storage_config = MinioStorageConfig(
    endpoint=f"{minio_storage_settings['GEMINI_STORAGE_HOSTNAME']}:{minio_storage_settings['GEMINI_STORAGE_PORT']}",
    access_key=minio_storage_settings['GEMINI_STORAGE_ACCESS_KEY'],
    secret_key=minio_storage_settings['GEMINI_STORAGE_SECRET_KEY'],
    bucket_name=minio_storage_settings['GEMINI_STORAGE_BUCKET_NAME'],
    secure=False
)
minio_storage_provider = MinioStorageProvider(minio_storage_config)

def _drop_experiment_file_row(bucket_name: str, object_name: str) -> None:
    """Remove the ``experiment_files`` pointer for a deleted object.

    The chunked-upload finaliser is the only writer of these rows and keys
    them on (bucket, object_name), the unique constraint — so this deletes
    at most one row. A warning, not an error: the MinIO object is already
    gone, and a later Experiment.delete() only logs a missing object.
    """
    try:
        from gemini.db.core.base import db_engine
        from gemini.db.models.experiment_files import ExperimentFileModel

        with db_engine.get_session() as session:
            session.execute(
                ExperimentFileModel.__table__.delete().where(
                    (ExperimentFileModel.bucket == bucket_name)
                    & (ExperimentFileModel.object_name == object_name)
                )
            )
            session.commit()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning(
            "experiment_files row sweep for %s/%s failed: %s",
            bucket_name, object_name, exc,
        )



_DATE_DIR = re.compile(r"(^|/)\d{4}-\d{2}-\d{2}/$")
_IMAGE = re.compile(r"\.(png|jpe?g)$", re.IGNORECASE)
_FRAME = re.compile(r"_frame(\d+)_")


def _children(list_folder, workers: int):
    from concurrent.futures import ThreadPoolExecutor

    def children(prefixes):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(list_folder, prefixes))

    return children


def _sensor_folders(children, root: str) -> list:
    """Each flight's ``{date}/{platform}/{sensor}/`` folder under ``root``
    (a site or population folder, or a crop below one)."""
    # Down to the date folders: the root itself, a crop below it, or one
    # more level (a site listing).
    level = [root]
    dates: list = []
    for _ in range(3):
        if not level:
            break
        nxt = []
        for folders, _files in children(level):
            for f in folders:
                (dates if _DATE_DIR.search(f) else nxt).append(f)
        level = [] if dates and not nxt else nxt
        if dates:
            break
    # {date}/ -> {platform}/ -> {sensor}/
    sensors = [f for folders, _ in children(dates) for f in folders]
    return [f for folders, _ in children(sensors) for f in folders]


_ORTHO = re.compile(r"/odm_orthophoto[^/]*\.tiff?$", re.IGNORECASE)


def ortho_files(list_folder, root: str, workers: int = 16) -> list:
    """The orthomosaics (``odm_orthophoto*.tif``, with their ``-Pyramid``
    copies) in each flight's sensor folder under ``root``, read one level
    at a time: none of the plot images or frames below are listed."""
    children = _children(list_folder, workers)
    sensors = _sensor_folders(children, root)
    out = [
        f
        for _folders, files in children(sensors)
        for f in files
        if _ORTHO.search(f["object_name"])
    ]
    return sorted(out, key=lambda f: f["object_name"])


def plot_image_files(list_folder, root: str, workers: int = 16) -> list:
    """Plot images under ``root`` (a site or population folder), walking
    one level at a time: down to each flight's ``{date}/{platform}/{sensor}/``
    and then only its plot image folders. ``list_folder(prefix)`` returns
    ``(sub-folders, files)`` one level down. Of the raw frames' crops, only
    each plot's best (lowest-numbered) frame is kept."""
    children = _children(list_folder, workers)
    sensors = _sensor_folders(children, root)

    # The sensor folders' children: PlotImages/ and PlotFrames/.
    leaves = []
    frames_dirs = []
    for folders, _ in children(sensors):
        for f in folders:
            if f.endswith("/PlotImages/"):
                leaves.append(f)
            elif f.endswith("/PlotFrames/"):
                frames_dirs.append(f)
    for folders, _ in children(frames_dirs):
        for f in folders:
            name = f.rstrip("/").rsplit("/", 1)[-1]
            if name in ("straightened", "crops"):
                leaves.append(f)
            else:  # another camera of the flight: its top-down views
                leaves.append(f + "straightened/")

    out = []
    for prefix, (_folders, files) in zip(leaves, children(leaves)):
        images = [f for f in files if _IMAGE.search(f["object_name"])]
        if prefix.endswith("/crops/"):
            best: dict = {}
            for f in images:
                base = f["object_name"].rsplit("/", 1)[-1]
                m = _FRAME.search(base)
                plot = base.split("_accession_", 1)[0]
                n = int(m.group(1)) if m else 0
                if plot not in best or n < best[plot][0]:
                    best[plot] = (n, f)
            images = [f for _, f in best.values()]
        out.extend(images)
    return sorted(out, key=lambda f: f["object_name"])

def admin_only(request) -> None:
    """Refuse (403) unless the caller is an admin. A no-op when per-user
    auth is disabled, like the other admin-only routes."""
    from gemini.rest_api.dependencies import provide_superuser

    provide_superuser(request)


def _thumbnail_too_large(detail: str) -> Response:
    return Response(
        content=RESTAPIError(error="Image too large for a thumbnail", error_description=detail),
        status_code=413,
    )


class FileController(Controller):

    @get(path="/metadata/{file_path:path}", sync_to_thread=True)
    def get_file_metadata(
        self,
        file_path: str
    ) -> FileMetadata:
        try:
            bucket_name = file_path.split('/')[1]
            if not minio_storage_provider.bucket_exists(bucket_name):
                error = RESTAPIError(
                    error="Bucket not found",
                    error_description=f"Bucket {bucket_name} does not exist"
                )
                return Response(content=error, status_code=404)
            object_name = '/'.join(file_path.split('/')[2:])
            file_exists = minio_storage_provider.file_exists(
                object_name=object_name,
                bucket_name=bucket_name
            )
            if not file_exists:
                error = RESTAPIError(
                    error="File not found",
                    error_description=f"File {file_path} does not exist"
                )
                return Response(content=error, status_code=404)
            file_info = minio_storage_provider.get_file_metadata(
                object_name=object_name,
                bucket_name=bucket_name
            )
            return FileMetadata(
                bucket_name=file_info['bucket_name'],
                object_name=file_info['object_name'],
                size=file_info['size'],
                last_modified=file_info['last_modified'],
                content_type=file_info['content_type'],
                etag=file_info['etag']
            )
        except Exception as e:
            error = RESTAPIError(
                error=str(e),
                error_description="An error occurred while retrieving file metadata"
            )
            return Response(content=error, status_code=500)
        
    @get(path="/list/{file_path:path}", sync_to_thread=True)
    def list_files(
        self,
        file_path: str,
        match: Optional[str] = Parameter(
            default=None,
            max_length=300,
            description=(
                "Only object names this regular expression finds a match in "
                "(e.g. the plot images of a folder of many files): a smaller "
                "answer to send."
            ),
        ),
    ) -> List[FileMetadata]:
        try:
            wanted = re.compile(match) if match else None
            bucket_name = file_path.split('/')[1]
            if not minio_storage_provider.bucket_exists(bucket_name):
                error = RESTAPIError(
                    error="Bucket not found",
                    error_description=f"Bucket {bucket_name} does not exist"
                )
                return Response(content=error, status_code=404)
            prefix = '/'.join(file_path.split('/')[2:])
            # Single MinIO list call returns object_name + size +
            # last_modified + etag inline. Content type isn't in the listing
            # response, so it's reported as unknown — callers that need it
            # can fetch the object directly.
            entries = minio_storage_provider.list_files_with_metadata(
                bucket_name=bucket_name,
                prefix=prefix,
            )
            return [
                FileMetadata(
                    bucket_name=entry["bucket_name"],
                    object_name=entry["object_name"],
                    size=entry["size"],
                    last_modified=entry["last_modified"],
                    content_type="application/octet-stream",
                    etag=entry["etag"],
                )
                for entry in entries
                if wanted is None or wanted.search(entry["object_name"])
            ]
        except re.error as e:
            return Response(
                content=RESTAPIError(
                    error="invalid_match",
                    error_description=f"Not a valid pattern: {e}",
                ),
                status_code=400,
            )
        except Exception as e:
            error = RESTAPIError(
                error=str(e),
                error_description="An error occurred while listing files"
            )
            return Response(content=error, status_code=500)
        
    @get(path="/upload_folders/{bucket_name:str}", sync_to_thread=True)
    def list_upload_folders(
        self,
        bucket_name: str,
        prefix: str = Parameter(default="Raw/", max_length=500),
    ) -> List[UploadFolder]:
        """Every folder under ``prefix`` that holds uploaded files, with a
        count per file extension, from the experiment_files register.

        The New Run dialog groups uploads by folder. Listing the bucket to
        find them walks every object (minutes once there are a few hundred
        thousand); the register answers the same question in about a second.
        An empty answer means the register holds nothing there (an older
        stack): the caller falls back to the listing.
        """
        from sqlalchemy import text

        from gemini.db.core.base import db_engine

        try:
            with db_engine.get_session() as session:
                rows = session.execute(
                    text(
                        "SELECT regexp_replace(object_name, '/[^/]*$', '') AS folder, "
                        "lower(substring(object_name from '\\.([^./]+)$')) AS extension, "
                        "count(*) AS n "
                        "FROM gemini.experiment_files "
                        "WHERE bucket = :bucket AND object_name LIKE :prefix "
                        "GROUP BY 1, 2"
                    ),
                    {
                        "bucket": bucket_name,
                        "prefix": prefix.replace("%", "").replace("_", "\\_") + "%",
                    },
                ).all()
            return [
                UploadFolder(folder=r.folder, extension=r.extension, count=int(r.n))
                for r in rows
            ]
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="An error occurred while listing upload folders",
                ),
                status_code=500,
            )

    @get(path="/orthos/{file_path:path}", sync_to_thread=True)
    def list_orthos(self, file_path: str) -> List[FileMetadata]:
        """The orthomosaics under a Processed/ site or population folder, for
        the Analyze map's underlay: each flight's ``odm_orthophoto*.tif`` in
        its ``{date}/{platform}/{sensor}/`` folder. Reads only the folders on
        the way there (a recursive listing reads every plot frame below and
        took 35-50 s on a population with 17k of them)."""
        return self._walk(file_path, ortho_files, "orthomosaics")

    def _walk(self, file_path: str, walk, what: str):
        try:
            bucket_name = file_path.split('/')[1]
            if not minio_storage_provider.bucket_exists(bucket_name):
                return Response(
                    content=RESTAPIError(
                        error="Bucket not found",
                        error_description=f"Bucket {bucket_name} does not exist",
                    ),
                    status_code=404,
                )
            root = '/'.join(file_path.split('/')[2:])
            if root and not root.endswith('/'):
                root += '/'
            files = walk(
                lambda prefix: minio_storage_provider.list_folder(
                    prefix, bucket_name=bucket_name
                ),
                root,
            )
            return [
                FileMetadata(
                    bucket_name=f["bucket_name"],
                    object_name=f["object_name"],
                    size=f["size"],
                    last_modified=f["last_modified"],
                    content_type="application/octet-stream",
                    etag=f["etag"],
                )
                for f in files
            ]
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description=f"An error occurred while listing {what}",
                ),
                status_code=500,
            )

    @get(path="/plot_images/{file_path:path}", sync_to_thread=True)
    def list_plot_images(self, file_path: str) -> List[FileMetadata]:
        """The plot images under a Processed/ site or population folder, for
        the Analyze Query view: each flight's ``PlotImages/``, the raw
        frames' ``PlotFrames/straightened/`` (and each other camera's), and
        the best frame of ``PlotFrames/crops/``.

        Walks the folders one level at a time and reads only those, so the
        thousands of frame crops, TIFFs and other files beside them are never
        listed (a recursive listing of a site took ~8 s, nearly all of it on
        the server).
        """
        return self._walk(file_path, plot_image_files, "plot images")

    @get(path="/image-gps/{file_path:path}", sync_to_thread=True)
    def list_image_gps(self, file_path: str) -> ImageGpsResponse:
        """Return per-image basename + GPS for every image at the given
        ``{bucket}/{prefix}``.

        Reads from the ``experiment_files.metadata_json`` cache when
        present; otherwise reads the image's EXIF header from MinIO
        (a ranged GET, in parallel), persists the result back to the
        cache, and includes it in the response. "No GPS" is cached too
        (``gps: null``), so those images aren't re-read on every call.
        """
        try:
            from sqlalchemy import select

            from gemini.db.core.base import db_engine
            from gemini.db.models.experiment_files import ExperimentFileModel

            # Path format matches list_files: leading slash makes parts[0]
            # the empty string, so the bucket is at index 1 and the prefix
            # is everything after.
            parts = file_path.split('/')
            if len(parts) < 2:
                return Response(
                    content=RESTAPIError(
                        error="Bad path",
                        error_description="Expected {bucket}/{prefix}",
                    ),
                    status_code=400,
                )
            bucket_name = parts[1] if not parts[0] else parts[0]
            prefix = '/'.join(parts[2:] if not parts[0] else parts[1:])

            if not minio_storage_provider.bucket_exists(bucket_name):
                return Response(
                    content=RESTAPIError(
                        error="Bucket not found",
                        error_description=f"Bucket {bucket_name} does not exist",
                    ),
                    status_code=404,
                )

            entries = minio_storage_provider.list_files_with_metadata(
                bucket_name=bucket_name,
                prefix=prefix,
            )
            image_entries = [
                e for e in entries if _is_image_object(e["object_name"])
            ]
            if not image_entries:
                return ImageGpsResponse(images=[])

            # Pull cached metadata in one query.
            object_names = [e["object_name"] for e in image_entries]
            with db_engine.get_session() as session:
                rows = session.execute(
                    select(
                        ExperimentFileModel.object_name,
                        ExperimentFileModel.metadata_json,
                    ).where(
                        ExperimentFileModel.bucket == bucket_name,
                        ExperimentFileModel.object_name.in_(object_names),
                    )
                ).all()
            # obj → gps dict, or None for "checked, no GPS". Objects not
            # in here have never been checked.
            cached = {
                r.object_name: r.metadata_json["gps"]
                for r in rows
                if isinstance(r.metadata_json, dict) and "gps" in r.metadata_json
            }

            synced = _synced_positions(bucket_name, prefix)
            missing = [
                e["object_name"]
                for e in image_entries
                if e["object_name"].rsplit("/", 1)[-1] not in synced
                and e["object_name"] not in cached
            ]

            def backfill(obj: str) -> tuple[str, dict | None]:
                try:
                    gps = _read_image_gps(bucket_name, obj)
                except Exception:
                    return obj, None  # transient: don't cache, retry next call
                _update_experiment_file_metadata(
                    bucket=bucket_name, object_name=obj, patch={"gps": gps}
                )
                return obj, gps

            if missing:
                from concurrent.futures import ThreadPoolExecutor

                with ThreadPoolExecutor(max_workers=8) as pool:
                    cached.update(pool.map(backfill, missing))

            out: list[ImageGpsEntry] = []
            for entry in image_entries:
                obj = entry["object_name"]
                basename = obj.rsplit("/", 1)[-1]
                gps = synced.get(basename) or cached.get(obj)
                if gps:
                    out.append(ImageGpsEntry(
                        name=basename,
                        lat=gps.get("lat"),
                        lon=gps.get("lon"),
                        alt=gps.get("alt"),
                    ))
                else:
                    out.append(ImageGpsEntry(name=basename))
            return ImageGpsResponse(images=out)
        except Exception as e:
            return Response(
                content=RESTAPIError(
                    error=str(e),
                    error_description="An error occurred while listing image GPS",
                ),
                status_code=500,
            )

    @get(path="/download/{file_path:path}", sync_to_thread=True)
    def download_file(
        self,
        file_path: str
    ) -> Stream:
        try:
            bucket_name = file_path.split('/')[1]
            if not minio_storage_provider.bucket_exists(bucket_name):
                error = RESTAPIError(
                    error="Bucket not found",
                    error_description=f"Bucket {bucket_name} does not exist"
                )
                return Response(content=error, status_code=404)
            object_name = '/'.join(file_path.split('/')[2:])
            file_name = object_name.split('/')[-1]
            file_exists = minio_storage_provider.file_exists(
                object_name=object_name,
                bucket_name=bucket_name
            )
            if not file_exists:
                error = RESTAPIError(
                    error="File not found",
                    error_description=f"File {file_path} does not exist"
                )
                return Response(content=error, status_code=404)
            file_stream = minio_storage_provider.download_file_stream(
                object_name=object_name,
                bucket_name=bucket_name
            )
            return Stream(
                content=file_stream.stream(),
                media_type=guess_type(file_name)[0] or "application/octet-stream",
                headers={"Content-Disposition": f"attachment; filename={file_name}"}
            )
        except Exception as e:
            error = RESTAPIError(
                error=str(e),
                error_description="An error occurred while downloading the file"
            )
            return Response(content=error, status_code=500)
        
    @post(path="/upload", sync_to_thread=True)
    def upload_file(
        self,
        data: Annotated[UploadFileRequest, Body(media_type=RequestEncodingType.MULTI_PART)]
    ) -> FileMetadata:
        try:
            bucket_name = data.bucket_name
            if not minio_storage_provider.bucket_exists(bucket_name):
                error = RESTAPIError(
                    error="Bucket not found",
                    error_description=f"Bucket {bucket_name} does not exist"
                )
                return Response(content=error, status_code=404)
            file_stream = data.file.file
            minio_storage_provider.upload_file(
                bucket_name=bucket_name,
                object_name=data.object_name,
                data_stream=file_stream
            )
            file_info = minio_storage_provider.get_file_metadata(
                object_name=data.object_name,
                bucket_name=bucket_name
            )
            return FileMetadata(
                bucket_name=file_info['bucket_name'],
                object_name=file_info['object_name'],
                size=file_info['size'],
                last_modified=file_info['last_modified'],
                content_type=file_info['content_type'],
                etag=file_info['etag']
            )
        except Exception as e:
            error_message = RESTAPIError(
                error=str(e),
                error_description="An error occurred while uploading the file"
            )
            return Response(content=error_message, status_code=500)
        
    
        
    @delete(path="/delete/{file_path:path}", sync_to_thread=True)
    def delete_file(
        self,
        file_path: str,
        request: Request,
    ) -> None:
        """
        Delete a single file from MinIO.

        This endpoint deliberately refuses prefix (folder) deletion —
        MinIO "folders" that correspond to datasets / experiments /
        sensors / etc. are owned by DB entities, and wiping the files
        without cleaning up the DB rows leaves dangling ``record_file``
        references. Delete via the entity's DELETE endpoint instead;
        that cascades to MinIO safely.
        """
        try:
            bucket_name = file_path.split('/')[1]
            if not minio_storage_provider.bucket_exists(bucket_name):
                error = RESTAPIError(
                    error="Bucket not found",
                    error_description=f"Bucket {bucket_name} does not exist"
                )
                return Response(content=error, status_code=404)
            object_name = '/'.join(file_path.split('/')[2:])
            # Models (weights, their training records, datasets) are shared
            # by every experiment: only admins delete them.
            if object_name.startswith("Models/"):
                admin_only(request)

            file_exists = minio_storage_provider.file_exists(
                object_name=object_name,
                bucket_name=bucket_name
            )
            if not file_exists:
                return Response(
                    content=RESTAPIError(
                        error="Not found",
                        error_description=(
                            f"No file at {file_path}. Folder (prefix) deletion "
                            "is not allowed here — delete the owning entity "
                            "(dataset, experiment, sensor, …) instead."
                        ),
                    ),
                    status_code=404,
                )

            is_deleted = minio_storage_provider.delete_file(
                object_name=object_name,
                bucket_name=bucket_name
            )
            if not is_deleted:
                return Response(
                    content=RESTAPIError(
                        error="File deletion failed",
                        error_description=f"Failed to delete file {file_path}"
                    ),
                    status_code=500,
                )
            # After a successful MinIO delete, drop the matching
            # experiment_files row so the DB doesn't keep a dangling
            # pointer at the now-gone object. The chunked-upload finaliser
            # at `_record_experiment_file` is the only writer of these
            # rows; it keys on (bucket, object_name) which is also our
            # unique constraint — so the DELETE is at-most-one-row.
            _drop_experiment_file_row(bucket_name, object_name)
            return None
        except HTTPException:
            raise
        except Exception as e:
            error_message = RESTAPIError(
                error=str(e),
                error_description="An error occurred while deleting the file"
            )
            return Response(content=error_message, status_code=500)

    @post(path="/delete_many", sync_to_thread=True)
    def delete_many(self, data: dict) -> Response:
        """Delete selected files (e.g. images picked in the viewer).

        Body: ``{"objects": [object names in the default bucket]}``.
        Each is removed exactly like ``DELETE /delete/{path}``: the MinIO
        object, then its ``experiment_files`` pointer row, so the owning
        dataset's file count stays right. Folder (prefix) paths are refused.
        Reports per-object outcomes rather than stopping at the first
        failure: ``{"deleted": [...], "failed": [{"object", "error"}]}``.
        """
        objects = [o for o in (data.get("objects") or []) if isinstance(o, str)]
        if not objects:
            return Response(
                content=RESTAPIError(
                    error="No files", error_description="Nothing to delete"
                ),
                status_code=400,
            )
        bucket = minio_storage_config.bucket_name
        deleted: list = []
        failed: list = []
        for obj in objects:
            if not obj or obj.endswith("/"):
                failed.append({"object": obj, "error": "Folder paths can't be deleted here"})
                continue
            try:
                if not minio_storage_provider.file_exists(
                    object_name=obj, bucket_name=bucket
                ):
                    failed.append({"object": obj, "error": "Not found"})
                    continue
                if not minio_storage_provider.delete_file(
                    object_name=obj, bucket_name=bucket
                ):
                    failed.append({"object": obj, "error": "Delete failed"})
                    continue
                _drop_experiment_file_row(bucket, obj)
                deleted.append(obj)
            except Exception as e:  # noqa: BLE001 — reported per object
                failed.append({"object": obj, "error": str(e)})
        return Response(
            content={"deleted": deleted, "failed": failed}, status_code=201
        )

    @post(path="/upload_chunk", sync_to_thread=True)
    def upload_chunk(
        self,
        data: Annotated[ChunkUploadRequest, Body(media_type=RequestEncodingType.MULTI_PART)]
    ) -> ChunkStatusResponse:
        """Receive a single chunk and stream it directly into a MinIO multipart part.

        The first chunk for a given file_identifier initiates the multipart
        upload; each chunk is uploaded as one S3 part (1-indexed); when the
        recorded part count equals total_chunks we ask MinIO to assemble.
        No local-disk buffering on the API container.
        """
        file_id = data.file_identifier
        try:
            chunk_idx = data.chunk_index
            total = data.total_chunks
            part_number = chunk_idx + 1  # S3 parts are 1-indexed
            bucket_name = data.bucket_name or minio_storage_config.bucket_name
            _sweep_stale_sessions()

            # Per-file_identifier lock prevents two parallel "first
            # chunk" requests from each creating a fresh multipart
            # upload + clobbering each other's session dict. Held only
            # for the cheap dict-init path; released before the
            # expensive `upload_part` MinIO write so chunks of the
            # same file can still upload in parallel.
            file_lock = _lock_for_file(file_id)
            with file_lock:
                session = _chunk_uploads.get(file_id)
                if session is not None and not (
                    _session_matches(session, data.object_name, bucket_name)
                    and session["total"] == total
                ):
                    # A leftover session for another destination (or a
                    # different chunking). Joining it would assemble this
                    # file at the old path; start over instead.
                    _chunk_uploads.pop(file_id, None)
                    _abort_session(session)
                    session = None
                if session is None:
                    upload_id = minio_storage_provider.create_multipart_upload(
                        object_name=data.object_name,
                        bucket_name=bucket_name,
                    )
                    session = {
                        "upload_id": upload_id,
                        "bucket_name": bucket_name,
                        "object_name": data.object_name,
                        "parts": {},
                        "total": total,
                        "touched": time.monotonic(),
                    }
                    _chunk_uploads[file_id] = session
                session["touched"] = time.monotonic()

            # Idempotent re-send of an already-uploaded part: skip the upload but
            # still report current progress.
            if part_number not in session["parts"]:
                chunk_bytes = data.file_chunk.file.read()
                etag = minio_storage_provider.upload_part(
                    object_name=session["object_name"],
                    upload_id=session["upload_id"],
                    part_number=part_number,
                    data=chunk_bytes,
                    bucket_name=session["bucket_name"],
                )
                # Mutating `session["parts"]` (a dict) from N threads
                # at once is technically a race — Python's GIL makes
                # individual dict-item writes atomic, but the
                # subsequent `len(...)` check can transiently see a
                # stale view. Re-take the per-file lock for the
                # write + the completeness check so the "did this
                # chunk complete the upload?" decision is consistent.
                with file_lock:
                    session["parts"][part_number] = etag

            with file_lock:
                uploaded_part_numbers = sorted(session["parts"].keys())
                should_finalize = len(uploaded_part_numbers) == total
                if should_finalize:
                    # Pop the session BEFORE actually calling
                    # complete_multipart_upload so a concurrent
                    # idempotent re-send of an already-finalised
                    # chunk doesn't try to finalize a second time.
                    _chunk_uploads.pop(file_id, None)

            if should_finalize:
                # Assemble what MinIO actually holds. A part sent twice at
                # once (a browser retry of a slow chunk) keeps the last
                # write, whose etag need not be the one recorded; assembling
                # with a stale etag fails with InvalidPart.
                try:
                    stored = minio_storage_provider.list_parts(
                        object_name=session["object_name"],
                        upload_id=session["upload_id"],
                        bucket_name=session["bucket_name"],
                    )
                except Exception:
                    logger.exception("list_parts failed; assembling with the recorded etags")
                    stored = dict(session["parts"])
                stale = [n for n, e in session["parts"].items()
                         if n in stored and stored[n].strip('"') != str(e).strip('"')]
                missing = [n for n in range(1, total + 1) if n not in stored]
                if stale:
                    logger.warning("Upload %s: %d recorded part etag(s) differ from MinIO's "
                                   "(e.g. part %s); assembling with MinIO's", session["object_name"],
                                   len(stale), stale[0])
                if missing:
                    # Parts recorded but not stored: ask the client for them
                    # again instead of failing the whole upload.
                    logger.warning("Upload %s: MinIO lacks %d part(s) (e.g. %s); asking the client to "
                                   "send them again", session["object_name"], len(missing), missing[:5])
                    with file_lock:
                        session["parts"] = {n: e for n, e in stored.items()}
                        _chunk_uploads.setdefault(file_id, session)
                    return ChunkStatusResponse(
                        file_identifier=file_id,
                        uploaded_part_numbers=sorted(stored),
                        total_chunks=total,
                        complete=False,
                    )
                try:
                    minio_storage_provider.complete_multipart_upload(
                        object_name=session["object_name"],
                        upload_id=session["upload_id"],
                        parts=list(stored.items()),
                        bucket_name=session["bucket_name"],
                    )
                except Exception:
                    # Put the session back so the client's retry of this
                    # chunk (already stored, so skipped) re-attempts the
                    # assembly. The TTL sweep aborts it if nobody retries.
                    with file_lock:
                        _chunk_uploads.setdefault(file_id, session)
                    raise
                # Phase 9j: write the authoritative pointer row so the
                # experiment-delete cascade can sweep this object by row
                # rather than guessing the path layout. Idempotent on
                # (bucket, object_name) so a retried-completion (e.g.
                # network error on the very last chunk's response) is
                # safe. Failure here is logged but not fatal — the
                # MinIO write already succeeded and we'd rather have an
                # untracked file than fail an upload the user already
                # paid for.
                if data.experiment_id:
                    _record_experiment_file(
                        experiment_id=data.experiment_id,
                        bucket=session["bucket_name"],
                        object_name=session["object_name"],
                        dataset_id=data.dataset_id,
                    )
                    # Cache EXIF GPS for image uploads so the Image
                    # Exclusion + GCP picker map views can render in one
                    # DB hit instead of fanning out HTTP Range requests
                    # to read EXIF in the browser. Lazy backfill in the
                    # /image-gps endpoint covers any image we miss here.
                    if _is_image_object(session["object_name"]):
                        try:
                            gps = _read_image_gps(
                                session["bucket_name"], session["object_name"]
                            )
                            _update_experiment_file_metadata(
                                bucket=session["bucket_name"],
                                object_name=session["object_name"],
                                patch={"gps": gps},
                            )
                        except Exception:
                            pass  # /image-gps backfills it later
                # Session was popped under the lock at the
                # finalize-decision point above; drop the per-file
                # lock too so the dict doesn't grow unbounded.
                with _chunk_uploads_lock:
                    _chunk_uploads_per_id_locks.pop(file_id, None)
                return ChunkStatusResponse(
                    file_identifier=file_id,
                    uploaded_part_numbers=uploaded_part_numbers,
                    total_chunks=total,
                    complete=True,
                )

            return ChunkStatusResponse(
                file_identifier=file_id,
                uploaded_part_numbers=uploaded_part_numbers,
                total_chunks=total,
                complete=False,
            )
        except Exception as e:
            # The session and its stored parts are kept: the client retries
            # the failed chunk, and one bad chunk used to discard every part
            # of a multi-GB upload. A client that gives up sends
            # /abort_upload; one that vanishes is swept after the TTL.
            return Response(
                content=RESTAPIError(error=str(e), error_description="Chunk upload failed"),
                status_code=500,
            )

    @post(path="/check_uploaded_chunks", sync_to_thread=True)
    def check_uploaded_chunks(
        self,
        data: dict,
    ) -> ChunkStatusResponse:
        """Report which part numbers MinIO has stored for this file_identifier.

        If the in-memory session is gone (e.g. API container restarted), we
        cannot recover the upload_id, so resume from MinIO is not possible and
        we report nothing uploaded — the client will start fresh. Parts are
        also withheld when the caller names a different destination
        (``object_name`` / ``bucket_name``) or chunk count than the session:
        they belong to another upload, and skipping them would assemble this
        file at that upload's path.
        """
        file_id = data.get("file_identifier", "")
        total = int(data.get("total_chunks", 0) or 0)
        session = _chunk_uploads.get(file_id)
        object_name = data.get("object_name")
        if session is not None and (
            session["total"] != total
            or (
                object_name is not None
                and not _session_matches(
                    session,
                    object_name,
                    data.get("bucket_name") or minio_storage_config.bucket_name,
                )
            )
        ):
            session = None
        uploaded_part_numbers = sorted(session["parts"].keys()) if session else []
        if session is not None:
            # What MinIO holds, not just what was recorded.
            try:
                stored = minio_storage_provider.list_parts(
                    object_name=session["object_name"],
                    upload_id=session["upload_id"],
                    bucket_name=session["bucket_name"],
                )
                uploaded_part_numbers = sorted(n for n in stored if n in session["parts"])
            except Exception:
                pass
        return ChunkStatusResponse(
            file_identifier=file_id,
            uploaded_part_numbers=uploaded_part_numbers,
            total_chunks=total,
            complete=False,
        )

    @post(path="/register", sync_to_thread=True)
    def register_file(
        self,
        data: FileRegisterRequest,
    ) -> dict:
        """Register an externally-written MinIO object as an
        ``experiment_files`` row (e.g. the amiga worker's extraction
        outputs).

        Idempotent on ``(bucket, object_name)``. Returns the same
        ``status: "ok"`` on first write or re-register, plus whether
        the call actually inserted a row.
        """
        # Same defensive behaviour as the chunked-upload finalize:
        # invalid experiment_id is logged and skipped rather than
        # surfacing a 400, because the caller is a worker mid-job
        # and we don't want a typo to fail the whole extraction.
        _record_experiment_file(
            experiment_id=data.experiment_id,
            bucket=data.bucket,
            object_name=data.object_name,
            dataset_id=data.dataset_id,
        )
        return {
            "status": "ok",
            "bucket": data.bucket,
            "object_name": data.object_name,
        }

    @post(path="/register_batch", sync_to_thread=True)
    def register_files_batch(
        self,
        data: FileRegisterBatchRequest,
    ) -> dict:
        """Bulk-register many MinIO objects against one (experiment,
        dataset) tuple. The amiga worker calls this once at the end
        of its upload phase instead of fanning out hundreds of
        per-file register POSTs — that fan-out was eating 30s+ per
        extraction on top of the actual MinIO writes."""
        inserted = _record_experiment_files_batch(
            experiment_id=data.experiment_id,
            dataset_id=data.dataset_id,
            entries=[(e.bucket, e.object_name) for e in data.files],
        )
        return {
            "status": "ok",
            "submitted": len(data.files),
            "inserted": inserted,
        }

    @post(path="/unregister", sync_to_thread=True)
    def unregister_file(
        self,
        data: FileUnregisterRequest,
    ) -> dict:
        """Drop the ``experiment_files`` row for a MinIO object that
        was removed externally. Logs and continues on miss — the caller
        already deleted the MinIO object, so the row's existence is the
        only state left to clean up."""
        deleted = _unregister_experiment_file(
            bucket=data.bucket,
            object_name=data.object_name,
        )
        return {
            "status": "ok",
            "bucket": data.bucket,
            "object_name": data.object_name,
            "row_deleted": deleted,
        }

    @post(path="/abort_upload", sync_to_thread=True)
    def abort_upload(
        self,
        data: AbortUploadRequest,
    ) -> dict:
        """Cancel an in-progress multipart upload and free its session state."""
        _drop_session(data.file_identifier)
        return {"status": "ok", "file_identifier": data.file_identifier}

    @post(path="/clear_upload_cache", sync_to_thread=True)
    def clear_upload_cache(
        self,
        data: dict,
    ) -> dict:
        """Backwards-compatible alias for /abort_upload."""
        file_id = data.get("file_identifier", "")
        _drop_session(file_id)
        return {"status": "ok", "file_identifier": file_id}

    @get(path="/presign/{file_path:path}", sync_to_thread=True)
    def presign_url(
        self,
        file_path: str,
        expires_seconds: int = 3600,
    ) -> PresignedUrlResponse:
        """Generate a presigned URL for direct file access from MinIO."""
        try:
            bucket_name = file_path.split('/')[1]
            object_name = '/'.join(file_path.split('/')[2:])
            url = minio_storage_provider.get_download_url(
                object_name=object_name,
                bucket_name=bucket_name,
                expires=timedelta(seconds=expires_seconds),
            )
            return PresignedUrlResponse(url=url, expires_in_seconds=expires_seconds)
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="Failed to generate presigned URL"),
                status_code=500,
            )

    @get(path="/list_nested", sync_to_thread=True)
    def list_dirs_nested(self) -> list:
        """Flat list of every file under Raw/ with metadata. The frontend
        groups these into a tree."""
        try:
            bucket = minio_storage_config.bucket_name
            client = minio_storage_provider.client
            objects = client.list_objects(
                bucket_name=bucket, prefix="Raw/", recursive=True
            )
            files = []
            for obj in objects:
                if obj.is_dir:
                    continue
                files.append({
                    'bucket_name': bucket,
                    'object_name': obj.object_name,
                    'size': obj.size or 0,
                    'last_modified': obj.last_modified.isoformat() if obj.last_modified else None,
                    'content_type': obj.content_type,
                })
            return files
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="Failed to list nested files"),
                status_code=500,
            )

    @get(path="/list_nested_processed", sync_to_thread=True)
    def list_dirs_nested_processed(self) -> dict:
        """List all directories nested under Processed/ in a tree structure."""
        try:
            bucket = minio_storage_config.bucket_name
            items = minio_storage_provider.list_files(
                bucket_name=bucket, prefix="Processed/"
            )
            tree = {}
            for object_name in items:
                parts = object_name.split("/")
                if len(parts) >= 6:
                    year = parts[1]
                    experiment = parts[2]
                    location = parts[3]
                    population = parts[4]
                    date = parts[5]
                    tree.setdefault(year, {}).setdefault(experiment, {}).setdefault(
                        location, {}
                    ).setdefault(population, [])
                    if date not in tree[year][experiment][location][population]:
                        tree[year][experiment][location][population].append(date)
            return tree
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="Failed to list nested processed dirs"),
                status_code=500,
            )

    @post(path="/download_zip", sync_to_thread=True)
    def download_zip(self, data: dict) -> Response:
        """Download many files as one ZIP.

        Body: ``{"files": [object names]}`` or ``{"prefix": "..."}`` (every
        object under it), or ``{"entries": [{"object", "name"}]}`` (each object
        under that name in the archive; one object may come several times),
        plus an optional ``"filename"`` for the download.

        The archive is spooled to a temp file rather than built in memory —
        a flight's images run to gigabytes. Entries keep their path relative
        to the common prefix, so same-named files from different dates or
        sensors don't collide. Already-compressed formats are stored, not
        re-deflated. Files that can't be read are listed in MISSING.txt
        inside the archive instead of vanishing silently.
        """
        import posixpath
        import tempfile
        import zipfile

        stored = (".jpg", ".jpeg", ".png", ".tif", ".tiff", ".zip", ".bin", ".gz")
        try:
            bucket = minio_storage_config.bucket_name
            files = [f for f in (data.get("files") or []) if f]
            prefix = data.get("prefix", "") or ""
            # Or entries with their names in the archive ([{"object", "name"}]), the same
            # object more than once allowed: raw frames named by each plot they show.
            entries = [(str(e.get("object") or ""), str(e.get("name") or ""))
                       for e in (data.get("entries") or []) if isinstance(e, dict)]
            entries = [(o, n) for o, n in entries if o and n and ".." not in n and not n.startswith("/")]
            if entries:
                files = [o for o, _ in entries]

            if prefix and not files:
                items = minio_storage_provider.list_files(
                    bucket_name=bucket, prefix=prefix
                )
                files = list(items)

            if not files:
                return Response(
                    content=RESTAPIError(error="No files", error_description="No files to download"),
                    status_code=400,
                )

            root = prefix if prefix and all(f.startswith(prefix) for f in files) else (
                posixpath.commonpath(files) + "/" if len(files) > 1 else posixpath.dirname(files[0]) + "/"
            )
            if root == "/":
                root = ""

            spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
            missing: list = []
            with zipfile.ZipFile(spool, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
                for i, file_path in enumerate(files):
                    arcname = entries[i][1] if entries else (
                        file_path[len(root):] if file_path.startswith(root) else file_path)
                    compress = (
                        zipfile.ZIP_STORED
                        if arcname.lower().endswith(stored)
                        else zipfile.ZIP_DEFLATED
                    )
                    try:
                        stream = minio_storage_provider.download_file_stream(
                            object_name=file_path, bucket_name=bucket
                        )
                        try:
                            with zf.open(
                                zipfile.ZipInfo(arcname) if compress == zipfile.ZIP_STORED else arcname,
                                "w",
                                force_zip64=True,
                            ) as dst:
                                for chunk in stream.stream(1024 * 1024):
                                    dst.write(chunk)
                        finally:
                            stream.close()
                            stream.release_conn()
                    except Exception as e:  # noqa: BLE001 — reported in MISSING.txt
                        missing.append(f"{file_path}: {e}")
                if missing:
                    zf.writestr("MISSING.txt", "\n".join(missing) + "\n")

            size = spool.tell()
            spool.seek(0)
            filename = (data.get("filename") or "download.zip").replace('"', "")
            if not filename.lower().endswith(".zip"):
                filename += ".zip"

            def chunks():
                try:
                    while True:
                        block = spool.read(1024 * 1024)
                        if not block:
                            break
                        yield block
                finally:
                    spool.close()

            return Stream(
                content=chunks(),
                media_type="application/zip",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Content-Length": str(size),
                },
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="Failed to create zip"),
                status_code=500,
            )

    @get(path="/list_paginated/{file_path:path}", sync_to_thread=True)
    def list_files_paginated(
        self,
        file_path: str,
        limit: int = Parameter(default=50, ge=1, le=500),
        offset: int = Parameter(default=0, ge=0),
    ) -> PaginatedFileList:
        try:
            parts = file_path.split('/')
            bucket_name = parts[1] if len(parts) > 1 else parts[0]
            prefix = '/'.join(parts[2:]) if len(parts) > 2 else ''
            if not minio_storage_provider.bucket_exists(bucket_name):
                return Response(
                    content=RESTAPIError(error="Bucket not found", error_description=f"Bucket {bucket_name} does not exist"),
                    status_code=404,
                )
            result = minio_storage_provider.list_files_paginated(
                bucket_name=bucket_name,
                prefix=prefix,
                limit=limit,
                offset=offset,
            )
            files = [
                FileMetadata(
                    bucket_name=f['bucket_name'],
                    object_name=f['object_name'],
                    size=f['size'],
                    last_modified=f['last_modified'],
                    content_type=f.get('content_type'),
                    etag=f.get('etag', ''),
                )
                for f in result['files']
            ]
            return PaginatedFileList(
                files=files,
                total_count=result['total_count'],
                limit=limit,
                offset=offset,
            )
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="An error occurred while listing files"),
                status_code=500,
            )

    @get(path="/thumbnail/{file_path:path}", sync_to_thread=True)
    def get_thumbnail(
        self,
        file_path: str,
        size: int = Parameter(default=200, ge=32, le=800),
    ) -> Stream:
        try:
            from PIL import Image as PILImage

            parts = file_path.split('/')
            bucket_name = parts[1] if len(parts) > 1 else parts[0]
            object_name = '/'.join(parts[2:]) if len(parts) > 2 else ''

            # Check for cached thumbnail
            thumb_object = f".thumbnails/{size}/{object_name}"
            if minio_storage_provider.file_exists(object_name=thumb_object, bucket_name=bucket_name):
                thumb_stream = minio_storage_provider.download_file_stream(
                    object_name=thumb_object, bucket_name=bucket_name
                )
                return Stream(
                    content=thumb_stream.stream(),
                    media_type="image/webp",
                    headers={"Cache-Control": "public, max-age=86400"},
                )

            source_size = (minio_storage_provider.get_file_metadata(
                object_name=object_name, bucket_name=bucket_name
            ) or {}).get("size") or 0
            if source_size > THUMBNAIL_MAX_SOURCE_BYTES:
                return _thumbnail_too_large(
                    f"Source is {source_size} bytes; thumbnails are only made "
                    f"for files up to {THUMBNAIL_MAX_SOURCE_BYTES} bytes"
                )

            # Generate thumbnail. Spool the source to disk past 16 MB
            # instead of holding it all in memory.
            file_stream = minio_storage_provider.download_file_stream(
                object_name=object_name, bucket_name=bucket_name
            )
            source = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
            try:
                shutil.copyfileobj(file_stream, source, 1024 * 1024)
            finally:
                file_stream.close()
                file_stream.release_conn()
            source.seek(0)
            try:
                img = PILImage.open(source)
                # JPEGs can be decoded straight at a reduced scale.
                img.draft("RGB", (size, size))
                # thumbnail() loads the pixels, so the spool can go after.
                img.thumbnail((size, size), PILImage.LANCZOS)
            except PILImage.DecompressionBombError as e:
                return _thumbnail_too_large(str(e))
            finally:
                source.close()

            # Convert to WebP
            thumb_buffer = io.BytesIO()
            img.save(thumb_buffer, format='WEBP', quality=75)
            thumb_buffer.seek(0)

            # Cache the thumbnail in MinIO
            try:
                thumb_bytes = thumb_buffer.getvalue()
                minio_storage_provider.upload_file(
                    object_name=thumb_object,
                    data_stream=io.BytesIO(thumb_bytes),
                    content_type="image/webp",
                    bucket_name=bucket_name,
                )
            except Exception:
                pass  # Cache failure is non-fatal

            thumb_buffer.seek(0)
            return Stream(
                content=thumb_buffer,
                media_type="image/webp",
                headers={"Cache-Control": "public, max-age=86400"},
            )
        except ImportError:
            # Pillow not installed — fall back to full image
            return self.download_file(file_path)
        except Exception as e:
            return Response(
                content=RESTAPIError(error=str(e), error_description="An error occurred while generating thumbnail"),
                status_code=500,
            )
