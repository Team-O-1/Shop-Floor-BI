class LLMError(Exception):
    pass


class ProviderError(LLMError):
    pass


class AuthenticationError(ProviderError):
    pass


class RateLimitError(ProviderError):
    pass


class TransportError(ProviderError):
    pass


class ContractError(LLMError):
    pass


def describe_failure(error: Exception) -> str:
    if isinstance(error, TransportError):
        return "Нет связи с моделью. Проверьте доступность API и настройки сети или VPN."
    if isinstance(error, AuthenticationError):
        return "Провайдер отклонил авторизацию. Проверьте ключ и тип доступа в настройках."
    if isinstance(error, RateLimitError):
        return "Провайдер ограничил частоту запросов. Повторите попытку позже."
    if isinstance(error, TimeoutError):
        return "Истекло время, отведённое на анализ."
    if isinstance(error, ContractError):
        return "Модель вернула ответ в неподдерживаемом формате."
    return "Провайдер не смог обработать запрос. Повторите попытку позже."
