"""
Routing and event-shape tests for scorer.lambda_router.

The drift tests read the Pulumi sources in ../infra, so the router fails CI
when an ALB rule or a Lambda definition changes without it.
"""

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from asgiref.sync import async_to_sync
from structlog.contextvars import bind_contextvars, get_contextvars

from scorer import lambda_router as lr
from scorer.test.lambda_router_helpers import asgi_call

INFRA = Path(__file__).resolve().parents[3] / "infra"

TS_TARGETS = {
    "pythonSubmitPassport": lr.SUBMIT_PASSPORT,
    "pythonCeramicCacheScorePost": lr.CC_SCORE_POST,
    "pythonCeramicCacheBulkPost": lr.CC_BULK_POST,
    "pythonCeramicCacheBulkPatch": lr.CC_BULK_PATCH,
    "pythonCeramicCacheBulkDelete": lr.CC_BULK_DELETE,
    "pythonPassportAnalysis": lr.PASSPORT_ANALYSIS,
    "pythonCeramicCacheScoreGet": lr.CC_SCORE_GET,
    "pythonCeramicCacheWeights": lr.CC_WEIGHTS,
    "pythonCeramicCacheStamp": lr.CC_STAMP_GET,
    "pythonV2ModelScore": lr.V2_MODEL_SCORE,
    "pythonV2StampScore": lr.V2_STAMP_SCORE,
    "pythonAppApiNonce": lr.APP_API_NONCE,
    "pythonAppApiAuthenticate": lr.APP_API_AUTHENTICATE,
    "pythonEmbedAddStamps": lr.EMBED_ADD_STAMPS,
    "pythonEmbedValidateKey": lr.EMBED_VALIDATE_KEY,
    "pythonEmbedGetScore": lr.EMBED_GET_SCORE,
    # ECS target groups, i.e. Django
    "pythonRegistry": lr.DJANGO,
    "pythonInternalTargetGroup": lr.DJANGO,
}


def read_infra(relative: str) -> str:
    path = INFRA / relative
    assert path.exists(), f"{path} is required to check the router against infra"
    return path.read_text()


def parse_routing_rules():
    """Return (listener, Rule) for every rule in routing-rules.ts."""
    source = read_infra("lib/scorer/routing-rules.ts")
    blocks = re.findall(
        r"create(?:Weighted)?ListenerRule\(\{(.*?)\n\s*\}\);", source, re.DOTALL
    )
    rules = []
    for block in blocks:
        listener = re.search(r"listenerArn: (\w+)", block).group(1)
        priority = int(re.search(r"priority: (\d+)", block).group(1))
        path = re.search(r'pathCondition\("([^"]+)"\)', block).group(1)
        methods = re.search(r"methodCondition\(([^)]*)\)", block)
        host = re.search(r'hostCondition\("([^"]+)"\)', block)
        if "fixedResponse" in block:
            body = re.search(r"msg: \"([^\"]+)\"", block).group(1)
            status = int(re.search(r'statusCode: "(\d+)"', block).group(1))
            content_type = re.search(r'contentType: "([^"]+)"', block).group(1)
            target = lr.FixedResponse(
                status, content_type, json.dumps({"msg": body}, separators=(",", ":"))
            )
        else:
            # The first target group of a weighted rule is the Python one
            tg = re.search(r"arn: (?:targetGroups\.)?(\w+)\.arn", block)
            if tg is None:
                tg = re.search(r"targetGroupArn: targetGroups\.(\w+)\.arn", block)
            target = TS_TARGETS[tg.group(1)]
        rules.append(
            (
                {"publicListenerArn": "public", "internalListenerArn": "internal"}[
                    listener
                ],
                lr.Rule(
                    priority,
                    path,
                    target,
                    tuple(re.findall(r'"([A-Z]+)"', methods.group(1)))
                    if methods
                    else (),
                    host.group(1) if host else None,
                ),
            )
        )
    return rules


def test_routing_rules_match_infra():
    parsed = parse_routing_rules()
    public = [rule for listener, rule in parsed if listener == "public"]
    internal = [rule for listener, rule in parsed if listener == "internal"]

    # The /registry/* rule of the registry ECS service lives in index.ts
    index = read_infra("aws/index.ts")
    registry = re.search(
        r'listenerRulePriority: (\d+),\s*httpListenerRulePaths: \[\s*\{\s*pathPattern: \{\s*values: \["([^"]+)"\]',
        index,
    )
    public.append(lr.Rule(int(registry.group(1)), registry.group(2), lr.DJANGO))
    assert "pythonRegistry: targetGroupRegistry" in index
    assert "pythonInternal: targetGroupInternal" in index

    assert sorted(public, key=lambda r: r.priority) == lr.PUBLIC_RULES
    assert sorted(internal, key=lambda r: r.priority) == lr.INTERNAL_RULES


