"""
Parity between the router and the Lambda handlers.

For each route the HTTP response served through scorer.lambda_router must be
the response the ALB would build from the handler's result when the handler is
invoked with the equivalent ALB event, and the event the router builds must be
that ALB event. Both calls run on the same single handler thread.
"""

import asyncio
import json
import threading
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest
from django.db import connections
from freezegun import freeze_time

from account.models import AccountAPIKey, AccountAPIKeyAnalytics
from registry.test.test_passport_submission import mock_passport
from scorer import lambda_router as lr
from scorer.test.conftest import (  # noqa: F401
    passport_holder_addresses,
    scorer_account,
    scorer_api_key,
    scorer_community_with_binary_scorer,
    scorer_user,
    ui_scorer,
    weight_config,
)
from scorer.test.lambda_router_helpers import asgi_call
from v2.aws_lambdas.tests.test_models_score_lambda import mock_post_response

pytestmark = pytest.mark.django_db(transaction=True)

ADDRESS = "0x06e3c221011767fe816d0b8f5b16253e43e4af7d"
TRACE = "105445aa7843bc8bf206b12000100000"


# One thread, so that the connection closed after each test is the only one
# the handlers opened.
POOL = lr.HandlerPool(
    threads=1,
    queue_size=4,
    max_abandoned=1,
    on_exhausted=lambda: pytest.fail("a handler timed out"),
)


@pytest.fixture(autouse=True)
def close_handler_thread_connections():
    yield
    POOL.call(connections.close_all)


def alb_event(target, method, path, headers, query=None, body="", b64=False):
    return {
        "requestContext": {
            "elb": {
                "targetGroupArn": f"arn:aws:elasticloadbalancing:local:000000000000:targetgroup/{target.target_group}/lambda-router"
            }
        },
        "httpMethod": method,
        "path": path,
        "queryStringParameters": query or {},
        "headers": headers,
        "body": body,
        "isBase64Encoded": b64,
    }


def analytics_rows():
    try:
        return list(
            AccountAPIKeyAnalytics.objects.order_by("id").values(
                "path",
                "path_segments",
                "query_params",
                "headers",
                "payload",
                "response",
                "error",
                "status_code",
            )
        )
    finally:
        # Runs on asgiref's thread; don't leave its connection open for the
        # next test's flush or the test database teardown.
        connections.close_all()


async def assert_parity(
    app, target, method, path, headers, expected_event, query=b"", body=b""
):
    """
    Serve the request through the router, then call the handler directly with
    the expected ALB event, and check both produce the same HTTP response and
    the same analytics.
    """
    real_handler = app.handlers[target.handler]
    captured = []

    def recorder(event, context):
        captured.append(deepcopy(event))
        return real_handler(event, context)

    router = lr.LambdaRouter(
        app.rules,
        app.django_app,
        {**app.handlers, target.handler: recorder},
        pool=POOL,
    )

    rows_before = await _rows()
    routed = await asgi_call(router, method, path, query, headers, body)
    rows_routed = (await _rows())[len(rows_before) :]

    assert captured == [expected_event]

    direct = POOL.call(
        lr.invoke_handler,
        real_handler,
        deepcopy(expected_event),
        lr.LambdaContext(target, TRACE),
    )
    rows_direct = (await _rows())[len(rows_before) + len(rows_routed) :]

    expected = lr.translate_response(direct)
    expected_headers = expected.headers + [("content-length", str(len(expected.body)))]
    assert routed == (expected.status, expected_headers, expected.body)
    assert rows_routed == rows_direct
    return routed, rows_routed


async def _rows():
    from asgiref.sync import sync_to_async

    return await sync_to_async(analytics_rows)()


def api_headers(api_key, **extra):
    headers = {
        "host": "api.passport.xyz",
        "x-api-key": api_key,
        "user-agent": "parity-test",
        "x-forwarded-for": "203.0.113.7",
        "x-forwarded-proto": "https",
        "x-cloud-trace-context": f"{TRACE}/1;o=1",
    }
    headers.update(extra)
    return headers


