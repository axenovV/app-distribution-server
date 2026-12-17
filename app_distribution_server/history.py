"""One optional, revocable history per upload project, platform and bundle ID."""

import argparse
import hashlib
import re
import secrets
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from app_distribution_server import config, storage
from app_distribution_server.build_info import BuildInfo, Platform
from app_distribution_server.errors import NotFoundError

LIMIT = 100
# A history link contains a non-secret lookup ID plus a random 256-bit secret.
CREDENTIAL = re.compile(r"([a-f0-9]{64})\.([a-zA-Z0-9_-]{43})")


class Scope(BaseModel):
    project: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    platform: Platform
    bundle_id: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,256}$")

    @property
    def identifier(self) -> str:
        value = f"{self.project}/{self.platform.value}/{self.bundle_id}"
        return hashlib.sha256(value.encode()).hexdigest()

    @classmethod
    def for_build(cls, info: BuildInfo) -> "Scope":
        return cls(project=info.project, platform=info.platform, bundle_id=info.bundle_id)


class HistoryIndex(BaseModel):
    key_digest: str | None = None
    builds: list[BuildInfo] = Field(default_factory=list)


def _path(identifier: str) -> str:
    return f"{storage.INDEXES_DIRECTORY}/history/{identifier}.json"


def _read_index(identifier: str) -> HistoryIndex:
    raw = storage._read(_path(identifier))
    if raw is None:
        return HistoryIndex()
    index = HistoryIndex.model_validate_json(raw)
    for build in index.builds:
        storage._validate_id(build.upload_id)
        if Scope.for_build(build).identifier != identifier:
            raise ValueError("Mismatched history scope")
    return index


def _write_index(identifier: str, index: HistoryIndex) -> None:
    storage._write(_path(identifier), index.model_dump_json())


def issue_link(scope: Scope, *, rotate: bool = False) -> str:
    identifier = scope.identifier
    secret = secrets.token_urlsafe(32)
    with storage._lock("history", identifier):
        index = _read_index(identifier)
        if index.key_digest and not rotate:
            raise ValueError("History already enabled. Use rotate to replace the current link.")
        if not index.key_digest and rotate:
            raise ValueError("No active link. Use create first.")
        index.key_digest = hashlib.sha256(secret.encode()).hexdigest()
        _write_index(identifier, index)

    # Fragments stay out of request URLs, reverse proxy logs and Referer headers.
    return config.get_absolute_url(f"/history#{identifier}.{secret}")


def revoke_link(scope: Scope) -> None:
    with storage._lock("history", scope.identifier):
        index = _read_index(scope.identifier)
        if not index.key_digest:
            raise ValueError("No active link for this application.")
        index.key_digest = None
        _write_index(scope.identifier, index)


def authorized_builds(credential: str) -> list[BuildInfo]:
    match = CREDENTIAL.fullmatch(credential)
    if not match:
        raise NotFoundError()
    identifier, secret = match.groups()
    with storage._lock("history", identifier, shared=True):
        index = _read_index(identifier)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    if not index.key_digest or not secrets.compare_digest(index.key_digest, digest):
        raise NotFoundError()
    return index.builds


def _timestamp(info: BuildInfo) -> datetime:
    created_at = info.created_at or datetime.min
    if created_at.tzinfo is None:
        return created_at.replace(tzinfo=timezone.utc)
    return created_at


def _update(info: BuildInfo, *, remove: bool, manual: bool = False) -> bool:
    # Serialize writers across workers, including the management command.
    # Never acquire an upload lock here: deletion holds it before this lock.
    identifier = Scope.for_build(info).identifier
    with storage._lock("history", identifier):
        index = _read_index(identifier)
        builds = [item for item in index.builds if item.upload_id != info.upload_id]
        if remove:
            if len(builds) == len(index.builds):
                return False
        elif index.key_digest:
            # Publication is indexed after the HTTP response. A concurrent delete
            # may have already finished, in which case we must not resurrect it.
            if storage._size(storage.get_app_file_path(info)) != info.file_size:
                return False
            builds.insert(0, info)
            builds.sort(key=_timestamp, reverse=True)
        else:
            return False
        index.builds = builds[:LIMIT]
        if not remove and info not in index.builds:
            if manual:
                raise ValueError(f"Upload is older than the {LIMIT} retained builds.")
            return False
        _write_index(identifier, index)
    return True


def record_upload(info: BuildInfo) -> None:
    _update(info, remove=False)


def record_deletion(info: BuildInfo) -> None:
    _update(info, remove=True)


def include_existing(scope: Scope, upload_id: str) -> None:
    """Explicit opt-in for old links or repairs. Never scan a shared bucket."""
    storage._validate_id(upload_id)
    with storage._lock("upload", upload_id):
        info = storage._read_build_info(upload_id)
        if Scope.for_build(info) != scope:
            raise ValueError("Upload belongs to a different project, platform or app.")
        if not _update(info, remove=False, manual=True):
            raise ValueError("No active link. Use create first.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "rotate", "revoke", "add"])
    parser.add_argument("platform", choices=[p.value for p in Platform])
    parser.add_argument("bundle_id")
    parser.add_argument("--project", default="default", choices=list(config.PROJECT_TOKENS))
    parser.add_argument("upload_ids", nargs="*", help="Only for add. Use IDs from /get/<id>.")
    args = parser.parse_args()
    if (args.action == "add") != bool(args.upload_ids):
        parser.error("Provide one or more upload IDs only for add.")
    try:
        scope = Scope(
            project=args.project, platform=Platform(args.platform), bundle_id=args.bundle_id
        )
        if args.action == "add":
            for upload_id in args.upload_ids:
                include_existing(scope, upload_id)
        elif args.action == "revoke":
            revoke_link(scope)
        else:
            print(issue_link(scope, rotate=args.action == "rotate"))  # noqa: T201
    except NotFoundError:
        parser.error("Upload not found.")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