def parse_lambda_functions():
    """Return {function name: (handler, memory, timeout, target group)} from infra."""
    functions = {}
    for relative in ("aws/index.ts", "aws/v2/index.ts"):
        source = read_infra(relative)
        target_groups = dict(
            (lambda_var, tg)
            for tg, lambda_var in re.findall(
                r'createLambdaTargetGroup\(\{\s*name: "([^"]+)",\s*lambda: (\w+),',
                source,
            )
        )
        for var, name, handler, memory, timeout in re.findall(
            r'const (\w+) = createDockerLambdaFunction\(\{\s*name: "([^"]+)",.*?dockerCommand: \["([^"]+)"\].*?memorySize: (\d+),\s*timeout: (\d+)',
            source,
            re.DOTALL,
        ):
            functions[name] = (handler, int(memory), int(timeout), target_groups[var])
    for relative in ("aws/app_api/index.ts", "aws/embed/index.ts"):
        source = read_infra(relative)
        names = dict(re.findall(r'const (\w+LambdaName) = "([^"]+)";', source))
        target_groups = dict(
            (lambda_var, tg)
            for tg, lambda_var in re.findall(
                r'createLambdaTargetGroup\(\{\s*name: "([^"]+)",\s*lambda: (\w+),',
                source,
            )
        )
        for var, name_var, handler, memory, timeout in re.findall(
            r"const \{ lambdaFunction: (\w+) \} = createLambdaFunction\(.*?name: (\w+),.*?handler: \"([^\"]+)\".*?memorySize: (\d+),\s*timeout: (\d+)",
            source,
            re.DOTALL,
        ):
            functions[names[name_var]] = (
                handler,
                int(memory),
                int(timeout),
                target_groups[var],
            )
    return functions


def test_lambda_targets_match_infra():
    functions = parse_lambda_functions()
    targets = {
        rule.target
        for rule in lr.PUBLIC_RULES + lr.INTERNAL_RULES
        if isinstance(rule.target, lr.LambdaTarget)
    }
    assert {t.function_name for t in targets} <= set(functions)
    for t in targets:
        assert functions[t.function_name] == (
            t.handler,
            t.memory_mb,
            t.timeout_seconds,
            t.target_group,
        )


def test_target_groups_are_single_value():
    source = read_infra("lib/scorer/routing-utils.ts")
    assert "lambdaMultiValueHeadersEnabled" not in source
    assert "multi_value_headers" not in source


# Every construct in infra that creates an ALB listener rule, and how many
# times each file uses it. The router models the rules of routing-rules.ts and
# the /registry/* rule of index.ts; anything else that can create a rule must
# be looked at (and added to the router if it routes to this code) before this
# table is updated.
LISTENER_RULE_CONSTRUCTS = re.compile(
    r"new (?:[\w.]+\.)?ListenerRule\("
    r"|\b(?:createListenerRule|createWeightedListenerRule|buildHttpLambdaFn"
    r"|createEmbedLambdaGeneric|createAppLambdaGeneric|createEmbedLambdaRateLimit"
    r"|createVerifierService|createScorerECSService)\("
    r"|httpListenerRulePaths:"
)
CONSTRUCT_DEFINITION = re.compile(r"function \w+\($")


def listener_rule_constructs() -> dict:
    found = {}
    for path in sorted(INFRA.rglob("*.ts")):
        if "node_modules" in path.parts:
            continue
        for line in path.read_text().splitlines():
            for match in LISTENER_RULE_CONSTRUCTS.finditer(line):
                if CONSTRUCT_DEFINITION.search(line[: match.end()]):
                    continue
                key = (
                    str(path.relative_to(INFRA)),
                    re.sub(r"new [\w.]+\.", "new ", match.group(0)).rstrip("(:"),
                )
                found[key] = found.get(key, 0) + 1
    return found


