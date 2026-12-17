import fcntl
import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError
from fs import errors, open_fs, path
from fs.opener.parse import parse_fs_url
from starlette.background import BackgroundTasks

from app_distribution_server.build_info import BuildInfo, LegacyAppInfo, Platform
from app_distribution_server.config import STORAGE_URL
from app_distribution_server.errors import NotFoundError
from app_distribution_server.logger import logger

BUILD_INFO_JSON_FILE_NAME = "build_info.json"
LEGACY_BUILD_INFO_JSON_FILE_NAME = "app_info.json"
INDEXES_DIRECTORY = "_indexes"
PRESIGNED_URL_EXPIRES_IN = int(os.getenv("PRESIGNED_URL_EXPIRES_IN", "3600"))
CHUNK_SIZE = 1024 * 1024

# Keep the original URL syntax, including custom endpoints and S3 folder prefixes.
filesystem = open_fs(STORAGE_URL, create=True)


def _parse_s3_storage_url() -> tuple[str, str] | None:
    if not STORAGE_URL.startswith("s3://"):
        return None
    bucket, _, prefix = parse_fs_url(STORAGE_URL).resource.partition("/")
    return bucket, path.relpath(path.normpath(prefix)).rstrip("/")


_s3_bucket_prefix = _parse_s3_storage_url()


def _create_s3_client():
    if _s3_bucket_prefix is None:
        return None
    url = parse_fs_url(STORAGE_URL)
    return boto3.client(
        "s3",
        endpoint_url=url.params.get("endpoint_url") or os.getenv("AWS_ENDPOINT_URL"),
        region_name=os.getenv("AWS_REGION"),
        aws_access_key_id=url.username or None,
        aws_secret_access_key=url.password or None,
        config=Config(
            connect_timeout=5,
            read_timeout=60,
            retries={"mode": "standard", "total_max_attempts": 3},
        ),
    )


_s3_client = _presign_client = _create_s3_client()
_s3_options = getattr(filesystem, "upload_args", None) or {}
_transfer = TransferConfig(
    multipart_threshold=8 * CHUNK_SIZE,
    multipart_chunksize=8 * CHUNK_SIZE,
    use_threads=False,
    preferred_transfer_client="classic",
)


def _location(filename: str) -> dict[str, str]:
    if _s3_bucket_prefix is None:
        raise RuntimeError("S3 is not configured")
    bucket, prefix = _s3_bucket_prefix
    return {"Bucket": bucket, "Key": path.join(prefix, filename)}


@contextmanager
def _ignore_missing() -> Iterator[None]:
    try:
        yield
    except errors.ResourceNotFound:
        pass
    except ClientError as error:
        if error.response["Error"]["Code"] not in {"NoSuchKey", "NotFound", "404"}:
            raise


def _read(filename: str) -> str | None:
    with _ignore_missing():
        if _s3_client is None:
            return filesystem.readtext(filename)
        with closing(_s3_client.get_object(**_location(filename))["Body"]) as body:
            return body.read().decode("utf-8")
    return None


def _size(filename: str) -> int | None:
    with _ignore_missing():
        if _s3_client is None:
            return filesystem.getsize(filename)
        return _s3_client.head_object(**_location(filename))["ContentLength"]
    return None


def _write(filename: str, content: str) -> None:
    if _s3_client is not None:
        # Do not apply a public artifact ACL or cache policy to the history index.
        options = _s3_options
        if filename.startswith(f"{INDEXES_DIRECTORY}/history/"):
            options = {"CacheControl": "private, no-store"}
        _s3_client.put_object(**_location(filename), Body=content.encode(), **options)
        return

    filesystem.makedirs(path.dirname(filename), recreate=True)
    if not filesystem.hassyspath(filename):
        filesystem.writetext(filename, content)
        return
    # Readers must never see a partially written JSON document or latest pointer.
    target = Path(filesystem.getsyspath(filename))
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        try:
            tmp.write(content.encode())
            tmp.close()
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _remove(filename: str) -> None:
    if _s3_client is None:
        with suppress(errors.ResourceNotFound):
            filesystem.remove(filename)
    else:
        _s3_client.delete_object(**_location(filename))


# Locks are shared by all Uvicorn processes in one container. Stripe by hash to
# bound the file count. Always take the upload lock before the bundle lock.
_lock_dir = Path(tempfile.gettempdir()) / f"app-distribution-{os.getuid()}"
_lock_dir.mkdir(mode=0o700, exist_ok=True)


@contextmanager
def _lock(group: str, name: str, *, shared: bool = False) -> Iterator[None]:
    stripe = hashlib.sha256(name.encode()).hexdigest()[:2]
    filename = _lock_dir / f"{group}-{stripe}"
    fd = os.open(filename, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b"):
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _validate_id(upload_id: str) -> None:
    if upload_id == INDEXES_DIRECTORY or not re.fullmatch(
        r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,255}", upload_id
    ):
        raise NotFoundError()


def get_app_file_path(build_info: BuildInfo) -> str:
    return path.join(build_info.upload_id, build_info.platform.app_file_name)


def save_app_file(build_info: BuildInfo, app_file: BinaryIO) -> None:
    filename = get_app_file_path(build_info)
    app_file.seek(0)
    if _s3_client is not None:
        _s3_client.upload_fileobj(
            Fileobj=app_file, **_location(filename), Config=_transfer, ExtraArgs=_s3_options
        )
    else:
        with filesystem.openbin(filename, "wb") as target:
            shutil.copyfileobj(app_file, target, length=CHUNK_SIZE)

    if _size(filename) != build_info.file_size:
        raise OSError("Uploaded file size mismatch")


