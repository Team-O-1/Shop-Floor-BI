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
        schema = SqlCandidate.model_json_schema()
        fields = schema["properties"]
        allowed = list(dict.fromkeys(query.allowed_parameters))
        fields["parameters"]["maxItems"] = len(allowed)
        if allowed:
            fields["parameters"]["items"] = {"type": "string", "enum": allowed}
        if query.expected_columns:
            fields["columns"] = {"const": list(query.expected_columns)}
        request = ProviderRequest(
            system=self._prompt, prompt=encode(query.model_dump(mode="json")), output_schema=schema,
        )
        candidate = self._client.generate_structured(request, SqlCandidate)
        if (not set(candidate.parameters) <= set(query.allowed_parameters)
            or (query.expected_columns and candidate.columns != query.expected_columns)
            or not candidate.sql.strip()):
            raise ContractError("SQL candidate does not match the query spec")
        return candidate