def test_no_listener_rules_outside_the_known_constructs():
    parsed = parse_routing_rules()
    source = read_infra("lib/scorer/routing-rules.ts")
    calls = len(re.findall(r"\bcreate(?:Weighted)?ListenerRule\(", source))
    # parse_routing_rules() read every rule routing-rules.ts creates
    assert calls == len(parsed)

    assert listener_rule_constructs() == {
        # The two helpers routing-rules.ts calls
        ("lib/scorer/routing-utils.ts", "new ListenerRule"): 2,
        ("lib/scorer/routing-rules.ts", "createListenerRule"): len(
            re.findall(r"\bcreateListenerRule\(", source)
        ),
        ("lib/scorer/routing-rules.ts", "createWeightedListenerRule"): len(
            re.findall(r"\bcreateWeightedListenerRule\(", source)
        ),
        # createScorerECSService adds a rule when given httpListenerRulePaths,
        # which only the registry service (/registry/*, priority 3000) is.
        # buildHttpLambdaFn is never called.
        ("lib/scorer/new_service.ts", "new ListenerRule"): 2,
        ("aws/index.ts", "createScorerECSService"): 3,
        ("aws/index.ts", "httpListenerRulePaths"): 1,
        # Never called: createEmbedLambdaGeneric (alias createAppLambdaGeneric)
        # and createEmbedLambdaRateLimit.
        ("aws/embed/lambda_generic.ts", "new ListenerRule"): 1,
        ("aws/embed/rate_limit.ts", "new ListenerRule"): 1,
        # /verifier/* on the internal listener goes to the verifier service,
        # which is not this code: the router leaves it out on purpose.
        ("aws/verifier.ts", "new ListenerRule"): 1,
        ("aws/index.ts", "createVerifierService"): 1,
    }
    index = read_infra("aws/index.ts")
    assert re.search(
        r'albPriorityRule: 1011,\s*pathPatterns: \["/verifier/\*"\]', index
    )


###########################################################
# Dispatch
###########################################################

PUB = "public"
INT = "internal"
HOST = "api.passport.xyz"

ROUTES = [
    (PUB, "POST", "/registry/submit-passport", HOST, lr.SUBMIT_PASSPORT),
    (PUB, "GET", "/registry/submit-passport", HOST, lr.DJANGO),
    (PUB, "GET", "/registry/score/1/0xabc", HOST, lr.DJANGO),
    (PUB, "POST", "/ceramic-cache/score/0xabc", HOST, lr.CC_SCORE_POST),
    (PUB, "GET", "/ceramic-cache/score/0xabc", HOST, lr.CC_SCORE_GET),
    (PUB, "GET", "/ceramic-cache/score/abc", HOST, lr.DJANGO),
    (PUB, "POST", "/ceramic-cache/stamps/bulk", HOST, lr.CC_BULK_POST),
    (PUB, "PATCH", "/ceramic-cache/stamps/bulk", HOST, lr.CC_BULK_PATCH),
    (PUB, "DELETE", "/ceramic-cache/stamps/bulk", HOST, lr.CC_BULK_DELETE),
    (PUB, "GET", "/ceramic-cache/stamps/bulk", HOST, lr.DJANGO),
    (PUB, "GET", "/passport/analysis/0xabc", HOST, lr.PASSPORT_ANALYSIS),
    (PUB, "GET", "/ceramic-cache/weights", HOST, lr.CC_WEIGHTS),
    (PUB, "HEAD", "/ceramic-cache/weights", HOST, lr.DJANGO),
    (PUB, "GET", "/ceramic-cache/stamp", HOST, lr.CC_STAMP_GET),
    (PUB, "GET", "/ceramic-cache/stamp/", HOST, lr.DJANGO),
    (PUB, "GET", "/v2/models/score/0xabc", HOST, lr.V2_MODEL_SCORE),
    (PUB, "GET", "/v2/models/score/0xabc", "API.Passport.XYZ:443", lr.V2_MODEL_SCORE),
    (PUB, "GET", "/v2/models/score/0xabc", "scorer-abc.a.run.app", lr.DJANGO),
    (PUB, "GET", "/v2/models/score/0xabc", "passport.xyz", lr.DJANGO),
    (PUB, "GET", "/v2/models/score/0xabc", "api.scorer.gitcoin.co", lr.GITCOIN_BLOCKED),
    (PUB, "GET", "/v2/stamps/1/score/0xabc", HOST, lr.V2_STAMP_SCORE),
    (PUB, "GET", "/v2/stamps/1/score/0xabc/history", HOST, lr.DJANGO),
    (PUB, "POST", "/v2/stamps/1/score/0xabc", HOST, lr.DJANGO),
    (PUB, "GET", "/v2/stamps/1", HOST, lr.DJANGO),
    (PUB, "GET", "/account/nonce", HOST, lr.APP_API_NONCE),
    (PUB, "OPTIONS", "/account/nonce", HOST, lr.APP_API_NONCE),
    (PUB, "POST", "/account/nonce", HOST, lr.DJANGO),
    (PUB, "POST", "/ceramic-cache/authenticate", HOST, lr.APP_API_AUTHENTICATE),
    (PUB, "POST", "/ceramic-cache/authenticate/v2", HOST, lr.APP_API_AUTHENTICATE),
    (PUB, "OPTIONS", "/ceramic-cache/authenticate", HOST, lr.APP_API_AUTHENTICATE),
    (PUB, "GET", "/ceramic-cache/authenticate", HOST, lr.DJANGO),
    # The public ALB has no /internal/* rule
    (PUB, "POST", "/internal/embed/stamps/0xabc", HOST, lr.DJANGO),
    (PUB, "GET", "/internal/embed/validate-api-key", HOST, lr.DJANGO),
    (INT, "POST", "/internal/embed/stamps/0xabc", "x", lr.EMBED_ADD_STAMPS),
    (INT, "GET", "/internal/embed/validate-api-key", "x", lr.EMBED_VALIDATE_KEY),
    (INT, "GET", "/internal/embed/score/1/0xabc", "x", lr.EMBED_GET_SCORE),
    (INT, "GET", "/internal/embed/weights", "x", lr.DJANGO),
    (INT, "GET", "/internal/score/v2/1/0xabc", "x", lr.DJANGO),
    (INT, "POST", "/registry/submit-passport", "x", lr.DJANGO),
    (INT, "GET", "/ceramic-cache/weights", "x", lr.DJANGO),
]


