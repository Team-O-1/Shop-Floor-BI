import argparse
import os

from dotenv import load_dotenv
import uvicorn

from backend.api import app, create_app
from backend.api.app import local_app
from backend.runtime import ROOT

__all__ = ["app", "create_app", "main"]


def main() -> None:
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description="Запустить Shop Floor BI.")
    parser.add_argument("--host", default=os.environ.get("SHOPFLOOR_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.environ.get("PORT", "8000"))
    options = parser.parse_args()
    uvicorn.run(local_app(), host=options.host, port=options.port, workers=1)


if __name__ == "__main__":
    main()
