import hashlib

import boto3
import pytest
from moto import mock_aws

from eduverify.storage import LocalStorage, key_for
from eduverify.storage_s3 import S3Storage, make_storage

BUCKET = "eduverify-test"


@pytest.fixture
def store():
    with mock_aws():
        client = boto3.client("s3", region_name="me-central-1",)
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "me-central-1"})
        yield S3Storage(BUCKET, prefix="prod", client=client)


def _key(data: bytes) -> str:
    return key_for(hashlib.sha256(data).hexdigest(), "image/png")


def test_roundtrip_under_prefix_encrypted(store):
    data = b"hello"
    k = store.put(_key(data), data)
    assert store.get(k) == data
    head = store.client.head_object(Bucket=BUCKET, Key="prod/" + k)
    assert head["ServerSideEncryption"] == "AES256"


def test_put_is_idempotent(store):
    data = b"same"
    k = store.put(_key(data), data)
    store.put(k, b"other bytes")  # existing key is never overwritten
    assert store.get(k) == data


def test_delete_and_missing(store):
    data = b"x"
    k = store.put(_key(data), data)
    store.delete(k)
    with pytest.raises(FileNotFoundError):
        store.get(k)


def test_bad_key_rejected(store):
    for bad in ["../etc/passwd", "documents/zz/abc.jpg", "other/key"]:
        with pytest.raises(ValueError):
            store.put(bad, b"x")


def test_make_storage_selection(monkeypatch, tmp_path):
    monkeypatch.delenv("STORAGE", raising=False)
    assert isinstance(make_storage(tmp_path), LocalStorage)
    monkeypatch.setenv("STORAGE", "s3")
    monkeypatch.delenv("S3_BUCKET", raising=False)
    with pytest.raises(ValueError):
        make_storage(tmp_path)
    monkeypatch.setenv("S3_BUCKET", BUCKET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "me-central-1")
    assert make_storage(tmp_path).name == "s3"