class Spy:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result or {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": "{}",
        }
        self.error = error

    def __call__(self, event, context):
        self.calls.append((event, context))
        if self.error:
            raise self.error
        return self.result() if callable(self.result) else self.result


class FakeDjango:
    def __init__(self):
        self.scopes = []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope)
        await send({"type": "http.response.start", "status": 299, "headers": []})
        await send({"type": "http.response.body", "body": b"django"})


POOLS = []


def make_pool(threads=2, queue_size=4, max_abandoned=2, on_exhausted=None):
    pool = lr.HandlerPool(
        threads,
        queue_size,
        max_abandoned,
        on_exhausted or (lambda: pytest.fail("pool exhausted")),
    )
    POOLS.append(pool)
    return pool


@pytest.fixture(autouse=True)
def shut_down_pools():
    yield
    while POOLS:
        POOLS.pop().shutdown()


def make_router(listener, spies=None, pool=None):
    spies = spies or {}
    handlers = {
        handler: spies.get(handler, Spy())
        for handler in {
            r.target.handler
            for r in lr.PUBLIC_RULES + lr.INTERNAL_RULES
            if isinstance(r.target, lr.LambdaTarget)
        }
    }
    rules = lr.PUBLIC_RULES if listener == PUB else lr.INTERNAL_RULES
    django = FakeDjango()
    router = lr.LambdaRouter(rules, django, handlers, pool=pool or make_pool())
    return router, handlers, django


@pytest.mark.parametrize("listener,method,path,host,expected", ROUTES)
async def test_dispatch(listener, method, path, host, expected):
    router, handlers, django = make_router(listener)
    status, headers, body = await asgi_call(
        router, method, path, headers=[("Host", host)]
    )

    called = {h: s.calls for h, s in handlers.items() if s.calls}
    if expected == lr.DJANGO:
        assert (status, body) == (299, b"django")
        assert called == {}
        assert django.scopes[0]["path"] == path
    elif isinstance(expected, lr.FixedResponse):
        assert status == 400
        assert dict(headers)["content-type"] == "application/json"
        assert json.loads(body) == {
            "msg": "This service is not available for requests to the `*.gitcoin.co` domain"
        }
        assert called == {} and django.scopes == []
    else:
        assert status == 200
        assert list(called) == [expected.handler]
        event, context = called[expected.handler][0]
        assert event["httpMethod"] == method
        assert event["path"] == path
        assert context.function_name == expected.function_name
        assert django.scopes == []


async def test_non_http_scope_goes_to_django():
    router, _, django = make_router(PUB)
    scope = {"type": "lifespan"}
    sent = []

    async def send(message):
        sent.append(message)

    await router(scope, None, send)
    assert django.scopes == [scope]


async def test_event_shape():
    spy = Spy()
    router, _, _ = make_router(PUB, {lr.V2_STAMP_SCORE.handler: spy})
    await asgi_call(
        router,
        "GET",
        "/v2/stamps/12/score/0xAbC",
        query=b"model=a%2Cb&x=1&x=2&flag&&plus=a+b",
        headers=[
            ("Host", "api.passport.xyz"),
            ("X-API-Key", "abc.def"),
            ("Cookie", "a=1"),
            ("Cookie", "b=2"),
            ("Content-Type", "application/json"),
            ("X-Cloud-Trace-Context", "105445aa7843bc8bf206b12000100000/1;o=1"),
        ],
        body=b'{"k": "v"}',
    )
    event, context = spy.calls[0]
    assert event == {
        "requestContext": {
            "elb": {
                "targetGroupArn": "arn:aws:elasticloadbalancing:local:000000000000:targetgroup/l-pp-v2-stamp-score/lambda-router"
            }
        },
        "httpMethod": "GET",
        "path": "/v2/stamps/12/score/0xAbC",
        "queryStringParameters": {
            "model": "a%2Cb",
            "x": "2",
            "flag": "",
            "plus": "a+b",
        },
        "headers": {
            "host": "api.passport.xyz",
            "x-api-key": "abc.def",
            "cookie": "b=2",
            "content-type": "application/json",
            "x-cloud-trace-context": "105445aa7843bc8bf206b12000100000/1;o=1",
        },
        "body": '{"k": "v"}',
        "isBase64Encoded": False,
    }
    assert context.aws_request_id == "105445aa7843bc8bf206b12000100000"
    assert context.function_name == "passport-v2-stamp-score"
    assert context.memory_limit_in_mb == "256"
    assert context.function_version == "$LATEST"
    assert 0 < context.get_remaining_time_in_millis() <= 60_000


