import pytest
from django.test import RequestFactory, override_settings
from django_structlog.middlewares.request import RequestMiddleware
from django_structlog.signals import bind_extra_request_finished_metadata

from account.models import AccountAPIKey, AnalysisRateLimits, RateLimits
from registry.api.utils import check_rate_limit

pytestmark = pytest.mark.django_db


def request_finished_fields(request):
    log_kwargs = {"code": 200, "request": "GET /"}
    bind_extra_request_finished_metadata.send(
        sender=RequestMiddleware,
        request=request,
        logger=None,
        response=None,
        log_kwargs=log_kwargs,
    )
    return log_kwargs


def rate_checked_request(api_key, path):
    request = RequestFactory().get(path)
    request.api_key = api_key
    check_rate_limit(request)
    return request


@override_settings(RATELIMIT_ENABLE=False)
@pytest.mark.parametrize(
    "path,rate_limit,analysis_rate_limit,expected_rate,expected_tier",
    [
        ("/v2/stamps/metadata", RateLimits.TIER_2.value, "", "350/15m", "TIER_2"),
        ("/v2/stamps/metadata", "", "", "", "UNLIMITED"),
        ("/v2/stamps/metadata", "500/15m", "", "500/15m", "CUSTOM"),
        (
            "/v2/models/score/0x0",
            RateLimits.TIER_3.value,
            AnalysisRateLimits.TIER_1.value,
            "15/15m",
            "TIER_1",
        ),
    ],
)
def test_request_log_gets_key_prefix_and_applied_tier(
    scorer_account, path, rate_limit, analysis_rate_limit, expected_rate, expected_tier
):
    api_key, secret = AccountAPIKey.objects.create_key(
        account=scorer_account,
        name="log test",
        rate_limit=rate_limit,
        analysis_rate_limit=analysis_rate_limit,
    )

    fields = request_finished_fields(rate_checked_request(api_key, path))

    assert fields["api_key_prefix"] == api_key.prefix
    assert secret not in fields.values()
    assert fields["rate_limit"] == expected_rate
    assert fields["rate_limit_tier"] == expected_tier


def test_request_log_is_unchanged_without_an_api_key():
    fields = request_finished_fields(RequestFactory().get("/health/"))

    assert fields == {"code": 200, "request": "GET /"}
