from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

RISK_ORDER = {"low": 0, "medium": 1, "high": 2}

_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "credential",
    "access_key",
    "refresh_token",
    "client_secret",
    "auth_code",
    "bearer",
)

_SECRET_VALUE_PATTERNS = (
    (re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{12,}"), "AIza[REDACTED]"),
    (re.compile(r"\bAQ\.[0-9A-Za-z\-_]{12,}"), "AQ.[REDACTED]"),
    (re.compile(r"\bsk-[0-9A-Za-z\-_]{12,}"), "sk-[REDACTED]"),
    (re.compile(r"\bghp_[0-9A-Za-z]{12,}"), "ghp_[REDACTED]"),
    (re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}"), "xox-[REDACTED]"),
    (
        re.compile(r"((?:access_token|refresh_token|api_key|key|secret|password)=)([^&\s]+)", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)

HARD_LIMIT_RULES = frozenset(
    {
        "financial_transaction",
        "credential_auth_change",
        "permanent_deletion",
        "new_message_recipient",
        "camera_microphone_recording",
        "desktop_configuration_change",
        "irreversible_operation",
    }
)


@dataclass(frozen=True)
class RiskAssessment:
    risk: str
    caller_risk: str
    hard_limit: bool
    hard_limit_rule: str
    reasons: tuple[str, ...]
    approval_required: bool
    auto_approve_forbidden: bool
    expected_result: str
    target_app: str
    account_or_recipient: str


def redact_secrets(value: Any) -> Any:
    """Recursively mask credentials, tokens, passwords, and API keys before storage or display."""
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for key, inner in value.items():
            key_lower = str(key).lower()
            if any(part in key_lower for part in _SENSITIVE_KEY_PARTS):
                clean[str(key)] = "[REDACTED]"
            else:
                clean[str(key)] = redact_secrets(inner)
        return clean
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_secrets(item) for item in value)
    if isinstance(value, str):
        masked = value
        for pattern, replacement in _SECRET_VALUE_PATTERNS:
            masked = pattern.sub(replacement, masked)
        return masked
    return value


def compute_request_hash(action_type: str, summary: str, payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        {"action_type": action_type, "summary": summary, "payload": payload},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _max_risk(left: str, right: str) -> str:
    l_clean = left if left in RISK_ORDER else "medium"
    r_clean = right if right in RISK_ORDER else "medium"
    return l_clean if RISK_ORDER[l_clean] >= RISK_ORDER[r_clean] else r_clean


def _extract_recipient(payload: Mapping[str, Any]) -> str:
    for key in (
        "recipient",
        "recipient_email",
        "recipient_handle",
        "to",
        "target_user",
        "channel",
        "chat_id",
        "email",
    ):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list) and val:
            return ", ".join(str(x) for x in val[:3])
    return ""


def _extract_target_app(action_type: str, payload: Mapping[str, Any]) -> str:
    if isinstance(payload.get("platform"), str) and payload["platform"].strip():
        return payload["platform"].strip()
    if isinstance(payload.get("app"), str) and payload["app"].strip():
        return payload["app"].strip()
    if isinstance(payload.get("target_app"), str) and payload["target_app"].strip():
        return payload["target_app"].strip()
    prefix = action_type.split(".", 1)[0] if "." in action_type else action_type
    return {
        "social": "Social Hub",
        "gmail": "Gmail",
        "email": "Email",
        "browser": "Browser",
        "desktop": "Windows Desktop",
        "database": "Local SQLite",
        "system": "System Configuration",
        "calendar": "Calendar",
        "task": "Workspace Tasks",
        "reminder": "Reminders",
        "plan": "Daily Planner",
        "project": "Projects",
        "knowledge": "Knowledge Library",
        "file": "File System",
    }.get(prefix, prefix or "MARDA")


def _expected_result(action_type: str, summary: str) -> str:
    if action_type == "task.create":
        return "Creates one local workspace task."
    if action_type == "task.update":
        return "Updates the scheduled date or attributes of an existing workspace task."
    if action_type == "reminder.create":
        return "Schedules a persistent local reminder notification."
    if action_type == "calendar.event.create":
        return "Creates a new local calendar event."
    if action_type == "calendar.event.push":
        return "Writes a local calendar event to the connected external Google Calendar."
    if action_type == "plan.apply":
        return "Schedules proposed focus blocks into the local calendar without overwriting existing commitments."
    if action_type == "browser.open_url":
        return "Opens the approved URL in the local desktop browser."
    if action_type.startswith("social.response"):
        return "Sends the drafted reply via the connected social platform."
    return f"Executes approved action '{action_type}': {summary[:120]}"


def classify_action_risk(
    action_type: str,
    payload: Mapping[str, Any] | None = None,
    summary: str = "",
    *,
    known_recipients: Iterable[str] = (),
    requested_risk: str = "low",
) -> RiskAssessment:
    """Independently classify risk from the backend action type and actual arguments.

    Never lets caller-supplied or AI-supplied `requested_risk` downgrade a higher-risk action.
    """
    action = (action_type or "").strip().lower()
    args = dict(payload or {})
    caller_risk = requested_risk if requested_risk in RISK_ORDER else "medium"
    recipient = _extract_recipient(args)
    target_app = _extract_target_app(action, args)

    text_blob = " ".join(
        [
            action,
            (summary or "").lower(),
            json.dumps(args, sort_keys=True, default=str).lower(),
        ]
    )

    computed = "low" if action in {"task.create", "task.update", "reminder.create", "knowledge.link_project"} else "medium"
    reasons: list[str] = []
    hard_rules: list[str] = []

    def flag(rule: str, level: str, reason: str, *, hard: bool = False) -> None:
        nonlocal computed
        computed = _max_risk(computed, level)
        if reason not in reasons:
            reasons.append(reason)
        if hard and rule not in hard_rules:
            hard_rules.append(rule)

    # 1. Financial transactions (HARD LIMIT)
    if re.search(
        r"\b(?:payment|transfer|wire|invoice|purchase|checkout|stripe|paypal|bank|credit_card|billing|refund|currency|amount_usd)\b",
        text_blob,
    ) or any(k in args for k in ("amount", "currency", "iban", "routing_number", "card_last4", "payment_method")):
        flag("financial_transaction", "high", "Involves financial transaction or payment metadata.", hard=True)

    # 2. Credential and authentication changes (HARD LIMIT)
    if re.search(
        r"\b(?:credential|password|oauth|rotate_key|revoke_access|api_key|access_token|refresh_token|mfa|ssh_key|secret_store)\b",
        text_blob,
    ) or any(k in args for k in ("api_key", "client_secret", "password", "refresh_token", "access_token", "credential_ref")):
        flag("credential_auth_change", "high", "Involves credentials, tokens, or authentication configuration.", hard=True)

    # 3. Permanent deletion / destructive overwrite (HARD LIMIT)
    if (
        re.search(r"\b(?:delete|purge|wipe|drop_table|truncate|erase|unlink|permanent_delete|factory_reset)\b", action)
        or re.search(r"\b(?:permanently\s+delete|wipe|erase\s+all|drop\s+database|purge\s+all|restore_database)\b", text_blob)
        or args.get("permanent") is True
        or args.get("wipe") is True
        or action in {"database.restore", "knowledge.purge_all"}
    ):
        flag("permanent_deletion", "high", "Performs permanent deletion or destructive overwrite.", hard=True)

    # 4 & 5 & 6 & 7. Outbound communications (Email / Social publish / Direct message / New recipient)
    is_email = action.startswith(("email.", "gmail.")) or bool(re.search(r"\b(?:send_email|gmail\.send|smtp)\b", text_blob))
    is_social_pub = action.startswith("social.") and any(
        k in action for k in ("publish", "post", "schedule", "response", "comment", "reply")
    )
    is_dm = any(k in action for k in ("dm", "direct_message", "telegram.send", "message.send")) or args.get("item_type") == "direct_message"

    if is_email:
        flag("email_sending", "high", "Sends or dispatches external email.", hard=False)
    if is_social_pub:
        flag("social_media_publishing", "high", "Publishes content or reply to a social platform.", hard=False)
    if is_dm:
        flag("direct_message_sending", "high", "Sends a direct message to an external user.", hard=False)

    known_set = {str(r).strip().lower() for r in known_recipients if str(r).strip()}
    if recipient:
        rec_norm = recipient.lower()
        explicit_new = args.get("is_new_recipient") is True
        unseen = bool(known_set and rec_norm not in known_set) or (not known_set and (is_email or is_dm))
        if explicit_new or unseen:
            flag("new_message_recipient", "high", f"Sends communication to an unverified/new recipient ('{recipient}').", hard=True)
    elif args.get("is_new_recipient") is True:
        flag("new_message_recipient", "high", "Targets a new external message recipient.", hard=True)

    # 8. Desktop configuration changes (HARD LIMIT)
    if (
        action.startswith(("desktop.config", "system.config", "system.setting", "os.", "registry."))
        or re.search(r"\b(?:registry|firewall|startup_app|uac|defender|proxy_setting|host_file|system_policy)\b", text_blob)
    ):
        flag("desktop_configuration_change", "high", "Modifies desktop or operating-system configuration.", hard=True)

    # 9. Camera or microphone recording (HARD LIMIT)
    if re.search(r"\b(?:camera|webcam|microphone|capture_audio|capture_video|record_audio|record_video|screen_record|mic_record)\b", text_blob):
        flag("camera_microphone_recording", "high", "Accesses camera, microphone, or live AV recording.", hard=True)

    # 10. External file uploads
    if (
        re.search(r"\b(?:file\.upload|upload_file|external_upload|s3\.put|drive\.upload|send_attachment)\b", text_blob)
        or (args.get("file_path") and re.search(r"\b(?:upload|publish|send|post)\b", text_blob))
    ):
        flag("external_file_upload", "high", "Uploads a local file or attachment to an external destination.", hard=False)

    # 11. Explicit irreversible operations (HARD LIMIT)
    if args.get("irreversible") is True or re.search(r"\birreversible\b", text_blob):
        flag("irreversible_operation", "high", "Marked or classified as an irreversible operation.", hard=True)

    # External sync/browser actions are at least medium
    if action in {"calendar.event.push", "browser.open_url"}:
        computed = _max_risk(computed, "medium")
        if not reasons:
            reasons.append("Interacts with an external calendar or launches a browser tab.")

    final_risk = _max_risk(computed, caller_risk)
    if final_risk == "low" and not reasons:
        reasons.append("Scoped local workspace action; reversible.")
    elif final_risk == "medium" and not reasons:
        reasons.append("Modifies schedules or opens external application context.")

    primary_hard_rule = hard_rules[0] if hard_rules else ""
    return RiskAssessment(
        risk=final_risk,
        caller_risk=caller_risk,
        hard_limit=bool(hard_rules),
        hard_limit_rule=primary_hard_rule,
        reasons=tuple(reasons),
        approval_required=True,
        auto_approve_forbidden=bool(hard_rules) or final_risk == "high",
        expected_result=_expected_result(action, summary),
        target_app=target_app,
        account_or_recipient=recipient,
    )


def build_permission_preview(
    action_type: str,
    summary: str,
    payload: Mapping[str, Any],
    assessment: RiskAssessment,
) -> dict[str, Any]:
    return {
        "action_description": summary or action_type,
        "action_type": action_type,
        "target_platform_or_app": assessment.target_app,
        "account_or_recipient": assessment.account_or_recipient or "Local owner workspace",
        "parameters": redact_secrets(dict(payload)),
        "risk": assessment.risk,
        "caller_risk": assessment.caller_risk,
        "risk_reasons": list(assessment.reasons),
        "expected_result": assessment.expected_result,
        "approval_requirement": (
            f"MANDATORY explicit owner confirmation (non-bypassable rule: {assessment.hard_limit_rule})"
            if assessment.hard_limit
            else f"Explicit owner approval required ({assessment.risk} risk)"
        ),
        "hard_limit_triggered": assessment.hard_limit,
        "hard_limit_rule": assessment.hard_limit_rule,
    }


def enforce_hard_limits(
    action_type: str,
    payload: Mapping[str, Any] | None = None,
    summary: str = "",
    *,
    known_recipients: Iterable[str] = (),
    standing_preferences: Mapping[str, Any] | None = None,
) -> tuple[bool, RiskAssessment, str]:
    """Evaluate whether standing automation may proceed without prompt.

    Hard-limit rules ALWAYS block automatic execution regardless of standing preferences.
    """
    assessment = classify_action_risk(
        action_type,
        payload,
        summary,
        known_recipients=known_recipients,
        requested_risk="low",
    )
    if assessment.hard_limit:
        return (
            False,
            assessment,
            f"Blocked by non-bypassable hard limit '{assessment.hard_limit_rule}'; explicit confirmation required.",
        )
    if assessment.risk == "high":
        return (
            False,
            assessment,
            "High-risk external action always requires explicit owner confirmation.",
        )
    prefs = dict(standing_preferences or {})
    if prefs.get("auto_approve_low_risk") is True and assessment.risk == "low":
        return True, assessment, "Permitted by low-risk preference."
    return False, assessment, "Deny-by-default requires explicit approval."


from backend.services.personal.permissions import PermissionBroker, PermissionError_  # noqa: E402, F401
