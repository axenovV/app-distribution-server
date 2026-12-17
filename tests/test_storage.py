"""Storage contracts for the local backend and a network-free S3 double."""

import sys
from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.stub import ANY, Stubber
from fs.errors import DirectoryExists

from app_distribution_server import storage
from app_distribution_server.build_info import BuildInfo, Platform
from app_distribution_server.errors import NotFoundError


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> Mock:
    callbacks = Mock()
    monkeypatch.setitem(sys.modules, "app_distribution_server.history", callbacks)
    return callbacks


def _build(data: bytes, bundle: str | None = None) -> BuildInfo:
    return BuildInfo(
        app_title="Demo",
        bundle_id=bundle or f"org.example.{uuid4().hex}",
        bundle_version="1",
        file_size=len(data),
        upload_id=str(uuid4()),
        created_at=None,
        platform=Platform.ios,
    )


class _BoundedStream(BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        assert size is not None and 0 < size <= storage.CHUNK_SIZE
        return super().read(size)


def test_local_upload_streams_and_rewinds(history: Mock) -> None:
    data = b"x" * storage.CHUNK_SIZE + b"end"
    stream = _BoundedStream(data)
    stream.seek(20)
    info = _build(data)
    storage.save_upload(info, stream)
    history.record_upload.assert_called_once_with(info)
    assert storage.load_build_info(info.upload_id) == info
    chunks = storage.iter_app_file(info)
    assert next(chunks) == data[: storage.CHUNK_SIZE]
    assert next(chunks) == b"end"
    assert not list(chunks)
    assert storage.get_app_file_presigned_url(info) is None


def test_delete_never_clears_a_newer_latest_and_history_is_best_effort(history: Mock) -> None:
    history.record_upload.side_effect = OSError("history unavailable")
    history.record_deletion.side_effect = OSError("history unavailable")
    first = _build(b"a")
    second = _build(b"b", first.bundle_id)
    storage.save_upload(first, BytesIO(b"a"))
    storage.save_upload(second, BytesIO(b"b"))

    storage.delete_upload(first.upload_id)
    history.record_deletion.assert_called_once_with(first)
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id) == second.upload_id
    assert storage.load_build_info(second.upload_id) == second
    storage.delete_upload(second.upload_id)
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id) is None
    with pytest.raises(NotFoundError):
        storage.load_build_info(second.upload_id)


@pytest.mark.parametrize("failure", ["size", "metadata", "latest"])
def test_failed_upload_rolls_back_without_publishing(
    failure: str, history: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _build(b"old")
    storage.save_upload(first, BytesIO(b"old"))
    second = _build(b"new", first.bundle_id)
    write = storage._write

    def fail_write(filename: str, content: str) -> None:
        if (failure == "latest" and filename.endswith(".txt")) or (
            failure == "metadata" and filename.endswith(".json")
        ):
            raise OSError("write failed")
        write(filename, content)

    monkeypatch.setattr(storage, "_write", fail_write)
    with pytest.raises(OSError):
        storage.save_upload(second, BytesIO(b"n" if failure == "size" else b"new"))
    history.record_upload.assert_called_once_with(first)
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id) == first.upload_id
    assert not storage.filesystem.exists(second.upload_id)
    with pytest.raises(NotFoundError):
        storage.load_build_info(second.upload_id)


def test_duplicate_id_cannot_overwrite_or_rollback_an_existing_build(history: Mock) -> None:
    first = _build(b"old")
    storage.save_upload(first, BytesIO(b"old"))
    with pytest.raises(DirectoryExists):
        storage.save_upload(first, BytesIO(b"new"))
    history.record_upload.assert_called_once_with(first)
    assert b"".join(storage.iter_app_file(first)) == b"old"


def test_incomplete_legacy_upload_is_not_served() -> None:
    info = _build(b"abc")
    storage.save_build_info(info)
    with pytest.raises(NotFoundError):
        storage.load_build_info(info.upload_id)
    storage.filesystem.writebytes(storage.get_app_file_path(info), b"a")
    with pytest.raises(NotFoundError):
        storage.load_build_info(info.upload_id)


