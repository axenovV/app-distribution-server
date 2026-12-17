"""History is shared separately from ordinary, single-build installation URLs."""

import asyncio
import json
import re
import secrets
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from io import BytesIO, StringIO
from threading import Barrier
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from starlette.background import BackgroundTasks

from app_distribution_server import config, history, storage
from app_distribution_server.app import app
from app_distribution_server.build_info import BuildInfo, Platform
from tests.test_compatibility import _ipa

DEFAULT = {"X-Auth-Token": config.UPLOADS_SECRET_AUTH_TOKEN}


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, base_url="https://test.example", follow_redirects=False) as http:
        yield http


@pytest.fixture
def bundle() -> str:
    return f"org.example.history{uuid4().hex}"


def _cli(*args: str) -> str:
    output = StringIO()
    with patch.object(sys, "argv", ["history", *args]), redirect_stdout(output):
        history.main()
    return output.getvalue().strip()


def _credential(link: str) -> str:
    url = urlsplit(link)
    assert url.geturl() == f"https://test.example/history#{url.fragment}"
    assert url.fragment
    return url.fragment


def _entries(client: TestClient, link: str) -> list[str]:
    credential = _credential(link)
    response = client.get("/api/history", headers={"Authorization": f"Bearer {credential}"})
    assert response.status_code == HTTPStatus.OK
    assert response.headers["content-type"].startswith("text/html")
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert credential not in response.text
    return re.findall(r'href="/get/([a-zA-Z0-9._-]+)"', response.text)


def _denied(client: TestClient, headers: dict[str, str]) -> None:
    response = client.get("/api/history", headers=headers)
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert "no-store" in response.headers["cache-control"]
    assert not response.content


def _upload(client: TestClient, bundle: str, project: str = "default") -> str:
    response = client.post(
        "/api/upload",
        headers={"X-Auth-Token": config.PROJECT_TOKENS[project]},
        files={"app_file": ("Sample.ipa", _ipa(bundle))},
    )
    assert response.status_code == HTTPStatus.OK
    return response.json()["upload_id"]


def _store(
    bundle: str, number: int, platform: Platform = Platform.ios, *, title: str = "Demo"
) -> str:
    data = str(number).encode()
    info = BuildInfo(
        upload_id=str(uuid4()),
        app_title=title,
        bundle_id=bundle,
        bundle_version="1",
        build_number=str(number),
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=number),
        platform=platform,
        file_size=len(data),
    )
    storage.save_upload(info, BytesIO(data))
    return info.upload_id


def test_history_is_opt_in_and_old_builds_require_add(client: TestClient, bundle: str) -> None:
    previous = _upload(client, bundle)
    legacy = str(uuid4())
    store = storage.filesystem
    store.makedirs(legacy)
    store.writebytes(f"{legacy}/app.ipa", _ipa(bundle))
    store.writetext(
        f"{legacy}/app_info.json",
        json.dumps({"app_title": "Sample", "bundle_id": bundle, "bundle_version": "1.0"}),
    )
    with pytest.raises(SystemExit):
        _cli("add", "ios", bundle, previous)
    link = _cli("create", "ios", bundle)
    assert _entries(client, link) == []
    current = _upload(client, bundle)
    assert _entries(client, link) == [current]

    _cli("add", "ios", bundle, legacy, previous, previous)
    assert _entries(client, link) == [current, previous, legacy]
    latest = client.get(f"/api/bundle/{bundle}/latest_upload", headers=DEFAULT)
    assert latest.json()["upload_id"] == current
    assert client.delete(f"/delete/{previous}", headers=DEFAULT).status_code == HTTPStatus.OK
    assert _entries(client, link) == [current, legacy]
    assert client.get(f"/get/{legacy}").status_code == HTTPStatus.OK


