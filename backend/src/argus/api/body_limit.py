"""Request body cap (Sentinel M8), a pure ASGI middleware outside every route, so it applies before any body is
parsed and before authentication.

A declared Content-Length over the cap (or not a number) is answered 413 without reading the body. Otherwise the
bytes actually received are counted (chunked uploads carry no length); past the cap the application is handed an
empty final chunk and whatever it answers is replaced by the 413 envelope, so a route that swallows the parse
error (FastAPI turns it into 400) still cannot answer differently.
"""

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from argus.contracts import ErrorEnvelope


def _too_large() -> tuple[Message, Message]:
    body = json.dumps(ErrorEnvelope(code="payload_too_large", message="the request body is too large")
                      .model_dump(mode="json")).encode()
    start = {"type": "http.response.start", "status": 413,
             "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                         (b"cache-control", b"no-store"), (b"connection", b"close")]}
    return start, {"type": "http.response.body", "body": body}


class BodyLimit:
    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_bytes):
            for message in _too_large():
                await send(message)
            return
        received, over, started = 0, False, False

        async def bounded_receive() -> Message:
            nonlocal received, over
            if over:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    over = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if over:  # replace the application's answer (a parse error or anything else) with the 413
                if message["type"] == "http.response.start" and not started:
                    started = True
                    for m in _too_large():
                        await send(m)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await self.app(scope, bounded_receive, guarded_send)
        if over and not started:  # the application answered nothing
            for message in _too_large():
                await send(message)
