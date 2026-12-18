"""Error envelope handling. Responses carry codes, messages and structural detail; never payload content."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from argus.contracts import ErrorEnvelope


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, detail: dict[str, Any] | None = None):
        self.status_code, self.envelope = status_code, ErrorEnvelope(code=code, message=message, detail=detail)


def _respond(status_code: int, envelope: ErrorEnvelope) -> JSONResponse:
    return JSONResponse(envelope.model_dump(mode="json"), status_code=status_code)


async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
    return _respond(exc.status_code, exc.envelope)


async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
    return _respond(exc.status_code, ErrorEnvelope(code=f"http_{exc.status_code}", message=str(exc.detail)))


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # Location and error type only: pydantic messages and `input` may echo submitted content.
    errors = [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]
    return _respond(422, ErrorEnvelope(code="validation_error", message="request failed validation",
                                       detail={"errors": errors}))


async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
    return _respond(500, ErrorEnvelope(code="internal_error", message="internal error"))


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(ApiError, _api_error)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _unhandled)
