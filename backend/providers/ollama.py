from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.providers.base import (
    ProviderError,
    ProviderMessage,
    ProviderUnavailableError,
    ProviderUsage,
    estimate_token_count,
)

logger = logging.getLogger(__name__)

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_DEFAULT_DISCOVERY_TIMEOUT = 2.5
_DEFAULT_GENERATION_TIMEOUT = 120.0
_CACHE_TTL_SECONDS = 30.0


@dataclass(frozen=True)
class OllamaOptions:
    temperature: float = 0.4
    top_p: float = 0.9
    num_ctx: int = 8192
    num_predict: int = 1024
    keep_alive: str = "5m"

    def to_payload(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "num_ctx": self.num_ctx,
            "num_predict": self.num_predict,
        }


def validate_ollama_base_url(base_url: str, *, allow_remote: bool = False) -> str:
    raw = (base_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ProviderUnavailableError(
            "OLLAMA_BASE_URL must be a valid http(s) URL such as http://127.0.0.1:11434."
        )
    hostname = (parsed.hostname or "").lower()
    if not allow_remote and hostname not in _LOOPBACK_HOSTS:
        raise ProviderUnavailableError(
            "Remote Ollama hosts are blocked by default; configure a loopback URL (127.0.0.1 or localhost)."
        )
    return raw


class OllamaProvider:
    """Lightweight async HTTP client for a local Ollama daemon via /api/tags, /api/show, and /api/chat."""

    name = "ollama"

    def __init__(
        self,
        model: str = "",
        *,
        base_url: str = DEFAULT_OLLAMA_URL,
        options: OllamaOptions | None = None,
        allow_remote: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        discovery_timeout: float = _DEFAULT_DISCOVERY_TIMEOUT,
        timeout: float = _DEFAULT_GENERATION_TIMEOUT,
    ) -> None:
        self._model = (model or "").strip()
        self._base_url_raw = (base_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
        self._allow_remote = allow_remote
        self._options = options or OllamaOptions()
        self._transport = transport
        self._discovery_timeout = discovery_timeout
        self._timeout = timeout
        self.last_usage: ProviderUsage | None = None
        self._availability_cache: tuple[float, dict[str, Any]] | None = None

    def _validated_base_url(self) -> str:
        return validate_ollama_base_url(self._base_url_raw, allow_remote=self._allow_remote)

    @property
    def model(self) -> str:
        return self._model

    def with_model(self, model: str) -> OllamaProvider:
        return OllamaProvider(
            model=model,
            base_url=self._base_url_raw,
            options=self._options,
            allow_remote=self._allow_remote,
            transport=self._transport,
            discovery_timeout=self._discovery_timeout,
            timeout=self._timeout,
        )

    async def list_models(self, *, include_cloud: bool = False) -> list[dict[str, Any]]:
        base_url = self._validated_base_url()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._discovery_timeout, connect=self._discovery_timeout),
                transport=self._transport,
            ) as client:
                response = await client.get(f"{base_url}/api/tags")
                if response.status_code >= 400:
                    raise ProviderUnavailableError(
                        f"Ollama /api/tags returned HTTP {response.status_code}."
                    )
                payload = response.json()
        except ProviderUnavailableError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("Local Ollama daemon timed out during model discovery.") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("Local Ollama daemon is not reachable.") from exc
        except ValueError as exc:
            raise ProviderError("Ollama returned invalid JSON from /api/tags.") from exc

        models: list[dict[str, Any]] = []
        for entry in payload.get("models") or []:
            if not isinstance(entry, Mapping):
                continue
            name = str(entry.get("name") or entry.get("model") or "").strip()
            if not name:
                continue
            if not include_cloud and name.endswith(":cloud"):
                continue
            details = entry.get("details") if isinstance(entry.get("details"), Mapping) else {}
            models.append(
                {
                    "name": name,
                    "size_bytes": int(entry.get("size") or 0),
                    "family": str(details.get("family") or ""),
                    "parameter_size": str(details.get("parameter_size") or ""),
                    "quantization": str(details.get("quantization_level") or ""),
                    "modified_at": str(entry.get("modified_at") or ""),
                }
            )
        return models

    async def inspect_model(self, model: str | None = None) -> dict[str, Any]:
        target_model = (model or self._model).strip()
        if not target_model:
            raise ProviderUnavailableError("No Ollama model name was provided to inspect.")
        base_url = self._validated_base_url()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._discovery_timeout, connect=self._discovery_timeout),
                transport=self._transport,
            ) as client:
                response = await client.post(
                    f"{base_url}/api/show",
                    json={"model": target_model},
                )
                if response.status_code == 404:
                    raise ProviderUnavailableError(f"Ollama model '{target_model}' is not installed.")
                if response.status_code >= 400:
                    raise ProviderError(f"Ollama /api/show returned HTTP {response.status_code}.")
                payload = response.json()
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("Local Ollama daemon timed out inspecting model.") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("Local Ollama daemon is not reachable.") from exc
        except ValueError as exc:
            raise ProviderError("Ollama returned invalid JSON from /api/show.") from exc

        details = payload.get("details") if isinstance(payload.get("details"), Mapping) else {}
        model_info = payload.get("model_info") if isinstance(payload.get("model_info"), Mapping) else {}
        context_length = 0
        for key, value in model_info.items():
            if str(key).endswith(".context_length") and isinstance(value, (int, float)):
                context_length = int(value)
                break
        return {
            "model": target_model,
            "family": str(details.get("family") or ""),
            "parameter_size": str(details.get("parameter_size") or ""),
            "quantization": str(details.get("quantization_level") or ""),
            "format": str(details.get("format") or ""),
            "context_length": context_length,
            "capabilities": list(payload.get("capabilities") or [])
            if isinstance(payload.get("capabilities"), list)
            else [],
        }

    async def check_availability(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._availability_cache is not None
            and (now - self._availability_cache[0]) < _CACHE_TTL_SECONDS
        ):
            return dict(self._availability_cache[1])

        try:
            base_url = self._validated_base_url()
        except ProviderUnavailableError as exc:
            status = {
                "available": False,
                "base_url": self._base_url_raw,
                "model": self._model,
                "models": [],
                "model_installed": False,
                "reason": exc.public_message,
            }
            self._availability_cache = (now, status)
            return dict(status)

        try:
            models = await self.list_models()
        except ProviderError as exc:
            status = {
                "available": False,
                "base_url": base_url,
                "model": self._model,
                "models": [],
                "model_installed": False,
                "reason": exc.public_message,
            }
            self._availability_cache = (now, status)
            return dict(status)

        names = [item["name"] for item in models]
        resolved_model = self._model or (names[0] if names else "")
        installed = bool(resolved_model and any(n == resolved_model or n.split(":", 1)[0] == resolved_model for n in names))
        if not names:
            reason = "Ollama daemon is reachable, but no local models are pulled yet."
        elif resolved_model and not installed:
            reason = f"Ollama is running, but configured model '{resolved_model}' is not pulled."
        else:
            reason = "Local Ollama daemon is ready."
        status = {
            "available": bool(names) and (installed if self._model else True),
            "daemon_reachable": True,
            "base_url": base_url,
            "model": resolved_model,
            "models": names,
            "model_installed": installed,
            "reason": reason,
        }
        self._availability_cache = (now, status)
        return dict(status)

    def invalidate_cache(self) -> None:
        self._availability_cache = None

    async def _resolve_model(self) -> str:
        if self._model:
            return self._model
        models = await self.list_models()
        if not models:
            raise ProviderUnavailableError(
                "No local Ollama models are installed. Run 'ollama pull <model>' first."
            )
        self._model = models[0]["name"]
        return self._model

    @staticmethod
    def _build_chat_messages(messages: Sequence[ProviderMessage]) -> list[dict[str, str]]:
        payload: list[dict[str, str]] = []
        for message in messages:
            text = message.content.strip()
            if not text:
                continue
            role = message.role if message.role in {"system", "user", "assistant"} else "user"
            payload.append({"role": role, "content": text})
        return payload

    async def stream(
        self,
        messages: Sequence[ProviderMessage],
        *,
        options: OllamaOptions | None = None,
    ) -> AsyncIterator[str]:
        self.last_usage = None
        base_url = self._validated_base_url()
        model_name = await self._resolve_model()
        active_options = options or self._options
        chat_messages = self._build_chat_messages(messages)
        payload = {
            "model": model_name,
            "messages": chat_messages,
            "stream": True,
            "keep_alive": active_options.keep_alive,
            "options": active_options.to_payload(),
        }
        prompt_text = "\n".join(item["content"] for item in chat_messages)
        collected_output: list[str] = []
        measured_in = 0
        measured_out = 0
        got_measured = False

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=self._discovery_timeout),
                transport=self._transport,
            ) as client:
                async with client.stream("POST", f"{base_url}/api/chat", json=payload) as response:
                    if response.status_code == 404:
                        raise ProviderUnavailableError(
                            f"Ollama model '{model_name}' was not found locally."
                        )
                    if response.status_code >= 400:
                        raw_err = await response.aread()
                        detail = ""
                        try:
                            detail = str(json.loads(raw_err).get("error") or "")[:180]
                        except (ValueError, TypeError):
                            pass
                        logger.warning("Ollama /api/chat failed (%s): %s", response.status_code, detail)
                        raise ProviderError(f"Ollama request failed ({response.status_code}).")

                    async for line in response.aiter_lines():
                        stripped = line.strip()
                        if not stripped:
                            continue
                        try:
                            chunk = json.loads(stripped)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(chunk.get("error"), str) and chunk["error"]:
                            raise ProviderError(f"Ollama returned error: {chunk['error'][:180]}")
                        msg = chunk.get("message")
                        if isinstance(msg, Mapping):
                            token_text = msg.get("content")
                            if isinstance(token_text, str) and token_text:
                                collected_output.append(token_text)
                                yield token_text
                        if chunk.get("done"):
                            if "prompt_eval_count" in chunk or "eval_count" in chunk:
                                measured_in = max(0, int(chunk.get("prompt_eval_count") or 0))
                                measured_out = max(0, int(chunk.get("eval_count") or 0))
                                got_measured = True
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("Local Ollama request timed out.") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("Could not reach the local Ollama daemon.") from exc

        if got_measured:
            self.last_usage = ProviderUsage(
                provider=self.name,
                model=model_name,
                input_tokens=measured_in,
                output_tokens=measured_out,
                cached_input_tokens=0,
                token_source="measured",
                is_local=True,
            )
        else:
            self.last_usage = ProviderUsage(
                provider=self.name,
                model=model_name,
                input_tokens=estimate_token_count(prompt_text),
                output_tokens=estimate_token_count("".join(collected_output)),
                cached_input_tokens=0,
                token_source="estimated",
                is_local=True,
            )
