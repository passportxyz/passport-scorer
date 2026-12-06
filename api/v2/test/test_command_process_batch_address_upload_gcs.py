"""
The batch scoring flow end to end with the GCS default storage, over an
in-memory bucket that, like the real client, only accepts bytes.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import override_settings

from passport.api import DetailedScoreModel, PassportAnalysisDetails
from registry.models import BatchModelScoringRequest, BatchRequestStatus

pytestmark = pytest.mark.django_db(transaction=True)

GCS_STORAGES = {
    "default": {
        "BACKEND": "scorer.storage_backends.GoogleCloudStorage",
        "OPTIONS": {"bucket_name": "bucket", "file_overwrite": False},
    },
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name
        self.content_encoding = None
        self.size = len(bucket.objects.get(name, b""))

    def upload_from_file(self, file, rewind=False, size=None, **kwargs):
        if rewind:
            file.seek(0)
        data = file.read()
        if not isinstance(data, bytes):
            raise TypeError("`data` must be bytes, received", type(data))
        self.bucket.objects[self.name] = data

    def download_to_file(self, file, **kwargs):
        file.write(self.bucket.objects[self.name])


class FakeBucket:
    def __init__(self):
        self.objects = {}

    def blob(self, name, chunk_size=None):
        return FakeBlob(self, name)

    def get_blob(self, name, chunk_size=None):
        return FakeBlob(self, name) if name in self.objects else None


def fake_blob(name, bucket, chunk_size=None):
    return FakeBlob(bucket, name)


@pytest.fixture
def bucket():
    fake_bucket = FakeBucket()
    with (
        patch("storages.backends.gcloud.Client") as client,
        patch("storages.backends.gcloud.Blob", side_effect=fake_blob),
        override_settings(STORAGES=GCS_STORAGES),
    ):
        client.return_value.bucket.return_value = fake_bucket
        yield fake_bucket


def test_batch_scoring_reads_and_writes_through_gcs(bucket):
    analysis = AsyncMock(
        return_value=type(
            "Analysis",
            (),
            {
                "details": PassportAnalysisDetails(
                    models={
                        "aggregate": DetailedScoreModel(
                            score=75,
                            num_transactions=1,
                            first_funder=None,
                            first_funder_amount=None,
                            first_funder_timestamp=None,
                        )
                    }
                )
            },
        )()
    )
    scoring_request = BatchModelScoringRequest.objects.create(
        status=BatchRequestStatus.PENDING.value,
        input_addresses_file=ContentFile(
            "Address\n0xd5680a051302d427efa518238fda2c848eebe715\n",
            name="addresses.csv",
        ),
        model_list="aggregate",
    )
    scoring_request.trigger("score")
    trigger_name = scoring_request.trigger_processing_file.name
    assert json.loads(bucket.objects[trigger_name])["action"] == "score"

    with (
        patch(
            "registry.management.commands.process_batch_model_address_upload.handle_get_analysis",
            analysis,
        ),
        patch(
            "registry.management.commands.process_batch_model_address_upload.BULK_MODEL_SCORE_RETRY_SLEEP",
            0,
        ),
    ):
        call_command("process_batch_model_address_upload", trigger_name)

    scoring_request.refresh_from_db()
    assert scoring_request.status == BatchRequestStatus.DONE.value
    results = bucket.objects[scoring_request.results_file.name].decode()
    assert results.splitlines()[0] == "Address,Result"
    assert "0xd5680a051302d427efa518238fda2c848eebe715" in results
