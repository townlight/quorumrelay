"""Versioned, authenticated ASGI adapter. No provider-specific behavior lives here."""

from __future__ import annotations

import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import replace
from threading import Lock
from uuid import uuid4
from urllib.parse import urlsplit

import anyio
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.middleware import Middleware
from starlette.exceptions import HTTPException
from jsonschema.exceptions import ValidationError
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Mount, Route

from .. import __version__
from ..models import OperationResult
from ..storage import ProgressRecorder, update_operation
from .openapi import document, validate_result
from .runtime import OPERATIONS, ServiceConfig, bound_request, execute, failure, resolve_input
from .files import allowed as file_input_allowed

HANDLE = re.compile(r"^[0-9a-f]{64}$")
ARTIFACT = re.compile(r"^[0-9a-f]{48}$")


def response(result, code=200, headers=None):
    try:
        value = validate_result(result.public_dict())
    except (ValueError, TypeError, ValidationError):
        value, code = failure("invalid_result", "The operation returned a non-JSON result.").public_dict(), 500
    return JSONResponse(value, status_code=code, headers=headers)


class RequestLimit:
    """Enforce actual streamed bytes before JSON/multipart parsing, not Content-Length alone."""

    def __init__(self, app, config):
        self.app, self.config = app, config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        try:
            host = urlsplit("http://" + headers.get(b"host", b"").decode("latin-1")).hostname
        except ValueError:
            host = None
        if host is None or host.lower() not in {h.lower().strip("[]") for h in self.config.allowed_hosts}:
            return await response(failure("host_denied", "Host is not allowed."), 400)(scope, receive, send)
        origin = headers.get(b"origin")
        if origin and origin.decode("latin-1") not in self.config.allowed_origins:
            return await response(failure("origin_denied", "Origin is not allowed."), 403)(scope, receive, send)
        upload = scope["path"] == "/v1/files"
        cap = self.config.transfer_bytes + 65536 if upload else self.config.json_bytes
        size, started = 0, False

        async def bounded_receive():
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > cap:
                    raise ValueError("transport_byte_limit")
            return message

        async def observed_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            # A streaming download has its own lifetime, not an input deadline.
            if scope["method"] in {"POST", "PUT", "PATCH"}:
                deadline_scope = anyio.CancelScope(
                    deadline=anyio.current_time() + self.config.request_timeout
                )
                scope.setdefault("state", {})["civic_request_deadline_scope"] = deadline_scope
                with deadline_scope:
                    await self.app(scope, bounded_receive, observed_send)
                if deadline_scope.cancel_called and not started:
                    await response(
                        failure("deadline_exceeded", "Request exceeded the service deadline."), 503
                    )(scope, receive, send)
            else:
                await self.app(scope, bounded_receive, observed_send)
        except ValueError as error:
            if str(error) != "transport_byte_limit" or started:
                raise
            await response(failure("size_limit", "Request exceeds the configured transport byte limit."), 413)(
                scope, receive, send)
        except TimeoutError:
            if not started:
                await response(failure("deadline_exceeded", "Request exceeded the service deadline."), 503)(
                    scope, receive, send)


