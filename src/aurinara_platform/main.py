"""FastAPI composition root."""

from collections.abc import Callable
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from aurinara_platform import __version__
from aurinara_platform.core.api import router
from aurinara_platform.core.auth import JwksTokenVerifier, TokenVerifier
from aurinara_platform.core.config import Settings, get_settings
from aurinara_platform.core.database import create_session_factory
from aurinara_platform.core.problems import install_problem_handlers
from aurinara_platform.core.services import (
    AuthorizationService,
    MembershipService,
    ObjectService,
    SiteService,
    StudyService,
    UserService,
)
from aurinara_platform.core.storage import (
    DevelopmentScanner,
    HttpMalwareScanner,
    MalwareScanner,
    ObjectStorage,
    S3ObjectStorage,
)
from aurinara_platform.playground.api import router as playground_router
from aurinara_platform.playground.service import (
    AgentCoreMemoryClient,
    AgentCoreRuntimeClient,
    PlaygroundService,
)
from aurinara_platform.repository.api import router as repository_router
from aurinara_platform.repository.rich import RichRepositoryService
from aurinara_platform.repository.service import RepositoryService
from aurinara_platform.workspace.api import internal_router as workspace_internal_router
from aurinara_platform.workspace.api import router as workspace_router
from aurinara_platform.workspace.repository import WorkspaceRepositoryService
from aurinara_platform.workspace.runtime import WorkspaceRuntime, create_workspace_runtime
from aurinara_platform.workspace.service import WorkspaceProxyAuthorizer, WorkspaceService


def create_app(
    settings: Settings | None = None,
    *,
    session_factory: object | None = None,
    token_verifier: TokenVerifier | None = None,
    object_storage: ObjectStorage | None = None,
    malware_scanner: MalwareScanner | None = None,
    workspace_runtime: WorkspaceRuntime | None = None,
) -> FastAPI:
    resolved = settings or get_settings()
    authorization = AuthorizationService(resolved)
    storage = object_storage or S3ObjectStorage(resolved)
    scanner = malware_scanner or (
        HttpMalwareScanner(resolved) if resolved.malware_scan_required else DevelopmentScanner()
    )
    app = FastAPI(
        title="Aurinara Platform Control Plane",
        version=__version__,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/v1/openapi.json",
    )
    app.state.settings = resolved
    app.state.session_factory = session_factory or create_session_factory(resolved)
    app.state.token_verifier = token_verifier or JwksTokenVerifier(resolved)
    app.state.authorization_service = authorization
    app.state.study_service = StudyService(authorization)
    app.state.site_service = SiteService(authorization)
    app.state.user_service = UserService(authorization)
    app.state.membership_service = MembershipService(authorization)
    app.state.object_service = ObjectService(resolved, authorization, storage, scanner)
    app.state.repository_service = RepositoryService(
        authorization, storage, resolved.object_presign_ttl_seconds
    )
    app.state.rich_repository_service = RichRepositoryService(
        resolved, app.state.repository_service, storage, scanner
    )
    app.state.playground_service = PlaygroundService(resolved, authorization)
    app.state.playground_runtime = AgentCoreRuntimeClient(
        resolved.playground_runtime_timeout_seconds
    )
    app.state.playground_memory = AgentCoreMemoryClient()
    app.state.workspace_service = WorkspaceService(
        resolved, workspace_runtime or create_workspace_runtime(resolved)
    )
    app.state.workspace_repository_service = WorkspaceRepositoryService(
        resolved, app.state.repository_service, storage, scanner
    )
    app.state.workspace_proxy_authorizer = WorkspaceProxyAuthorizer(
        app.state.workspace_service, resolved.workspace_proxy_cache_seconds
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "If-Match",
            "Idempotency-Key",
            "X-Correlation-ID",
            "X-AgentCore-Access-Token",
            "X-Request-ID",
        ],
        expose_headers=["ETag", "Location", "X-Correlation-ID", "X-Request-ID"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next: Callable[[Request], object]) -> Response:
        request.state.request_id = request.headers.get("X-Request-ID") or str(uuid4())
        request.state.correlation_id = request.headers.get("X-Correlation-ID") or str(uuid4())
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers["X-Correlation-ID"] = request.state.correlation_id
        return response

    install_problem_handlers(app)
    app.include_router(router, prefix=resolved.api_prefix)
    app.include_router(repository_router, prefix=resolved.api_prefix)
    app.include_router(playground_router, prefix=resolved.api_prefix)
    app.include_router(workspace_router, prefix=resolved.api_prefix)
    app.include_router(workspace_internal_router, prefix=resolved.api_prefix)

    @app.get("/health/live", include_in_schema=False)
    def live() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
