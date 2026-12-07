"""
Redaction of Lambda / ALB events before they are logged.

Kept free of Django and boto imports so it can be imported and tested anywhere.
"""

from typing import Any, Optional

REDACTED = "[REDACTED]"

# Header and query parameter names are matched case-insensitively.
SENSITIVE_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
    }
)

# Any name containing one of these is treated as sensitive. This covers
# variants such as x-internal-key, x-auth-token, x-serverless-authorization
# and x-goog-iap-jwt-assertion. None of the standard request headers the ALB
# or Cloud Run forward (content-type, content-length, accept, user-agent,
# host, x-forwarded-*, x-amzn-trace-id, traceparent, x-cloud-trace-context)
# contain them, so no allowlist is needed.
SENSITIVE_SUBSTRINGS = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "key",
    "password",
    "jwt",
    "signature",
    "session",
    "credential",
)

# Paths whose request body carries a signed message or other secret material.
SENSITIVE_BODY_PATH_MARKERS = ("/authenticate",)

# Matches the prefix length of API keys, which is also logged as api_key_prefix.
API_KEY_PREFIX_LENGTH = 8


def is_sensitive_name(name: Any) -> bool:
    lowered = str(name).lower()
    return lowered in SENSITIVE_NAMES or any(
        marker in lowered for marker in SENSITIVE_SUBSTRINGS
    )


def _redact_value(name: str, value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_redact_value(name, v) for v in value]
    if str(name).lower() == "x-api-key" and isinstance(value, str) and "." in value:
        prefix = value.split(".", 1)[0]
        # A value with no real prefix (e.g. a key without a dot, which
        # strip_event turns into "<whole key>.***") is redacted entirely.
        if 0 < len(prefix) <= API_KEY_PREFIX_LENGTH:
            return f"{prefix}.{REDACTED}"
    return REDACTED


def redact_mapping(mapping: Optional[dict]) -> Optional[dict]:
    """Return a copy of a headers or query-parameter dict with sensitive values redacted."""
    if not isinstance(mapping, dict):
        return mapping
    return {
        name: _redact_value(name, value) if is_sensitive_name(name) else value
        for name, value in mapping.items()
    }


def redact_event(event: Any) -> Any:
    """
    Return a copy of a Lambda / ALB event that is safe to log.

    Sensitive header and query parameter values are replaced by "[REDACTED]"
    (the x-api-key header keeps its 8-character prefix), and the body is
    replaced for paths that receive signed authentication payloads. The
    event passed in is not modified, since handlers read the real values
    after logging.
    """
    if not isinstance(event, dict):
        return event

    redacted = dict(event)
    for field in (
        "headers",
        "multiValueHeaders",
        "queryStringParameters",
        "multiValueQueryStringParameters",
    ):
        if field in redacted:
            redacted[field] = redact_mapping(redacted[field])

    path = str(event.get("path") or "")
    if redacted.get("body") and any(m in path for m in SENSITIVE_BODY_PATH_MARKERS):
        redacted["body"] = REDACTED

    return redacted
