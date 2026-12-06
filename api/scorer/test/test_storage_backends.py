import csv
import os
import subprocess
import sys
from datetime import timedelta
from unittest.mock import MagicMock

from scorer.storage_backends import GoogleCloudStorage


def default_storage_backend(**env):
    environment = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "scorer.settings",
        "AWS_STORAGE_BUCKET_NAME": "",
        "GS_BUCKET_NAME": "",
        **env,
    }
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import django; django.setup(); from django.conf import settings; "
            "print(getattr(settings, 'STORAGES', {}).get('default', {}).get('BACKEND'))",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_default_storage_follows_the_bucket_env():
    assert default_storage_backend() == "django.core.files.storage.FileSystemStorage"
    assert (
        default_storage_backend(AWS_STORAGE_BUCKET_NAME="s3-bucket")
        == "storages.backends.s3.S3Storage"
    )
    assert (
        default_storage_backend(GS_BUCKET_NAME="gcs-bucket")
        == "scorer.storage_backends.GoogleCloudStorage"
    )


def test_url_is_signed_through_iam_without_a_private_key(mocker):
    GoogleCloudStorage._signing_credentials = None
    credentials = MagicMock(valid=False, token="token-1")
    credentials.service_account_email = "runtime@p.iam.gserviceaccount.com"
    mocker.patch(
        "scorer.storage_backends.google.auth.default",
        return_value=(credentials, "p"),
    )
    storage = GoogleCloudStorage(bucket_name="bucket", expiration=timedelta(hours=24))
    storage._client = MagicMock()
    blob = storage._client.bucket.return_value.blob.return_value
    blob.generate_signed_url.return_value = "https://signed"

    assert storage.url("batch_model_scoring_request/results/r.csv") == "https://signed"

    credentials.refresh.assert_called_once()
    storage._client.bucket.return_value.blob.assert_called_once_with(
        "batch_model_scoring_request/results/r.csv"
    )
    assert blob.generate_signed_url.call_args.kwargs == {
        "service_account_email": "runtime@p.iam.gserviceaccount.com",
        "access_token": "token-1",
        "expiration": timedelta(hours=24),
        "version": "v4",
    }
    GoogleCloudStorage._signing_credentials = None


def test_text_mode_reads_return_str_like_the_s3_backend():
    storage = GoogleCloudStorage(bucket_name="bucket")
    storage._client = MagicMock()
    blob = storage._client.bucket.return_value.get_blob.return_value
    blob.download_to_file.side_effect = lambda f: f.write(b"address\n0xabc\n")

    with storage.open("batch_model_scoring_request/address-lists/a.csv", "r") as f:
        assert list(csv.reader(f)) == [["address"], ["0xabc"]]

    with storage.open("batch_model_scoring_request/triggers/t.json", "rb") as f:
        assert f.read() == b"address\n0xabc\n"
