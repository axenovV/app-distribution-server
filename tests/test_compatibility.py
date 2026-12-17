"""HTTP contracts used by previously distributed links and existing CI clients."""

import json
import plistlib
from collections.abc import Iterator
from datetime import datetime
from html import unescape
from http import HTTPStatus
from io import BytesIO
from unittest.mock import Mock
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient

from app_distribution_server import config, storage
from app_distribution_server.app import app
from app_distribution_server.qrcode import get_qr_code_svg
from app_distribution_server.storage import filesystem

BASE_URL = "https://test.example"
AUTH = {"X-Auth-Token": config.UPLOADS_SECRET_AUTH_TOKEN}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as http:
        yield http


@pytest.fixture
def bundle_id() -> str:
    return f"org.example.compat{uuid4().hex}"


def _archive(filename: str, data: bytes) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(filename, data)
    return buffer.getvalue()


def _ipa(bundle_id: str) -> bytes:
    info = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleDisplayName": "Sample App",
        "CFBundleShortVersionString": "1.2",
        "CFBundleVersion": "42",
    }
    return _archive("Payload/Sample.app/Info.plist", plistlib.dumps(info, fmt=plistlib.FMT_BINARY))


def _existing_link(bundle_id: str, data: bytes, platform: str, *, legacy: bool = False) -> str:
    # Write historical formats directly, without invoking the current upload code.
    upload_id = str(uuid4())
    info: dict[str, object] = {
        "app_title": "Sample App",
        "bundle_id": bundle_id,
        "bundle_version": "1.2",
    }
    if not legacy:
        info.update(
            upload_id=upload_id,
            file_size=len(data),
            created_at="2025-01-02T03:04:05Z",
            platform=platform,
        )
    metadata = "app_info.json" if legacy else "build_info.json"
    filename = "app.ipa" if platform == "ios" else "app.apk"
    filesystem.makedirs(upload_id)
    filesystem.writetext(f"{upload_id}/{metadata}", json.dumps(info))
    filesystem.writebytes(f"{upload_id}/{filename}", data)
    return f"/get/{upload_id}"


def _read(client: TestClient, path: str, media_type: str) -> httpx.Response:
    head = client.head(path)
    assert head.status_code == HTTPStatus.OK
    assert not head.content
    response = client.get(path)
    assert response.status_code == HTTPStatus.OK
    assert response.headers["content-type"].startswith(media_type)
    assert head.headers["content-type"] == response.headers["content-type"]
    if media_type == "application/octet-stream":
        assert head.headers["content-length"] == str(len(response.content))
        assert response.headers["content-length"] == str(len(response.content))
        assert response.headers["content-disposition"].startswith("attachment;")
    return response


@pytest.mark.parametrize("legacy", [True, False], ids=["app_info", "build_info"])
def test_existing_ios_link(client: TestClient, bundle_id: str, legacy: bool) -> None:
    ipa = _ipa(bundle_id)
    page = _existing_link(bundle_id, ipa, "ios", legacy=legacy)
    html = _read(client, page, "text/html").text
    install = f"itms-services://?action=download-manifest&url={BASE_URL}{page}/app.plist"
    assert f'href="{install}"' in unescape(html)
    assert get_qr_code_svg(install) in html

    manifest = _read(client, f"{page}/app.plist", "application/xml")
    item = plistlib.loads(manifest.content, fmt=plistlib.FMT_XML)["items"][0]
    assert item["metadata"]["bundle-identifier"] == bundle_id
    assert item["metadata"]["bundle-version"] == "1.2"
    assert item["metadata"]["title"] == "Sample App"
    asset = item["assets"][0]
    assert asset["kind"] == "software-package"
    assert asset["url"] == f"{BASE_URL}{page}/app.ipa"
    assert _read(client, asset["url"], "application/octet-stream").content == ipa
    assert client.get(f"{page}/app.apk").status_code == HTTPStatus.NOT_FOUND


