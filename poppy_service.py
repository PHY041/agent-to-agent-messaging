"""Signed-out Poppy 1.0 JSON routes for one local test pairing."""

import asyncio
import json
import re
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from poppy_discovery import document, domain


LIMIT = 64 * 1024
ROOT = "/poppy/conversations"
DISCOVERY = "/.well-known/poppy.json"
OAUTH = "/.well-known/oauth-protected-resource"
IDENTIFIER = re.compile("[A-Za-z0-9_-]{1,256}")


def error(code="invalid_request", status=400):
    return JSONResponse({"error": code}, status, headers={"Cache-Control": "no-store"})


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate field")
        result[key] = value
    return result


async def read_object(request):
    media = request.headers.get("content-type", "")
    if not re.fullmatch(
        r'application/json(?:\s*;\s*charset=(?:utf-8|"utf-8"))?', media, re.I
    ):
        raise ValueError("Expected UTF-8 JSON")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > LIMIT:
            raise ValueError("Body too large")
        data.extend(chunk)
    obj = json.loads(data.decode("utf8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("Expected an object")
    # Reject unpaired surrogates and non-finite numbers before recording a request.
    json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
    return obj


def read_options(request):
    fields = unique(
        parse_qsl(
            request.scope["query_string"].decode("ascii"),
            keep_blank_values=True,
            strict_parsing=True,
            errors="strict",
            max_num_fields=2,
        )
    )
    if fields.keys() - {"cursor", "wait"} or not re.fullmatch(
        "[0-9]+", fields.get("wait", "0")
    ):
        raise ValueError("Unexpected query")
    cursor = fields.get("cursor")
    if request.method == "GET":
        cursor = request.headers.get("last-event-id", cursor)
    if cursor is not None and not IDENTIFIER.fullmatch(cursor):
        raise ValueError("Invalid cursor format")
    return cursor, "wait" in fields


def service(origin, verifier, conversation):
    host = domain(origin)

    async def handle(request):
        scope, headers = request.scope, request.headers
        path = scope["path"]
        names = [key.lower() for key, _ in scope["headers"]]
        if (
            scope["scheme"] != "https"
            or headers.get("host") != host
            or scope.get("raw_path") != path.encode()
            or b"authorization" in names
            or b"content-encoding" in names
            or len(names) != len(set(names))
        ):
            return error()
        if path in (DISCOVERY, OAUTH):
            if (
                request.method != "GET"
                or "poppy-session" in headers
                or "poppy-version" in headers
            ):
                return error()
            if path == OAUTH:
                return error("not_found", 404)
            return JSONResponse(document(origin))

        action = request.path_params.get("action", "create")
        cid = request.path_params.get("cid")
        if path != (ROOT if cid is None else f"{ROOT}/{cid}/{action}"):
            return error()
        if cid is not None and action not in ("messages", "events", "close"):
            return error("not_found", 404)
        if cid is not None and not IDENTIFIER.fullmatch(cid):
            return error()
        if request.method != ("GET" if action == "events" else "POST"):
            return error(status=405)
        if headers.get("poppy-version") != "1.0":
            return error("version_unsupported")
        token = headers.get("poppy-session")
        if not token or "," in token or not token.isascii() or not token.strip():
            return error("invalid_session")
        try:
            verifier.verify(token, request.method, origin + path)
        except ValueError:
            return error("invalid_session")
        try:
            cursor, wait = read_options(request)
            body = None if action == "events" else await read_object(request)
        except (ValueError, RecursionError):
            return error()
        status, payload = await asyncio.to_thread(
            conversation.dispatch, action, cid, body, cursor, wait
        )
        return JSONResponse(payload, status, headers={"Cache-Control": "no-store"})

    async def failure(request, exc):
        return error(
            "not_found" if exc.status_code == 404 else "invalid_request",
            exc.status_code,
        )

    app = Starlette(
        routes=[
            Route(path, handle, methods=["GET", "POST"])
            for path in (DISCOVERY, OAUTH, ROOT, ROOT + "/{cid}/{action}")
        ],
        exception_handlers={404: failure, 405: failure},
    )
    app.router.redirect_slashes = False
    return app
