import base64
import json
from copy import deepcopy

import pytest

from aws_lambdas.redact import REDACTED, redact_event
from aws_lambdas.scorer_api_passport.tests.helpers import MockContext

API_KEY = "abcd1234.SuperSecretApiKeyValue"
BEARER = "eyJhbGciOiJSUzI1NiJ9.secret-jwt-payload.secret-jwt-signature"
COOKIE = "sessionid=secret-session-cookie"
INTERNAL_KEY = "secret-internal-key-value"
SIWE_SIGNATURE = "0xsecretsiwesignature"

SECRETS = [
    "SuperSecretApiKeyValue",
    "secret-jwt-payload",
    "secret-jwt-signature",
    "secret-session-cookie",
    INTERNAL_KEY,
    "secret-serverless-token",
    SIWE_SIGNATURE,
]


def make_event(path="/v2/stamps/1/score/0xabc", body=None, is_base64=False):
    headers = {
        "X-API-Key": API_KEY,
        "Authorization": f"Bearer {BEARER}",
        "cookie": COOKIE,
        "x-internal-key": INTERNAL_KEY,
        "x-serverless-authorization": "Bearer secret-serverless-token",
        "content-type": "application/json",
        "user-agent": "pytest-agent",
        "x-forwarded-for": "203.0.113.7",
    }
    return {
        "httpMethod": "POST",
        "path": path,
        "queryStringParameters": {"limit": "10", "token": "secret-serverless-token"},
        "headers": headers,
        "multiValueHeaders": {k: [v] for k, v in headers.items()},
        "body": body,
        "isBase64Encoded": is_base64,
    }


def assert_no_secrets(text):
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} leaked into {text!r}"


def assert_safe_fields_kept(text):
    for kept in [
        "/v2/stamps/1/score/0xabc",
        "POST",
        "application/json",
        "pytest-agent",
        "203.0.113.7",
        "limit",
        "abcd1234",
    ]:
        assert kept in text


def test_redacts_sensitive_headers_case_insensitively():
    redacted = redact_event(make_event(body='{"scorer_id": 1}'))

    assert_no_secrets(str(redacted))
    assert_no_secrets(json.dumps(redacted))
    assert_safe_fields_kept(str(redacted))
    assert redacted["headers"]["X-API-Key"] == f"abcd1234.{REDACTED}"
    assert redacted["headers"]["Authorization"] == REDACTED
    assert redacted["multiValueHeaders"]["cookie"] == [REDACTED]
    assert redacted["queryStringParameters"]["token"] == REDACTED
    assert redacted["body"] == '{"scorer_id": 1}'


def test_does_not_modify_the_original_event():
    event = make_event(body='{"scorer_id": 1}')
    original = deepcopy(event)

    redact_event(event)

    assert event == original


@pytest.mark.parametrize(
    "api_key",
    [
        "SuperSecretApiKeyValue",  # no dot at all
        "SuperSecretApiKeyValue.***",  # what strip_event makes of a key with no dot
        ".SuperSecretApiKeyValue",  # empty prefix
    ],
)
def test_api_key_without_a_short_prefix_is_fully_redacted(api_key):
    event = make_event()
    event["headers"]["X-API-Key"] = api_key

    redacted = redact_event(event)

    assert redacted["headers"]["X-API-Key"] == REDACTED


@pytest.mark.parametrize("is_base64", [False, True])
@pytest.mark.parametrize(
    "path", ["/ceramic-cache/authenticate", "/ceramic-cache/authenticate/v2"]
)
def test_redacts_body_on_authenticate_paths(path, is_base64):
    body = json.dumps({"message": "siwe message", "signature": SIWE_SIGNATURE})
    if is_base64:
        body = base64.b64encode(body.encode()).decode()

    redacted = redact_event(make_event(path=path, body=body, is_base64=is_base64))

    assert redacted["body"] == REDACTED
    assert_no_secrets(str(redacted))
    assert path in str(redacted)


@pytest.mark.parametrize("event", [{}, {"path": "/x"}, {"headers": None}, None])
def test_handles_events_without_headers(event):
    assert redact_event(event) == event


def logged_text(mock_logger):
    lines = []
    for method_call in mock_logger.method_calls:
        args = method_call.args
        lines.append(args[0] % args[1:] if len(args) > 1 else str(args))
    return "\n".join(lines)


@pytest.mark.django_db
class TestWrappersLogRedactedEvents:
    def test_internal_api_wrapper(self, mocker):
        from aws_lambdas import utils

        mock_logger = mocker.patch.object(utils, "logger")
        seen = {}

        def handler(event, context):
            seen["authorization"] = event["headers"]["Authorization"]
            return {"statusCode": 200}

        utils.with_request_exception_handling(handler)(
            make_event(body='{"scorer_id": 1}'), MockContext()
        )

        text = logged_text(mock_logger)
        assert "Received event" in text
        assert_no_secrets(text)
        assert_safe_fields_kept(text)
        # The handler still gets the real header
        assert seen["authorization"] == f"Bearer {BEARER}"

    def test_public_api_wrapper(self, mocker):
        from aws_lambdas import utils

        mock_logger = mocker.patch.object(utils, "logger")
        event = make_event()
        event["headers"]["x-api-key"] = event["headers"].pop("X-API-Key")

        # The key does not exist, so the request is rejected after the event is logged
        response = utils.with_api_request_exception_handling(lambda *a: {})(
            event, MockContext()
        )

        assert response["statusCode"] == 401
        text = logged_text(mock_logger)
        assert "Received event" in text
        assert_no_secrets(text)
        assert_safe_fields_kept(text)

    @pytest.mark.parametrize(
        "module_name, wrapper_name",
        [
            ("embed.lambda_fn", "with_embed_request_exception_handling"),
            ("app_api.lambda_fn", "with_app_api_no_auth_request_exception_handling"),
        ],
    )
    def test_embed_and_app_api_wrappers(self, mocker, module_name, wrapper_name):
        import importlib

        module = importlib.import_module(module_name)
        mock_logger = mocker.patch.object(module, "logger")
        body = json.dumps({"signature": SIWE_SIGNATURE})
        seen = {}

        def handler(event, context, body, sensitive_data):
            seen["body"] = body
            return {"statusCode": 200}

        getattr(module, wrapper_name)(handler)(
            make_event(path="/ceramic-cache/authenticate", body=body), MockContext()
        )

        text = logged_text(mock_logger)
        assert "Received event" in text
        assert_no_secrets(text)
        # The handler still gets the real body
        assert seen["body"] == {"signature": SIWE_SIGNATURE}

    def test_get_token_from_event(self, mocker):
        from aws_lambdas.scorer_api_passport import utils

        mock_logger = mocker.patch.object(utils, "logger")
        event = {"headers": {"authorization": f"Bearer {BEARER}"}}

        token = utils.get_token_from_event(event)

        assert token == BEARER
        text = logged_text(mock_logger)
        assert "headers" in text
        assert_no_secrets(text)
