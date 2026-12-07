import asyncio
from urllib.parse import unquote


async def asgi_call(
    app, method, path, query=b"", headers=(), body=b"", raw_path=None, disconnect=None
):
    """
    Drive an ASGI app with one HTTP request and collect the response, or None
    if the app sent none.

    As with uvicorn, receive() returns http.disconnect after the body only once
    the response is complete, or once `disconnect` (an asyncio.Event) is set.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": unquote(path),
        "raw_path": raw_path if raw_path is not None else path.encode(),
        "query_string": query,
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    sent = []
    gone = disconnect or asyncio.Event()

    async def receive():
        if messages:
            return messages.pop(0)
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            gone.set()

    await app(scope, receive, send)
    if not sent:
        return None
    start = sent[0]
    return (
        start["status"],
        [(k.decode(), v.decode()) for k, v in start["headers"]],
        b"".join(m.get("body", b"") for m in sent[1:]),
    )