@freeze_time("2026-12-01T00:00:00Z")
async def test_v2_stamp_score(
    scorer_api_key, scorer_community_with_binary_scorer, mocker
):
    mocker.patch("registry.atasks.aget_passport", return_value=mock_passport)
    mocker.patch("registry.atasks.validate_credential", return_value=[])
    community_id = scorer_community_with_binary_scorer.id
    path = f"/v2/stamps/{community_id}/score/{ADDRESS}"
    headers = api_headers(scorer_api_key)
    masked = api_headers("***")

    (status, _, body), rows = await assert_parity(
        lr.public_application,
        lr.V2_STAMP_SCORE,
        "GET",
        path,
        list(headers.items()),
        alb_event(lr.V2_STAMP_SCORE, "GET", path, headers),
    )
    assert status == 200
    assert json.loads(body)["address"] == ADDRESS
    assert len(rows) == 1
    assert rows[0]["headers"] == masked
    assert rows[0]["status_code"] == 200


async def test_v2_models_score(scorer_api_key, mocker):
    mocker.patch("passport.api.fetch", side_effect=mock_post_response)
    path = f"/v2/models/score/{ADDRESS}"
    headers = api_headers(scorer_api_key)

    (status, response_headers, body), rows = await assert_parity(
        lr.public_application,
        lr.V2_MODEL_SCORE,
        "GET",
        path,
        list(headers.items()),
        alb_event(
            lr.V2_MODEL_SCORE,
            "GET",
            path,
            headers,
            query={"model": "ethereum_activity"},
        ),
        query=b"model=ethereum_activity",
    )
    assert status == 200
    assert dict(response_headers)["access-control-allow-origin"] == "*"
    assert json.loads(body)["details"]["models"]["ethereum_activity"]["score"] == 75
    assert len(rows) == 1
    assert rows[0]["query_params"] == {"model": "ethereum_activity"}


async def test_passport_analysis(scorer_api_key, mocker):
    mocker.patch("passport.api.fetch", side_effect=mock_post_response)
    path = f"/passport/analysis/{ADDRESS}"
    headers = api_headers(scorer_api_key)

    (status, _, body), rows = await assert_parity(
        lr.public_application,
        lr.PASSPORT_ANALYSIS,
        "GET",
        path,
        list(headers.items()),
        alb_event(
            lr.PASSPORT_ANALYSIS,
            "GET",
            path,
            headers,
            query={"model_list": "ethereum_activity%2Cnft"},
        ),
        query=b"model_list=ethereum_activity%2Cnft",
    )
    # The ALB passes the query undecoded; the handler unquotes it itself
    assert status == 400
    assert json.loads(body) == {
        "error": "Currently, only one model name can be provided at a time"
    }
    assert len(rows) == 1
    assert rows[0]["query_params"] == {"model_list": "ethereum_activity%2Cnft"}


@freeze_time("2026-12-01T00:00:00Z")
async def test_submit_passport(
    scorer_api_key, scorer_community_with_binary_scorer, mocker
):
    mocker.patch("registry.atasks.aget_passport", return_value=mock_passport)
    mocker.patch("registry.atasks.validate_credential", return_value=[])
    path = "/registry/submit-passport"
    headers = api_headers(scorer_api_key, **{"content-type": "application/json"})
    body = json.dumps(
        {"address": ADDRESS, "scorer_id": str(scorer_community_with_binary_scorer.id)}
    )

    (status, _, response_body), rows = await assert_parity(
        lr.public_application,
        lr.SUBMIT_PASSPORT,
        "POST",
        path,
        list(headers.items()),
        alb_event(lr.SUBMIT_PASSPORT, "POST", path, headers, body=body),
        body=body.encode(),
    )
    assert status == 200
    assert json.loads(response_body)["address"] == ADDRESS
    assert len(rows) == 1
    assert rows[0]["payload"] == json.loads(body)


