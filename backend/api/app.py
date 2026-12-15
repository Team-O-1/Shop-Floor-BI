from __future__ import annotations

from contextlib import ExitStack, asynccontextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from backend.llm.ports import LLMProvider
from backend.llm.settings import LLMSettings
from backend.runtime import Runtime

from .routes import router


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
        # Browsers omit default ports from the Origin header.
        host = url.hostname if ":" not in url.hostname else f"[{url.hostname}]"
        default_port = 443 if url.scheme == "https" else 80
        port = f":{url.port}" if url.port is not None and url.port != default_port else ""
        origins.append(f"{url.scheme}://{host}{port}")
    return list(dict.fromkeys(origins))


def create_app(*, settings: LLMSettings | None = None, provider: LLMProvider | None = None) -> FastAPI:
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

    app.include_router(router)
    return app


app = create_app()
