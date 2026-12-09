import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from account.models import Account, Community, Customization, FeaturedCampaign
from scorer.test.conftest import weight_config  # noqa: F401

User = get_user_model()

pytestmark = pytest.mark.django_db


@pytest.fixture
def customization(weight_config):  # noqa: F811
    user = User.objects.create_user(username="campaign-test-user", password="12345")
    account = Account.objects.create(user=user, address="0xCAMPAIGNTEST")
    community = Community.objects.create(
        name="campaign-community", description="Test", account=account
    )
    return Customization.objects.create(path="campaign-test", scorer=community)


@pytest.fixture
def campaigns(db):
    # Two campaigns share an image, so image_tag cannot identify them.
    common = {
        "partner_name": "Partner",
        "image_tag": "shared-image",
        "header_text": "Header",
        "body_text": "Body",
        "destination_url": "https://example.com",
    }
    first = FeaturedCampaign.objects.create(
        **common, audience_label="For builders", details_text="Line one\nLine two"
    )
    second = FeaturedCampaign.objects.create(**common, display_order=1)
    return first, second


def assert_campaigns(response, campaigns):
    assert response.status_code == 200
    returned = response.json()["featuredCampaigns"]
    first, second = campaigns

    # Migrations seed other campaigns, so check uniqueness across all of them
    ids = [c["id"] for c in returned]
    assert len(ids) == len(set(ids))

    by_id = {c["id"]: c for c in returned}
    ours = [by_id[str(first.pk)], by_id[str(second.pk)]]
    assert all(c["imageTag"] == "shared-image" for c in ours)
    assert ours[0]["audienceLabel"] == "For builders"
    assert ours[0]["details"] == "Line one\nLine two"
    assert ours[1]["audienceLabel"] == ""
    assert ours[1]["details"] == ""


def test_base_customization_campaign_ids_are_unique(campaigns):
    assert_campaigns(Client().get("/account/customization"), campaigns)


def test_dashboard_customization_campaign_ids_are_unique(customization, campaigns):
    response = Client().get(f"/account/customization/{customization.path}/")
    assert_campaigns(response, campaigns)


@pytest.mark.django_db
def test_unknown_dashboard_customization_is_not_found():
    response = Client().get("/account/customization/no-such-dashboard/")
    assert response.status_code == 404
    assert response.json() == {"detail": "Customization not found"}
