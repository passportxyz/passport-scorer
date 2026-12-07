from unittest.mock import PropertyMock

import pytest
from django.contrib.auth.models import User
from django.db.models.fields.files import FieldFile
from django.test import Client

from ceramic_cache.models import BanList, RevocationList

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_client():
    user = User.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.parametrize(
    "model,url",
    [
        (RevocationList, "/admin/ceramic_cache/revocationlist/"),
        (BanList, "/admin/ceramic_cache/banlist/"),
    ],
)
def test_changelist_links_the_csv_file(admin_client, mocker, model, url):
    model.objects.create(name="list", csv_file="lists/a.csv")
    mocker.patch.object(
        FieldFile,
        "url",
        new_callable=PropertyMock,
        return_value="https://storage.example/lists/a.csv?sig=1",
    )

    response = admin_client.get(url)

    assert response.status_code == 200
    assert (
        b'<a href="https://storage.example/lists/a.csv?sig=1">lists/a.csv</a>'
        in response.content
    )


@pytest.mark.parametrize(
    "model,url",
    [
        (RevocationList, "/admin/ceramic_cache/revocationlist/"),
        (BanList, "/admin/ceramic_cache/banlist/"),
    ],
)
def test_changelist_survives_a_url_that_cannot_be_signed(
    admin_client, mocker, model, url
):
    model.objects.create(name="list", csv_file="lists/a.csv")
    mocker.patch.object(
        FieldFile,
        "url",
        new_callable=PropertyMock,
        side_effect=Exception("Permission iam.serviceAccounts.signBlob denied"),
    )

    response = admin_client.get(url)

    assert response.status_code == 200
    assert b"lists/a.csv (unavailable)" in response.content
