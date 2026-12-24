from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from backend.providers.base import (
    AIProvider,
    ProviderMessage,
    ProviderUnavailableError,
    ProviderUsage,
)
from backend.providers.ollama import OllamaProvider

logger = logging.getLogger(__name__)

TIER_FAST = "FAST"
TIER_LOCAL = "LOCAL"
TIER_DEEP = "DEEP"

# Anchored trivial greetings/acknowledgements/simple formatting so complex requests
# are never mistakenly routed to a weaker tier.
_FAST_WHOLE_PATTERNS = (
    re.compile(
        r"^(?:hi|hello|hey|hiya|yo|howdy|good\s+(?:morning|afternoon|evening|night)|"
        r"thanks?|thank\s+you|thx|cheers|ok(?:ay)?|got\s+it|sounds\s+good|cool|great|"
        r"nice|awesome|bye|goodbye|see\s+ya|yes|no|yep|nope)[!.,?\s]*$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:fix\s+(?:grammar|typos|spelling)|format\s+as\s+(?:bullets?|list|json|table)|"
        r"capitalize|lowercase|uppercase|shorten\s+this)\b[:\s].{0,220}$",
        re.IGNORECASE | re.DOTALL,
    ),
)

_LOCAL_ROUTINE_PATTERNS = (
    re.compile(
        r"^(?:classify|categorize|categorise|tag|label|triage|summarize|summarise|"
        r"tl;?\s*dr|extract\s+(?:action\s+items|key\s+points|entities)|"
        r"draft\s+(?:a\s+)?(?:short\s+)?(?:reply|response|message|email|tweet|post))\b",
        re.IGNORECASE,
    ),
)

_DEEP_SIGNALS = re.compile(
    r"\b(?:architect(?:ure)?|design\s+(?:a|an|the)?|compar(?:e|ison)|evaluat(?:e|ion)|"
    r"trade[\s-]?offs?|debug|diagnos(?:e|is)|analy[sz]e|synthesi[sz]e|research|"
    r"multi[\s-]?(?:source|step|stage)|strateg(?:y|ic)|roadmap|migration|security\s+audit|"
    r"explain\s+(?:why|how|in\s+detail)|prove|derive|optimi[sz]e|benchmark)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RouteDecision:
    tier: str
    reason: str
    prefer_local: bool
    recommended_provider: str
    recommended_model: str


def classify_route(
    user_text: str,
    *,
    primary_provider: str = "gemini",
    fast_model: str = "",
    local_model: str = "",
    deep_model: str = "",
) -> RouteDecision:
    """Deterministically assign FAST, LOCAL, or DEEP without calling an LLM."""
    text = (user_text or "").strip()
    length = len(text)
    has_code_or_multi = "```" in text or text.count("\n") >= 4 or text.count("?") >= 2

    if not text:
        return RouteDecision(
            tier=TIER_FAST,
            reason="Empty prompt routed to fast default.",
            prefer_local=primary_provider == "ollama",
            recommended_provider=primary_provider,
            recommended_model=fast_model or deep_model,
        )

    if length <= 260 and not has_code_or_multi and not _DEEP_SIGNALS.search(text):
        for pattern in _FAST_WHOLE_PATTERNS:
            if pattern.match(text):
                use_local = primary_provider == "ollama" or bool(local_model and primary_provider == "none")
                return RouteDecision(
                    tier=TIER_FAST,
                    reason="Greeting, acknowledgement, or short formatting command.",
                    prefer_local=use_local,
                    recommended_provider="ollama" if use_local else primary_provider,
                    recommended_model=(local_model if use_local else fast_model) or deep_model,
                )

    if (
        length <= 1600
        and not has_code_or_multi
        and not _DEEP_SIGNALS.search(text)
        and any(pattern.search(text) for pattern in _LOCAL_ROUTINE_PATTERNS)
    ):
        if local_model or primary_provider == "ollama":
            return RouteDecision(
                tier=TIER_LOCAL,
                reason="Routine classification, summary, or draft suitable for local inference.",
                prefer_local=True,
                recommended_provider="ollama",
                recommended_model=local_model,
            )
        return RouteDecision(
            tier=TIER_FAST,
            reason="Routine summary/draft routed to configured fast tier (no local model configured).",
            prefer_local=False,
            recommended_provider=primary_provider,
            recommended_model=fast_model or deep_model,
        )

    return RouteDecision(
        tier=TIER_DEEP,
        reason="Substantive reasoning, synthesis, planning, or open-ended query preserved on DEEP tier.",
        prefer_local=primary_provider == "ollama",
        recommended_provider=primary_provider,
        recommended_model=deep_model or fast_model,
    )


class RoutedAIProvider:
    """Routes requests deterministically across fast, local Ollama, and deep cloud providers."""

    def __init__(
        self,
        *,
        primary_provider: AIProvider,
        ollama_provider: OllamaProvider | None = None,
        fast_provider: AIProvider | None = None,
        fast_model: str = "",
        local_model: str = "",
        deep_model: str = "",
    ) -> None:
        self._primary = primary_provider
        self._ollama = ollama_provider
        self._fast = fast_provider
        self._fast_model = fast_model.strip()
        self._local_model = local_model.strip()
        self._deep_model = deep_model.strip()
        self.last_route: RouteDecision | None = None
        self.last_usage: ProviderUsage | None = None

    @property
    def name(self) -> str:
        return getattr(self._primary, "name", "none")

    def decide(self, messages: Sequence[ProviderMessage]) -> RouteDecision:
        last_user = ""
        for msg in reversed(messages):
            if msg.role == "user":
                last_user = msg.content
                break
        primary_name = getattr(self._primary, "name", "none")
        decision = classify_route(
            last_user,
            primary_provider=primary_name,
            fast_model=self._fast_model,
            local_model=self._local_model,
            deep_model=self._deep_model,
        )
        self.last_route = decision
        return decision

    async def _pick_provider(self, decision: RouteDecision) -> AIProvider:
        if decision.tier == TIER_LOCAL and self._ollama is not None:
            status = await self._ollama.check_availability()
            if status.get("available"):
                return self._ollama.with_model(self._local_model) if self._local_model else self._ollama
            logger.info("Local Ollama unavailable (%s); falling back cleanly.", status.get("reason"))
            if getattr(self._primary, "name", "none") == "none":
                raise ProviderUnavailableError(str(status.get("reason") or "Local Ollama daemon is unavailable."))
        if decision.tier == TIER_FAST:
            if getattr(self._primary, "name", "none") == "ollama" and self._ollama is not None:
                return self._ollama
            if self._fast is not None:
                return self._fast
        return self._primary

    async def stream(self, messages: Sequence[ProviderMessage]) -> AsyncIterator[str]:
        self.last_usage = None
        decision = self.decide(messages)
        provider = await self._pick_provider(decision)
        try:
            async for chunk in provider.stream(messages):
                yield chunk
        finally:
            self.last_usage = getattr(provider, "last_usage", None)