def test_history_requires_separate_bearer_credential(client: TestClient, bundle: str) -> None:
    link = _cli("create", "ios", bundle)
    credential = _credential(link)
    identifier, secret = credential.split(".")
    previous = _upload(client, bundle)
    current = _upload(client, bundle)
    page = client.get(f"/get/{previous}")
    assert page.status_code == HTTPStatus.OK
    assert current not in page.text
    assert "/history" not in page.text
    assert secret not in page.text
    shell = client.get("/history")
    assert shell.status_code == HTTPStatus.OK
    assert "no-store" in shell.headers["cache-control"]
    assert shell.headers["referrer-policy"] == "no-referrer"
    assert previous not in shell.text
    assert current not in shell.text
    assert secret not in shell.text
    assert secret not in storage.filesystem.readtext(f"_indexes/history/{identifier}.json")

    _denied(client, {})
    _denied(client, DEFAULT)
    _denied(client, {"Authorization": f"Bearer {previous}"})
    _denied(client, {"Authorization": f"Basic {credential}"})
    _denied(client, {"Authorization": f"Bearer {identifier}"})
    wrong = ("a" if secret[0] != "a" else "b") + secret[1:]
    _denied(client, {"Authorization": f"Bearer {identifier}.{wrong}"})
    assert _entries(client, link) == [current, previous]


def test_history_renders_build_number_and_escapes_app_name(client: TestClient, bundle: str) -> None:
    link = _cli("create", "ios", bundle)
    _store(bundle, 98765, title="Example <beta> & Test")
    response = client.get("/api/history", headers={"Authorization": f"Bearer {_credential(link)}"})
    assert response.status_code == HTTPStatus.OK
    assert "Example &lt;beta&gt; &amp; Test" in response.text
    assert "98765" in response.text


def test_rotate_revoke_and_reenable(client: TestClient, bundle: str) -> None:
    with pytest.raises(SystemExit):
        _cli("rotate", "ios", bundle)
    link = _cli("create", "ios", bundle)
    first = _upload(client, bundle)
    with pytest.raises(SystemExit):
        _cli("create", "ios", bundle)
    assert _entries(client, link) == [first]

    rotated = _cli("rotate", "ios", bundle)
    assert rotated != link
    _denied(client, {"Authorization": f"Bearer {_credential(link)}"})
    assert _entries(client, rotated) == [first]
    _cli("revoke", "ios", bundle)
    _denied(client, {"Authorization": f"Bearer {_credential(rotated)}"})
    assert client.get(f"/get/{first}").status_code == HTTPStatus.OK
    hidden = _upload(client, bundle)
    assert client.delete(f"/api/delete/{first}", headers=DEFAULT).status_code == HTTPStatus.OK
    restored = _cli("create", "ios", bundle)
    assert _entries(client, restored) == []
    assert client.get(f"/get/{hidden}").status_code == HTTPStatus.OK
    _denied(client, {"Authorization": f"Bearer {_credential(rotated)}"})


