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
