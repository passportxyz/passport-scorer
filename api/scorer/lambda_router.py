"""
ASGI entrypoint that serves the AWS Lambda routes in-process.

On AWS, the ALB listener rules (infra/lib/scorer/routing-rules.ts) send some
requests to Python Lambda functions and everything else to the Django ECS
services. This module reproduces those rules so a single container can serve
both: a request that matches a Lambda rule is turned into the ALB event that
the Lambda would receive and handed to the unchanged Lambda handler; any other
request goes to the normal Django ASGI application.

Use `scorer.lambda_router:public_application` for the service behind the
public load balancer and `scorer.lambda_router:internal_application` for the
service behind the internal one. `scorer.asgi:application` is unchanged.
"""

import asyncio
import base64
import importlib
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

# isort: off
# Django has to be set up, exactly as scorer.asgi does it for ECS, before
# anything reads settings.
from scorer.asgi import application as django_application
import api_logging as logging
# isort: on

log = logging.getLogger(__name__)

ONE_MB = 1024 * 1024


@dataclass(frozen=True)
class LambdaTarget:
    function_name: str
    target_group: str
    handler: str
    timeout_seconds: int
    memory_mb: int


@dataclass(frozen=True)
class FixedResponse:
    status: int
    content_type: str
    body: str


DJANGO = "django"


@dataclass(frozen=True)
class Rule:
    priority: int
    path: str
    target: Union[LambdaTarget, FixedResponse, str]
    methods: tuple = ()
    host: Optional[str] = None
    _path_re: re.Pattern = field(init=False, repr=False, compare=False)
    _host_re: Optional[re.Pattern] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "_path_re", _glob(self.path, re.NOFLAG))
        object.__setattr__(
            self, "_host_re", _glob(self.host, re.IGNORECASE) if self.host else None
        )

    def matches(self, method: str, path: str, host: str) -> bool:
        if self.methods and method not in self.methods:
            return False
        if self._host_re is not None and not self._host_re.match(host):
            return False
        return bool(self._path_re.match(path))


def _glob(pattern: str, flags) -> re.Pattern:
    # ALB wildcards: `*` is zero or more characters (including `/`), `?` is one.
    regex = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern
    )
    return re.compile(f"^{regex}$", flags | re.DOTALL)


# Lambda functions as defined in infra (name, target group, handler, timeout, memory)
SUBMIT_PASSPORT = LambdaTarget(
    "submit-passport-0",
    "l-submit-passport",
    "aws_lambdas.submit_passport.submit_passport.handler",
    60,
    1024,
)
CC_SCORE_POST = LambdaTarget(
    "cc-v1-score-POST-0",
    "l-cc-v1-score-POST-0",
    "aws_lambdas.scorer_api_passport.v1.score_POST.handler",
    60,
    512,
)
CC_BULK_POST = LambdaTarget(
    "cc-v1-st-bulk-POST-0",
    "l-cc-st-bulk-POST-0",
    "aws_lambdas.scorer_api_passport.v1.stamps.bulk_POST.handler",
    60,
    512,
)
CC_BULK_PATCH = LambdaTarget(
    "cc-v1-st-bulk-PATCH-0",
    "l-cc-st-bulk-PATCH-0",
    "aws_lambdas.scorer_api_passport.v1.stamps.bulk_PATCH.handler",
    60,
    512,
)
CC_BULK_DELETE = LambdaTarget(
    "cc-v1-st-bulk-DELETE-0",
    "l-cc-st-bulk-DEL-0",
    "aws_lambdas.scorer_api_passport.v1.stamps.bulk_DELETE.handler",
    60,
    512,
)
PASSPORT_ANALYSIS = LambdaTarget(
    "passport-analysis-GET-0",
    "l-pp-anlys-GET-0",
    "aws_lambdas.passport.analysis_GET.handler",
    60,
    256,
)
CC_SCORE_GET = LambdaTarget(
    "cc-v1-score-GET-0",
    "l-cc-v1-score-GET-0",
    "aws_lambdas.scorer_api_passport.v1.score_GET.handler",
    60,
    512,
)
CC_WEIGHTS = LambdaTarget(
    "cc-weights-GET-0",
    "l-cc-weights-GET-0",
    "aws_lambdas.scorer_api_passport.v1.weights_GET.handler",
    60,
    512,
)
CC_STAMP_GET = LambdaTarget(
    "cc-v1-st-GET-0",
    "l-cc-v1-st-GET-0",
    "aws_lambdas.scorer_api_passport.v1.stamp_GET.handler",
    60,
    512,
)
V2_MODEL_SCORE = LambdaTarget(
    "passport-v2-model-score",
    "l-pp-v2-model-score",
    "v2.aws_lambdas.models_score_GET.handler",
    90,
    256,
)
V2_STAMP_SCORE = LambdaTarget(
    "passport-v2-stamp-score",
    "l-pp-v2-stamp-score",
    "v2.aws_lambdas.stamp_score_GET.handler",
    60,
    256,
)
APP_API_NONCE = LambdaTarget(
    "cc-nonce-lambda",
    "cc-nonce-lambda",
    "app_api.lambda_fn.lambda_handler_account_nonce",
    60,
    512,
)
APP_API_AUTHENTICATE = LambdaTarget(
    "cc-auth-lambda",
    "cc-auth-lambda",
    "app_api.lambda_fn.lambda_handler_authenticate",
    60,
    512,
)
EMBED_ADD_STAMPS = LambdaTarget(
    "embed-st-lambda",
    "embed-st-lambda",
    "embed.lambda_fn.lambda_handler_save_stamps",
    60,
    512,
)
EMBED_VALIDATE_KEY = LambdaTarget(
    "embed-rl-lambda",
    "embed-rl-lambda",
    "embed.lambda_fn.lambda_handler_get_rate_limit",
    60,
    512,
)
EMBED_GET_SCORE = LambdaTarget(
    "embed-gs-lambda",
    "embed-gs-lambda",
    "embed.lambda_fn.lambda_handler_get_score",
    60,
    512,
)