def create_app(engine, config: ServiceConfig | None = None, *, mcp_token_verifier=None, mcp_principal_resolver=None):
    config = config or ServiceConfig()
    config.validate()
    from .agent_ready import (
        AgentPublicPolicyMiddleware,
        BearerAuthFailure,
        SlidingWindowRateLimiter,
        agent_principal,
        authorization_header_values,
        build_agent_ready,
        create_agent_store,
        parse_agent_authorization,
    )

    store = create_agent_store()
    limiter = SlidingWindowRateLimiter()
    jobs, jobs_lock = {}, Lock()
    executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="civic-job")

    def authenticate(request):
        values = authorization_header_values(request.headers)
        agent_token, has_agent = parse_agent_authorization(values)
        if has_agent:
            if agent_token is None:
                store.record_rejected("invalid_agent_token")
                return None, response(failure("invalid_agent_token", "Invalid agent token format."), 401)
            result = store.authenticate_bearer("Bearer " + agent_token)
            if isinstance(result, BearerAuthFailure):
                store.record_rejected(result.code)
                headers = {"Retry-After": str(result.retry_after_secs)} if result.retry_after_secs else None
                return None, response(failure(result.code, result.message), result.status, headers=headers)
            retry_after = store.check_rate_limit(result.token_id)
            if retry_after is not None:
                store.record_rejected("agent_rate_limited")
                store.record_rate_limited_audit(token_id=result.token_id, token_name=result.token_name)
                return None, response(
                    failure("agent_rate_limited", "Agent token rate limit exceeded."),
                    429,
                    headers={"Retry-After": str(retry_after)},
                )
            request.state.agent_token = result
            return agent_principal(result), None
        if len(values) > 1:
            return None, response(failure("authentication_required", "A valid service bearer token is required."), 401)
        header = values[0] if values else None
        principal = config.authenticate(header)
        if principal is None:
            return None, response(failure("authentication_required", "A valid service bearer token is required."), 401)
        return principal, None

    def finish(request, result, code=200, headers=None):
        token = getattr(request.state, "agent_token", None)
        if token is not None:
            outcome = result.errors[0].code if result.errors else result.status
            store.record_audit(
                token_id=token.token_id,
                token_name=token.token_name,
                method=request.method,
                path_or_tool=request.url.path,
                outcome=outcome,
                status_code=code,
            )
        return response(result, code=code, headers=headers)

    def run(operation, payload, principal, context, content):
        try:
            result = execute(engine, principal, operation, payload, context=context, content=content)
            result = replace(result, operation_id=context.operation_id)
            if operation == "export" and isinstance(result.data, dict) and result.data.get("artifact_id"):
                artifact_id = result.data["artifact_id"]
                result = replace(result, data={**result.data, "file_handle": artifact_id,
                                              "download_path": "/v1/files/" + artifact_id})
        except Exception:
            result = failure("internal_error", "The operation failed; inspect protected service diagnostics.",
                             operation_id=context.operation_id)
        if engine.storage is not None:
            if isinstance(context.progress, ProgressRecorder):
                context.progress.flush()
            update_operation(engine.storage, context.operation_id, {
                "operation": operation, "state": result.status, "result": result.public_dict(),
            }, scope=context.scope)
        return result

    def scoped_file(handle, context):
        from .files import open_file_input
        return open_file_input(engine, handle, context=context)

    async def dispatch(request: Request):
        principal, denied = authenticate(request)
        if denied:
            return denied
        operation = request.path_params["operation"]
        if operation not in OPERATIONS:
            return finish(request, failure("unknown_operation", "Unknown API operation."), 404)
        if operation == "commit_write" and getattr(request.state, "agent_token", None) is not None:
            store.record_rejected("human_only_gate")
            return finish(
                request,
                failure(
                    "human_only_gate",
                    "commit_write requires a human operator service token, not an agent Bearer token.",
                ),
                403,
            )
        if operation not in principal.operations:
            return finish(request, failure("permission_denied", "Operation is not permitted by caller policy."), 403)
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            return finish(request, failure("content_type", "Use application/json."), 415)
        context = None
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Each operation request must be a JSON object.")
            payload = dict(payload)
            if any(k in payload for k in ("authorization", "credentials", "principal", "client_id", "tenant", "context")):
                raise ValueError("Identity, credentials and grants cannot be supplied as operation arguments.")
            payload = bound_request(operation, payload, config)
            context = principal.context()
            context.operation_id = uuid4().hex
            payload, content = await anyio.to_thread.run_sync(
                lambda: resolve_input(engine, operation, payload, context=context))
            if operation == "cancel":
                operation_id = payload.get("operation_id")
                with jobs_lock:
                    event = jobs.get((context.scope, operation_id))
                if event is not None:
                    event.set()
            asynchronous = request.url.path.startswith("/v1/jobs/")
            if asynchronous and (engine.storage is None or operation in {"status", "cancel"}):
                return finish(
                    request, failure("storage_required", "Background work requires configured durable storage."), 400
                )
            if engine.storage is not None:
                update_operation(engine.storage, context.operation_id, {
                    "operation": operation, "state": "running", "cancel_requested": False,
                }, scope=context.scope)
                context.progress = ProgressRecorder(engine.storage, context.operation_id,
                                                    scope=context.scope, operation=operation)
            with jobs_lock:
                jobs[(context.scope, context.operation_id)] = context.cancellation

            def work():
                try:
                    return run(operation, payload, principal, context, content)
                finally:
                    with jobs_lock:
                        jobs.pop((context.scope, context.operation_id), None)

            if asynchronous:
                if len(jobs) > 64:
                    with jobs_lock:
                        jobs.pop((context.scope, context.operation_id), None)
                    return finish(request, failure("busy", "Too many bounded operations; retry later."), 503)
                executor.submit(work)
                return finish(request, OperationResult("partial", data={
                    "state": "running", "status_operation": {"operation_id": context.operation_id},
                }, operation_id=context.operation_id), 202)
            try:
                result = await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
            finally:
                context.cancellation.set()
            return finish(request, result)
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "transport_byte_limit":
                return finish(
                    request,
                    failure("size_limit", "Request exceeds the configured transport byte limit."),
                    413,
                )
            return finish(request, failure("invalid_request", str(error)), 400)
        except BaseException as exc:
            if context is not None:
                context.cancellation.set()
            deadline_scope = request.scope.get("state", {}).get("civic_request_deadline_scope")
            deadline_exceeded = bool(
                deadline_scope is not None and getattr(deadline_scope, "cancel_called", False)
            )
            if deadline_exceeded:
                return finish(
                    request,
                    failure("deadline_exceeded", "Request exceeded the service deadline."),
                    503,
                )
            token = getattr(request.state, "agent_token", None)
            if token is not None:
                if isinstance(exc, (anyio.get_cancelled_exc_class(), ClientDisconnect)):
                    outcome, status_code = "cancelled", 499
                else:
                    outcome, status_code = "internal_error", 500
                store.record_audit(
                    token_id=token.token_id,
                    token_name=token.token_name,
                    method=request.method,
                    path_or_tool=request.url.path,
                    outcome=outcome,
                    status_code=status_code,
                )
            raise

    async def upload(request: Request):
        principal, denied = authenticate(request)
        if denied:
            return denied
        if not file_input_allowed(principal.context()):
            return finish(request, failure("permission_denied", "File access is not permitted."), 403)
        context = principal.context()
        kind = request.headers.get("content-type", "").split(";")[0]
        from ..interchange import stage_input
        from .files import validate_metadata
        def stage(source, filename, content_type):
            validate_metadata(filename, content_type)
            return stage_input(engine, uuid4().hex, source, filename=filename, content_type=content_type,
                               context=context, max_bytes=config.transfer_bytes)
        try:
            if kind == "multipart/form-data":
                async with request.form(max_files=1, max_fields=0, max_part_size=65536) as form:
                    uploaded = form.get("file")
                    if not isinstance(uploaded, UploadFile):
                        raise ValueError("multipart upload requires exactly one file part named file.")
                    metadata = await anyio.to_thread.run_sync(
                        lambda: stage(uploaded.file, uploaded.filename, uploaded.content_type))
            elif kind == "application/octet-stream":
                filename, content_type = request.headers.get("x-file-name", "upload.bin"), kind
                with tempfile.TemporaryFile() as staging:
                    size = 0
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > config.transfer_bytes:
                            return finish(request, failure("size_limit", "File exceeds configured transfer byte limit."), 413)
                        staging.write(chunk)
                    staging.seek(0)
                    metadata = await anyio.to_thread.run_sync(lambda: stage(staging, filename, content_type))
            else:
                return finish(request, failure("content_type", "Use multipart/form-data or application/octet-stream."), 415)
            return finish(request, OperationResult("completed", data=metadata))
        except ValueError as error:
            if str(error) == "transport_byte_limit":
                return finish(
                    request,
                    failure("size_limit", "Request exceeds the configured transport byte limit."),
                    413,
                )
            limit = "exceeds" in str(error) and "limit" in str(error)
            return finish(request, failure("size_limit" if limit else "invalid_file", str(error)), 413 if limit else 400)
        except TimeoutError:
            return finish(
                request,
                failure("deadline_exceeded", "Request exceeded the service deadline."),
                503,
            )
        except BaseException as exc:
            token = getattr(request.state, "agent_token", None)
            if token is not None:
                deadline_scope = request.scope.get("state", {}).get("civic_request_deadline_scope")
                deadline_exceeded = bool(
                    deadline_scope is not None and getattr(deadline_scope, "cancel_called", False)
                )
                if deadline_exceeded:
                    outcome, status_code = "deadline_exceeded", 503
                elif isinstance(exc, (anyio.get_cancelled_exc_class(), ClientDisconnect)):
                    outcome, status_code = "cancelled", 499
                else:
                    outcome, status_code = "internal_error", 500
                store.record_audit(
                    token_id=token.token_id,
                    token_name=token.token_name,
                    method=request.method,
                    path_or_tool=request.url.path,
                    outcome=outcome,
                    status_code=status_code,
                )
            raise

    async def download(request: Request):
        principal, denied = authenticate(request)
        if denied:
            return denied
        if "fetch" not in principal.operations and "export" not in principal.operations:
            return finish(request, failure("permission_denied", "File download is not permitted."), 403)
        context = principal.context()
        token = getattr(request.state, "agent_token", None)
        try:
            handle = request.path_params["handle"]
            if ARTIFACT.fullmatch(handle):
                from ..interchange import open_artifact
                metadata, source = open_artifact(engine, handle, context=context)
                if metadata["byte_length"] > config.transfer_bytes:
                    source.close()
                    raise ValueError("File exceeds the configured transfer byte limit.")
                def artifact_chunks():
                    with source:
                        while chunk := source.read(1024 * 1024):
                            yield chunk
                if token is not None:
                    store.record_audit(token_id=token.token_id, token_name=token.token_name,
                                       method=request.method, path_or_tool=request.url.path,
                                       outcome="completed", status_code=200)
                return StreamingResponse(artifact_chunks(), media_type="application/octet-stream", headers={
                    "Content-Disposition": 'attachment; filename="export.bin"',
                    "Content-Length": str(metadata["byte_length"]), "X-Content-Type-Options": "nosniff",
                })
            item, source = await anyio.to_thread.run_sync(
                lambda: scoped_file(request.path_params["handle"], context))
            if item["byte_length"] > config.transfer_bytes:
                source.close()
                raise ValueError("File exceeds the configured transfer byte limit.")
            def chunks():
                with source as stream:
                    while chunk := stream.read(1024 * 1024):
                        yield chunk
            if token is not None:
                store.record_audit(token_id=token.token_id, token_name=token.token_name,
                                   method=request.method, path_or_tool=request.url.path,
                                   outcome="completed", status_code=200)
            return StreamingResponse(chunks(), media_type="application/octet-stream", headers={
                "Content-Disposition": 'attachment; filename="capture.bin"',
                "Content-Length": str(item["byte_length"]),
                "X-Content-Type-Options": "nosniff",
            })
        except ValueError:
            return finish(request, failure("not_found", "No downloadable file exists in this caller scope."), 404)

    async def info(request):
        principal, denied = authenticate(request)
        if denied:
            return denied
        return finish(request, OperationResult("completed", data={
            "version": __version__, "schema_version": "2.0.0", "api_version": "v1",
            "operations": sorted(principal.operations),
        }))

    async def openapi(request):
        return JSONResponse(document())

    routes = [
        Route("/openapi.json", openapi, methods=["GET"]),
        Route("/v1/info", info, methods=["GET"]),
        Route("/v1/operations/{operation}", dispatch, methods=["POST"]),
        Route("/v1/jobs/{operation}", dispatch, methods=["POST"]),
        Route("/v1/files", upload, methods=["POST"]),
        Route("/v1/files/{handle}", download, methods=["GET"]),
    ]
    routes.extend(build_agent_ready(engine=engine, config=config, store=store, limiter=limiter))
    mcp_server = None
    if config.mcp:
        from .mcp import create_server, http_app
        mcp_server = create_server(engine, config=config, token_verifier=mcp_token_verifier,
                                   principal_resolver=mcp_principal_resolver, agent_store=store)
        routes.append(Mount("/", app=http_app(mcp_server, config, agent_store=store)))

    @asynccontextmanager
    async def lifespan(app):
        if mcp_server is not None:
            async with mcp_server.session_manager.run():
                yield
        else:
            yield
        with jobs_lock:
            for event in jobs.values():
                event.set()
        executor.shutdown(wait=True, cancel_futures=True)
        if mcp_server is not None:
            mcp_server._civic_input_uploads.close()
        from ..interchange import cleanup_artifacts
        cleanup_artifacts(engine)

    async def http_error(request, error):
        return response(failure("invalid_http_request", "Check the request route, method, and multipart framing."),
                        error.status_code)

    app = Starlette(routes=routes, lifespan=lifespan,
                    exception_handlers={HTTPException: http_error},
                    middleware=[
                        Middleware(RequestLimit, config=config),
                        Middleware(AgentPublicPolicyMiddleware, store=store, limiter=limiter),
                    ])
    app.state.engine, app.state.config, app.state.agent_access_store = engine, config, store
    return app