def test_s3_preserves_keys_and_publishes_only_after_upload(
    history: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "s3://bucket/nested/apps/?endpoint_url=https%3A%2F%2Fobjects.example"
    monkeypatch.setattr(storage, "STORAGE_URL", url)
    monkeypatch.setattr(storage, "_s3_bucket_prefix", storage._parse_s3_storage_url())
    s3 = Mock()
    factory = Mock(return_value=s3)
    monkeypatch.setattr(storage.boto3, "client", factory)
    monkeypatch.setattr(storage, "_s3_client", storage._create_s3_client())
    assert factory.call_args.kwargs["endpoint_url"] == "https://objects.example"
    data = b"demo"
    info = _build(data)
    stream = BytesIO(data)
    missing = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    s3.head_object.side_effect = [missing, {"ContentLength": len(data)}]
    s3.get_object.side_effect = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    storage.save_upload(info, stream)
    history.record_upload.assert_called_once_with(info)
    request = s3.upload_fileobj.call_args.kwargs
    assert request["Bucket"] == "bucket"
    assert request["Key"] == f"nested/apps/{info.upload_id}/app.ipa"
    assert request["Fileobj"] is stream
    assert not request["Config"].use_threads
    assert [call.kwargs["Key"] for call in s3.put_object.call_args_list] == [
        f"nested/apps/{info.upload_id}/build_info.json",
        f"nested/apps/_indexes/latest_upload_by_bundle_id/{info.bundle_id}.txt",
    ]
    assert [call[0] for call in s3.method_calls][-4:] == [
        "upload_fileobj",
        "head_object",
        "put_object",
        "put_object",
    ]


def test_s3_legacy_keys_and_storage_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(storage, "_s3_bucket_prefix", ("bucket", ""))
    s3 = Mock()
    monkeypatch.setattr(storage, "_s3_client", s3)
    info = _build(b"ipa")
    s3.head_object.return_value = {"ContentLength": info.file_size}
    s3.get_object.side_effect = [
        ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject"),
        {"Body": BytesIO(info.model_dump_json().encode())},
        ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject"),
    ]
    assert storage.load_build_info(info.upload_id) == info
    assert s3.get_object.call_args.kwargs["Key"] == f"{info.upload_id}/app_info.json"
    assert s3.put_object.call_args.kwargs["Key"] == f"{info.upload_id}/build_info.json"
    with pytest.raises(ClientError, match="AccessDenied"):
        storage.load_build_info(info.upload_id)


def test_latest_is_scoped_by_project_and_default_keeps_old_path(history: Mock) -> None:
    first = _build(b"a")
    second = _build(b"b", first.bundle_id).model_copy(update={"project": "team-A"})
    storage.save_upload(first, BytesIO(b"a"))
    storage.save_upload(second, BytesIO(b"b"))
    history.record_upload.assert_called_with(second)

    filename = f"latest_upload_by_bundle_id/{first.bundle_id}.txt"
    assert storage._read(f"_indexes/{filename}") == first.upload_id
    assert storage._read(f"_indexes/projects/team-A/{filename}") == second.upload_id
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id, "team-A") == second.upload_id
    storage.delete_upload(second.upload_id)
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id, "team-A") is None
    assert storage.get_latest_upload_id_by_bundle_id(first.bundle_id) == first.upload_id


@pytest.mark.parametrize("outcome", ["committed", "unknown", "rejected"])
def test_s3_lost_latest_put_response(
    history: Mock, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    s3 = Mock()
    monkeypatch.setattr(storage, "_s3_bucket_prefix", ("bucket", "builds"))
    monkeypatch.setattr(storage, "_s3_client", s3)
    info = _build(b"data")
    missing = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    s3.head_object.side_effect = [missing, {"ContentLength": info.file_size}]
    read_back = {
        "committed": {"Body": BytesIO(info.upload_id.encode())},
        "unknown": TimeoutError("read timed out"),
        "rejected": {"Body": BytesIO(b"earlier-build")},
    }
    s3.get_object.side_effect = [missing, read_back[outcome]]
    s3.put_object.side_effect = [{}, TimeoutError("write timed out")]

    if outcome == "committed":
        storage.save_upload(info, BytesIO(b"data"))
        history.record_upload.assert_called_once_with(info)
    else:
        with pytest.raises(TimeoutError):
            storage.save_upload(info, BytesIO(b"data"))
        history.record_upload.assert_not_called()

    latest = f"builds/_indexes/latest_upload_by_bundle_id/{info.bundle_id}.txt"
    assert s3.get_object.call_args.kwargs["Key"] == latest
    if outcome == "rejected":
        assert s3.delete_object.called
        assert all(
            call.kwargs["Key"].startswith(f"builds/{info.upload_id}/")
            for call in s3.delete_object.call_args_list
        )
    else:
        s3.delete_object.assert_not_called()


def test_real_s3_transfer_splits_upload_and_verifies_size(monkeypatch: pytest.MonkeyPatch) -> None:
    data = b"x" * (9 * storage.CHUNK_SIZE)
    info = _build(data)
    s3 = storage.boto3.client(
        "s3",
        region_name="us-east-1",
        config=Config(signature_version=UNSIGNED),
    )
    monkeypatch.setattr(storage, "_s3_bucket_prefix", ("bucket", "nested"))
    monkeypatch.setattr(storage, "_s3_client", s3)
    location = {"Bucket": "bucket", "Key": f"nested/{info.upload_id}/app.ipa"}
    with Stubber(s3) as stub:
        stub.add_response("create_multipart_upload", {"UploadId": "parts"}, location)
        parts = []
        for number in [1, 2]:
            etag = {"ETag": f"etag-{number}"}
            parts.append({**etag, "PartNumber": number})
            stub.add_response(
                "upload_part",
                etag,
                {**location, "UploadId": "parts", "PartNumber": number, "Body": ANY},
            )
        stub.add_response(
            "complete_multipart_upload",
            {},
            {**location, "UploadId": "parts", "MultipartUpload": {"Parts": parts}},
        )
        stub.add_response("head_object", {"ContentLength": len(data)}, location)
        storage.save_app_file(info, BytesIO(data))
        stub.assert_no_pending_responses()
