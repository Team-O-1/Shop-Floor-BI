from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend.llm.ports import LLMProvider
from backend.llm.settings import LLMSettings
from backend.runtime import ROOT, Runtime

from .query.routes import router as query_router
from .imports import router as imports_router
from .workspace import router as workspace_router
from .watch.service import ShiftWatch
from .watch.routes import router as watch_router
from .reports.routes import router as reports_router


FRONTEND_DIST = ROOT / "frontend" / "dist"


def frontend_origins(value: str) -> list[str]:
    origins = []
    for entry in value.split(","):
        origin = entry.strip().rstrip("/")
        if not origin:
            continue
        url = urlsplit(origin)
        if (
            url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
            or url.path or url.query or url.fragment or "*" in origin or any(c.isspace() for c in origin)
        ):
            raise ValueError("CORS_ORIGINS must contain HTTP(S) origins without credentials, paths or wildcards")
        host = url.hostname if ":" not in url.hostname else f"[{url.hostname}]"
        default_port = 443 if url.scheme == "https" else 80
        port = f":{url.port}" if url.port is not None and url.port != default_port else ""
        origins.append(f"{url.scheme}://{host}{port}")
    return list(dict.fromkeys(origins))


def create_app(*, settings: LLMSettings | None = None, provider: LLMProvider | None = None,
               state_dir: Path | None = None, watch_interval: float = 30) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        with ExitStack() as stack:
            active = settings
            if active is None and os.environ.get("LLM_PROVIDER", "demo") != "demo":
                active = LLMSettings.from_env()
            if provider is not None:
                if active is None:
                    active = LLMSettings.from_env({})
                stack.callback(provider.close)
            root = Path(stack.enter_context(TemporaryDirectory(prefix="shop-floor-bi-")))
            app.state.runtime = Runtime(root, stack, active, provider)
            app.state.watch = ShiftWatch(app.state.runtime, state_dir or root / "watch", watch_interval)
            stack.callback(app.state.watch.close)
            app.state.watch.start()
            yield

    app = FastAPI(title="Shop Floor BI", version="1.0", lifespan=lifespan)

    @app.middleware("http")
    async def protect_session_responses(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") and request.url.path != "/api/datasets":
            response.headers["Cache-Control"] = "no-store"
        return response

    origins = frontend_origins(os.environ.get("CORS_ORIGINS", ""))
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", "X-Session-Token"],
        )

    app.include_router(query_router)
    app.include_router(imports_router)
    app.include_router(workspace_router)
    app.include_router(reports_router)
    app.include_router(watch_router)
    if (FRONTEND_DIST / "index.html").is_file():
        app.mount("/", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
    return app


def local_app():
    return create_app(state_dir=Path(os.environ.get("SHOPFLOOR_STATE_DIR", ROOT / ".shopfloor")))


app = local_app()
