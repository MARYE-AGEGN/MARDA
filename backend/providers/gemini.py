from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime, timezone
from typing import Any

import httpx

from backend.providers.base import (
    ProviderError,
    ProviderMessage,
    ProviderUnavailableError,
    ProviderUsage,
    estimate_token_count,
)

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_CACHE_URL = "https://generativelanguage.googleapis.com/v1beta/cachedContents"
_VERTEX_BASE_URL = "https://aiplatform.googleapis.com/v1/publishers/google/models"
_DEFAULT_MIN_CACHE_TOKENS = 4096
_DEFAULT_CACHE_TTL_SECONDS = 1800
_CACHE_BACKOFF_SECONDS = 600.0
_TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
_LIVE_MODEL_HINTS = ("live", "native-audio")


class GeminiProvider:
    """Streams chat replies from Google AI Studio or Vertex AI Express Mode (`AQ.` keys).

    The API key is sent in the ``x-goog-api-key`` header, never in the URL, so it
    cannot leak into HTTP request logs. Supports usage accounting, safe retry/backoff,
    and optional AI Studio context caching with automatic error backoff.
    """

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sync_transport: httpx.BaseTransport | None = None,
        timeout: float = 60.0,
        enable_context_cache: bool = True,
        min_cache_tokens: int = _DEFAULT_MIN_CACHE_TOKENS,
        cache_ttl_seconds: int = _DEFAULT_CACHE_TTL_SECONDS,
        max_retries: int = 2,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = (model or DEFAULT_GEMINI_MODEL).strip()
        self._transport = transport
        self._sync_transport = sync_transport
        self._timeout = timeout
        self._enable_context_cache = enable_context_cache
        self._min_cache_tokens = max(256, int(min_cache_tokens))
        self._cache_ttl_seconds = max(60, int(cache_ttl_seconds))
        self._max_retries = max(0, int(max_retries))
        self._sleep_fn = sleep_fn
        self._cache_entries: dict[str, tuple[str, float]] = {}
        self._cache_backoff_until: float = 0.0
        self._resolved_base_url: str | None = None
        self._resolved_model: str | None = None
        self.last_usage: ProviderUsage | None = None
        self.last_cache_status: str = "bypass"

    @property
    def model(self) -> str:
        return self._resolved_model or self._model

    @property
    def configured_model(self) -> str:
        return self._model

    def with_model(self, model: str) -> GeminiProvider:
        return GeminiProvider(
            self._api_key,
            model or self._model,
            transport=self._transport,
            sync_transport=self._sync_transport,
            timeout=self._timeout,
            enable_context_cache=self._enable_context_cache,
            min_cache_tokens=self._min_cache_tokens,
            cache_ttl_seconds=self._cache_ttl_seconds,
            max_retries=self._max_retries,
            sleep_fn=self._sleep_fn,
        )

    def _is_vertex_express(self) -> bool:
        if self._resolved_base_url is not None:
            return self._resolved_base_url == _VERTEX_BASE_URL
        return self._api_key.startswith("AQ.")

    def _active_base_url(self) -> str:
        if self._resolved_base_url is not None:
            return self._resolved_base_url
        return _VERTEX_BASE_URL if self._api_key.startswith("AQ.") else _BASE_URL

    def _endpoint_url(self, method: str = "streamGenerateContent?alt=sse") -> str:
        base = self._active_base_url()
        active_model = self.model
        return f"{base}/{active_model}:{method}"

    def _try_fallback_route(self, status_code: int) -> bool:
        """Fallback from Vertex Express to AI Studio or retired model on 401/403/404."""
        if (
            self._active_base_url() == _VERTEX_BASE_URL
            and self._api_key.startswith("AQ.")
            and status_code in (401, 403, 404)
        ):
            logger.info(
                "Vertex Express endpoint returned HTTP %s for AQ key; switching to Google AI Studio.",
                status_code,
            )
            self._resolved_base_url = _BASE_URL
            self._cache_entries.clear()
            return True
        if status_code == 404 and self.model != DEFAULT_GEMINI_MODEL:
            logger.info(
                "Gemini model %s returned HTTP 404; switching to %s.",
                self.model,
                DEFAULT_GEMINI_MODEL,
            )
            self._resolved_model = DEFAULT_GEMINI_MODEL
            self._cache_entries.clear()
            return True
        return False

    @staticmethod
    def _split_messages(
        messages: Sequence[ProviderMessage],
    ) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []
        for message in messages:
            text = message.content.strip()
            if not text:
                continue
            if message.role == "system":
                system_parts.append({"text": text})
                continue
            role = "model" if message.role == "assistant" else "user"
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].append({"text": text})
            else:
                contents.append({"role": role, "parts": [{"text": text}]})
        return system_parts, contents or [{"role": "user", "parts": [{"text": "Hello"}]}]

    @classmethod
    def _payload(
        cls,
        messages: Sequence[ProviderMessage],
        *,
        cached_content_name: str = "",
    ) -> dict[str, Any]:
        system_parts, contents = cls._split_messages(messages)
        payload: dict[str, Any] = {"contents": contents}
        if cached_content_name:
            payload["cachedContent"] = cached_content_name
        elif system_parts:
            payload["systemInstruction"] = {"parts": system_parts}
        return payload

    @staticmethod
    def _parse_expire_epoch(expire_time: str, fallback_ttl: int) -> float:
        if expire_time:
            try:
                normalized = expire_time.replace("Z", "+00:00")
                dt = datetime.fromisoformat(normalized)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                pass
        return time.time() + fallback_ttl

    async def _maybe_get_cached_content(
        self,
        client: httpx.AsyncClient,
        system_parts: list[dict[str, str]],
        headers: dict[str, str],
    ) -> str:
        if not self._enable_context_cache or not system_parts:
            self.last_cache_status = "disabled"
            return ""
        if self._is_vertex_express():
            self.last_cache_status = "unsupported_vertex_express"
            return ""

        now_mono = time.monotonic()
        if now_mono < self._cache_backoff_until:
            self.last_cache_status = "backoff"
            return ""

        system_text = "\n\n".join(part["text"] for part in system_parts)
        est_tokens = estimate_token_count(system_text)
        if est_tokens < self._min_cache_tokens:
            self.last_cache_status = "below_threshold"
            return ""

        digest = hashlib.sha256(f"{self.model}\n{system_text}".encode("utf-8")).hexdigest()
        now_epoch = time.time()
        cached = self._cache_entries.get(digest)
        if cached and cached[1] > (now_epoch + 15.0):
            self.last_cache_status = "hit"
            return cached[0]
        if cached:
            self._cache_entries.pop(digest, None)

        create_body = {
            "model": f"models/{self.model}",
            "systemInstruction": {"parts": system_parts},
            "ttl": f"{self._cache_ttl_seconds}s",
        }
        try:
            response = await client.post(_CACHE_URL, headers=headers, json=create_body)
        except httpx.HTTPError:
            self._cache_backoff_until = now_mono + _CACHE_BACKOFF_SECONDS
            self.last_cache_status = "error_backoff"
            return ""

        if response.status_code >= 400:
            logger.info(
                "Gemini context cache unavailable (HTTP %s); disabling cache creation for %.0fs.",
                response.status_code,
                _CACHE_BACKOFF_SECONDS,
            )
            self._cache_backoff_until = now_mono + _CACHE_BACKOFF_SECONDS
            self.last_cache_status = f"http_{response.status_code}_backoff"
            return ""

        try:
            body = response.json()
        except ValueError:
            self._cache_backoff_until = now_mono + _CACHE_BACKOFF_SECONDS
            self.last_cache_status = "invalid_response_backoff"
            return ""

        name = str(body.get("name") or "").strip()
        if not name:
            self._cache_backoff_until = now_mono + _CACHE_BACKOFF_SECONDS
            self.last_cache_status = "missing_name_backoff"
            return ""

        expires_epoch = self._parse_expire_epoch(
            str(body.get("expireTime") or ""),
            self._cache_ttl_seconds,
        )
        self._cache_entries[digest] = (name, expires_epoch)
        self.last_cache_status = "created"
        return name

    async def stream(self, messages: Sequence[ProviderMessage]) -> AsyncIterator[str]:
        if not self._api_key:
            raise ProviderUnavailableError("GEMINI_API_KEY is not configured.")
        self.last_usage = None
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}
        system_parts, _ = self._split_messages(messages)
        prompt_text = "\n".join(m.content.strip() for m in messages if m.content.strip())

        attempt = 0
        route_switches = 0
        while True:
            url = self._endpoint_url("streamGenerateContent?alt=sse")
            collected_output: list[str] = []
            measured_usage: ProviderUsage | None = None
            emitted_any = False
            cached_name = ""

            try:
                async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
                    cached_name = await self._maybe_get_cached_content(client, system_parts, headers)
                    payload = self._payload(messages, cached_content_name=cached_name)
                    async with client.stream("POST", url, headers=headers, json=payload) as response:
                        if (
                            response.status_code in _TRANSIENT_STATUS_CODES
                            and attempt < self._max_retries
                        ):
                            retry_after = response.headers.get("retry-after", "").strip()
                            delay = 0.5 * (2**attempt)
                            if retry_after.isdigit():
                                delay = min(10.0, max(0.2, float(retry_after)))
                            attempt += 1
                            await response.aread()
                            await self._sleep_fn(delay)
                            continue

                        if response.status_code >= 400:
                            raw_err = await response.aread()
                            if route_switches < 2 and self._try_fallback_route(response.status_code):
                                route_switches += 1
                                continue
                            err_msg = ""
                            try:
                                err_msg = str(
                                    (json.loads(raw_err).get("error") or {}).get("message") or ""
                                )[:200]
                            except (ValueError, TypeError):
                                pass
                            # If stale cachedContent caused 400/404, invalidate & fall back once without cache.
                            if cached_name and response.status_code in (400, 404) and attempt < self._max_retries:
                                self._cache_entries.clear()
                                self._cache_backoff_until = time.monotonic() + _CACHE_BACKOFF_SECONDS
                                attempt += 1
                                continue
                            logger.warning(
                                "Gemini request returned HTTP %s: %s",
                                response.status_code,
                                err_msg,
                            )
                            if response.status_code in (401, 403):
                                raise ProviderUnavailableError(
                                    "Gemini rejected the API key or access is not allowed."
                                )
                            if response.status_code == 429:
                                raise ProviderUnavailableError(
                                    "Gemini quota or rate limit reached. Try again later."
                                )
                            raise ProviderError(f"Gemini request failed ({response.status_code}): {err_msg or 'unknown error'}")

                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if not data or data == "[DONE]":
                                continue
                            try:
                                chunk = json.loads(data)
                            except json.JSONDecodeError:
                                continue

                            meta = chunk.get("usageMetadata")
                            if isinstance(meta, dict):
                                measured_usage = ProviderUsage(
                                    provider=self.name,
                                    model=self.model,
                                    input_tokens=max(0, int(meta.get("promptTokenCount") or 0)),
                                    output_tokens=max(
                                        0,
                                        int(meta.get("candidatesTokenCount") or 0),
                                    ),
                                    cached_input_tokens=max(
                                        0,
                                        int(meta.get("cachedContentTokenCount") or 0),
                                    ),
                                    token_source="measured",
                                    is_local=False,
                                    cache_hit=bool(cached_name)
                                    or int(meta.get("cachedContentTokenCount") or 0) > 0,
                                )

                            for candidate in chunk.get("candidates") or []:
                                for part in (candidate.get("content") or {}).get("parts") or []:
                                    text = part.get("text")
                                    if isinstance(text, str) and text:
                                        emitted_any = True
                                        collected_output.append(text)
                                        yield text
                break
            except httpx.HTTPError as exc:
                if not emitted_any and attempt < self._max_retries:
                    attempt += 1
                    await self._sleep_fn(0.5 * (2 ** (attempt - 1)))
                    continue
                raise ProviderUnavailableError("Could not reach the Gemini API.") from exc

        if measured_usage is not None:
            self.last_usage = measured_usage
        else:
            self.last_usage = ProviderUsage(
                provider=self.name,
                model=self.model,
                input_tokens=estimate_token_count(prompt_text),
                output_tokens=estimate_token_count("".join(collected_output)),
                cached_input_tokens=0,
                token_source="estimated",
                is_local=False,
                cache_hit=bool(cached_name),
            )

    def _build_tool_payload(
        self,
        contents: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]],
        system_instruction: str = "",
        temperature: float = 0.2,
        max_output_tokens: int = 1024,
        response_mime_type: str | None = None,
    ) -> dict[str, Any]:
        gen_cfg: dict[str, Any] = {
            "temperature": float(temperature),
            "maxOutputTokens": int(max_output_tokens),
        }
        if response_mime_type and str(response_mime_type).strip():
            gen_cfg["responseMimeType"] = str(response_mime_type).strip()
        payload: dict[str, Any] = {
            "contents": list(contents),
            "generationConfig": gen_cfg,
        }
        if system_instruction.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": list(tools)}]
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "AUTO"}}
        return payload

    @staticmethod
    def _parse_generate_response(body: dict[str, Any], *, model: str, latency_ms: int) -> dict[str, Any]:
        candidates = body.get("candidates") or []
        candidate_content: dict[str, Any] = {"role": "model", "parts": []}
        text_parts: list[str] = []
        function_calls: list[dict[str, Any]] = []
        finish_reason = ""
        if candidates:
            cand = candidates[0] or {}
            finish_reason = str(cand.get("finishReason") or "")
            raw_content = cand.get("content")
            if isinstance(raw_content, dict):
                candidate_content = {
                    "role": str(raw_content.get("role") or "model"),
                    "parts": list(raw_content.get("parts") or []),
                }
                for part in candidate_content["parts"]:
                    if isinstance(part.get("text"), str) and part["text"]:
                        text_parts.append(part["text"])
                    fc = part.get("functionCall")
                    if isinstance(fc, dict) and fc.get("name"):
                        function_calls.append(
                            {
                                "id": str(fc.get("id") or ""),
                                "name": str(fc.get("name") or ""),
                                "args": dict(fc.get("args") or {}),
                            }
                        )
        meta = body.get("usageMetadata") if isinstance(body.get("usageMetadata"), dict) else {}
        usage = ProviderUsage(
            provider="gemini",
            model=model,
            input_tokens=max(0, int(meta.get("promptTokenCount") or 0)),
            output_tokens=max(0, int(meta.get("candidatesTokenCount") or 0)),
            cached_input_tokens=max(0, int(meta.get("cachedContentTokenCount") or 0)),
            token_source="measured" if meta else "estimated",
            is_local=False,
            cache_hit=int(meta.get("cachedContentTokenCount") or 0) > 0,
        )
        return {
            "model": model,
            "text": "\n".join(text_parts).strip(),
            "function_calls": function_calls,
            "candidate_content": candidate_content,
            "finish_reason": finish_reason,
            "usage": usage,
            "latency_ms": latency_ms,
        }

    def generate_with_tools(
        self,
        contents: Sequence[dict[str, Any]],
        *,
        tools: Sequence[dict[str, Any]],
        system_instruction: str = "",
        temperature: float = 0.2,
        max_output_tokens: int = 1024,
        response_mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Execute a synchronous single-step Gemini generateContent call with function calling."""
        if not self._api_key:
            raise ProviderUnavailableError("GEMINI_API_KEY is not configured.")
        self.last_usage = None
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}
        payload = self._build_tool_payload(
            contents,
            tools=tools,
            system_instruction=system_instruction,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            response_mime_type=response_mime_type,
        )
        attempt = 0
        route_switches = 0
        started = time.perf_counter()
        while True:
            url = self._endpoint_url("generateContent")
            try:
                with httpx.Client(timeout=self._timeout, transport=self._sync_transport) as client:
                    response = client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                if attempt < self._max_retries:
                    attempt += 1
                    time.sleep(0.4 * (2 ** (attempt - 1)))
                    continue
                raise ProviderUnavailableError("Could not reach the Gemini API.") from exc

            if response.status_code in _TRANSIENT_STATUS_CODES and attempt < self._max_retries:
                retry_after = response.headers.get("retry-after", "").strip()
                delay = 0.4 * (2**attempt)
                if retry_after.isdigit():
                    delay = min(10.0, max(0.2, float(retry_after)))
                attempt += 1
                time.sleep(delay)
                continue

            if response.status_code >= 400:
                if route_switches < 2 and self._try_fallback_route(response.status_code):
                    route_switches += 1
                    continue
                err_msg = ""
                try:
                    err_msg = str(((response.json() or {}).get("error") or {}).get("message") or "")[:240]
                except (ValueError, TypeError):
                    pass
                logger.warning("Gemini generateContent HTTP %s: %s", response.status_code, err_msg)
                if response.status_code in (401, 403):
                    raise ProviderUnavailableError(
                        f"Gemini rejected the API key or access is not allowed ({response.status_code})."
                    )
                if response.status_code == 429:
                    raise ProviderUnavailableError(
                        "Gemini quota or rate limit reached. Try again later."
                    )
                raise ProviderError(
                    f"Gemini request failed ({response.status_code}): {err_msg or 'unknown error'}"
                )

            try:
                body = response.json()
            except ValueError as exc:
                raise ProviderError("Gemini returned an invalid JSON payload.") from exc

            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            parsed = self._parse_generate_response(body, model=self.model, latency_ms=latency_ms)
            self.last_usage = parsed["usage"]
            return parsed

    def check_connectivity(self) -> dict[str, Any]:
        """Verify live Gemini connectivity and inspect available generateContent / Live API models."""
        if not self._api_key:
            return {
                "configured": False,
                "connected": False,
                "configured_model": self._model,
                "active_model": self.model,
                "endpoint": "none",
                "live_api_models": [],
                "error": "GEMINI_API_KEY is not configured.",
            }
        headers = {"x-goog-api-key": self._api_key}
        started = time.perf_counter()
        live_models: list[str] = []
        generate_models: list[str] = []
        error_text = ""
        try:
            with httpx.Client(timeout=min(15.0, self._timeout), transport=self._sync_transport) as client:
                probe_res = client.get(f"{_BASE_URL}?pageSize=100", headers=headers)
                if probe_res.status_code == 200:
                    models = (probe_res.json() or {}).get("models") or []
                    for item in models:
                        name = str(item.get("name") or "").removeprefix("models/")
                        methods = list(item.get("supportedGenerationMethods") or [])
                        if "bidiGenerateContent" in methods or any(h in name for h in _LIVE_MODEL_HINTS):
                            live_models.append(name)
                        if "generateContent" in methods:
                            generate_models.append(name)
                result = self.generate_with_tools(
                    [{"role": "user", "parts": [{"text": "Reply with OK only."}]}],
                    tools=[],
                    temperature=0.0,
                    max_output_tokens=16,
                )
            latency_ms = max(1, int((time.perf_counter() - started) * 1000))
            if self.model not in generate_models and self.model:
                generate_models.insert(0, self.model)
            return {
                "configured": True,
                "connected": True,
                "configured_model": self._model,
                "active_model": result["model"],
                "endpoint": "google_ai_studio" if self._active_base_url() == _BASE_URL else "vertex_express",
                "latency_ms": latency_ms,
                "reply": result["text"],
                "live_api_models": live_models[:8],
                "available_models_count": len(generate_models),
                "error": "",
            }
        except (ProviderError, httpx.HTTPError, ValueError) as exc:
            error_text = str(exc)
        return {
            "configured": True,
            "connected": False,
            "configured_model": self._model,
            "active_model": self.model,
            "endpoint": "google_ai_studio" if self._active_base_url() == _BASE_URL else "vertex_express",
            "live_api_models": live_models[:8],
            "error": error_text or "Gemini connectivity check failed.",
        }