GITCOIN_BLOCKED = FixedResponse(
    400,
    "application/json",
    json.dumps(
        {
            "msg": "This service is not available for requests to the `*.gitcoin.co` domain"
        },
        separators=(",", ":"),
    ),
)

# Weighted Python/Rust rules list only the Python target: production routes
# 0% to Rust.
PUBLIC_RULES = sorted(
    [
        Rule(1030, "/registry/submit-passport", SUBMIT_PASSPORT, ("POST",)),
        Rule(1031, "/ceramic-cache/score/*", CC_SCORE_POST, ("POST",)),
        Rule(1032, "/ceramic-cache/stamps/bulk", CC_BULK_POST, ("POST",)),
        Rule(1033, "/ceramic-cache/stamps/bulk", CC_BULK_PATCH, ("PATCH",)),
        Rule(1034, "/ceramic-cache/stamps/bulk", CC_BULK_DELETE, ("DELETE",)),
        Rule(1035, "/passport/analysis/*", PASSPORT_ANALYSIS, ("GET",)),
        Rule(1036, "/ceramic-cache/score/0x*", CC_SCORE_GET, ("GET",)),
        Rule(1037, "/ceramic-cache/weights", CC_WEIGHTS, ("GET",)),
        Rule(1038, "/ceramic-cache/stamp", CC_STAMP_GET, ("GET",)),
        Rule(2000, "/v2/*", GITCOIN_BLOCKED, host="*.gitcoin.co"),
        Rule(2110, "/v2/models/score/*", V2_MODEL_SCORE, ("GET",), "*.passport.xyz"),
        Rule(
            2111,
            "/v2/stamps/*/score/*/history",
            DJANGO,
            ("GET",),
            "*.passport.xyz",
        ),
        Rule(
            2112,
            "/v2/stamps/*/score/*",
            V2_STAMP_SCORE,
            ("GET",),
            "*.passport.xyz",
        ),
        Rule(2200, "/v2/*", DJANGO, host="*.passport.xyz"),
        Rule(3000, "/registry/*", DJANGO),
        Rule(5000, "/account/nonce", APP_API_NONCE, ("GET", "OPTIONS")),
        Rule(
            5001,
            "/ceramic-cache/authenticate*",
            APP_API_AUTHENTICATE,
            ("POST", "OPTIONS"),
        ),
    ],
    key=lambda r: r.priority,
)

INTERNAL_RULES = sorted(
    [
        Rule(2104, "/internal/embed/stamps/*", EMBED_ADD_STAMPS, ("POST",)),
        Rule(2105, "/internal/embed/validate-api-key", EMBED_VALIDATE_KEY, ("GET",)),
        Rule(2106, "/internal/embed/score/*/*", EMBED_GET_SCORE, ("GET",)),
        Rule(2120, "/internal/*", DJANGO),
    ],
    key=lambda r: r.priority,
)


