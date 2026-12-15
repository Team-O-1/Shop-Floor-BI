"""Command-line entry point for the Shop Floor BI ASGI application."""

import argparse
import os

import uvicorn

from backend.api import app, create_app

__all__ = ["app", "create_app", "main"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Запустить API Shop Floor BI.")
    parser.add_argument("--host", default=os.environ.get("SHOPFLOOR_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.environ.get("PORT", "8000"))
    options = parser.parse_args()
    uvicorn.run(app, host=options.host, port=options.port, workers=1)


if __name__ == "__main__":
    main()
