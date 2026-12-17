"""A shared link can gain members without expanding an individual link's scope."""

import hashlib
import re
import sys
from collections.abc import Iterator
from http import HTTPStatus
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app_distribution_server import history, history_group, storage
from app_distribution_server.app import app
from app_distribution_server.build_info import Platform
from tests.test_history import _store

GROUP = "/api/history/group"
ENTRIES = "/api/history"
SUMMARY = "/api/history/summary"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, base_url="https://test.example", follow_redirects=False) as http:
        yield http


def _scope() -> history.Scope:
    return history.Scope(platform=Platform.ios, bundle_id=f"org.example.demo{uuid4().hex}")


@pytest.fixture
def link() -> str:
    return history.issue_link(_scope()) + "~" + urlsplit(history.issue_link(_scope())).fragment


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _digest(link: str) -> str:
    return hashlib.sha256(urlsplit(link).fragment.encode()).hexdigest()


def _members(client: TestClient, link: str) -> list[str]:
    response = client.get(GROUP, headers=_bearer(_digest(link)))
    assert response.status_code == HTTPStatus.OK
    assert "no-store" in response.headers["cache-control"]
    payload = response.json()
    assert set(payload) == {"members"}
    for key in payload["members"]:
        assert re.fullmatch(r"g\.[a-f0-9]{64}\.[a-f0-9]{64}\.[A-Za-z0-9_-]{43}", key)
    return payload["members"]


def _denied(client: TestClient, key: str) -> None:
    for path in (ENTRIES, SUMMARY):
        assert client.get(path, headers=_bearer(key)).status_code == HTTPStatus.NOT_FOUND


def test_group_requires_distinct_active_histories(link: str) -> None:
    single = link.split("~")[0]
    for invalid in (single, single + "~broken", single + "~" + urlsplit(single).fragment):
        with pytest.raises(ValueError):
            history_group.create(invalid)
    scope = _scope()
    combined = single + "~" + urlsplit(history.issue_link(scope)).fragment
    history.revoke_link(scope)
    with pytest.raises(ValueError):
        history_group.create(combined)
    history_group.create(link)
    with pytest.raises(ValueError):
        history_group.create(link)
    with pytest.raises(ValueError):
        history_group.add(link, scope)


def test_same_group_link_exposes_only_added_histories(client: TestClient, link: str) -> None:
    headers = _bearer(_digest(link))
    assert client.get(GROUP, headers=headers).status_code == HTTPStatus.NOT_FOUND
    history_group.create(link.replace("/history#", "/history?v=2#"))
    assert _members(client, link) == []
    scope, other = _scope(), _scope()
    direct = urlsplit(history.issue_link(scope)).fragment
    history.issue_link(other)
    history_group.add(link, scope)
    history_group.add(link, scope)
    (key,) = _members(client, link)
    build = _store(scope.bundle_id, 1, title="Example")
    unrelated = _store(other.bundle_id, 2, title="Unrelated")
    assert client.get(SUMMARY, headers=_bearer(key)).json()["app_title"] == "Example"
    page = client.get(ENTRIES, headers=_bearer(key))
    assert build in page.text and unrelated not in page.text
    assert direct not in page.text
    _denied(client, _digest(link))
    history_group.add(link, other)
    assert set(_members(client, link)) > {key}
    _denied(client, key.replace(scope.identifier, other.identifier))
    for invalid in ("", "invalid", direct, key, _digest(link.split("~")[0])):
        assert client.get(GROUP, headers=_bearer(invalid)).status_code == HTTPStatus.NOT_FOUND
    history_group.remove(link, scope)
    _denied(client, key)
    history_group.add(link, scope)
    assert key not in _members(client, link)
    _denied(client, key)
    grants = _members(client, link)
    history_group.disable(link)
    assert client.get(GROUP, headers=headers).status_code == HTTPStatus.NOT_FOUND
    for grant in grants:
        _denied(client, grant)
    for original in [direct, *urlsplit(link).fragment.split("~")]:
        assert client.get(ENTRIES, headers=_bearer(original)).status_code == HTTPStatus.OK


@pytest.mark.parametrize("rotate", [True, False])
def test_member_access_ends_with_the_underlying_history(
    client: TestClient, link: str, rotate: bool
) -> None:
    scope = _scope()
    history.issue_link(scope)
    history_group.create(link)
    history_group.add(link, scope)
    (key,) = _members(client, link)
    if rotate:
        history.issue_link(scope, rotate=True)
    else:
        history.revoke_link(scope)
    _denied(client, key)


def test_enroll_new_app_with_one_command(
    client: TestClient,
    link: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scope = _scope()
    history_group.create(link)
    monkeypatch.setattr(history_group, "getpass", lambda _: link)
    monkeypatch.setattr(
        sys, "argv", ["history_group", "add", "ios", scope.bundle_id, "--create-history"]
    )
    history_group.main()
    direct = urlsplit(capsys.readouterr().out.strip()).fragment
    (grant,) = _members(client, link)
    assert direct and grant != direct
    group_id = grant.split(".")[1]
    raw = storage.filesystem.readtext(f"_indexes/history/groups/{group_id}.json")
    for secret in [direct, grant, *urlsplit(link).fragment.split("~")]:
        assert secret.split(".")[-1] not in raw
    assert _digest(link) not in raw
    assert scope.bundle_id not in raw
    upload = _store(scope.bundle_id, 1)
    for key in (grant, direct):
        assert upload in client.get(ENTRIES, headers=_bearer(key)).text
    with pytest.raises(SystemExit):
        history_group.main()
    assert _members(client, link) == [grant]
