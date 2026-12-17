"""Published history links always resolve to the current interface."""

import re
from http import HTTPStatus
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app_distribution_server import history
from app_distribution_server.app import app
from app_distribution_server.build_info import Platform
from app_distribution_server.page_version import page_version


@pytest.mark.parametrize(
    "asset", ["templates/demo.jinja.html", "static/demo.css", "static/demo.js"]
)
def test_version_tracks_content_across_deployments(tmp_path: Path, asset: str) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    for root in (first, second):
        (root / "templates").mkdir(parents=True)
        (root / "static").mkdir()
        (root / asset).write_text("one")
    version = page_version(first)
    assert re.fullmatch(r"[a-f0-9]{16}", version)
    assert page_version(second) == version
    (second / asset).write_text("two")
    assert page_version(second) != version


def test_stable_and_legacy_links_serve_current_assets() -> None:
    version = page_version(Path(__file__).resolve().parents[1])
    with TestClient(app, base_url="https://test.example", follow_redirects=False) as client:
        page = client.get("/history")
        legacy = client.get("/history?v=2")
        for response in (page, legacy):
            assert response.status_code == HTTPStatus.OK
            assert response.headers["x-page-version"] == version
            assert "no-store" in response.headers["cache-control"]
        assert page.content == legacy.content
        assert re.search(rf'<html\b[^>]*data-version="{version}"', page.text)
        assets = re.findall(r'(?:src|href)="(/static/[^"]+)"', page.text)
        assert f"/static/history.js?v={version}" in assets
        assert f"/static/history.css?v={version}" in assets
        for url in assets:
            assert urlsplit(url).query == f"v={version}"
            assert client.get(url).status_code == HTTPStatus.OK


def test_history_responses_signal_current_version_even_when_access_is_denied() -> None:
    scope = history.Scope(platform=Platform.ios, bundle_id=f"org.example.demo{uuid4().hex}")
    credential = urlsplit(history.issue_link(scope)).fragment
    with TestClient(app, base_url="https://test.example", follow_redirects=False) as client:
        version = client.get("/history").headers["x-page-version"]
        for path in ("/api/history", "/api/history/summary"):
            denied = client.get(path)
            assert denied.status_code == HTTPStatus.NOT_FOUND
            assert denied.headers["x-page-version"] == version
            allowed = client.get(path, headers={"Authorization": f"Bearer {credential}"})
            assert allowed.status_code == HTTPStatus.OK
            assert allowed.headers["x-page-version"] == version