def test_scopes_use_project_platform_and_bundle(
    client: TestClient, bundle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(config.PROJECT_TOKENS, "sandbox", secrets.token_urlsafe(32))
    old_other_id = _upload(client, bundle, "sandbox")
    ios = _cli("create", "ios", bundle)
    android = _cli("create", "android", bundle)
    other = _cli("create", "ios", bundle, "--project", "sandbox")
    ios_id = _upload(client, bundle)
    android_id = _store(bundle, 1, Platform.android)
    other_id = _upload(client, bundle, "sandbox")
    unrelated_id = _upload(client, f"{bundle}.other")
    _cli("add", "ios", bundle, old_other_id, "--project", "sandbox")
    for wrong_id in (android_id, other_id, unrelated_id):
        with pytest.raises(SystemExit):
            _cli("add", "ios", bundle, wrong_id)
    with pytest.raises(SystemExit):
        _cli("add", "ios", bundle, ios_id, "--project", "sandbox")
    assert (
        client.delete(f"/api/delete/{other_id}", headers=DEFAULT).status_code
        == HTTPStatus.NOT_FOUND
    )
    assert _entries(client, ios) == [ios_id]
    assert _entries(client, android) == [android_id]
    assert _entries(client, other) == [other_id, old_other_id]


def test_history_cap_keeps_newest_100_and_all_files(client: TestClient, bundle: str) -> None:
    link = _cli("create", "ios", bundle)
    # Publish out of date order, with the oldest upload arriving last.
    order = [*range(1, 102, 2), *range(100, -1, -2)]
    ids = {number: _store(bundle, number) for number in order}
    assert _entries(client, link) == [ids[n] for n in range(101, 1, -1)]
    with pytest.raises(SystemExit):
        _cli("add", "ios", bundle, ids[0])
    for number, upload_id in ids.items():
        assert storage.filesystem.readbytes(f"{upload_id}/app.ipa") == str(number).encode()
    assert client.get(f"/get/{ids[0]}").status_code == HTTPStatus.OK


def test_concurrent_publication_deletion_and_rotation(client: TestClient, bundle: str) -> None:
    scope = history.Scope(platform=Platform.ios, bundle_id=bundle)
    original = history.issue_link(scope)
    removed = _store(bundle, 0)
    workers = 8
    barrier = Barrier(workers + 1, timeout=15)

    def publish(number: int) -> str:
        barrier.wait()
        return _store(bundle, number)

    def rotate() -> str:
        barrier.wait()
        return history.issue_link(scope, rotate=True)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        uploads = [pool.submit(publish, n) for n in range(1, workers)]
        rotated = pool.submit(rotate)
        barrier.wait()
        storage.delete_upload(removed)
        ids = [task.result(timeout=15) for task in uploads]
        link = rotated.result(timeout=15)

    _denied(client, {"Authorization": f"Bearer {_credential(original)}"})
    assert _entries(client, link) == ids[::-1]


def test_delayed_index_does_not_restore_deleted_build(client: TestClient, bundle: str) -> None:
    link = _cli("create", "ios", bundle)
    data = _ipa(bundle)
    info = BuildInfo(
        app_title="Demo",
        bundle_id=bundle,
        upload_id=str(uuid4()),
        file_size=len(data),
        platform=Platform.ios,
        created_at=None,
        bundle_version="1",
    )
    pending = BackgroundTasks()
    storage.save_upload(info, BytesIO(data), pending)
    assert _entries(client, link) == []
    assert client.get(f"/get/{info.upload_id}").status_code == HTTPStatus.OK
    storage.delete_upload(info.upload_id)
    asyncio.run(pending())
    assert _entries(client, link) == []


def test_history_outage_does_not_fail_http_upload(client: TestClient, bundle: str) -> None:
    link = _cli("create", "ios", bundle)
    with patch.object(history, "_write_index", side_effect=TimeoutError()):
        upload_id = _upload(client, bundle)
    assert client.get(f"/get/{upload_id}").status_code == HTTPStatus.OK
    assert _entries(client, link) == []
    _cli("add", "ios", bundle, upload_id)
    assert _entries(client, link) == [upload_id]


def test_s3_history_does_not_inherit_public_artifact_acl(
    monkeypatch: pytest.MonkeyPatch,
    bundle: str,
) -> None:
    s3 = Mock()
    monkeypatch.setattr(storage, "_s3_bucket_prefix", ("bucket", "apps"))
    monkeypatch.setattr(storage, "_s3_client", s3)
    monkeypatch.setattr(storage, "_s3_options", {"ACL": "public-read", "CacheControl": "public"})
    s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    link = _cli("create", "ios", bundle)
    identifier, secret = _credential(link).split(".")
    request = s3.put_object.call_args.kwargs
    assert "ACL" not in request
    assert request["CacheControl"] == "private, no-store"
    assert request["Key"] == f"apps/_indexes/history/{identifier}.json"
    assert secret.encode() not in request["Body"]