async def test_submit_passport_bad_key():
    path = "/registry/submit-passport"
    headers = api_headers("bad.key", **{"content-type": "application/json"})
    body = json.dumps({"address": ADDRESS, "scorer_id": "1"})

    (status, _, response_body), rows = await assert_parity(
        lr.public_application,
        lr.SUBMIT_PASSPORT,
        "POST",
        path,
        list(headers.items()),
        alb_event(lr.SUBMIT_PASSPORT, "POST", path, headers, body=body),
        body=body.encode(),
    )
    assert status == 401
    assert json.loads(response_body) == {"error": "Invalid API Key."}
    assert rows == []


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("OPTIONS", "/ceramic-cache/authenticate", ""),
        ("POST", "/ceramic-cache/authenticate", "{}"),
        ("POST", "/ceramic-cache/authenticate/v2", '{"message": "x"}'),
    ],
)
async def test_ceramic_cache_authenticate(method, path, body):
    headers = {"host": "api.passport.xyz", "origin": "https://app.passport.xyz"}
    if body:
        headers["content-type"] = "application/json"

    (status, response_headers, response_body), _ = await assert_parity(
        lr.public_application,
        lr.APP_API_AUTHENTICATE,
        method,
        path,
        list(headers.items()),
        alb_event(lr.APP_API_AUTHENTICATE, method, path, headers, body=body),
        body=body.encode(),
    )
    response_headers = dict(response_headers)
    assert response_headers["access-control-allow-origin"] == "*"
    if method == "OPTIONS":
        assert response_headers["access-control-allow-methods"] == "POST,OPTIONS"
        assert (status, response_body) == (200, b"")
    else:
        assert status == 400
        assert json.loads(response_body) == {"detail": "An error has occurred"}


@pytest.mark.parametrize("method", ["GET", "OPTIONS"])
async def test_account_nonce(method, mocker):
    mocker.patch(
        "app_api.lambda_fn.Nonce.create_nonce",
        return_value=SimpleNamespace(nonce="fixed-nonce"),
    )
    path = "/account/nonce"
    headers = {"host": "api.passport.xyz"}

    (status, _, body), _ = await assert_parity(
        lr.public_application,
        lr.APP_API_NONCE,
        method,
        path,
        list(headers.items()),
        alb_event(lr.APP_API_NONCE, method, path, headers),
    )
    assert status == 200
    assert body == (b'{"nonce": "fixed-nonce"}' if method == "GET" else b"")


async def test_ceramic_cache_bulk_post_without_token():
    path = "/ceramic-cache/stamps/bulk"
    headers = {"host": "api.passport.xyz", "content-type": "application/json"}
    body = json.dumps([{"provider": "Google", "stamp": {}}])

    (status, _, response_body), _ = await assert_parity(
        lr.public_application,
        lr.CC_BULK_POST,
        "POST",
        path,
        list(headers.items()),
        alb_event(lr.CC_BULK_POST, "POST", path, headers, body=body),
        body=body.encode(),
    )
    assert status == 401
    assert "error" in json.loads(response_body)


@freeze_time("2026-12-01T00:00:00Z")
async def test_ceramic_cache_bulk_post(ui_scorer, mocker):
    mocker.patch(
        "aws_lambdas.scorer_api_passport.utils.auth.get_validated_token",
        return_value={"did": f"did:pkh:eip155:1:{ADDRESS}"},
    )
    path = "/ceramic-cache/stamps/bulk"
    headers = {
        "host": "api.passport.xyz",
        "content-type": "application/json",
        "authorization": "Bearer token",
    }
    body = json.dumps([])

    (status, _, response_body), _ = await assert_parity(
        lr.public_application,
        lr.CC_BULK_POST,
        "POST",
        path,
        list(headers.items()),
        alb_event(lr.CC_BULK_POST, "POST", path, headers, body=body),
        body=body.encode(),
    )
    assert status == 201
    assert json.loads(response_body)["success"] is True


async def test_ceramic_cache_weights(ui_scorer):
    path = "/ceramic-cache/weights"
    headers = {"host": "api.passport.xyz"}

    (status, _, body), _ = await assert_parity(
        lr.public_application,
        lr.CC_WEIGHTS,
        "GET",
        path,
        list(headers.items()),
        alb_event(lr.CC_WEIGHTS, "GET", path, headers),
    )
    assert status == 200
    assert json.loads(body)


