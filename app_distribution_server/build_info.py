import os
import plistlib
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from enum import Enum
from typing import BinaryIO
from uuid import uuid4
from xml.parsers.expat import ExpatError

from androguard.core.apk import APK, get_apkid
from pydantic import BaseModel, Field, field_validator

from app_distribution_server.errors import InvalidFileTypeError


class Platform(str, Enum):
    ios = "ios"
    android = "android"

    @property
    def display_name(self):
        match = {
            self.ios: "iOS",
            self.android: "Android",
        }
        return match[self]

    @property
    def app_file_name(self):
        match = {
            self.ios: "app.ipa",
            self.android: "app.apk",
        }
        return match[self]


class LegacyAppInfo(BaseModel):
    """
    This was the structure used by v1.
    We keep this model unchanged in order to perform the migration from the old app_info.json fle.
    """

    app_title: str
    bundle_id: str
    bundle_version: str

    @field_validator("bundle_id")
    def validate_bundle_id(cls, v):
        if not re.match(r"^[a-zA-Z0-9\.\-\_]{1,256}$", v):
            raise ValueError(
                "Bundle ID can only contain alphanumeric characters, dots, hyphens and underscores."
            )
        return v


class UploadResponse(LegacyAppInfo):
    """Preserve the exact JSON contract for existing integrations."""

    upload_id: str
    file_size: int
    created_at: datetime | None
    platform: Platform


class BuildInfo(UploadResponse):
    build_number: str | None = None
    project: str = Field(default="default", pattern=r"^[a-zA-Z0-9_-]{1,64}$")

    @property
    def human_file_size(self) -> str:
        one_kb = 1024
        if self.file_size is None:
            return "unknown size"

        if self.file_size < one_kb:
            return f"{self.file_size}B"

        if self.file_size < one_kb**2:
            return f"{self.file_size / one_kb:.2f}KB"

        if self.file_size < one_kb**3:
            return f"{self.file_size / one_kb**2:.2f}MB"

        return f"{self.file_size / one_kb**3:.2f}GB"


# Keep only the small manifest in memory, even when a build contains extensions.
MAX_PLIST_SIZE = 4 * 1024 * 1024
MAX_APK_METADATA_SIZE = 64 * 1024 * 1024
CHUNK_SIZE = 1024 * 1024


def _ios_metadata(stream: BinaryIO) -> tuple[str, str, str, str | None]:
    with zipfile.ZipFile(stream) as archive:
        plists = [
            entry for entry in archive.infolist() if entry.filename.endswith(".app/Info.plist")
        ]
        if not plists:
            raise InvalidFileTypeError()
        # Prefer Payload/<app>.app over embedded watch apps, keep older layouts readable.
        main = min(plists, key=lambda entry: entry.filename.count("/"))
        if main.file_size > MAX_PLIST_SIZE:
            raise InvalidFileTypeError()
        info = plistlib.loads(archive.read(main))
        if not isinstance(info, dict):
            raise InvalidFileTypeError()
        title = info.get("CFBundleDisplayName") or info.get("CFBundleName")
        if not title:
            raise InvalidFileTypeError()
        number = info.get("CFBundleVersion")
        return (
            info["CFBundleIdentifier"],
            title,
            info["CFBundleShortVersionString"],
            str(number) if number is not None else None,
        )


def _android_metadata(stream: BinaryIO) -> tuple[str, str, str, str | None]:
    # Androguard loads its input into memory. Give it just the entries it
    # needs for the name and versions. Save the original, signed APK unchanged.
    with tempfile.NamedTemporaryFile(suffix=".apk") as target:
        with zipfile.ZipFile(stream) as archive, zipfile.ZipFile(target, "w") as metadata:
            for name in ("AndroidManifest.xml", "resources.arsc"):
                if name == "resources.arsc" and name not in archive.namelist():
                    continue
                entry = archive.getinfo(name)
                if entry.file_size > MAX_APK_METADATA_SIZE:
                    raise InvalidFileTypeError()
                with archive.open(entry) as source, metadata.open(name, "w") as output:
                    shutil.copyfileobj(source, output, CHUNK_SIZE)
        target.flush()
        try:
            bundle_id, number, version = get_apkid(target.name)
            title = APK(target.name).get_app_name()
        except (IndexError, TypeError, AttributeError) as exc:
            raise InvalidFileTypeError() from exc
        return bundle_id, title, version, number


def get_build_info(platform: Platform, stream: BinaryIO) -> BuildInfo:
    file_size = stream.seek(0, os.SEEK_END)
    stream.seek(0)

    try:
        if platform == Platform.ios:
            bundle_id, title, version, number = _ios_metadata(stream)
        else:
            bundle_id, title, version, number = _android_metadata(stream)
        return BuildInfo(
            upload_id=str(uuid4()),
            platform=platform,
            app_title=title,
            bundle_id=bundle_id,
            bundle_version=version,
            build_number=number,
            created_at=datetime.now(timezone.utc),
            file_size=file_size,
        )
    except (
        zipfile.BadZipFile,
        plistlib.InvalidFileException,
        ExpatError,
        KeyError,
        ValueError,
        RuntimeError,
    ) as exc:
        raise InvalidFileTypeError() from exc
    finally:
        stream.seek(0)
