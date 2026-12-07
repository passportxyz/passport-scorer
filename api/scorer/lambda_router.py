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

On AWS every call gets a Lambda instance of its own and is cut off at the
function's timeout. Here handlers run on a bounded pool of threads in the
worker process (see HandlerPool): a call past its timeout gets the ALB's 502,
and a request that finds the pool and its queue full gets a 503.
"""

import asyncio
import base64
import importlib
import json
import os
import queue
import re
import signal
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional, Union

from structlog.contextvars import clear_contextvars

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
        if self._host_re is not None and not self._host_re.fullmatch(host):
            return False
        return bool(self._path_re.fullmatch(path))


def _glob(pattern: str, flags) -> re.Pattern:
    # ALB wildcards: `*` is zero or more characters (including `/`), `?` is one.
    # Always used with fullmatch: `$` would also match before a final newline.
    regex = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern
    )
    return re.compile(regex, flags | re.DOTALL)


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


def request_path(scope) -> str:
    """
    The path as the client sent it, still percent-encoded. Rules are matched
    against it and it is the event's `path`, so a handler sees exactly the
    path that selected it. AWS documents that rules are evaluated after "URI
    normalization" without saying what that does, so encoded characters are
    left as they are rather than guessed at.
    """
    raw_path = scope.get("raw_path")
    return raw_path.decode("latin-1") if raw_path else scope["path"]


_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def build_event(scope, body: bytes, target: LambdaTarget) -> dict:
    headers = _headers_dict(scope)
    path = request_path(scope)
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


def invoke_handler(handler: Callable, event: dict, context: LambdaContext):
    """Run a handler the way the Lambda runtime does. Call it on a handler thread."""
    # Handlers bind request_id and status to structlog's context; a thread
    # serves many functions, so nothing may carry over from its last call.
    clear_contextvars()
    return handler(event, context)


class PoolFull(Exception):
    pass


class PoolExhausted(Exception):
    pass


_QUEUED, _RUNNING, _FINISHED, _ABANDONED, _SKIPPED = range(5)


class _Job:
    """
    One call for a handler thread. `started` resolves with True when the call
    starts, or False if it is skipped; `done` resolves with
    (result, exception). From an event loop they are futures of that loop;
    otherwise `wait()` blocks until the call is done.
    """

    def __init__(self, call: Callable, client_gone: threading.Event, loop=None):
        self.call = call
        self.client_gone = client_gone
        self.state = _QUEUED
        self.loop = loop
        if loop is not None:
            self.started = loop.create_future()
            self.done = loop.create_future()
        else:
            self._finished = threading.Event()
            self._outcome = None

    def resolve_started(self, started: bool):
        if self.loop is not None:
            self._resolve(self.started, started)
        elif not started:
            self.resolve_done((None, None))

    def resolve_done(self, outcome):
        if self.loop is not None:
            self._resolve(self.done, outcome)
        else:
            self._outcome = outcome
            self._finished.set()

    def _resolve(self, future, value):
        def _set():
            if not future.done():
                future.set_result(value)

        try:
            self.loop.call_soon_threadsafe(_set)
        except RuntimeError:
            pass  # the request's event loop is gone

    def wait(self):
        self._finished.wait()
        return self._outcome


class HandlerPool:
    """
    Threads that run Lambda handlers, one call at a time each, like warm
    Lambda instances: a thread keeps its own event loop and DB connection.

    At most `threads` calls run at once and at most `queue_size` wait; a
    request beyond that is refused (503) rather than queued without bound.

    A call that outlives its function's timeout is answered with a 502 and
    abandoned: a thread can't be stopped, so it keeps running, and another
    thread takes its place. When `max_abandoned` threads are stuck at once the
    pool refuses new calls from then on and `on_exhausted` runs, which by
    default stops this worker process so that a fresh one replaces it. Calls
    already queued still run. Handler threads are daemon threads, so a stuck
    one does not hold up the exit.

    Threads are started on first use, never at import, so that a server that
    imports the app before forking its workers gets threads in each worker.
    """

    def __init__(
        self,
        threads: int,
        queue_size: int,
        max_abandoned: int,
        on_exhausted: Optional[Callable[[], None]] = None,
    ):
        if threads < 1 or queue_size < 1 or max_abandoned < 1:
            raise ValueError("threads, queue_size and max_abandoned must be >= 1")
        self.threads = threads
        self.queue_size = queue_size
        self.max_abandoned = max_abandoned
        self.on_exhausted = on_exhausted or _replace_worker
        self._lock = threading.Lock()
        self._jobs: queue.Queue = queue.Queue(maxsize=queue_size)
        self._started = False
        self._live_threads = 0
        self.abandoned = 0
        self.exhausted = False

    @classmethod
    def from_env(cls) -> "HandlerPool":
        return cls(
            threads=int(os.environ.get("LAMBDA_ROUTER_THREADS", "8")),
            queue_size=int(os.environ.get("LAMBDA_ROUTER_QUEUE", "32")),
            max_abandoned=int(os.environ.get("LAMBDA_ROUTER_MAX_ABANDONED", "4")),
        )

    def _start_thread(self):
        self._live_threads += 1
        threading.Thread(target=self._work, name="lambda-handler", daemon=True).start()

    def _ensure_started(self):
        if not self._started:
            self._started = True
            for _ in range(self.threads):
                self._start_thread()

    def submit(self, call: Callable, client_gone: threading.Event) -> _Job:
        """Queue `call` to run on a handler thread. Call from an event loop."""
        job = _Job(call, client_gone, asyncio.get_running_loop())
        with self._lock:
            if self.exhausted:
                raise PoolExhausted()
            self._ensure_started()
            try:
                self._jobs.put_nowait(job)
            except queue.Full:
                raise PoolFull() from None
        return job

    def cancel(self, job: _Job):
        """Skip `job` if it hasn't started (its request was cancelled)."""
        with self._lock:
            if job.state == _QUEUED:
                job.state = _SKIPPED

    def abandon(self, job: _Job) -> bool:
        """
        Give up on a running job. Returns False if it has already finished, in
        which case its result is (or is about to be) in `job.done`.
        """
        with self._lock:
            if job.state != _RUNNING:
                return False
            job.state = _ABANDONED
            self.abandoned += 1
            self._start_thread()
            first_time_exhausted = (
                self.abandoned >= self.max_abandoned and not self.exhausted
            )
            if first_time_exhausted:
                self.exhausted = True
        if first_time_exhausted:
            log.error(
                "%d Lambda handler threads are stuck past their timeout; replacing this worker",
                self.abandoned,
            )
            self.on_exhausted()
        return True

    def stats(self) -> dict:
        with self._lock:
            return {
                "threads": self._live_threads,
                "queued": self._jobs.qsize(),
                "abandoned": self.abandoned,
                "exhausted": self.exhausted,
            }

    def _work(self):
        _init_handler_thread()
        try:
            while True:
                job = self._jobs.get()
                if job is None:
                    return
                if not self._run(job):
                    return
        finally:
            # Imported here: Django is set up by the time a handler runs.
            from django.db import connections

            connections.close_all()
            with self._lock:
                self._live_threads -= 1

    def _run(self, job: _Job) -> bool:
        """Run one job. Returns False if this thread should retire."""
        with self._lock:
            # A client that went away while queued gets no call, as one that
            # goes away before its body is read.
            if job.state != _QUEUED or job.client_gone.is_set():
                job.state = _SKIPPED
            else:
                job.state = _RUNNING
        if job.state == _SKIPPED:
            job.resolve_started(False)
            return True

        job.resolve_started(True)
        try:
            outcome = (job.call(), None)
        except (
            BaseException
        ) as exc:  # as on Lambda, even SystemExit fails only the call
            outcome = (None, exc)

        with self._lock:
            if job.state == _ABANDONED:
                self.abandoned -= 1
                # A replacement thread was started when this one was abandoned.
                return False
            job.state = _FINISHED
        job.resolve_done(outcome)
        return True

    def call(self, fn: Callable, *args):
        """Run `fn` on a handler thread and wait for it, from synchronous code."""
        job = _Job(lambda: fn(*args), threading.Event())
        with self._lock:
            self._ensure_started()
        self._jobs.put(job)
        value, exc = job.wait()
        if exc is not None:
            raise exc
        return value

    def shutdown(self):
        """Stop idle threads once the queue drains. For tests."""
        with self._lock:
            count = self._live_threads if self._started else 0
        for _ in range(count):
            self._jobs.put(None)


