#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
npm --prefix frontend run build
LLM_PROVIDER=gigachat LLM_AGENT_FIRST=true \
    SHOPFLOOR_STATE_DIR="${SHOPFLOOR_STATE_DIR:-.shopfloor/gigachat-test}" \
    .venv/bin/python -m backend.main --host 127.0.0.1 --port "${SHOPFLOOR_GIGACHAT_PORT:-8767}"
