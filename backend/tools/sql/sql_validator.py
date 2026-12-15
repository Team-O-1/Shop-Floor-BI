import re
from typing import Any


class SqlValidator:
    FORBIDDEN_KEYWORDS: tuple[str, ...] = (
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "GRANT",
        "REVOKE",
        "EXEC",
        "EXECUTE",
        "COPY",
        "VACUUM",
        "MERGE",
        "CALL",
    )

    DANGEROUS_PATTERNS: tuple[re.Pattern[str], ...] = (
        re.compile(r";\s*\S+", re.IGNORECASE),
        re.compile(r"--[^\n]*", re.IGNORECASE),
        re.compile(r"/\*.*?\*/", re.IGNORECASE | re.DOTALL),
        re.compile(
            r"\bINTO\s+OUTFILE\b|\bINTO\s+DUMPFILE\b"
            r"|\bPG_SLEEP\b|\bDBLINK\b",
            re.IGNORECASE,
        ),
    )

    def __init__(
        self,
        allowed_tables: set[str] | tuple[str, ...] | None = None,
        default_limit: int = 200,
        max_limit: int = 1000,
    ) -> None:
        self.allowed_tables: set[str] | None = (
            set(allowed_tables) if allowed_tables else None
        )
        self.default_limit = default_limit
        self.max_limit = max_limit

    def validate_candidate(
        self,
        candidate: Any,
        allowed_tables: set[str] | tuple[str, ...] | None = None,
        allowed_parameters: tuple[str, ...] | None = None,
        expected_columns: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return self.validate(
            sql=candidate.sql,
            allowed_tables=allowed_tables,
            allowed_parameters=allowed_parameters,
            expected_columns=expected_columns,
            candidate_parameters=candidate.parameters,
            candidate_columns=candidate.columns,
        )

    def validate(
        self,
        sql: str,
        allowed_tables: set[str] | tuple[str, ...] | None = None,
        allowed_parameters: tuple[str, ...] | None = None,
        expected_columns: tuple[str, ...] | None = None,
        candidate_parameters: tuple[str, ...] | None = None,
        candidate_columns: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []

        if not sql or not sql.strip():
            return {
                "is_valid": False,
                "sanitized_sql": None,
                "errors": ["Пустой SQL-запрос."],
                "warnings": [],
            }

        cleaned = sql.strip()
        if cleaned.endswith(";") and cleaned.count(";") == 1:
            cleaned = cleaned[:-1].strip()

        upper_sql = cleaned.upper()
        if not (
            upper_sql.startswith("SELECT ") or upper_sql.startswith("WITH ")
        ):
            errors.append(
                "Разрешены только SELECT / WITH запросы "
                "(только чтение данных)."
            )

        for pattern in self.DANGEROUS_PATTERNS:
            if pattern.search(cleaned):
                errors.append(
                    f"Запрещённая конструкция SQL: {pattern.pattern}"
                )

        for kw in self.FORBIDDEN_KEYWORDS:
            if re.search(rf"\b{kw}\b", upper_sql):
                errors.append(f"Запрещённое ключевое слово SQL: {kw}")

        permitted = (
            set(allowed_tables)
            if allowed_tables is not None
            else self.allowed_tables
        )
        if permitted:
            referenced = self._extract_table_candidates(cleaned)
            cte_names = self._extract_cte_names(cleaned)
            allowed_lower = {t.lower() for t in permitted}
            for tbl in referenced:
                if (
                    tbl.lower() not in allowed_lower
                    and tbl.lower() not in cte_names
                ):
                    errors.append(
                        f"Таблица или источник '{tbl}' "
                        "не разрешён схемой."
                    )

        sql_params = self._extract_sql_parameters(cleaned)
        if allowed_parameters is not None:
            allowed_set = set(allowed_parameters)
            extra = sql_params - allowed_set
            if extra:
                errors.append(
                    "Неразрешённые параметры в SQL: "
                    f"{sorted(extra)}"
                )
            if (
                candidate_parameters is not None
                and not set(candidate_parameters).issubset(allowed_set)
            ):
                errors.append(
                    "Параметры кандидата не совпадают с "
                    "allowed_parameters."
                )

        if expected_columns and candidate_columns is not None:
            missing = set(expected_columns) - set(candidate_columns)
            if missing:
                errors.append(
                    f"В колонках кандидата не хватает ожидаемых полей: {sorted(missing)}"
                )

        if errors:
            return {
                "is_valid": False,
                "sanitized_sql": None,
                "errors": errors,
                "warnings": warnings,
            }

        sanitized = self._enforce_limit(cleaned, warnings)
        return {
            "is_valid": True,
            "sanitized_sql": sanitized,
            "errors": [],
            "warnings": warnings,
        }

    @staticmethod
    def _extract_sql_parameters(sql: str) -> set[str]:
        return set(re.findall(r"(?<!:):([a-zA-Z_][a-zA-Z0-9_]*)", sql))

    @staticmethod
    def _extract_cte_names(sql: str) -> set[str]:
        return {
            m.group(1).lower()
            for m in re.finditer(
                r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(",
                sql,
                re.IGNORECASE,
            )
        }

    @staticmethod
    def _extract_table_candidates(sql: str) -> list[str]:
        matches = re.findall(
            r"\b(?:FROM|JOIN)\s+"
            r"([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)?)",
            sql,
            flags=re.IGNORECASE,
        )
        result: list[str] = []
        for item in matches:
            short_name = item.split(".")[-1]
            if short_name.upper() not in {"SELECT", "LATERAL", "UNNEST"}:
                result.append(short_name)
        return result

    def _enforce_limit(self, sql: str, warnings: list[str]) -> str:
        limit_match = re.search(
            r"\bLIMIT\s+(\d+)\b", sql, flags=re.IGNORECASE
        )
        if limit_match:
            current_limit = int(limit_match.group(1))
            if current_limit > self.max_limit:
                warnings.append(
                    f"LIMIT {current_limit} уменьшен до {self.max_limit}."
                )
                return re.sub(
                    r"\bLIMIT\s+\d+\b",
                    f"LIMIT {self.max_limit}",
                    sql,
                    count=1,
                    flags=re.IGNORECASE,
                )
            return sql

        warnings.append(
            f"Добавлен лимит строк: LIMIT {self.default_limit}."
        )
        return f"{sql} LIMIT {self.default_limit}"
