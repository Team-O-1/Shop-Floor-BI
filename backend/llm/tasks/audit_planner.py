from typing import Literal

from pydantic import Field

from ..client import LLMClient
from ..context import encode
from ..contracts import Contract, ProviderRequest


class AuditPlan(Contract):
    priority: Literal["output", "quality", "reliability", "cost"]
    additional: list[Literal["orders", "defects", "stops", "forecast"]] = Field(max_length=3)


def choose_checks(client: LLMClient, question, period, metrics):
    request = ProviderRequest(
        system=(
            "Составь план дополнительных проверок для аудита производства. Верни JSON по схеме. "
            "Обязательные этапы уже выполняются: сверка выпуска и потерь, телеметрия худшей смены, "
            "статистика, экономика и контроль мер. Выбери приоритет и до трёх нужных дополнительных проверок. "
            "orders — сроки и стоимость ресурсов, defects — худшая смена по доле брака, "
            "stops — максимальный простой, forecast — сверка прогноза худшей смены. Не изменяй область."
        ),
        prompt=encode(dict(question=question[:2000], period=period, results=metrics)),
    )
    return client.generate_structured(request, AuditPlan)