async def test_ceramic_cache_stamp_get(ui_scorer):
    path = "/ceramic-cache/stamp"
    headers = {"host": "api.passport.xyz"}

    (status, _, body), _ = await assert_parity(
        lr.public_application,
        lr.CC_STAMP_GET,
        "GET",
        path,
        list(headers.items()),
        alb_event(lr.CC_STAMP_GET, "GET", path, headers, query={"address": ADDRESS}),
        query=f"address={ADDRESS}".encode(),
    )
    assert status == 200
    assert json.loads(body)["stamps"] == []


async def test_embed_validate_api_key(scorer_account):
    from asgiref.sync import sync_to_async

    _, key = await sync_to_async(AccountAPIKey.objects.create_key)(
        account=scorer_account, name="embed"
    )
    path = "/internal/embed/validate-api-key"
    headers = {"host": "internal.example", "x-api-key": key}

    (status, _, body), _ = await assert_parity(
        lr.internal_application,
        lr.EMBED_VALIDATE_KEY,
        "GET",
        path,
        list(headers.items()),
        alb_event(lr.EMBED_VALIDATE_KEY, "GET", path, headers),
    )
    assert status == 200
    assert "embed_rate_limit" in json.loads(body)


async def test_embed_get_score_unknown_scorer():
    path = f"/internal/embed/score/999999/{ADDRESS}"
    headers = {"host": "internal.example"}

    (status, _, body), _ = await assert_parity(
        lr.internal_application,
        lr.EMBED_GET_SCORE,
        "GET",
        path,
        list(headers.items()),
        alb_event(lr.EMBED_GET_SCORE, "GET", path, headers),
    )
    assert status == 400
    assert json.loads(body) == {"detail": "Invalid scorer_id"}


async def test_embed_add_stamps_bad_body():
    path = f"/internal/embed/stamps/{ADDRESS}"
    headers = {"host": "internal.example", "content-type": "application/json"}
    body = json.dumps({"scorer_id": "1"})

    (status, _, response_body), _ = await assert_parity(
        lr.internal_application,
        lr.EMBED_ADD_STAMPS,
        "POST",
        path,
        list(headers.items()),
        alb_event(lr.EMBED_ADD_STAMPS, "POST", path, headers, body=body),
        body=body.encode(),
    )
    assert status == 400
    assert "detail" in json.loads(response_body)


async def test_real_handlers_run_concurrently():
    """
    Many nonce requests at once on an 8-thread pool: every one is served from
    the database, and the calls run side by side on several threads.
    """
    pool = lr.HandlerPool(
        threads=8,
        queue_size=64,
        max_abandoned=1,
        on_exhausted=lambda: pytest.fail("a handler timed out"),
    )
    real_handler = lr.public_application.handlers[lr.APP_API_NONCE.handler]
    lock = threading.Lock()
    seen = {"threads": set(), "running": 0, "peak": 0}

    def recorder(event, context):
        with lock:
            seen["threads"].add(threading.get_ident())
            seen["running"] += 1
            seen["peak"] = max(seen["peak"], seen["running"])
        try:
            time.sleep(0.05)
            return real_handler(event, context)
        finally:
            with lock:
                seen["running"] -= 1

    router = lr.LambdaRouter(
        lr.PUBLIC_RULES,
        lr.public_application.django_app,
        {**lr.public_application.handlers, lr.APP_API_NONCE.handler: recorder},
        pool=pool,
    )
    try:
        responses = await asyncio.gather(
            *[
                asgi_call(
                    router,
                    "GET",
                    "/account/nonce",
                    headers=[("host", "api.passport.xyz")],
                )
                for _ in range(40)
            ]
        )
    finally:
        # Each thread closes its database connection as it stops.
        pool.shutdown()
        deadline = time.monotonic() + 10
        while pool.stats()["threads"] and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
    assert pool.stats()["threads"] == 0
    assert [status for status, _, _ in responses] == [200] * 40
    assert len({json.loads(body)["nonce"] for _, _, body in responses}) == 40
    assert len(seen["threads"]) > 1
    assert seen["peak"] > 1
