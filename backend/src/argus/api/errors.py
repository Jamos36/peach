"""Error envelope handling. Responses carry codes, messages and structural detail; never payload content."""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from argus.contracts import ErrorEnvelope


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, detail: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None):
        self.status_code, self.envelope = status_code, ErrorEnvelope(code=code, message=message, detail=detail)
        self.headers = headers


def _respond(status_code: int, envelope: ErrorEnvelope, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(envelope.model_dump(mode="json"), status_code=status_code, headers=headers)


async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    return _respond(exc.status_code, exc.envelope, exc.headers)


async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return _respond(exc.status_code, ErrorEnvelope(code=f"http_{exc.status_code}", message=str(exc.detail)))


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Location and error type only: pydantic messages and `input` may echo submitted content.
    errors = [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
    return _respond(422, ErrorEnvelope(code="validation_error", message="request failed validation",
                                       detail={"errors": errors}))


log = logging.getLogger("argus.api")


class _Unhandled:
    """Outermost pure-ASGI guard. Starlette's ServerErrorMiddleware re-raises after its handler, so the server
    would log the message and traceback (which can quote payload); here the error ends as a 500 envelope and only
    its type name is logged."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started = False

        async def tracked(message):
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, tracked)
        except Exception as exc:  # noqa: BLE001 - type name only; messages can quote payload
            log.error("request.unhandled_error", extra={"error_type": type(exc).__name__})
            if not started:  # otherwise the response is already under way; the connection just ends
                await _respond(500, ErrorEnvelope(code="internal_error", message="internal error"))(
                    scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_middleware(_Unhandled)  # call after other middleware is added: the last added is outermost
