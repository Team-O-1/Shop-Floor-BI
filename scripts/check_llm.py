from __future__ import annotations

import argparse
import json

from fastapi.testclient import TestClient

from backend.api import create_app
from backend.llm.contracts import ProviderReply, ProviderRequest
from backend.llm.settings import LLMSettings


QUESTION = "Почему смена отстала от плана на S-102 и что изменится, если вернуть час работы?"


class SmokeProvider:
    def __init__(self) -> None:
        self.called = False

    def complete(self, request: ProviderRequest) -> ProviderReply:
        if self.called or not request.output_schema or "action" not in request.output_schema["properties"]:
            raise RuntimeError("Ожидался один запрос выбора инструмента.")
        self.called = True
        action = {
            "kind": "call_tool",
            "tool": "investigate_and_simulate",
            "arguments": {"machine_code": "S-102", "recovery_minutes": 60},
        }
        return ProviderReply(text=json.dumps({"action": action}))

    def close(self) -> None:
        pass


def check_llm(live: bool) -> None:
    provider = None if live else SmokeProvider()
    settings = LLMSettings.from_env() if live else LLMSettings.from_env({})
    with TestClient(create_app(settings=settings, provider=provider)) as client:
        created = client.post("/api/sessions", json={"dataset": "overlap"})
        created.raise_for_status()
        headers = {"X-Session-Token": created.json()["session_token"]}

        response = client.post("/api/query", headers=headers, json={"question": QUESTION})
        response.raise_for_status()
        outcome = response.json()
        if outcome["status"] != "ok" or outcome["engine"] != settings.provider:
            raise RuntimeError(f"Расследование не завершилось успешно: {outcome['status']} — {outcome['text']}")

        if provider is not None and not provider.called:
            raise RuntimeError("Агент не вызвал тестовый провайдер.")

        calls = {step["tool"] for step in outcome["trace"] if step["status"] == "ok"}
        if not {"investigate_and_simulate", "diagnose_anomalies", "run_what_if_scenario"} <= calls:
            raise RuntimeError("В трассировке нет расследования или расчёта сценария.")

        tables = {}
        for result_id in outcome["table_ids"]:
            response = client.get(f"/api/tables/{result_id}", headers=headers)
            response.raise_for_status()
            table = response.json()
            tables[table["source_tool"]] = table["rows"]

        hours = tables.get("get_shift_hours", [])
        scenario = tables.get("run_what_if_scenario", [])
        actual_qty = sum(row["actual_qty"] for row in hours)
        if len(hours) != 8 or actual_qty != 720 or len(scenario) != 1 or scenario[0]["profit_delta"] != 1000:
            raise RuntimeError("Контрольные значения не совпали с таблицами расследования.")

    profile = settings.provider if live else "тестовый провайдер"
    print(f"LLM ({profile}): 8 почасовых записей, выпуск 720 шт., эффект сценария +1000 ₽.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Сквозная проверка агента через FastAPI")
    parser.add_argument("--live", action="store_true", help="вызвать модель из настроек окружения")
    check_llm(parser.parse_args().live)


if __name__ == "__main__":
    main()