def match_rule(rules, method: str, path: str, host: str) -> Optional[Rule]:
    for rule in rules:
        if rule.matches(method, path, host):
            return rule
    return None


###########################################################
# Event, context and response translation
###########################################################

TEXT_CONTENT_TYPES = {"application/json", "application/javascript", "application/xml"}


def _headers_dict(scope) -> dict:
    # Multi-value headers are not enabled on the target groups, so the ALB
    # keeps the last value of a repeated header.
    headers = {}
    for name, value in scope.get("headers", []):
        headers[name.decode("latin-1").lower()] = value.decode("latin-1")
    return headers


def _query_dict(query_string: bytes) -> dict:
    # The ALB passes query parameters without URL-decoding them.
    params = {}
    for part in query_string.decode("latin-1").split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        params[key] = value
    return params


def _encode_body(body: bytes, headers: dict) -> tuple:
    if not body:
        return "", False
    if "content-encoding" not in headers:
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type.startswith("text/") or content_type in TEXT_CONTENT_TYPES:
            return body.decode("utf-8", errors="replace"), False
    return base64.b64encode(body).decode("ascii"), True


def build_event(scope, body: bytes, target: LambdaTarget) -> dict:
    headers = _headers_dict(scope)
    raw_path = scope.get("raw_path")
    path = raw_path.decode("latin-1") if raw_path else scope["path"]
    encoded_body, is_base64 = _encode_body(body, headers)
    return {
        "requestContext": {
            "elb": {
                "targetGroupArn": f"arn:aws:elasticloadbalancing:local:000000000000:targetgroup/{target.target_group}/lambda-router"
            }
        },
        "httpMethod": scope["method"],
        "path": path,
        "queryStringParameters": _query_dict(scope.get("query_string", b"")),
        "headers": headers,
        "body": encoded_body,
        "isBase64Encoded": is_base64,
    }


def request_id_from_headers(headers: dict) -> str:
    cloud_trace = headers.get("x-cloud-trace-context", "")
    if cloud_trace:
        trace_id = cloud_trace.split("/")[0].split(";")[0]
        if trace_id:
            return trace_id
    traceparent = headers.get("traceparent", "").split("-")
    if len(traceparent) >= 2 and traceparent[1]:
        return traceparent[1]
    return str(uuid.uuid4())


class LambdaContext:
    """The subset of the AWS Lambda Python context object that handlers can use."""

    def __init__(self, target: LambdaTarget, aws_request_id: str):
        self.function_name = target.function_name
        self.function_version = "$LATEST"
        self.invoked_function_arn = (
            f"arn:aws:lambda:local:000000000000:function:{target.function_name}"
        )
        self.memory_limit_in_mb = str(target.memory_mb)
        self.aws_request_id = aws_request_id
        self.log_group_name = f"/aws/lambda/{target.function_name}"
        self.log_stream_name = "lambda-router"
        self._deadline = time.monotonic() + target.timeout_seconds

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.monotonic()) * 1000))


@dataclass
class HttpResponse:
    status: int
    headers: list
    body: bytes


def alb_error(status: int, reason: str) -> HttpResponse:
    body = (
        f"<html>\r\n<head><title>{status} {reason}</title></head>\r\n<body>\r\n"
        f"<center><h1>{status} {reason}</h1></center>\r\n</body>\r\n</html>\r\n"
    ).encode()
    return HttpResponse(status, [("content-type", "text/html")], body)


HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
    "te",
    "trailer",
    "proxy-authenticate",
    "proxy-authorization",
    "content-length",
}


def translate_response(result) -> HttpResponse:
    """Turn a Lambda result into what the ALB sends to the client."""
    try:
        if not isinstance(result, dict):
            raise ValueError("Lambda result is not an object")
        if len(json.dumps(result).encode()) > ONE_MB:
            raise ValueError("Lambda response exceeds 1 MB")
        status = int(result["statusCode"])
        body = result.get("body") or ""
        if result.get("isBase64Encoded"):
            body_bytes = base64.b64decode(body)
        else:
            body_bytes = body.encode("utf-8")
        headers = [
            (str(name).lower(), str(value))
            for name, value in (result.get("headers") or {}).items()
            if str(name).lower() not in HOP_BY_HOP
        ]
    except Exception:
        log.exception("Invalid Lambda response")
        return alb_error(502, "Bad Gateway")
    return HttpResponse(status, headers, body_bytes)


