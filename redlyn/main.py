"""The FastAPI app. Run with: uvicorn --factory redlyn.main:create_app"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI, Request
from fastapi.openapi.docs import get_swagger_ui_html, get_swagger_ui_oauth2_redirect_html
from fastapi.responses import HTMLResponse

from . import __version__
from .ai_settings import server_key
from .auth import service as auth_service
from .branding import ICON_LINKS
from .core.ai import AiProvider, from_settings, provider_with_key
from .core.bodylimit import BodyLimitMiddleware
from .core.config import Settings
from .core.db import make_engine, make_sessionmaker
from .core.errors import install_error_handlers
from .core.http import Http, keep_vins_out_of_logs
from .core.ids import CanonicalIdsMiddleware
from .core.ratelimit import RateLimiter
from .core.timestamps import utcnow
from .documents import storage
from .fuel import ingest
from .importer.parsing import MAX_FILE_BYTES as MAX_IMPORT_BYTES
from .jobs import scheduler
from .push import worker as push_worker
from .push.apns import Apns
from .reports.move_in import MAX_BODY_BYTES as MOVE_IN_BYTES
from .routers import ROUTERS
from .settings.service import ExportGate, remove_abandoned_exports
from .trips import sync

log = logging.getLogger("redlyn")

_UPLOAD_LIMIT = storage.MAX_FILE_BYTES + storage.FORM_SLACK
BODY_LIMITS = {
    # The routes that take more than small JSON (everything else: 64 KB), each with room above
    # the route's own, stricter check: that one gives the specific answer, this one only stops
    # what nobody should be able to make the server read.
    "/api/sync/push": sync.MAX_PUSH_BYTES + 64 * 1024,
    "/api/documents": _UPLOAD_LIMIT,
    "/api/import/everlance": MAX_IMPORT_BYTES + 64 * 1024,
    # A cluster tag can list the ticked trips of a big route (up to 5,000 ids).
    "/api/import/*": 256 * 1024,
    "/api/fuel/receipts": _UPLOAD_LIMIT,
    # A stack's photos, one per request (the save's JSON is checked by its own model).
    "/api/fuel/scans/*": _UPLOAD_LIMIT,
    "/api/ingest/fuel": ingest.MAX_BODY_BYTES + 64 * 1024,
    "/api/entitlements/storekit": 256 * 1024,
    "/api/move-in": MOVE_IN_BYTES,
    "/api/entitlements/app-store-notifications": 256 * 1024,
    "/mcp/*": 1024 * 1024,
    "/oauth/*": 128 * 1024,
}


def create_app(
    settings: Settings | None = None,
    *,
    ai: AiProvider | None = None,
    claude: AiProvider | None = None,  # compatibility for existing test/integration callers
    http: Http | None = None,
    ai_for_key: Callable[[str, str], AiProvider] | None = None,
) -> FastAPI:
    """Build the app. Tests pass fakes for `ai` and `http`; the server builds the real ones."""
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    keep_vins_out_of_logs()

    engine = make_engine(settings.database_url)
    if ai is not None and claude is not None:
        raise ValueError("Pass ai or claude, not both.")
    ai = ai if ai is not None else claude
    owns_ai = ai is None
    if ai is None:
        ai = from_settings(settings)
    if http is None:
        http = Http()
    apns = Apns(settings, http)
    if not ai.enabled:
        log.info(
            "AI features are off (no key for the selected provider): "
            "trips are sorted by rules only."
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _announce_setup(app)
        server_key.load_at_start(app.state)  # a key an admin saved in the app goes back in
        await scheduler.start(app)
        await push_worker.start(app)
        try:
            yield
        finally:
            await scheduler.stop(app)
            await push_worker.stop(app)
            apns.close()
            if owns_ai:
                ai.close()
            for built in app.state.built_ai:
                built.close()
            engine.dispose()

    app = FastAPI(
        title="Redlyn",
        version=__version__,
        lifespan=lifespan,
        # The interactive docs stay on: the contract lives in docs/API.md, this is a handy mirror.
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    @app.get("/api/docs", include_in_schema=False)
    def docs(request: Request) -> HTMLResponse:
        root_path = request.scope.get("root_path", "").rstrip("/")
        html = get_swagger_ui_html(
            openapi_url=root_path + "/api/openapi.json",
            title="Redlyn - Swagger UI",
            oauth2_redirect_url=root_path + app.swagger_ui_oauth2_redirect_url,
            swagger_favicon_url="/favicon.svg",
        )
        return HTMLResponse(html.body.decode().replace("</head>", f"{ICON_LINKS}</head>"))

    @app.get(app.swagger_ui_oauth2_redirect_url, include_in_schema=False)
    def docs_oauth_redirect() -> HTMLResponse:
        html = get_swagger_ui_oauth2_redirect_html()
        return HTMLResponse(html.body.decode().replace("</head>", f"{ICON_LINKS}</head>"))

    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = make_sessionmaker(engine)
    app.state.limiter = RateLimiter()
    app.state.ai = ai
    app.state.server_ai = (settings, ai)  # read together: core.ai.server_ai
    app.state.claude = ai  # legacy access; features use app.state.ai
    # Builds a provider on someone's own key (Settings → AI). Tests pass a fake.
    app.state.ai_for_key = ai_for_key or partial(provider_with_key, settings)
    # The settings file's AI, kept for when an admin's key from the app is removed
    # (ai_settings/server_key.py swaps settings and ai while that key is in use).
    app.state.env_settings = settings
    app.state.env_ai = ai
    app.state.built_ai = []
    app.state.server_key_since = utcnow()
    app.state.build_server_ai = (
        (lambda new_settings, provider, key: from_settings(new_settings))
        if owns_ai
        else (lambda new_settings, provider, key: app.state.ai_for_key(provider, key))
    )
    app.state.http = http
    app.state.apns = apns
    app.state.export_gate = ExportGate()
    # Archives a crash or restart left behind would sit on the data disk for good.
    remove_abandoned_exports(settings)
    # The first account's setup code when the owner didn't set SETUP_TOKEN (ADMIN_EMAIL alone
    # isn't a secret, so it doesn't replace the code).
    app.state.setup_code = None if settings.setup_token else auth_service.new_setup_code()

    install_error_handlers(app)
    # The phone's ids are uppercase (Swift); paths and queries get the stored lowercase spelling.
    app.add_middleware(CanonicalIdsMiddleware)
    # Outermost: a body over its route's limit is refused before anything reads it.
    app.add_middleware(BodyLimitMiddleware, limits=BODY_LIMITS)
    for router in ROUTERS:
        app.include_router(router)
    return app


def _announce_setup(app: FastAPI) -> None:
    """On a server with no accounts yet, say how the owner makes the first one (the admin)."""
    settings: Settings = app.state.settings
    try:
        with app.state.sessionmaker() as db:
            empty = auth_service.user_count(db) == 0
    except Exception:  # not migrated yet: nothing to announce
        return
    if not empty:
        return
    only = f" It's for {settings.admin_email} (ADMIN_EMAIL)." if settings.admin_email else ""
    if app.state.setup_code is not None:
        log.warning(
            "No accounts yet. The first account becomes the admin and needs this setup code: %s.%s",
            app.state.setup_code,
            only,
        )
    else:
        log.info("No accounts yet. The first signup needs the SETUP_TOKEN.%s", only)
