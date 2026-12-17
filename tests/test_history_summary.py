"""A history credential discloses only the latest display metadata for its own scope."""

import secrets
from collections.abc import Iterator
from datetime import datetime, timezone
from http import HTTPStatus
from io import BytesIO
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app_distribution_server import history, storage
from app_distribution_server.app import app
from app_distribution_server.build_info import BuildInfo, Platform
from app_distribution_server.routers.history_router import PRIVATE_HEADERS

SUMMARY = "/api/history/summary"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, base_url="https://test.example", follow_redirects=False) as http:
        yield http


@pytest.fixture
def scope() -> history.Scope:
    return history.Scope(platform=Platform.ios, bundle_id=f"org.example.demo{uuid4().hex}")


def _bearer(scope: history.Scope, *, rotate: bool = False) -> dict[str, str]:
    credential = urlsplit(history.issue_link(scope, rotate=rotate)).fragment
    return {"Authorization": f"Bearer {credential}"}


def _publish(scope: history.Scope, title: str, day: int | None) -> None:
    info = BuildInfo(
        project=scope.project,
        bundle_id=scope.bundle_id,
        platform=scope.platform,
        upload_id=str(uuid4()),
        app_title=title,
        bundle_version="1.2",
        build_number=str(day) if day else None,
        created_at=datetime(2025, 1, day, tzinfo=timezone.utc) if day else None,
        file_size=1,
    )
    storage.save_upload(info, BytesIO(b"x"))


def _denied(client: TestClient, headers: dict[str, str]) -> None:
    response = client.get(SUMMARY, headers=headers)
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert not response.content
    for name, value in PRIVATE_HEADERS.items():
        assert response.headers[name] == value


def test_summary_uses_only_the_latest_build_of_one_history(
    client: TestClient, scope: history.Scope
) -> None:
    other = scope.model_copy(update={"project": "sandbox"})
    android = scope.model_copy(update={"platform": Platform.android})
    first, second, third = _bearer(scope), _bearer(other), _bearer(android)
    _publish(scope, "Demo", 2)
    _publish(scope, "Backfill", 1)
    _publish(other, "Sandbox", 3)
    _publish(android, "Legacy", None)

    response = client.get(SUMMARY, headers=first)
    assert response.status_code == HTTPStatus.OK
    for name, value in PRIVATE_HEADERS.items():
        assert response.headers[name] == value
    assert response.json() == {
        "app_title": "Demo",
        "platform": "iOS",
        "bundle_version": "1.2",
        "build_number": "2",
        "created_at": "2025-01-02T00:00:00+00:00",
    }
    assert client.get(SUMMARY, headers=second).json()["app_title"] == "Sandbox"
    assert client.get(SUMMARY, headers=third).json() == {
        "app_title": "Legacy",
        "platform": "Android",
        "bundle_version": "1.2",
        "build_number": None,
        "created_at": None,
    }


def test_empty_summary_is_json_null(client: TestClient, scope: history.Scope) -> None:
    response = client.get(SUMMARY, headers=_bearer(scope))
    assert response.status_code == HTTPStatus.OK
    assert response.headers["content-type"] == "application/json"
    assert response.json() is None
    for name, value in PRIVATE_HEADERS.items():
        assert response.headers[name] == value


def test_summary_requires_a_current_bearer_for_this_scope(
    client: TestClient, scope: history.Scope
) -> None:
    original = _bearer(scope)
    _publish(scope, "Demo", 1)
    _denied(client, {})
    _denied(client, {"Authorization": original["Authorization"].replace("Bearer ", "Basic ")})
    _denied(client, {"Authorization": f"Bearer {scope.identifier}.{secrets.token_urlsafe(32)}"})
    rotated = _bearer(scope, rotate=True)
    _denied(client, original)
    assert client.get(SUMMARY, headers=rotated).status_code == HTTPStatus.OK
    history.revoke_link(scope)
    _denied(client, rotated)