def iter_app_file(build_info: BuildInfo) -> Iterator[bytes]:
    """Local download fallback. S3 downloads use a fresh signed URL instead."""
    with filesystem.openbin(get_app_file_path(build_info), "rb") as stream:
        while chunk := stream.read(CHUNK_SIZE):
            yield chunk


def get_app_file_presigned_url(
    build_info: BuildInfo, expires_in: int = PRESIGNED_URL_EXPIRES_IN
) -> str | None:
    if _presign_client is None:
        return None
    return _presign_client.generate_presigned_url(
        "get_object", Params=_location(get_app_file_path(build_info)), ExpiresIn=expires_in
    )


def save_build_info(build_info: BuildInfo) -> None:
    _write(
        path.join(build_info.upload_id, BUILD_INFO_JSON_FILE_NAME),
        build_info.model_dump_json(indent=2),
    )


def migrate_legacy_app_info(upload_id: str) -> BuildInfo:
    raw = _read(path.join(upload_id, LEGACY_BUILD_INFO_JSON_FILE_NAME))
    if raw is None:
        raise NotFoundError()
    file_size = _size(path.join(upload_id, Platform.ios.app_file_name))
    if file_size is None:
        raise NotFoundError()
    legacy = LegacyAppInfo.model_validate_json(raw)
    info = BuildInfo(
        **legacy.model_dump(),
        upload_id=upload_id,
        file_size=file_size,
        created_at=None,
        platform=Platform.ios,
    )
    save_build_info(info)
    return info


def _read_build_info(upload_id: str) -> BuildInfo:
    raw = _read(path.join(upload_id, BUILD_INFO_JSON_FILE_NAME))
    if raw is None:
        return migrate_legacy_app_info(upload_id)
    info = BuildInfo.model_validate_json(raw)
    if info.upload_id != upload_id or _size(get_app_file_path(info)) != info.file_size:
        raise NotFoundError()
    return info


def load_build_info(upload_id: str) -> BuildInfo:
    _validate_id(upload_id)
    with _lock("upload", upload_id, shared=True):
        return _read_build_info(upload_id)


def get_latest_upload_by_bundle_id_filepath(bundle_id: str, project: str = "default") -> str:
    root = INDEXES_DIRECTORY
    if project != "default":
        root = path.join(root, "projects", project)
    return path.join(root, "latest_upload_by_bundle_id", f"{bundle_id}.txt")


def get_latest_upload_id_by_bundle_id(bundle_id: str, project: str = "default") -> str | None:
    latest = get_latest_upload_by_bundle_id_filepath(bundle_id, project)
    with _lock("bundle", latest, shared=True):
        return (_read(latest) or "").strip() or None


def _remove_upload(info: BuildInfo) -> None:
    if _s3_client is None:
        with suppress(errors.ResourceNotFound):
            filesystem.removetree(info.upload_id)
        return
    _remove(get_app_file_path(info))
    _remove(path.join(info.upload_id, BUILD_INFO_JSON_FILE_NAME))
    _remove(path.join(info.upload_id, LEGACY_BUILD_INFO_JSON_FILE_NAME))


def delete_upload(upload_id: str) -> None:
    _validate_id(upload_id)
    with _lock("upload", upload_id):
        info = _read_build_info(upload_id)
        latest = get_latest_upload_by_bundle_id_filepath(info.bundle_id, info.project)
        with _lock("bundle", latest):
            if (_read(latest) or "").strip() == upload_id:
                _remove(latest)
        _remove_upload(info)

        try:
            from app_distribution_server.history import record_deletion  # noqa: PLC0415

            record_deletion(info)
        except Exception:
            logger.exception("Could not remove upload %s from history", upload_id)


def _rollback_upload(info: BuildInfo) -> None:
    try:
        _remove_upload(info)
    except Exception:
        logger.exception("Could not clean up incomplete upload %s", info.upload_id)


def _publish(info: BuildInfo, app_file: BinaryIO) -> None:
    # Reserve the ID before enabling rollback, so an ID collision can never
    # trigger removal of an existing build.
    upload_id = info.upload_id
    if _s3_client is None:
        filesystem.makedirs(upload_id, recreate=False)
    elif (
        _size(get_app_file_path(info)) is not None
        or _read(path.join(upload_id, BUILD_INFO_JSON_FILE_NAME)) is not None
    ):
        raise FileExistsError(upload_id)

    try:
        save_app_file(info, app_file)
        save_build_info(info)
    except Exception:
        _rollback_upload(info)
        raise

    latest = get_latest_upload_by_bundle_id_filepath(info.bundle_id, info.project)
    with _lock("bundle", latest):
        try:
            _write(latest, upload_id)
        except Exception:
            # S3 may have committed the PUT even if we lost its response.
            # Check under the same lock. If the read also fails, keep both
            # objects: deleting them could strand a successfully written index.
            if _s3_client is not None and _read(latest) == upload_id:
                return
            _rollback_upload(info)
            raise


def _record_published_build(info: BuildInfo) -> None:
    try:
        from app_distribution_server.history import record_upload  # noqa: PLC0415

        record_upload(info)
    except Exception:
        logger.exception("Could not add upload %s to history", info.upload_id)


def save_upload(
    build_info: BuildInfo, app_file: BinaryIO, background: BackgroundTasks | None = None
) -> BuildInfo:
    _validate_id(build_info.upload_id)
    with _lock("upload", build_info.upload_id):
        _publish(build_info, app_file)
    # A slow history index must never hold the HTTP response or the installation lock.
    if background is None:
        _record_published_build(build_info)
    else:
        background.add_task(_record_published_build, build_info)
    return build_info
