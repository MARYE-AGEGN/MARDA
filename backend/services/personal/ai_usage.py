from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from backend.database.connection import DatabaseService

logger = logging.getLogger(__name__)

# Configurable USD per 1M tokens. Can be extended or overridden via AI_PRICING_JSON
# or explicit constructor overrides. Local (Ollama) and deterministic routes cost $0.00.
DEFAULT_MODEL_PRICING_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.10, "cached_input": 0.025, "output": 0.40},
    "gemini-3.5-flash": {"input": 0.15, "cached_input": 0.0375, "output": 0.60},
    "gemini-3.1-flash-lite": {"input": 0.10, "cached_input": 0.025, "output": 0.40},
    "gemini-3-flash-preview": {"input": 0.15, "cached_input": 0.0375, "output": 0.60},
    "gemini-2.5-flash": {"input": 0.15, "cached_input": 0.0375, "output": 0.60},
    "gemini-2.5-flash-lite": {"input": 0.10, "cached_input": 0.025, "output": 0.40},
    "gemini-2.5-pro": {"input": 1.25, "cached_input": 0.3125, "output": 10.00},
    "gemini-2.0-flash": {"input": 0.10, "cached_input": 0.025, "output": 0.40},
    "gemini-2.0-flash-lite": {"input": 0.075, "cached_input": 0.01875, "output": 0.30},
    "gemini-1.5-flash": {"input": 0.075, "cached_input": 0.01875, "output": 0.30},
    "gemini-1.5-pro": {"input": 1.25, "cached_input": 0.3125, "output": 5.00},
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _load_env_pricing() -> dict[str, dict[str, float]]:
    merged = {k: dict(v) for k, v in DEFAULT_MODEL_PRICING_PER_1M.items()}
    raw = os.getenv("AI_PRICING_JSON", "").strip()
    if not raw:
        return merged
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("Ignoring invalid AI_PRICING_JSON environment variable.")
        return merged
    if isinstance(parsed, Mapping):
        for model_key, rates in parsed.items():
            if not isinstance(rates, Mapping):
                continue
            merged[str(model_key).strip().lower()] = {
                "input": float(rates.get("input", 0.0) or 0.0),
                "cached_input": float(rates.get("cached_input", 0.0) or 0.0),
                "output": float(rates.get("output", 0.0) or 0.0),
            }
    return merged


