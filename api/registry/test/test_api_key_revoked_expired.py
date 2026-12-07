"""
Revoked and expired API keys must be rejected on every API-key route, sync
(ApiKey) and async (aapi_key) alike, with the same 401 response as any other
invalid key.
"""

import json
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from account.models import AccountAPIKey
from aws_lambdas.scorer_api_passport.tests.helpers import MockContext
from aws_lambdas.submit_passport.tests.test_submit_passport_lambda import (
    make_test_event,
)
from aws_lambdas.utils import with_api_request_exception_handling

pytestmark = pytest.mark.django_db

INVALID_KEY_BODY = {"detail": "Invalid API Key."}

# Routes authenticated by the sync ApiKey class
SYNC_ROUTES = [
    ("get", "/registry/signing-message"),
    ("get", "/registry/score/SCORER"),
    ("get", "/registry/score/SCORER/ADDRESS"),
    ("get", "/registry/stamps/ADDRESS"),
    ("get", "/registry/stamp-metadata"),
    ("get", "/v2/stamps/SCORER/score/ADDRESS/history"),
    ("get", "/v2/stamps/metadata"),
    ("get", "/v2/stamps/ADDRESS"),
    ("get", "/internal/embed/validate-api-key"),
]

# Routes authenticated by the async aapi_key function
ASYNC_ROUTES = [
    ("post", "/registry/submit-passport"),
    ("get", "/v2/stamps/SCORER/score/ADDRESS"),
    ("get", "/v2/models/score/ADDRESS"),
    ("get", "/passport/analysis/ADDRESS"),
]

# Async routes whose handlers call external services once authenticated, so
# they are only exercised with keys that must be rejected
ASYNC_ROUTES_REJECT_ONLY = {
    "/v2/models/score/ADDRESS",
    "/passport/analysis/ADDRESS",
}


def _create_key(account, state):
    api_key, secret = AccountAPIKey.objects.create_key(
        account=account, name=f"{state} key", historical_endpoint=True
    )
    now = timezone.now()
    if state == "revoked":
        api_key.revoked = True
    elif state == "expired":
        api_key.expiry_date = now - timedelta(days=1)
    elif state == "future_expiry":
        api_key.expiry_date = now + timedelta(days=1)
    api_key.save()
    return secret


def _call(route, community, secret, header):
    method, path = route
    path = path.replace("SCORER", str(community.id)).replace(
        "ADDRESS", community.account.address
    )
    if header == "x-api-key":
        headers = {"HTTP_X-API-Key": secret}
    else:
        headers = {"HTTP_AUTHORIZATION": f"Token {secret}"}

    client = Client()
    if method == "post":
        payload = {"address": community.account.address, "scorer_id": community.id}
        return client.post(
            path, json.dumps(payload), content_type="application/json", **headers
        )
    return client.get(path, **headers)


@pytest.mark.parametrize("header", ["x-api-key", "authorization"])
@pytest.mark.parametrize("state", ["revoked", "expired"])
@pytest.mark.parametrize("route", SYNC_ROUTES + ASYNC_ROUTES)
def test_revoked_or_expired_key_is_rejected(scorer_community, route, state, header):
    secret = _create_key(scorer_community.account, state)

    response = _call(route, scorer_community, secret, header)

    assert response.status_code == 401
    assert response.json() == INVALID_KEY_BODY


@pytest.mark.parametrize("state", ["active", "future_expiry"])
@pytest.mark.parametrize(
    "route",
    SYNC_ROUTES + [r for r in ASYNC_ROUTES if r[1] not in ASYNC_ROUTES_REJECT_ONLY],
)
def test_active_or_unexpired_key_is_accepted(scorer_community, route, state):
    secret = _create_key(scorer_community.account, state)

    response = _call(route, scorer_community, secret, "x-api-key")

    assert response.status_code not in (401, 403)


@pytest.mark.parametrize("state", ["revoked", "expired"])
def test_lambda_wrapper_rejects_revoked_or_expired_key(
    scorer_community_with_binary_scorer, state
):
    community = scorer_community_with_binary_scorer
    secret = _create_key(community.account, state)
    wrapped = with_api_request_exception_handling(lambda *args: {"ok": True})

    ret = wrapped(
        make_test_event(secret, community.account.address, community.id),
        MockContext(),
    )

    assert ret["statusCode"] == 401
    assert ret["body"] == '{"error": "Invalid API Key."}'
