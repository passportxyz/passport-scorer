"""
Storage backends that need more than the django-storages defaults.
"""

import io

import google.auth
import google.auth.transport.requests
from django.core.files.base import ContentFile
from storages.backends import gcloud

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GoogleCloudStorage(gcloud.GoogleCloudStorage):
    """
    On Cloud Run the runtime credentials have no private key, so a V4 signed
    URL is signed through the IAM signBlob API as the runtime service account
    instead. That account needs iam.serviceAccounts.signBlob on itself.
    """

    _signing_credentials = None

    def _open(self, name, mode="rb"):
        file = super()._open(name, mode)
        # The S3 backend returns text for mode "r" and this one returns bytes;
        # callers such as the batch scoring command csv-read in mode "r".
        if "r" in mode and "b" not in mode:
            file.file = io.TextIOWrapper(file.file, encoding="utf-8")
        return file

    def _save(self, name, content):
        # The GCS client only uploads bytes, while the S3 backend also encodes
        # str content; the batch trigger and results files are str ContentFiles.
        if isinstance(content.read(0), str):
            content.seek(0)
            content = ContentFile(content.read().encode("utf-8"), name=content.name)
        return super()._save(name, content)

    def url(self, name, parameters=None):
        if self.credentials is None and self.querystring_auth:
            parameters = {**self._iam_signing_parameters(), **(parameters or {})}
        return super().url(name, parameters)

    def _iam_signing_parameters(self):
        credentials = GoogleCloudStorage._signing_credentials
        if credentials is None:
            credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
            GoogleCloudStorage._signing_credentials = credentials
        if not credentials.valid:
            # Refreshing also resolves service_account_email from "default".
            credentials.refresh(google.auth.transport.requests.Request())
        return {
            "service_account_email": credentials.service_account_email,
            "access_token": credentials.token,
        }