def _replace_worker():
    # gunicorn's and uvicorn's graceful shutdown on SIGTERM: in-flight
    # requests finish, then the process exits. gunicorn starts a new worker in
    # its place; a single uvicorn process exits and Cloud Run starts a new
    # instance.
    os.kill(os.getpid(), signal.SIGTERM)


_default_pool_lock = threading.Lock()
_default_pool: Optional[HandlerPool] = None


def default_pool() -> HandlerPool:
    """
    The process's handler pool, configured by LAMBDA_ROUTER_THREADS (default
    8), LAMBDA_ROUTER_QUEUE (default 32) and LAMBDA_ROUTER_MAX_ABANDONED
    (default 4).
    """
    global _default_pool
    with _default_pool_lock:
        if _default_pool is None:
            _default_pool = HandlerPool.from_env()
        return _default_pool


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


async def _watch_disconnect(receive, client_gone: threading.Event):
    # Once the body is read, receive() returns only when the client goes away
    # or the response is complete.
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            client_gone.set()
            return


class LambdaRouter:
    def __init__(self, rules, django_app, handlers: dict, pool=None):
        self.rules = rules
        self.django_app = django_app
        self.handlers = handlers
        self._pool = pool

    @property
    def pool(self) -> HandlerPool:
        return self._pool or default_pool()

    def route(self, scope) -> Optional[Rule]:
        host = _headers_dict(scope).get("host", "")
        host = re.sub(r":\d+$", "", host)
        return match_rule(self.rules, scope["method"], request_path(scope), host)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.django_app(scope, receive, send)

        # ALB path patterns exclude control characters (0x00-0x1f, 0x7f), so
        # no rule could match such a path: refuse it rather than pass it on.
        if _CONTROL_CHARACTERS.search(request_path(scope)):
            return await _send(send, alb_error(400, "Bad Request"))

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
        request_id = request_id_from_headers(event["headers"])
        handler = self.handlers[target.handler]

        def call():
            # Built on the handler thread, so the deadline that
            # get_remaining_time_in_millis() reports starts with the call.
            return invoke_handler(handler, event, LambdaContext(target, request_id))

        client_gone = threading.Event()
        watcher = asyncio.ensure_future(_watch_disconnect(receive, client_gone))
        try:
            response = await self._run(target, call, client_gone)
        finally:
            watcher.cancel()
        if response is not None:
            await _send(send, response)

    async def _run(self, target: LambdaTarget, call, client_gone):
        pool = self.pool
        try:
            job = pool.submit(call, client_gone)
        except (PoolFull, PoolExhausted) as exc:
            log.warning(
                "No Lambda handler thread for %s (%s): %s",
                target.function_name,
                type(exc).__name__,
                pool.stats(),
            )
            return alb_error(503, "Service Temporarily Unavailable")

        try:
            if not await job.started:
                return None  # the client went away while the call was queued
            # Timed from when the call starts, not from when it was queued.
            try:
                result, exc = await asyncio.wait_for(
                    asyncio.shield(job.done), target.timeout_seconds
                )
            except asyncio.TimeoutError:
                if pool.abandon(job):
                    log.error(
                        "Lambda handler %s timed out after %ss",
                        target.function_name,
                        target.timeout_seconds,
                    )
                    return alb_error(502, "Bad Gateway")
                result, exc = await job.done
        except asyncio.CancelledError:
            pool.cancel(job)
            raise

        if exc is not None:
            log.error(
                "Lambda handler %s raised",
                target.function_name,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return alb_error(502, "Bad Gateway")
        return translate_response(result)


_handlers = _load_handlers()

public_application = LambdaRouter(PUBLIC_RULES, django_application, _handlers)
internal_application = LambdaRouter(INTERNAL_RULES, django_application, _handlers)