###########################################################
# Handler execution
###########################################################


def _load(dotted: str) -> Callable:
    module_name, attr = dotted.rsplit(".", 1)
    return getattr(importlib.import_module(module_name), attr)


def _load_handlers() -> dict:
    """
    Import every Lambda handler, after Django is set up as it is for ECS.

    app_api and embed set LAMBDA_ONLY_APPS and aws_lambdas.utils sets a
    default CERAMIC_CACHE_SCORER_ID at import; Django has already read its
    settings by now, and the environment is restored so nothing else sees them.
    """
    saved = {
        k: os.environ.get(k) for k in ("LAMBDA_ONLY_APPS", "CERAMIC_CACHE_SCORER_ID")
    }
    try:
        targets = {
            rule.target
            for rule in PUBLIC_RULES + INTERNAL_RULES
            if isinstance(rule.target, LambdaTarget)
        }
        return {t.handler: _load(t.handler) for t in targets}
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _init_handler_thread():
    # Handlers expect what a Lambda runtime thread gives them: no running loop,
    # but asyncio.get_event_loop() returning a usable one.
    asyncio.set_event_loop(asyncio.new_event_loop())


_executor_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None


def handler_executor() -> ThreadPoolExecutor:
    """
    Threads that run Lambda handlers, one request at a time each.

    LAMBDA_ROUTER_THREADS (default 1) sets how many handlers a process runs at
    once. Each thread keeps its own DB connection and event loop between
    calls, like a warm Lambda instance.
    """
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=int(os.environ.get("LAMBDA_ROUTER_THREADS", "1")),
                thread_name_prefix="lambda-handler",
                initializer=_init_handler_thread,
            )
        return _executor


def invoke_handler(handler: Callable, event: dict, context: LambdaContext):
    """Run a handler the way the Lambda runtime does. Call it on a handler thread."""
    return handler(event, context)


###########################################################
# ASGI application
###########################################################


class _ClientDisconnected(Exception):
    pass


async def _read_body(receive, limit: int) -> Optional[bytes]:
    chunks = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            # The ALB never invokes the Lambda for an incomplete request
            raise _ClientDisconnected()
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


async def _send(send, response: HttpResponse):
    headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in response.headers]
    headers.append((b"content-length", str(len(response.body)).encode()))
    await send(
        {"type": "http.response.start", "status": response.status, "headers": headers}
    )
    await send({"type": "http.response.body", "body": response.body})


class LambdaRouter:
    def __init__(self, rules, django_app, handlers: dict):
        self.rules = rules
        self.django_app = django_app
        self.handlers = handlers

    def route(self, scope) -> Optional[Rule]:
        host = _headers_dict(scope).get("host", "")
        host = re.sub(r":\d+$", "", host)
        return match_rule(self.rules, scope["method"], scope["path"], host)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.django_app(scope, receive, send)

        rule = self.route(scope)
        if rule is None or rule.target == DJANGO:
            return await self.django_app(scope, receive, send)

        if isinstance(rule.target, FixedResponse):
            fixed = rule.target
            return await _send(
                send,
                HttpResponse(
                    fixed.status,
                    [("content-type", fixed.content_type)],
                    fixed.body.encode(),
                ),
            )

        target: LambdaTarget = rule.target
        try:
            body = await _read_body(receive, ONE_MB)
        except _ClientDisconnected:
            return
        if body is None:
            return await _send(send, alb_error(413, "Request Entity Too Large"))

        event = build_event(scope, body, target)
        context = LambdaContext(target, request_id_from_headers(event["headers"]))
        handler = self.handlers[target.handler]
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(
                handler_executor(), invoke_handler, handler, event, context
            )
        except Exception:
            log.exception("Lambda handler %s raised", target.function_name)
            return await _send(send, alb_error(502, "Bad Gateway"))

        await _send(send, translate_response(result))


_handlers = _load_handlers()

public_application = LambdaRouter(PUBLIC_RULES, django_application, _handlers)
internal_application = LambdaRouter(INTERNAL_RULES, django_application, _handlers)