def test_existing_android_link(client: TestClient, bundle_id: str) -> None:
    apk = b"existing Android package"
    page = _existing_link(bundle_id, apk, "android")
    html = _read(client, page, "text/html").text
    install = f"{BASE_URL}{page}/app.apk"
    assert f'href="{install}"' in html
    assert get_qr_code_svg(install) in html
    assert "itms-services:" not in html
    assert _read(client, install, "application/octet-stream").content == apk
    assert client.get(f"{page}/app.plist").status_code == HTTPStatus.NOT_FOUND
    assert client.get(f"{page}/app.ipa").status_code == HTTPStatus.NOT_FOUND


def test_existing_latest_index(client: TestClient, bundle_id: str) -> None:
    page = _existing_link(bundle_id, _ipa(bundle_id), "ios")
    upload_id = page.removeprefix("/get/")
    directory = "_indexes/latest_upload_by_bundle_id"
    filesystem.makedirs(directory, recreate=True)
    filesystem.writetext(f"{directory}/{bundle_id}.txt", upload_id)

    latest = client.get(f"/api/bundle/{bundle_id}/latest_upload", headers=AUTH)
    assert latest.status_code == HTTPStatus.OK
    assert latest.json()["upload_id"] == upload_id
    assert latest.json()["bundle_id"] == bundle_id


@pytest.mark.parametrize(("platform", "filename"), [("ios", "app.ipa"), ("android", "app.apk")])
def test_s3_presigns_only_get(
    client: TestClient,
    bundle_id: str,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    filename: str,
) -> None:
    data = _ipa(bundle_id) if platform == "ios" else b"existing Android package"
    page = _existing_link(bundle_id, data, platform)
    path = f"{page}/{filename}"
    signed_url = "https://storage.example/download?signature=mock"
    s3 = Mock()
    s3.generate_presigned_url.return_value = signed_url
    monkeypatch.setattr(storage, "_s3_bucket_prefix", ("test-bucket", "uploads"))
    monkeypatch.setattr(storage, "_presign_client", s3)

    head = client.head(path)
    assert head.status_code == HTTPStatus.OK
    assert not head.content
    assert head.headers["content-length"] == str(len(data))
    assert head.headers["accept-ranges"] == "bytes"
    s3.generate_presigned_url.assert_not_called()

    response = client.get(path)
    assert response.status_code == HTTPStatus.FOUND
    assert response.headers["location"] == signed_url
    s3.generate_presigned_url.assert_called_once()
    params = s3.generate_presigned_url.call_args.kwargs["Params"]
    assert params == {"Bucket": "test-bucket", "Key": f"uploads/{path.removeprefix('/get/')}"}


@pytest.mark.parametrize("prefix", ["", "/api"], ids=["plaintext", "json"])
def test_upload_latest_and_delete(client: TestClient, bundle_id: str, prefix: str) -> None:
    ipa = _ipa(bundle_id)
    response = client.post(
        f"{prefix}/upload",
        headers=AUTH,
        files={"app_file": ("Sample 1.2(42).ipa", ipa, "application/octet-stream")},
    )
    assert response.status_code == HTTPStatus.OK
    if prefix == "/api":
        assert response.headers["content-type"].startswith("application/json")
        upload_id = str(UUID(response.json()["upload_id"]))
    else:
        assert response.headers["content-type"].startswith("text/plain")
        upload_id = str(UUID(response.text.removeprefix(f"{BASE_URL}/get/")))
        assert response.text == f"{BASE_URL}/get/{upload_id}"

    latest = f"/api/bundle/{bundle_id}/latest_upload"
    info = client.get(latest, headers=AUTH)
    assert info.status_code == HTTPStatus.OK
    payload = info.json()
    assert datetime.fromisoformat(payload["created_at"]).tzinfo is not None
    assert payload == {
        "upload_id": upload_id,
        "bundle_id": bundle_id,
        "bundle_version": "1.2",
        "app_title": "Sample App",
        "platform": "ios",
        "file_size": len(ipa),
        "created_at": payload["created_at"],
    }
    if prefix == "/api":
        assert response.json() == payload
    assert client.get(f"/get/{upload_id}/app.ipa").content == ipa

    delete = f"{prefix}/delete/{upload_id}"
    deleted = client.delete(delete, headers=AUTH)
    assert deleted.status_code == HTTPStatus.OK
    assert deleted.text == "Upload deleted successfully"
    assert client.get(f"/get/{upload_id}").status_code == HTTPStatus.NOT_FOUND
    assert client.get(latest, headers=AUTH).status_code == HTTPStatus.NOT_FOUND
    assert client.delete(delete, headers=AUTH).status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("headers", [{}, {"X-Auth-Token": "wrong"}], ids=["missing", "incorrect"])
