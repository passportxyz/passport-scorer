"""
Per-tier rate limits on the v2 API with RATELIMIT_ENABLE on. Each tier is
filled to its limit through check_rate_limit (cheap Redis increments), then the
next request must be refused, over HTTP where the endpoint allows it.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from django.test import Client, RequestFactory, override_settings
from django_ratelimit.exceptions import Ratelimited

from account.models import AccountAPIKey, AnalysisRateLimits, RateLimits
from registry.api.utils import check_rate_limit

pytestmark = pytest.mark.django_db

ADDRESS = "0xd49e5a2c0EF6ca8B5A826c93e1c4720026da565D"
STAMPS_PATH = "/v2/stamps/metadata"
MODELS_PATH = f"/v2/models/score/{ADDRESS}"

TIER_LIMITS = [
    (RateLimits.TIER_1, 125),
    (RateLimits.TIER_2, 350),
    (RateLimits.TIER_3, 2000),
]
ANALYSIS_TIER_LIMITS = [
    (AnalysisRateLimits.TIER_1, 15),
    (AnalysisRateLimits.TIER_2, 350),
    (AnalysisRateLimits.TIER_3, 2000),
]


@pytest.fixture(autouse=True)
def frozen_window(mocker):
    # django_ratelimit uses fixed windows; a rollover mid-test would reset the count.
    mocker.patch(
        "django_ratelimit.core.time", MagicMock(time=MagicMock(return_value=1.765e9))
    )


def create_key(account, rate_limit="", analysis_rate_limit=""):
    api_key, secret = AccountAPIKey.objects.create_key(
        account=account,
        name="tier test",
        rate_limit=rate_limit,
        analysis_rate_limit=analysis_rate_limit,
    )
    return api_key, secret


def use_up(api_key, path, times):
    request = RequestFactory().get(path)
    request.api_key = api_key
    for _ in range(times):
        check_rate_limit(request)
    return request


@override_settings(RATELIMIT_ENABLE=True)
@pytest.mark.parametrize("tier,limit", TIER_LIMITS, ids=lambda t: str(t))
def test_standard_tier_allows_its_limit_then_returns_429(scorer_account, tier, limit):
    api_key, secret = create_key(scorer_account, rate_limit=tier.value)
    use_up(api_key, STAMPS_PATH, limit - 1)
    client = Client()

    assert client.get(STAMPS_PATH, HTTP_X_API_KEY=secret).status_code == 200
    assert client.get(STAMPS_PATH, HTTP_X_API_KEY=secret).status_code == 429


@override_settings(RATELIMIT_ENABLE=True)
@pytest.mark.parametrize("tier,limit", ANALYSIS_TIER_LIMITS, ids=lambda t: str(t))
def test_analysis_tier_allows_its_limit_then_returns_429(
    scorer_account, mocker, tier, limit
):
    mocker.patch(
        "v2.api.api_models.handle_get_analysis",
        AsyncMock(
            return_value={
                "address": ADDRESS,
                "details": {"models": {"ethereum_activity": {"score": 50}}},
            }
        ),
    )
    api_key, secret = create_key(
        scorer_account,
        rate_limit=RateLimits.TIER_1.value,
        analysis_rate_limit=tier.value,
    )
    use_up(api_key, MODELS_PATH, limit - 1)
    client = Client()

    assert client.get(MODELS_PATH, HTTP_X_API_KEY=secret).status_code == 200
    assert client.get(MODELS_PATH, HTTP_X_API_KEY=secret).status_code == 429
    # The analysis budget is separate from the standard one.
    assert client.get(STAMPS_PATH, HTTP_X_API_KEY=secret).status_code == 200


@override_settings(RATELIMIT_ENABLE=True)
def test_unlimited_tier_is_never_limited(scorer_account):
    api_key, secret = create_key(scorer_account)
    request = use_up(api_key, STAMPS_PATH, 2001)

    assert request.limited is False
    assert Client().get(STAMPS_PATH, HTTP_X_API_KEY=secret).status_code == 200


@override_settings(RATELIMIT_ENABLE=True)
def test_check_rate_limit_raises_ratelimited_past_the_limit(scorer_account):
    api_key, _ = create_key(scorer_account, rate_limit=RateLimits.TIER_1.value)
    request = use_up(api_key, STAMPS_PATH, 125)

    with pytest.raises(Ratelimited):
        check_rate_limit(request)