class AIUsageLedger:
    """Tracks genuine token usage, latency, local/cloud mix, and configurable cost estimates."""

    def __init__(
        self,
        database: DatabaseService,
        *,
        pricing_overrides: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        self._db = database
        self._pricing = _load_env_pricing()
        if pricing_overrides:
            self.update_pricing(pricing_overrides)

    def update_pricing(self, overrides: Mapping[str, Mapping[str, float]]) -> None:
        for model_key, rates in overrides.items():
            self._pricing[str(model_key).strip().lower()] = {
                "input": float(rates.get("input", 0.0) or 0.0),
                "cached_input": float(rates.get("cached_input", 0.0) or 0.0),
                "output": float(rates.get("output", 0.0) or 0.0),
            }

    def get_pricing(self) -> dict[str, dict[str, float]]:
        return {k: dict(v) for k, v in self._pricing.items()}

    def _rates_for_model(self, provider: str, model: str, *, is_local: bool) -> dict[str, float] | None:
        if is_local or provider in {"ollama", "none", "deterministic"}:
            return {"input": 0.0, "cached_input": 0.0, "output": 0.0}
        normalized = (model or "").strip().lower()
        if normalized in self._pricing:
            return self._pricing[normalized]
        # Prefix match longest key first (e.g. gemini-2.5-flash-preview -> gemini-2.5-flash)
        for key in sorted(self._pricing.keys(), key=len, reverse=True):
            if normalized.startswith(key):
                return self._pricing[key]
        return None

    def calculate_cost_usd(
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        is_local: bool = False,
    ) -> float:
        rates = self._rates_for_model(provider, model, is_local=is_local)
        if rates is None:
            return 0.0
        cached = max(0, min(cached_input_tokens, input_tokens))
        uncached_input = max(0, input_tokens - cached)
        cost = (
            (uncached_input / 1_000_000.0) * rates.get("input", 0.0)
            + (cached / 1_000_000.0) * rates.get("cached_input", 0.0)
            + (max(0, output_tokens) / 1_000_000.0) * rates.get("output", 0.0)
        )
        return round(cost, 8)

    def record(
        self,
        *,
        owner_id: str = "local",
        request_id: str = "",
        conversation_id: str = "",
        task_id: str = "",
        provider: str,
        model: str = "",
        tier: str = "",
        feature: str = "chat",
        status: str = "completed",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
        token_source: str = "measured",
        latency_ms: float = 0.0,
        is_local: bool | None = None,
        error_code: str = "",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        entry_id = str(uuid.uuid4())
        resolved_local = bool(provider in {"ollama", "none", "deterministic"}) if is_local is None else bool(is_local)
        resolved_source = token_source if token_source in {"measured", "estimated", "none"} else "measured"
        in_tok = max(0, int(input_tokens))
        out_tok = max(0, int(output_tokens))
        cached_tok = max(0, int(cached_input_tokens))
        est_cost = self.calculate_cost_usd(
            provider=provider,
            model=model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
            is_local=resolved_local,
        )
        stamp = created_at or _now_iso()
        req_id = request_id or entry_id
        try:
            with self._db.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO ai_usage_ledger (
                        id, owner_id, request_id, conversation_id, task_id,
                        provider, model, tier, feature, status,
                        input_tokens, output_tokens, cached_input_tokens,
                        token_source, estimated_cost_usd, latency_ms, is_local,
                        error_code, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id,
                        owner_id,
                        req_id,
                        conversation_id,
                        task_id,
                        provider,
                        model,
                        tier,
                        feature,
                        status,
                        in_tok,
                        out_tok,
                        cached_tok,
                        resolved_source,
                        est_cost,
                        round(float(latency_ms), 2),
                        1 if resolved_local else 0,
                        error_code,
                        stamp,
                    ),
                )
        except sqlite3.OperationalError as exc:
            logger.warning("Skipping AI usage ledger write (%s).", exc)
        return {
            "id": entry_id,
            "owner_id": owner_id,
            "request_id": req_id,
            "conversation_id": conversation_id,
            "task_id": task_id,
            "provider": provider,
            "model": model,
            "tier": tier,
            "feature": feature,
            "status": status,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cached_input_tokens": cached_tok,
            "token_source": resolved_source,
            "estimated_cost_usd": est_cost,
            "latency_ms": round(float(latency_ms), 2),
            "is_local": resolved_local,
            "error_code": error_code,
            "created_at": stamp,
        }

    @staticmethod
    def _build_where(
        owner_id: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        feature: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if date_from:
            clauses.append("date(created_at) >= date(?)")
            params.append(date_from)
        if date_to:
            clauses.append("date(created_at) <= date(?)")
            params.append(date_to)
        if provider:
            clauses.append("provider = ?")
            params.append(provider)
        if model:
            clauses.append("model = ?")
            params.append(model)
        if feature:
            clauses.append("feature = ?")
            params.append(feature)
        return " AND ".join(clauses), params

    def query(
        self,
        owner_id: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        feature: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        where_sql, params = self._build_where(
            owner_id,
            date_from=date_from,
            date_to=date_to,
            provider=provider,
            model=model,
            feature=feature,
        )
        capped = max(1, min(int(limit), 500))
        with self._db.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT id, request_id, conversation_id, task_id, provider, model, tier,
                       feature, status, input_tokens, output_tokens, cached_input_tokens,
                       token_source, estimated_cost_usd, latency_ms, is_local, error_code, created_at
                FROM ai_usage_ledger
                WHERE {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                [*params, capped],
            ).fetchall()
        items = [
            {
                "id": r["id"],
                "request_id": r["request_id"],
                "conversation_id": r["conversation_id"],
                "task_id": r["task_id"],
                "provider": r["provider"],
                "model": r["model"],
                "tier": r["tier"],
                "feature": r["feature"],
                "status": r["status"],
                "input_tokens": int(r["input_tokens"] or 0),
                "output_tokens": int(r["output_tokens"] or 0),
                "cached_input_tokens": int(r["cached_input_tokens"] or 0),
                "token_source": r["token_source"],
                "estimated_cost_usd": float(r["estimated_cost_usd"] or 0.0),
                "latency_ms": float(r["latency_ms"] or 0.0),
                "is_local": bool(r["is_local"]),
                "error_code": r["error_code"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        return {
            "items": items,
            "summary": self.summary(
                owner_id,
                date_from=date_from,
                date_to=date_to,
                provider=provider,
                model=model,
                feature=feature,
            ),
        }

    def summary(
        self,
        owner_id: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        feature: str | None = None,
    ) -> dict[str, Any]:
        where_sql, params = self._build_where(
            owner_id,
            date_from=date_from,
            date_to=date_to,
            provider=provider,
            model=model,
            feature=feature,
        )
        with self._db.connect() as connection:
            agg = connection.execute(
                f"""
                SELECT
                    COUNT(*) AS total_requests,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_requests,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_requests,
                    SUM(CASE WHEN is_local = 1 AND provider != 'deterministic' THEN 1 ELSE 0 END) AS local_requests,
                    SUM(CASE WHEN is_local = 0 THEN 1 ELSE 0 END) AS cloud_requests,
                    SUM(CASE WHEN provider = 'deterministic' THEN 1 ELSE 0 END) AS deterministic_requests,
                    SUM(CASE WHEN token_source = 'measured' THEN 1 ELSE 0 END) AS measured_requests,
                    SUM(CASE WHEN token_source = 'estimated' THEN 1 ELSE 0 END) AS estimated_requests,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd,
                    COALESCE(AVG(NULLIF(latency_ms, 0)), 0.0) AS avg_latency_ms
                FROM ai_usage_ledger
                WHERE {where_sql}
                """,
                params,
            ).fetchone()
            by_provider_rows = connection.execute(
                f"""
                SELECT provider,
                       COUNT(*) AS requests,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_input_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM ai_usage_ledger
                WHERE {where_sql}
                GROUP BY provider
                ORDER BY requests DESC
                """,
                params,
            ).fetchall()
            by_feature_rows = connection.execute(
                f"""
                SELECT feature,
                       COUNT(*) AS requests,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM ai_usage_ledger
                WHERE {where_sql}
                GROUP BY feature
                ORDER BY requests DESC
                """,
                params,
            ).fetchall()
            by_model_rows = connection.execute(
                f"""
                SELECT model, provider,
                       COUNT(*) AS requests,
                       COALESCE(SUM(input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS estimated_cost_usd
                FROM ai_usage_ledger
                WHERE {where_sql}
                GROUP BY model, provider
                ORDER BY requests DESC
                """,
                params,
            ).fetchall()

        return {
            "total_requests": int(agg["total_requests"] or 0),
            "completed_requests": int(agg["completed_requests"] or 0),
            "failed_requests": int(agg["failed_requests"] or 0),
            "local_requests": int(agg["local_requests"] or 0),
            "cloud_requests": int(agg["cloud_requests"] or 0),
            "deterministic_requests": int(agg["deterministic_requests"] or 0),
            "measured_requests": int(agg["measured_requests"] or 0),
            "estimated_requests": int(agg["estimated_requests"] or 0),
            "input_tokens": int(agg["input_tokens"] or 0),
            "output_tokens": int(agg["output_tokens"] or 0),
            "cached_input_tokens": int(agg["cached_input_tokens"] or 0),
            "estimated_cost_usd": round(float(agg["estimated_cost_usd"] or 0.0), 6),
            "avg_latency_ms": round(float(agg["avg_latency_ms"] or 0.0), 1),
            "by_provider": [dict(row) for row in by_provider_rows],
            "by_feature": [dict(row) for row in by_feature_rows],
            "by_model": [dict(row) for row in by_model_rows],
        }

    def clear_history(self, owner_id: str) -> int:
        with self._db.connect() as connection:
            cur = connection.execute(
                "DELETE FROM ai_usage_ledger WHERE owner_id = ?",
                (owner_id,),
            )
            connection.commit()
        return int(cur.rowcount)
