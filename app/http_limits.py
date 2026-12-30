"""Bornes appliquées à toute requête : taille du corps, compression, journaux."""
import logging

from fastapi import HTTPException
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import JSONResponse

_MAX_BODY = 2 * 1024 * 1024
# Le fichier d'import (10 Mo, vérifié par la route) et son enveloppe multipart.
_MAX_BODY_BY_PATH = {"/settings/import": 11 * 1024 * 1024}


class BodyLimitMiddleware:
    """Refuse un corps trop gros pendant sa lecture. FastAPI le lit en entier avant
    les dépendances, donc avant l'authentification et la limite de débit."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = _MAX_BODY_BY_PATH.get(scope["path"], _MAX_BODY)
        declared = dict(scope["headers"]).get(b"content-length", b"0")
        if declared.isdigit() and int(declared[:20]) > limit:
            response = JSONResponse({"detail": "Request body too large"}, status_code=413)
            return await response(scope, receive, send)
        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(status_code=413, detail="Request body too large")
            return message

        await self.app(scope, bounded_receive, send)


class TextGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope, receive, send) -> None:
        if scope.get("path") == "/proxy/img":
            return await self.app(scope, receive, send)
        await super().__call__(scope, receive, send)


def _one_line(value):
    if isinstance(value, (str, Exception)):
        return str(value).replace("\r", "\\r").replace("\n", "\\n")
    return value


def install_log_sanitizer() -> None:
    """Une valeur venue d'un site distant ne peut plus écrire une fausse ligne de journal."""
    previous = logging.getLogRecordFactory()
    if getattr(previous, "_excerpta", False):
        return

    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        if record.name.startswith("excerpta") and isinstance(record.args, tuple):
            record.args = tuple(_one_line(a) for a in record.args)
        return record

    factory._excerpta = True
    logging.setLogRecordFactory(factory)
