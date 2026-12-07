from logging import Logger

from ..client import LLMClient
from ..context import encode, load_prompt
from ..contracts import ProviderRequest, SqlCandidate, SqlRequest
from ..errors import ContractError


class SqlGenerator:

    def __init__(self, client: LLMClient, logger: Logger) -> None:
        self._client = client
        self._logger = logger
        self._prompt = load_prompt("text_to_sql")

    def generate(self, query: SqlRequest) -> SqlCandidate:
        self._logger.debug("[LLM]: Генерация SQL-кандидата")
        request = ProviderRequest(system=self._prompt, prompt=encode(query.model_dump(mode="json")))
        candidate = self._client.generate_structured(request, SqlCandidate)
        if (set(candidate.parameters) != set(query.allowed_parameters)
            or candidate.columns != query.expected_columns
            or not candidate.sql.strip()):
            raise ContractError("SQL candidate does not match the query spec")
        return candidate
