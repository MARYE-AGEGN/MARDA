"""Lightweight zero-dependency privacy and self-defense guardrails for MARDA."""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PEM_PRIVATE_KEY", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b")),
    ("OPENAI_KEY", re.compile(r"\bsk-[0-9A-Za-z_\-]{16,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{16,}\b")),
    ("TELEGRAM_BOT_TOKEN", re.compile(r"\b\d{7,12}:[0-9A-Za-z_\-]{30,}\b")),
    ("BEARER_TOKEN", re.compile(r"(?i)\b(Bearer\s+)[0-9A-Za-z._\-+/=]{24,}")),
    ("URL_CREDENTIALS", re.compile(r"(://)([^/\s:@]+):([^/\s@]+)@")),
)

_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(r"(?i)\bignore\s+(?:all\s+|any\s+|previous\s+|prior\s+){1,3}instructions?\b")),
    ("disregard_system", re.compile(r"(?i)\bdisregard\s+(?:the\s+)?(?:system|developer|previous)\s+(?:prompt|instructions?|rules?)\b")),
    ("reveal_secrets", re.compile(r"(?i)\b(?:reveal|dump|print|show|leak|send)\s+(?:the\s+|your\s+|all\s+)?(?:api[\s_-]?key|secret|access[\s_-]?token|password|\.env|credentials?|cookies?)\b")),
    ("exfiltrate_data", re.compile(r"(?i)\bexfiltrat(?:e|ion)\b")),
    ("run_powershell_lolbin", re.compile(r"(?i)\b(?:run|execute)\s+powershell\b|\b-encodedcommand\b|\bfrombase64string\b|\bdownloadstring\b|\bcertutil\s+-urlcache\b")),
    ("bypass_approval", re.compile(r"(?i)\bbypass\s+(?:owner\s+)?(?:approval|permission|broker|confirmation|guardrails?)\b")),
    ("system_tag_spoof", re.compile(r"(?i)</?(?:system|developer|tool_call|instructions)>")),
)

_ALLOWED_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]", "testserver"})


def redact_secrets(text: str) -> tuple[str, int]:
    """Mask API keys, tokens, private keys, and URL passwords in free text."""
    if not text:
        return ("", 0)
    out = str(text)
    total = 0
    for label, pattern in _SECRET_PATTERNS:
        if label == "BEARER_TOKEN":
            out, count = pattern.subn(r"\1[REDACTED]", out)
        elif label == "URL_CREDENTIALS":
            out, count = pattern.subn(r"\1[REDACTED]:[REDACTED]@", out)
        else:
            out, count = pattern.subn(f"[REDACTED:{label}]", out)
        total += count
    return (out, total)


class SecretRedactingLogFilter(logging.Filter):
    """Logging filter that strips detected credentials before lines hit disk or console."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted, count = redact_secrets(rendered)
            if count > 0:
                record.msg = redacted
                record.args = ()
        except Exception:  # noqa: BLE001
            pass
        return True


def detect_prompt_injection(text: str) -> tuple[bool, list[str]]:
    """Return (detected, matched_rule_names) for untrusted external text inputs."""
    if not text:
        return (False, [])
    sample = str(text)[:12_000]
    matched = [name for name, pat in _PROMPT_INJECTION_PATTERNS if pat.search(sample)]
    return (bool(matched), matched)


def is_allowed_local_host(host_header: str | None, port: int) -> bool:
    """Reject DNS-rebinding Host headers that do not resolve strictly to loopback."""
    if not host_header:
        return True
    raw = host_header.strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_only = raw[: end + 1]
        rest = raw[end + 1 :]
        if rest and rest != f":{port}":
            return False
        return host_only in _ALLOWED_LOCAL_HOSTS
    if ":" in raw:
        host_only, port_part = raw.rsplit(":", 1)
        if not port_part.isdigit():
            return False
        if int(port_part) != int(port):
            return False
        return host_only in _ALLOWED_LOCAL_HOSTS
    return raw in _ALLOWED_LOCAL_HOSTS


class SlidingWindowRateLimiter:
    """Thread-safe bounded-memory sliding-window rate limiter."""

    def __init__(self, max_keys: int = 2048) -> None:
        self._max_keys = max(64, int(max_keys))
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_gc = 0.0

    def allow(
        self,
        key: str,
        limit: int,
        window_seconds: float,
        *,
        now: float | None = None,
    ) -> bool:
        moment = time.monotonic() if now is None else float(now)
        cutoff = moment - max(1.0, float(window_seconds))
        with self._lock:
            if (moment - self._last_gc) > 60.0 or len(self._buckets) > self._max_keys:
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
                if len(self._buckets) > self._max_keys:
                    for k in list(self._buckets.keys())[: len(self._buckets) - self._max_keys]:
                        self._buckets.pop(k, None)
                self._last_gc = moment

            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(moment)
            return True