@pytest.mark.parametrize(
    "headers,body,expected_body,expected_b64",
    [
        ([], b"", "", False),
        ([("Content-Type", "application/json; charset=utf-8")], b"[1]", "[1]", False),
        ([("Content-Type", "text/plain")], b"hi", "hi", False),
        ([("Content-Type", "application/xml")], b"<a/>", "<a/>", False),
        ([], b"[1]", base64.b64encode(b"[1]").decode(), True),
        ([("Content-Type", "application/octet-stream")], b"\x00", "AA==", True),
        (
            [("Content-Type", "application/json"), ("Content-Encoding", "gzip")],
            b"[1]",
            base64.b64encode(b"[1]").decode(),
            True,
        ),
    ],
)
async def test_body_encoding(headers, body, expected_body, expected_b64):
    spy = Spy()
    router, _, _ = make_router(PUB, {lr.CC_BULK_POST.handler: spy})
    await asgi_call(
        router, "POST", "/ceramic-cache/stamps/bulk", headers=headers, body=body
    )
    event, _ = spy.calls[0]
    assert (event["body"], event["isBase64Encoded"]) == (expected_body, expected_b64)
    assert event["queryStringParameters"] == {}


async def test_request_id_from_traceparent_or_random():
    spy = Spy()
    router, _, _ = make_router(PUB, {lr.CC_WEIGHTS.handler: spy})
    await asgi_call(
        router,
        "GET",
        "/ceramic-cache/weights",
        headers=[
            ("traceparent", "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
        ],
    )
    await asgi_call(router, "GET", "/ceramic-cache/weights")
    assert spy.calls[0][1].aws_request_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert re.fullmatch(r"[0-9a-f-]{36}", spy.calls[1][1].aws_request_id)


async def test_response_translation():
    spy = Spy(
        {
            "statusCode": 201,
            "statusDescription": "200 OK",
            "isBase64Encoded": True,
            "headers": {
                "Content-Type": "application/octet-stream",
                "Access-Control-Allow-Origin": "*",
                "Content-Length": "999",
                "Connection": "close",
            },
            "body": base64.b64encode(b"\x01\x02").decode(),
        }
    )
    router, _, _ = make_router(PUB, {lr.CC_WEIGHTS.handler: spy})
    status, headers, body = await asgi_call(router, "GET", "/ceramic-cache/weights")
    assert status == 201
    assert body == b"\x01\x02"
    assert headers == [
        ("content-type", "application/octet-stream"),
        ("access-control-allow-origin", "*"),
        ("content-length", "2"),
    ]


async def test_response_without_base64_flag():
    spy = Spy({"statusCode": 200, "headers": {"A": "b"}, "body": "ok"})
    router, _, _ = make_router(PUB, {lr.CC_WEIGHTS.handler: spy})
    assert await asgi_call(router, "GET", "/ceramic-cache/weights") == (
        200,
        [("a", "b"), ("content-length", "2")],
        b"ok",
    )


@pytest.mark.parametrize(
    "spy",
    [
        Spy(error=RuntimeError("boom")),
        Spy({"headers": {}, "body": ""}),
        Spy("not a dict"),
        Spy({"statusCode": 200, "headers": {}, "body": "x" * (1024 * 1024)}),
        Spy({"statusCode": 200, "headers": {}, "body": object()}),
    ],
)
async def test_bad_lambda_result_is_502(spy):
    router, _, _ = make_router(PUB, {lr.CC_WEIGHTS.handler: spy})
    status, headers, body = await asgi_call(router, "GET", "/ceramic-cache/weights")
    assert status == 502
    assert dict(headers)["content-type"] == "text/html"
    assert b"<h1>502 Bad Gateway</h1>" in body


async def test_request_body_over_1mb_is_413():
    spy = Spy()
    router, _, _ = make_router(PUB, {lr.CC_BULK_POST.handler: spy})
    status, _, body = await asgi_call(
        router,
        "POST",
        "/ceramic-cache/stamps/bulk",
        headers=[("Content-Type", "application/json")],
        body=b"x" * (1024 * 1024 + 1),
    )
    assert status == 413
    assert b"413 Request Entity Too Large" in body
    assert spy.calls == []


async def test_client_disconnect_does_not_invoke_handler():
    spy = Spy()
    router, _, _ = make_router(PUB, {lr.CC_BULK_POST.handler: spy})
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/ceramic-cache/stamps/bulk",
        "headers": [],
        "query_string": b"",
    }
    messages = [
        {"type": "http.request", "body": b"[", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    await router(scope, receive, send)
    assert spy.calls == [] and sent == []


async def test_handler_runs_like_a_lambda_runtime():
    """
    Handlers get a thread with no running loop but a usable
    asyncio.get_event_loop(), and async_to_sync works inside them.
    """
    seen = {}

    async def coro():
        return "async"

    def handler(event, context):
        loop = asyncio.get_event_loop()
        seen["loop_running"] = loop.is_running()
        seen["run_until_complete"] = loop.run_until_complete(asyncio.sleep(0, "ok"))
        seen["async_to_sync"] = async_to_sync(coro)()
        return {"statusCode": 200, "headers": {}, "body": ""}

    router, _, _ = make_router(PUB, {lr.CC_WEIGHTS.handler: handler})
    for _ in range(2):
        status, _, _ = await asgi_call(router, "GET", "/ceramic-cache/weights")
        assert status == 200
        assert seen == {
            "loop_running": False,
            "run_until_complete": "ok",
            "async_to_sync": "async",
        }


def test_applications_use_their_own_tables():
    assert lr.public_application.rules is lr.PUBLIC_RULES
    assert lr.internal_application.rules is lr.INTERNAL_RULES
    assert lr.public_application.pool is lr.internal_application.pool
    assert lr.public_application.pool is lr.default_pool()
    assert set(lr.public_application.handlers) == {
        r.target.handler
        for r in lr.PUBLIC_RULES + lr.INTERNAL_RULES
        if isinstance(r.target, lr.LambdaTarget)
    }


def test_imports_standalone_like_gunicorn():
    """gunicorn imports the module with no settings module configured."""
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    result = subprocess.run(
        [sys.executable, "-c", "import scorer.lambda_router"],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-2000:]


###########################################################
# Paths
###########################################################


@pytest.mark.parametrize(
    "method,path,expected,event_path",
    [
        # `$` would match before the trailing newline of a decoded path
        ("GET", "/ceramic-cache/weights%0A", lr.DJANGO, None),
        ("GET", "/ceramic-cache/weights%0a", lr.DJANGO, None),
        # Encoded letters are not decoded before matching
        ("GET", "/ceramic-cache/w%65ights", lr.DJANGO, None),
        ("GET", "/account/%6Eonce", lr.DJANGO, None),
        # An encoded slash is not a path separator
        ("GET", "/v2/models/score%2F0xabc", lr.DJANGO, None),
        (
            "GET",
            "/v2/stamps/1/score/0xabc%2Fhistory",
            lr.V2_STAMP_SCORE,
            "/v2/stamps/1/score/0xabc%2Fhistory",
        ),
        # Wildcards match encoded characters as they are, and the handler sees
        # the path that matched
        (
            "GET",
            "/v2/models/score/0xabc%0A",
            lr.V2_MODEL_SCORE,
            "/v2/models/score/0xabc%0A",
        ),
        (
            "POST",
            "/ceramic-cache/score/0x%61bc",
            lr.CC_SCORE_POST,
            "/ceramic-cache/score/0x%61bc",
        ),
    ],
)
async def test_rules_match_the_raw_path(method, path, expected, event_path):
    router, handlers, django = make_router(PUB)
    status, _, _ = await asgi_call(router, method, path, headers=[("Host", HOST)])
    called = {h: s.calls for h, s in handlers.items() if s.calls}
    if expected == lr.DJANGO:
        assert status == 299 and called == {}
    else:
        assert status == 200
        assert list(called) == [expected.handler]
        assert called[expected.handler][0][0]["path"] == event_path


@pytest.mark.parametrize(
    "raw", [b"/ceramic-cache/weights\n", b"/account/no\x00nce", b"/x\x7f"]
)
async def test_control_characters_in_the_path_are_400(raw):
    router, handlers, django = make_router(PUB)
    status, headers, body = await asgi_call(
        router, "GET", "/", raw_path=raw, headers=[("Host", HOST)]
    )
    assert status == 400
    assert dict(headers)["content-type"] == "text/html"
    assert b"<h1>400 Bad Request</h1>" in body
    assert django.scopes == [] and not any(s.calls for s in handlers.values())


def test_glob_is_anchored_at_both_ends():
    rule = lr.Rule(1, "/a/*/b", lr.DJANGO)
    assert rule.matches("GET", "/a/x/b", "h")
    assert not rule.matches("GET", "/a/x/b\n", "h")
    assert not rule.matches("GET", "/a/x/bc", "h")
    assert not rule.matches("GET", "x/a/x/b", "h")
    host_rule = lr.Rule(1, "/*", lr.DJANGO, host="*.passport.xyz")
    assert not host_rule.matches("GET", "/", "api.passport.xyz\n")


###########################################################
# Concurrency, timeouts and the queue
###########################################################

# Timeouts well clear of the tests' waits; the timeout tests use their own.
SLOW = lr.LambdaTarget("slow-fn", "l-slow", "test.slow.handler", 30, 128)
FAST = lr.LambdaTarget("fast-fn", "l-fast", "test.fast.handler", 30, 128)


class Gate:
    """A handler that blocks until released, and records when it ran."""

    def __init__(self):
        self.release = threading.Event()
        self.entered = 0
        self.remaining_ms = []
        self.lock = threading.Lock()

    def __call__(self, event, context):
        with self.lock:
            self.entered += 1
        self.remaining_ms.append(context.get_remaining_time_in_millis())
        self.release.wait(10)
        return {"statusCode": 200, "headers": {}, "body": "slow"}


def fast(event, context):
    return {"statusCode": 200, "headers": {}, "body": "fast"}


def make_test_router(pool, slow, slow_target=SLOW):
    rules = [
        lr.Rule(1, "/slow", slow_target, ("GET",)),
        lr.Rule(2, "/fast", FAST, ("GET",)),
    ]
    django = FakeDjango()
    handlers = {slow_target.handler: slow, FAST.handler: fast}
    return lr.LambdaRouter(rules, django, handlers, pool=pool)


async def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        await asyncio.sleep(0.01)


async def test_slow_handlers_do_not_block_a_fast_route_within_the_pool():
    gate = Gate()
    router = make_test_router(make_pool(threads=3, queue_size=4), gate)
    slow = [asyncio.create_task(asgi_call(router, "GET", "/slow")) for _ in range(2)]
    try:
        await wait_until(lambda: gate.entered == 2)
        started = time.monotonic()
        assert await asgi_call(router, "GET", "/fast") == (
            200,
            [("content-length", "4")],
            b"fast",
        )
        assert time.monotonic() - started < 0.5
        assert not any(task.done() for task in slow)
    finally:
        gate.release.set()
    assert [(await task)[2] for task in slow] == [b"slow", b"slow"]


async def test_a_call_waits_for_a_thread_when_the_pool_is_busy():
    gate = Gate()
    router = make_test_router(make_pool(threads=2, queue_size=4), gate)
    slow = [asyncio.create_task(asgi_call(router, "GET", "/slow")) for _ in range(2)]
    await wait_until(lambda: gate.entered == 2)
    queued = asyncio.create_task(asgi_call(router, "GET", "/fast"))
    await asyncio.sleep(0.2)
    assert not queued.done()
    gate.release.set()
    assert (await queued)[2] == b"fast"
    await asyncio.gather(*slow)


async def test_full_queue_is_503():
    gate = Gate()
    pool = make_pool(threads=1, queue_size=1)
    router = make_test_router(pool, gate)
    running = asyncio.create_task(asgi_call(router, "GET", "/slow"))
    await wait_until(lambda: gate.entered == 1)
    queued = asyncio.create_task(asgi_call(router, "GET", "/fast"))
    await wait_until(lambda: pool.stats()["queued"] == 1)

    status, headers, body = await asgi_call(router, "GET", "/fast")
    assert status == 503
    assert dict(headers)["content-type"] == "text/html"
    assert b"<h1>503 Service Temporarily Unavailable</h1>" in body

    gate.release.set()
    assert (await running)[0] == 200
    assert (await queued)[0] == 200
    assert (await asgi_call(router, "GET", "/fast"))[0] == 200


async def test_timeout_is_502_and_a_new_thread_takes_over():
    gate = Gate()
    target = lr.LambdaTarget("slow-fn", "l-slow", "test.slow.handler", 0.3, 128)
    pool = make_pool(threads=1, queue_size=2, max_abandoned=2)
    router = make_test_router(pool, gate, target)
    try:
        started = time.monotonic()
        status, headers, body = await asgi_call(router, "GET", "/slow")
        assert status == 502
        assert dict(headers)["content-type"] == "text/html"
        assert b"<h1>502 Bad Gateway</h1>" in body
        assert 0.3 <= time.monotonic() - started < 2
        assert pool.stats() == {
            "threads": 2,
            "queued": 0,
            "abandoned": 1,
            "exhausted": False,
        }
        # The pool still has a thread for other calls
        assert (await asgi_call(router, "GET", "/fast"))[2] == b"fast"
    finally:
        gate.release.set()
    # The abandoned thread retires once its call returns
    await wait_until(lambda: pool.stats()["threads"] == 1)
    assert pool.stats()["abandoned"] == 0
    assert (await asgi_call(router, "GET", "/fast"))[2] == b"fast"


async def test_too_many_stuck_threads_replace_the_worker():
    gate = Gate()
    exhausted = []
    target = lr.LambdaTarget("slow-fn", "l-slow", "test.slow.handler", 0.2, 128)
    pool = make_pool(
        threads=2,
        queue_size=2,
        max_abandoned=2,
        on_exhausted=lambda: exhausted.append(1),
    )
    router = make_test_router(pool, gate, target)
    try:
        results = await asyncio.gather(
            asgi_call(router, "GET", "/slow"), asgi_call(router, "GET", "/slow")
        )
        assert [r[0] for r in results] == [502, 502]
        assert exhausted == [1]
        assert pool.stats()["exhausted"]
        # No more Lambda calls in this worker; Django still answers
        assert (await asgi_call(router, "GET", "/fast"))[0] == 503
        assert (await asgi_call(router, "GET", "/other"))[0] == 299
    finally:
        gate.release.set()
    await wait_until(lambda: pool.stats()["abandoned"] == 0)
    assert exhausted == [1]


async def test_deadline_starts_when_the_call_starts():
    first, second = Gate(), Gate()
    target = lr.LambdaTarget("short-fn", "l-short", "test.short.handler", 0.5, 128)
    pool = make_pool(threads=1, queue_size=2)
    rules = [lr.Rule(1, "/a", target, ("GET",)), lr.Rule(2, "/b", SLOW, ("GET",))]
    router = lr.LambdaRouter(
        rules, FakeDjango(), {target.handler: second, SLOW.handler: first}, pool=pool
    )
    blocker = asyncio.create_task(asgi_call(router, "GET", "/b"))
    await wait_until(lambda: first.entered == 1)
    queued = asyncio.create_task(asgi_call(router, "GET", "/a"))
    # Longer in the queue than the function's whole timeout
    await asyncio.sleep(0.6)
    first.release.set()
    await wait_until(lambda: second.entered == 1)
    await asyncio.sleep(0.1)
    second.release.set()
    assert (await queued)[0] == 200
    assert second.remaining_ms[0] > 400
    await blocker


async def test_client_gone_while_queued_skips_the_handler():
    gate = Gate()
    spy = Spy()
    pool = make_pool(threads=1, queue_size=2)
    rules = [lr.Rule(1, "/slow", SLOW, ("GET",)), lr.Rule(2, "/fast", FAST, ("GET",))]
    router = lr.LambdaRouter(
        rules, FakeDjango(), {SLOW.handler: gate, FAST.handler: spy}, pool=pool
    )
    running = asyncio.create_task(asgi_call(router, "GET", "/slow"))
    await wait_until(lambda: gate.entered == 1)
    gone = asyncio.Event()
    queued = asyncio.create_task(asgi_call(router, "GET", "/fast", disconnect=gone))
    await wait_until(lambda: pool.stats()["queued"] == 1)
    gone.set()
    await asyncio.sleep(0.05)
    gate.release.set()
    assert await queued is None
    assert spy.calls == []
    await running
    # The thread is free for the next call
    assert (await asgi_call(router, "GET", "/fast"))[0] == 200


async def test_context_does_not_carry_over_between_calls():
    seen = []

    def first(event, context):
        bind_contextvars(leaked="yes")
        return {"statusCode": 200, "headers": {}, "body": ""}

    def second(event, context):
        seen.append(dict(get_contextvars()))
        return {"statusCode": 200, "headers": {}, "body": ""}

    # One thread, so both calls run on it
    router, _, _ = make_router(
        PUB,
        {lr.CC_WEIGHTS.handler: first, lr.CC_STAMP_GET.handler: second},
        pool=make_pool(threads=1),
    )
    await asgi_call(router, "GET", "/ceramic-cache/weights")
    await asgi_call(router, "GET", "/ceramic-cache/stamp")
    assert seen == [{}]


def test_pool_settings_from_environment(monkeypatch):
    for name in (
        "LAMBDA_ROUTER_THREADS",
        "LAMBDA_ROUTER_QUEUE",
        "LAMBDA_ROUTER_MAX_ABANDONED",
    ):
        monkeypatch.delenv(name, raising=False)
    pool = lr.HandlerPool.from_env()
    assert (pool.threads, pool.queue_size, pool.max_abandoned) == (8, 32, 4)

    monkeypatch.setenv("LAMBDA_ROUTER_THREADS", "3")
    monkeypatch.setenv("LAMBDA_ROUTER_QUEUE", "5")
    monkeypatch.setenv("LAMBDA_ROUTER_MAX_ABANDONED", "2")
    pool = lr.HandlerPool.from_env()
    assert (pool.threads, pool.queue_size, pool.max_abandoned) == (3, 5, 2)

    monkeypatch.setenv("LAMBDA_ROUTER_QUEUE", "0")
    with pytest.raises(ValueError):
        lr.HandlerPool.from_env()