def test_protected_routes_reject_invalid_auth(
    client: TestClient, bundle_id: str, headers: dict[str, str]
) -> None:
    ipa = _ipa(bundle_id)
    page = _existing_link(bundle_id, ipa, "ios")
    upload_id = page.removeprefix("/get/")
    latest = f"/api/bundle/{bundle_id}/latest_upload"
    assert client.get(latest, headers=headers).status_code == HTTPStatus.FORBIDDEN
    for prefix in ("", "/api"):
        response = client.post(
            f"{prefix}/upload", headers=headers, files={"app_file": ("Sample.ipa", ipa)}
        )
        assert response.status_code == HTTPStatus.FORBIDDEN
        denied = client.delete(f"{prefix}/delete/{upload_id}", headers=headers)
        assert denied.status_code == HTTPStatus.FORBIDDEN

    assert client.get(latest, headers=AUTH).status_code == HTTPStatus.NOT_FOUND
    assert client.get(f"{page}/app.ipa").content == ipa


@pytest.mark.parametrize("path", ["/upload", "/api/upload"])
@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("app.zip", b"unsupported", id="extension"),
        pytest.param("app.ipa", b"broken zip", id="broken-ipa"),
        pytest.param("app.apk", b"broken zip", id="broken-apk"),
        pytest.param("app.apk", _archive("readme.txt", b"no manifest"), id="missing-manifest"),
        pytest.param("app.ipa", _archive("readme.txt", b"no manifest"), id="missing-plist"),
        pytest.param("app.ipa", _archive("Payload/App.app/Info.plist", b"invalid"), id="bad-plist"),
        pytest.param(
            "app.ipa",
            _archive("Payload/App.app/Info.plist", b"<?xml version='1.0'?><plist><dict>"),
            id="truncated-xml",
        ),
        pytest.param(
            "app.ipa", _archive("Payload/App.app/Info.plist", plistlib.dumps({})), id="empty-plist"
        ),
    ],
)
def test_invalid_build(client: TestClient, path: str, name: str, content: bytes) -> None:
    response = client.post(path, headers=AUTH, files={"app_file": (name, content)})
    assert response.status_code == HTTPStatus.BAD_REQUEST


@pytest.mark.parametrize("path", ["/upload", "/api/upload"])
def test_missing_app_file(client: TestClient, path: str) -> None:
    response = client.post(path, headers=AUTH)
    assert response.status_code == HTTPStatus.UNPROCESSABLE_ENTITY


@pytest.mark.parametrize("suffix", ["", "/app.plist", "/app.ipa", "/app.apk"])
def test_unknown_link(client: TestClient, suffix: str) -> None:
    path = f"/get/{uuid4()}{suffix}"
    assert client.get(path).status_code == HTTPStatus.NOT_FOUND
    assert client.head(path).status_code == HTTPStatus.NOT_FOUND


def test_no_implicit_token_when_unconfigured(
    client: TestClient, bundle_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = _existing_link(bundle_id, _ipa(bundle_id), "ios")
    monkeypatch.setattr(config, "PROJECT_TOKENS", config._project_tokens(""))
    assert config.PROJECT_TOKENS == {}
    response = client.post(
        "/upload", headers=AUTH, files={"app_file": ("App.ipa", _ipa(bundle_id))}
    )
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert client.get(page).status_code == HTTPStatus.OK
