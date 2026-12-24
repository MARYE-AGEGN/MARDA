from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ProviderMessage:
    role: str
    content: str


@dataclass(frozen=True)
class ProviderUsage:
    provider: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    token_source: str = "measured"
    is_local: bool = False
    cache_hit: bool = False


def estimate_token_count(text: str) -> int:
    """Rough fallback estimate (~4 chars/token) used only when provider telemetry is absent."""
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, (len(stripped) + 3) // 4)


class ProviderError(RuntimeError):
    code = "provider_error"
    public_message = "The configured provider could not complete this request."


class ProviderUnavailableError(ProviderError):
    code = "provider_unavailable"

    def __init__(self, public_message: str = "No AI provider is configured.") -> None:
        super().__init__(public_message)
        self.public_message = public_message


class AIProvider(Protocol):
    name: str

    def stream(self, messages: Sequence[ProviderMessage]) -> AsyncIterator[str]: ...


class UnconfiguredProvider:
    name = "none"

    def __init__(self, message: str = "No AI provider is configured.") -> None:
        self._message = message

    def stream(self, messages: Sequence[ProviderMessage]) -> AsyncIterator[str]:
        raise ProviderUnavailableError(self._message)
