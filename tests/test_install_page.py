"""Public installation pages should describe just the requested build."""

import re
import secrets
from collections.abc import Iterator
from datetime import datetime, timezone
from html import escape, unescape
from io import BytesIO
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app_distribution_server import config, history, storage
from app_distribution_server.app import app
from app_distribution_server.build_info import BuildInfo, Platform
from app_distribution_server.page_version import PAGE_VERSION
from app_distribution_server.qrcode import get_qr_code_svg
from tests.test_compatibility import BASE_URL, _existing_link, _ipa, _read


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, base_url=BASE_URL, follow_redirects=False) as http:
        yield http


def _install_page(client: TestClient, path: str, platform: Platform) -> str:
    response = _read(client, path, "text/html")
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in response.headers["x-robots-tag"]
    html = response.text
    assert '<html lang="ru">' in html
    for asset in ("build.css", "install.css", "install.js"):
        assert f'"/static/{asset}?v={PAGE_VERSION}"' in html
    if platform == Platform.ios:
        target = f"itms-services://?action=download-manifest&url={BASE_URL}{path}/app.plist"
        label = "Установить на iPhone"
        assert "Скачать APK" not in html
    else:
        target = f"{BASE_URL}{path}/app.apk"
        label = "Скачать APK"
        assert "Установить на iPhone" not in html
        assert "itms-services:" not in html

    links = re.findall(r'<a\b[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>', html, re.DOTALL)
    assert any(unescape(href) == target and label in body for href, body in links)
    assert all(urlsplit(href).path != "/history" for href, _ in links)
    assert "/api/history" not in html
    assert get_qr_code_svg(target) in html
    assert "None" not in html
    return html


@pytest.mark.parametrize(
    ("platform", "legacy"),
    [(Platform.ios, True), (Platform.ios, False), (Platform.android, False)],
    ids=["v1-ios-without-date", "v2-ios", "v2-android"],
)
def test_published_links_without_build_number(
    client: TestClient, platform: Platform, legacy: bool
) -> None:
    bundle = f"org.example.old{uuid4().hex}"
    data = _ipa(bundle) if platform == Platform.ios else b"existing Android package"
    path = _existing_link(bundle, data, platform.value, legacy=legacy)
    html = _install_page(client, path, platform)
    assert "Sample App" in html
    assert ">1.2</" in html
    assert 'class="number"' not in html
    if legacy:
        assert "<time " not in html
    else:
        assert "2025-01-02" in html


@pytest.mark.parametrize("platform", [Platform.ios, Platform.android])
def test_new_page_escapes_title_and_hides_private_context(
    client: TestClient, platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = f"internal-{uuid4().hex}"
    upload_token = secrets.token_urlsafe(32)
    monkeypatch.setitem(config.PROJECT_TOKENS, project, upload_token)
    bundle = f"org.example.test{uuid4().hex}"
    scope = history.Scope(project=project, platform=platform, bundle_id=bundle)
    history_secret = urlsplit(history.issue_link(scope)).fragment.split(".")[1]
    title = "Приложение" * 40 + " <strong>Тест</strong> & QA"
    data = _ipa(bundle) if platform == Platform.ios else b"Android package"
    info = BuildInfo(
        upload_id=str(uuid4()),
        app_title=title,
        bundle_id=bundle,
        bundle_version="7.4.3",
        build_number="985431",
        created_at=datetime(2026, 8, 24, 10, 30, tzinfo=timezone.utc),
        platform=platform,
        file_size=len(data),
        project=project,
    )
    storage.save_upload(info, BytesIO(data))

    html = _install_page(client, f"/get/{info.upload_id}", platform)
    assert f"<h1>{escape(title)}</h1>" in html
    assert "<strong>Тест</strong>" not in html
    assert "7.4.3" in html
    assert "(985431)" in html
    assert "2026-08-24" in html
    for private_value in (bundle, project, upload_token, scope.identifier, history_secret):
        assert private_value not in html
