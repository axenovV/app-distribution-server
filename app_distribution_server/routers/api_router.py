import secrets
import time
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, Path, UploadFile
from fastapi.responses import PlainTextResponse
from fastapi.security import APIKeyHeader

from app_distribution_server import config
from app_distribution_server.build_info import BuildInfo, Platform, UploadResponse, get_build_info
from app_distribution_server.errors import InvalidFileTypeError, NotFoundError, UnauthorizedError
from app_distribution_server.logger import logger
from app_distribution_server.storage import (
    delete_upload,
    get_latest_upload_id_by_bundle_id,
    load_build_info,
    save_upload,
)

router = APIRouter(tags=["API"])


def authenticated_project(token: Annotated[str, Depends(APIKeyHeader(name="X-Auth-Token"))]) -> str:
    for project, expected in config.PROJECT_TOKENS.items():
        if secrets.compare_digest(token.encode(), expected.encode()):
            return project
    raise UnauthorizedError()


Project = Annotated[str, Depends(authenticated_project)]


def _upload_app(
    background: BackgroundTasks,
    app_file: Annotated[UploadFile, File(description="An IPA or APK build")],
    project: Project,
) -> BuildInfo:
    name = (app_file.filename or "").lower()
    if name.endswith(".ipa"):
        platform = Platform.ios
    elif name.endswith(".apk"):
        platform = Platform.android
    else:
        raise InvalidFileTypeError()

    started = time.monotonic()
    info = get_build_info(platform, app_file.file)
    info.project = project
    parsed = time.monotonic()
    save_upload(info, app_file.file, background)
    logger.info(
        "Upload ready platform=%s bytes=%s parse_s=%.3f storage_s=%.3f",
        info.platform.value,
        info.file_size,
        parsed - started,
        time.monotonic() - parsed,
    )
    return info


@router.post("/upload", response_class=PlainTextResponse)
def _plaintext_post_upload(build_info: Annotated[BuildInfo, Depends(_upload_app)]) -> str:
    return config.get_absolute_url(f"/get/{build_info.upload_id}")


@router.post("/api/upload", response_model=UploadResponse)
def _json_api_post_upload(build_info: Annotated[BuildInfo, Depends(_upload_app)]) -> BuildInfo:
    return build_info


@router.delete("/api/delete/{upload_id}", response_class=PlainTextResponse)
@router.delete("/delete/{upload_id}", deprecated=True, response_class=PlainTextResponse)
def _api_delete_app_upload(upload_id: str, project: Project) -> str:
    if load_build_info(upload_id).project != project:
        raise NotFoundError()
    delete_upload(upload_id)
    return "Upload deleted successfully"


@router.get("/api/bundle/{bundle_id}/latest_upload", response_model=UploadResponse)
def api_get_latest_upload_by_bundle_id(
    project: Project,
    bundle_id: str = Path(pattern=r"^[a-zA-Z0-9.\-_]{1,256}$"),
) -> BuildInfo:
    upload_id = get_latest_upload_id_by_bundle_id(bundle_id, project)
    if not upload_id:
        raise NotFoundError()
    info = load_build_info(upload_id)
    if info.project != project or info.bundle_id != bundle_id:
        raise NotFoundError()
    return info
