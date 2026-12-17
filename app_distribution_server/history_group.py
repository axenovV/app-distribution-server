"""Extend an existing multi-application history link without changing its URL."""

import argparse
import base64
import hashlib
import hmac
import re
import secrets
from getpass import getpass
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from app_distribution_server import config, history, storage
from app_distribution_server.build_info import BuildInfo, Platform
from app_distribution_server.errors import NotFoundError

MIN_ORIGINALS = 2
MAX_ORIGINALS = 10
MAX_MEMBERS = 50
MEMBER = re.compile(r"g\.([a-f0-9]{64})\.([a-f0-9]{64})\.([a-zA-Z0-9_-]{43})")
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Grant(BaseModel):
    nonce: str = Field(default_factory=lambda: secrets.token_hex(16))
    binding: str = ""

    def secret(self, bearer: str, identifier: str) -> str:
        # A separate read-only capability per membership. Re-adding an application
        # creates a fresh nonce, so a previously shared member link stays revoked.
        data = f"history-member:{identifier}:{self.nonce}".encode()
        mac = hmac.digest(bytes.fromhex(bearer), data, "sha256")
        return base64.urlsafe_b64encode(mac).decode().rstrip("=")

    def valid(self, secret: str, index: history.HistoryIndex) -> bool:
        # Bind to this generation of the direct link without storing its key.
        return index.key_digest is not None and secrets.compare_digest(
            self.binding, _digest(f"{secret}:{index.key_digest}")
        )


class Group(BaseModel):
    originals: list[Digest] = Field(min_length=MIN_ORIGINALS, max_length=MAX_ORIGINALS)
    members: dict[Digest, Grant] = Field(default_factory=dict, max_length=MAX_MEMBERS)


def _path(group_id: str) -> str:
    # This subtree is always private, even with public ACLs for artifacts.
    return f"{storage.INDEXES_DIRECTORY}/history/groups/{group_id}.json"


def _read(group_id: str) -> Group:
    raw = storage._read(_path(group_id))
    if raw is None:
        raise NotFoundError()
    return Group.model_validate_json(raw)


def _parse(link: str) -> tuple[str, list[str]]:
    # Ignore query parameters, including the legacy page version. Only a
    # one-way digest of the complete fragment is sent by the browser.
    url = urlsplit(link)
    keys = url.fragment.split("~")
    if (
        url.path != "/history"
        or not MIN_ORIGINALS <= len(keys) <= MAX_ORIGINALS
        or not all(history.CREDENTIAL.fullmatch(key) for key in keys)
        or len({key.split(".")[0] for key in keys}) != len(keys)
    ):
        raise ValueError("Expected a shared history URL with 2 to 10 distinct applications.")
    return _digest(url.fragment), keys


def create(link: str) -> None:
    bearer, keys = _parse(link)
    group_id = _digest(bearer)
    try:
        for key in keys:
            history.authorized_builds(key)
    except NotFoundError:
        raise ValueError("An original history link is inactive or invalid.") from None
    with storage._lock("groups", group_id):
        if storage._read(_path(group_id)) is not None:
            raise ValueError("This group already exists.")
        group = Group(originals=[key.split(".")[0] for key in keys])
        storage._write(_path(group_id), group.model_dump_json())


def add(link: str, scope: history.Scope, *, create_history: bool = False) -> None:
    bearer, _ = _parse(link)
    group_id = _digest(bearer)
    identifier = scope.identifier
    with storage._lock("groups", group_id):
        group = _read(group_id)
        if identifier in group.originals:
            raise ValueError("This application is already in the original link.")
        grant = group.members.get(identifier)
        if not grant and len(group.members) >= MAX_MEMBERS:
            raise ValueError("Group is full.")
        if create_history:
            # Print the independent link once, just as the standalone create command does.
            print(history.issue_link(scope))  # noqa: T201
        with storage._lock("history", identifier, shared=True):
            index = history._read_index(identifier)
        if not index.key_digest:
            raise ValueError("Enable history for this application first.")
        if grant and grant.valid(grant.secret(bearer, identifier), index):
            return
        grant = Grant()
        grant.binding = _digest(f"{grant.secret(bearer, identifier)}:{index.key_digest}")
        group.members[identifier] = grant
        storage._write(_path(group_id), group.model_dump_json())


def remove(link: str, scope: history.Scope) -> None:
    bearer, _ = _parse(link)
    group_id = _digest(bearer)
    with storage._lock("groups", group_id):
        group = _read(group_id)
        if not group.members.pop(scope.identifier, None):
            raise ValueError("Not an additional member of this group.")
        storage._write(_path(group_id), group.model_dump_json())


def disable(link: str) -> None:
    bearer, _ = _parse(link)
    group_id = _digest(bearer)
    with storage._lock("groups", group_id):
        storage._remove(_path(group_id))


def members(bearer: str) -> list[str]:
    if not re.fullmatch(r"[a-f0-9]{64}", bearer):
        raise NotFoundError()
    group_id = _digest(bearer)
    with storage._lock("groups", group_id, shared=True):
        group = _read(group_id)
    return [
        f"g.{group_id}.{identifier}.{grant.secret(bearer, identifier)}"
        for identifier, grant in group.members.items()
    ]


def authorized_builds(credential: str) -> list[BuildInfo]:
    match = MEMBER.fullmatch(credential)
    if not match:
        raise NotFoundError()
    group_id, identifier, secret = match.groups()
    with storage._lock("groups", group_id, shared=True):
        grant = _read(group_id).members.get(identifier)
    if not grant:
        raise NotFoundError()
    with storage._lock("history", identifier, shared=True):
        index = history._read_index(identifier)
    if not grant.valid(secret, index):
        raise NotFoundError()
    return index.builds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("create")
    actions.add_parser("disable")
    for action in ("add", "remove"):
        command = actions.add_parser(action)
        command.add_argument("platform", choices=[p.value for p in Platform])
        command.add_argument("bundle_id")
        command.add_argument("--project", default="default", choices=list(config.PROJECT_TOKENS))
        if action == "add":
            command.add_argument("--create-history", action="store_true")
    args = parser.parse_args()
    link = getpass("Shared history URL (hidden): ").strip()
    try:
        if args.action == "create":
            create(link)
        elif args.action == "disable":
            disable(link)
        else:
            scope = history.Scope(
                project=args.project, platform=Platform(args.platform), bundle_id=args.bundle_id
            )
            if args.action == "add":
                add(link, scope, create_history=args.create_history)
            else:
                remove(link, scope)
    except NotFoundError:
        parser.error("Group not found. Register the original shared URL first.")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
