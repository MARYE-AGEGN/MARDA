from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from backend.services.personal.timeutil import get_zone

from backend.database.connection import DatabaseService
from backend.security.credential_store import (
    CredentialStore,
    CredentialStoreUnavailable,
    WindowsCredentialStore,
)
from backend.services.social_media.adapters import PlatformRegistry, create_default_registry
from backend.services.social_media.agent import SocialMediaManagerAgent
from backend.services.social_media.base import (
    PlatformAdapterError,
    PlatformAuthError,
    PlatformPermissionError,
    PlatformRateLimitError,
)
from backend.services.social_media.intelligence import (
    HARD_BLOCKED_RISK_CATEGORIES,
    RESPONSE_STYLES,
    SocialIntelligenceEngine,
)
from backend.services.social_media.reports import SocialReportGenerator
from backend.services.social_media.telegram_personal import TelegramPersonalManager

if TYPE_CHECKING:
    from backend.application.events import EventBroker
    from backend.application.gmail import GmailService
    from backend.application.reminders import ReminderService


_DRAFT_FIELDS = {
    "title",
    "content",
    "platform",
    "account_id",
    "content_type",
    "media",
    "hashtags",
    "mentions",
    "link_url",
    "source_note_id",
}
_REVIEW_LIFETIME = timedelta(hours=24)
_SENSITIVE_AUDIT_KEYS = {
    "access_token",
    "refresh_token",
    "bot_token",
    "client_secret",
    "password",
    "token",
    "secret",
}
_PRIORITY_RANK = {"low": 0, "normal": 1, "high": 2, "urgent": 3}
logger = logging.getLogger(__name__)


def _invoke_gemini_text(
    gemini_agent: Any | None,
    *,
    prompt: str,
    system_instruction: str = "",
    temperature: float = 0.25,
    max_output_tokens: int = 1200,
    response_mime_type: str | None = None,
) -> str:
    """Call Gemini text/JSON generation cleanly across orchestrators and test stubs."""
    if gemini_agent is None:
        return ""
    try:
        if hasattr(gemini_agent, "generate_text"):
            return str(
                gemini_agent.generate_text(
                    prompt=prompt,
                    system_instruction=system_instruction,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                    response_mime_type=response_mime_type,
                )
                or ""
            ).strip()
        is_cfg = bool(hasattr(gemini_agent, "is_configured") and gemini_agent.is_configured())
        provider = getattr(gemini_agent, "_provider", None)
        if not is_cfg or provider is None:
            return ""
        if hasattr(provider, "generate_with_tools"):
            res = provider.generate_with_tools(
                [{"role": "user", "parts": [{"text": prompt}]}],
                tools=[],
                system_instruction=system_instruction,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
                response_mime_type=response_mime_type,
            )
            return str((res or {}).get("text") or "").strip()
        if hasattr(provider, "generate"):
            msgs: list[dict[str, str]] = []
            if system_instruction.strip():
                msgs.append({"role": "system", "content": system_instruction.strip()})
            msgs.append({"role": "user", "content": prompt})
            raw = provider.generate(msgs)
            return str(getattr(raw, "content", raw) or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Gemini helper call failed: %s", exc)
    return ""


class SocialHubConflictError(ValueError):
    pass


class SocialHubIntegrationError(RuntimeError):
    pass


class SocialHubService:
    def __init__(
        self,
        database: DatabaseService,
        *,
        credential_store: CredentialStore | None = None,
        registry: PlatformRegistry | None = None,
        event_broker: EventBroker | None = None,
        reminder_service: ReminderService | None = None,
        gmail_service: GmailService | None = None,
        telegram_personal: TelegramPersonalManager | None = None,
        data_dir: Path | None = None,
        port: int = 8000,
    ) -> None:
        self._database = database
        self._credentials: CredentialStore = credential_store or WindowsCredentialStore()
        self._registry = registry or create_default_registry()
        self._event_broker = event_broker
        self._reminder_service = reminder_service
        self._gmail_service = gmail_service
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._port = port
        self._intelligence = SocialIntelligenceEngine(database)
        self._reports = SocialReportGenerator(database)
        self._agent = SocialMediaManagerAgent(self)
        self._tg_personal = telegram_personal or TelegramPersonalManager(
            self._credentials,
            data_dir=self._data_dir,
            on_new_message=self._handle_tdlib_new_message,
        )
        self._oauth_states: dict[str, dict[str, Any]] = {}
        self._oauth_lock = threading.Lock()

    @property
    def registry(self) -> PlatformRegistry:
        return self._registry

    @property
    def intelligence(self) -> SocialIntelligenceEngine:
        return self._intelligence

    # ------------------------------------------------------------------
    # Platform registry & capability discovery
    # ------------------------------------------------------------------

    def list_platforms(self) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        for adapter in self._registry.all():
            summary = adapter.platform_summary()
            summary["default_redirect_uri"] = self._default_redirect_uri(adapter.platform)
            items.append(summary)
        return items

    def get_account_capabilities(
        self,
        owner_id: str,
        account_id: str,
    ) -> list[dict[str, str]] | None:
        account = self.get_account(owner_id, account_id)
        if account is None:
            return None
        return list(account["capabilities"])  # type: ignore[arg-type]

    def refresh_account_capabilities(
        self,
        owner_id: str,
        account_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            adapter = self._registry.get(row["platform"])
            granted = self._safe_json_list(row["granted_scopes"])
            caps = adapter.discover_capabilities(
                granted,
                auth_status=row["auth_status"],
            )
            connection.execute("BEGIN IMMEDIATE")
            self._store_capabilities(connection, account_id, caps)
            self._write_audit(
                connection,
                owner_id,
                "social.account.capabilities_refreshed",
                account_id,
                "success",
                {"platform": row["platform"], "count": len(caps)},
            )
            connection.commit()
        return self.get_account(owner_id, account_id)

    # ------------------------------------------------------------------
    # OAuth App configuration & Authorized account connections
    # ------------------------------------------------------------------

    def list_oauth_apps(self, owner_id: str) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, platform, client_id, redirect_uri, scopes_json, configured, updated_at
                FROM social_oauth_apps
                WHERE owner_id = ?
                ORDER BY platform
                """,
                (owner_id,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "platform": row["platform"],
                "client_id": row["client_id"],
                "redirect_uri": row["redirect_uri"],
                "scopes": self._safe_json_list(row["scopes_json"]),
                "configured": bool(row["configured"]),
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def configure_oauth_app(
        self,
        owner_id: str,
        *,
        platform: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str = "",
        scopes: list[str] | None = None,
    ) -> dict[str, object]:
        adapter = self._registry.get(platform)
        if adapter.auth_method == "bot_token":
            raise SocialHubConflictError(
                "Telegram uses a Bot API token directly; OAuth client credentials are not required."
            )
        clean_id = client_id.strip()
        clean_secret = client_secret.strip()
        if not clean_id or not clean_secret:
            raise SocialHubConflictError("Client ID and Client Secret are required.")

        final_redirect = redirect_uri.strip() or self._default_redirect_uri(platform)
        scope_list = scopes or list(adapter.default_scopes)
        cred_ref = f"social.oauth_app.{owner_id}.{platform}"
        self._store_secret_json(
            cred_ref,
            {"client_id": clean_id, "client_secret": clean_secret},
        )
        if platform == "gmail" and self._gmail_service is not None and clean_id.endswith(".apps.googleusercontent.com"):
            try:
                self._gmail_service.configure(clean_id, clean_secret)
            except Exception:
                pass

        app_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_oauth_apps
                    (id, owner_id, platform, client_id, redirect_uri, credential_ref, scopes_json, configured, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
                ON CONFLICT (owner_id, platform) DO UPDATE SET
                    client_id = excluded.client_id,
                    redirect_uri = excluded.redirect_uri,
                    credential_ref = excluded.credential_ref,
                    scopes_json = excluded.scopes_json,
                    configured = 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    app_id,
                    owner_id,
                    platform,
                    clean_id,
                    final_redirect,
                    cred_ref,
                    json.dumps(scope_list),
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.oauth_app.configured",
                platform,
                "success",
                {"platform": platform, "redirect_uri": final_redirect},
            )
            connection.commit()

        apps = [a for a in self.list_oauth_apps(owner_id) if a["platform"] == platform]
        return apps[0]

    def start_oauth_connect(
        self,
        owner_id: str,
        *,
        platform: str,
        account_id: str | None = None,
        scopes: list[str] | None = None,
    ) -> dict[str, str]:
        adapter = self._registry.get(platform)
        if adapter.auth_method == "bot_token":
            raise SocialHubConflictError(
                "Connect Telegram bots using the Bot API token endpoint."
            )
        if platform == "gmail" and self._gmail_service is not None:
            gmail_status = self._gmail_service.status()
            if gmail_status.get("configured"):
                return {
                    "authorization_url": self._gmail_service.authorization_url(),
                    "state": "gmail_managed",
                    "platform": "gmail",
                }

        app_cfg = self._get_oauth_app_with_secret(owner_id, platform)
        if app_cfg is None:
            raise SocialHubConflictError(
                f"Configure the {adapter.display_name} OAuth application (Client ID & Client Secret) in Integration Settings first."
            )

        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        redirect_uri = app_cfg["redirect_uri"] or self._default_redirect_uri(platform)
        scope_list = scopes or app_cfg["scopes"] or list(adapter.default_scopes)
        with self._oauth_lock:
            self._prune_oauth_states()
            self._oauth_states[state] = {
                "owner_id": owner_id,
                "platform": platform,
                "account_id": account_id,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "expires_at": time.monotonic() + 600,
            }

        url = adapter.build_authorization_url(
            client_id=app_cfg["client_id"],
            redirect_uri=redirect_uri,
            state=state,
            code_verifier=verifier,
            scopes=scope_list,
        )
        return {"authorization_url": url, "state": state, "platform": platform}

    def cancel_oauth_connect(self, state: str) -> None:
        with self._oauth_lock:
            self._oauth_states.pop(state, None)

    def complete_oauth_callback(
        self,
        platform: str,
        *,
        state: str,
        code: str,
    ) -> dict[str, object]:
        with self._oauth_lock:
            flow = self._oauth_states.pop(state, None)
        if flow is None or flow["expires_at"] <= time.monotonic():
            raise SocialHubConflictError("OAuth authorization state expired or is invalid.")
        if flow["platform"] != platform:
            raise SocialHubConflictError("OAuth callback platform mismatch.")

        owner_id = str(flow["owner_id"])
        adapter = self._registry.get(platform)
        app_cfg = self._get_oauth_app_with_secret(owner_id, platform)
        if app_cfg is None:
            raise SocialHubConflictError(f"{adapter.display_name} OAuth client configuration is missing.")

        try:
            token_bundle = adapter.exchange_code(
                client_id=app_cfg["client_id"],
                client_secret=app_cfg["client_secret"],
                code=code,
                redirect_uri=flow["redirect_uri"],
                code_verifier=flow["verifier"],
            )
            profile = self._fetch_adapter_profile(
                owner_id,
                adapter,
                token_bundle["access_token"],
                account_id=str(flow["account_id"]) if flow.get("account_id") else None,
            )
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

        if profile.get("page_access_token"):
            token_bundle["access_token"] = str(profile.pop("page_access_token"))
        if platform in {"facebook", "instagram"} and hasattr(adapter, "fetch_granted_permissions"):
            live_perms = adapter.fetch_granted_permissions(token_bundle["access_token"])
            if live_perms:
                token_bundle["scopes"] = live_perms

        account = self._upsert_authenticated_account(
            owner_id=owner_id,
            platform=platform,
            account_id=flow.get("account_id"),
            auth_method="oauth2",
            profile=profile,
            token_bundle=token_bundle,
        )
        return account

    def connect_with_access_token(
        self,
        owner_id: str,
        *,
        platform: str,
        access_token: str,
        refresh_token: str = "",
        scopes: list[str] | None = None,
        display_name: str = "",
        external_account_id: str = "",
    ) -> dict[str, object]:
        adapter = self._registry.get(platform)
        if adapter.auth_method == "bot_token":
            return self.connect_telegram_bot(
                owner_id,
                bot_token=access_token,
                default_chat_id=external_account_id,
                display_name=display_name,
            )
        token = access_token.strip()
        if not token:
            raise SocialHubConflictError("Access token cannot be blank.")
        try:
            profile = self._fetch_adapter_profile(
                owner_id,
                adapter,
                token,
                external_id_hint=external_account_id,
            )
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

        effective_token = str(profile.pop("page_access_token", "") or token)
        if display_name.strip():
            profile["display_name"] = display_name.strip()
        if external_account_id.strip():
            profile["external_id"] = external_account_id.strip()

        clean_scopes = [s.strip() for s in (scopes or []) if s and s.strip()]
        if not clean_scopes and platform in {"facebook", "instagram"} and hasattr(adapter, "fetch_granted_permissions"):
            clean_scopes = adapter.fetch_granted_permissions(token) or list(adapter.default_scopes)
        return self._upsert_authenticated_account(
            owner_id=owner_id,
            platform=platform,
            account_id=None,
            auth_method="oauth2_token",
            profile=profile,
            token_bundle={
                "access_token": effective_token,
                "refresh_token": refresh_token.strip(),
                "expires_at": None,
                "scopes": clean_scopes or list(adapter.default_scopes),
            },
        )

    def connect_telegram_bot(
        self,
        owner_id: str,
        *,
        bot_token: str,
        default_chat_id: str = "",
        display_name: str = "",
    ) -> dict[str, object]:
        token = bot_token.strip()
        if not token or ":" not in token:
            raise SocialHubConflictError("Enter a valid Telegram Bot API token from @BotFather.")
        adapter = self._registry.get("telegram")
        try:
            profile = adapter.fetch_profile(token)
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

        if display_name.strip():
            profile["display_name"] = display_name.strip()
        metadata = {
            "external_id": profile.get("external_id", ""),
            "default_chat_id": default_chat_id.strip(),
        }
        account = self._upsert_authenticated_account(
            owner_id=owner_id,
            platform="telegram",
            account_id=None,
            auth_method="bot_token",
            profile=profile,
            token_bundle={
                "access_token": token,
                "refresh_token": "",
                "expires_at": None,
                "scopes": list(adapter.default_scopes),
            },
            metadata=metadata,
            identifier_override=default_chat_id.strip() or profile.get("username") or profile.get("external_id"),
        )
        return account

    def connect_whatsapp_cloud(
        self,
        owner_id: str,
        *,
        access_token: str,
        phone_number_id: str,
        default_recipient: str = "",
        display_name: str = "",
    ) -> dict[str, object]:
        token = access_token.strip()
        phone_id = phone_number_id.strip()
        if not token or not phone_id:
            raise SocialHubConflictError("WhatsApp Cloud API requires both Phone Number ID and Access Token.")
        adapter = self._registry.get("whatsapp")
        try:
            profile = adapter.fetch_profile(token, phone_number_id_hint=phone_id)
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

        if display_name.strip():
            profile["display_name"] = display_name.strip()
        metadata = {
            "external_id": phone_id,
            "phone_number_id": phone_id,
            "default_recipient": default_recipient.strip(),
        }
        return self._upsert_authenticated_account(
            owner_id=owner_id,
            platform="whatsapp",
            account_id=None,
            auth_method="access_token",
            profile=profile,
            token_bundle={
                "access_token": token,
                "refresh_token": "",
                "expires_at": None,
                "scopes": list(adapter.default_scopes),
            },
            metadata=metadata,
            identifier_override=profile.get("username") or phone_id,
        )

    # ------------------------------------------------------------------
    # Telegram Personal Account (Official TDLib — separate from Bot API)
    # ------------------------------------------------------------------

    def get_telegram_personal_config(self, owner_id: str) -> dict[str, Any]:
        return self._tg_personal.get_app_config(owner_id)

    def get_telegram_personal_state(self, owner_id: str) -> dict[str, Any]:
        st = self._tg_personal.get_auth_state(owner_id)
        acct = self._get_personal_telegram_account(owner_id)
        return {**st, "account": acct}

    def save_telegram_personal_config(
        self,
        owner_id: str,
        *,
        api_id: int | str,
        api_hash: str,
    ) -> dict[str, Any]:
        try:
            return self._tg_personal.save_app_config(owner_id, api_id=api_id, api_hash=api_hash)
        except PlatformAdapterError as exc:
            raise SocialHubConflictError(str(exc)) from exc

    def start_telegram_personal_qr(self, owner_id: str) -> dict[str, Any]:
        try:
            res = self._tg_personal.start_qr_login(owner_id)
            if res.get("status") == "authorized" and res.get("profile"):
                acc = self.connect_telegram_personal_session(owner_id, profile=dict(res["profile"]))
                return {**res, "account": acc}
            return res
        except PlatformPermissionError as exc:
            raise SocialHubConflictError(str(exc)) from exc
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

    def poll_telegram_personal_qr(self, owner_id: str, login_id: str = "") -> dict[str, Any]:
        res = self._tg_personal.poll_qr_login(owner_id, login_id)
        if res.get("status") == "authorized" and res.get("profile"):
            acc = self.connect_telegram_personal_session(owner_id, profile=dict(res["profile"]))
            return {"login_id": res.get("login_id") or login_id, "status": "authorized", "account": acc}
        return res

    def start_telegram_personal_phone(self, owner_id: str, phone_number: str) -> dict[str, Any]:
        try:
            res = self._tg_personal.start_phone_login(owner_id, phone_number)
            if res.get("status") == "authorized" and res.get("profile"):
                acc = self.connect_telegram_personal_session(owner_id, profile=dict(res["profile"]))
                return {**res, "account": acc}
            return res
        except PlatformPermissionError as exc:
            raise SocialHubConflictError(str(exc)) from exc
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

    def verify_telegram_personal_phone(
        self,
        owner_id: str,
        *,
        login_id: str = "",
        code: str,
        password: str = "",
    ) -> dict[str, Any]:
        try:
            res = self._tg_personal.verify_phone_login(owner_id, code=code, password=password, login_id=login_id)
        except PlatformPermissionError as exc:
            raise SocialHubConflictError(str(exc)) from exc
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        if res.get("status") == "authorized" and res.get("profile"):
            acc = self.connect_telegram_personal_session(owner_id, profile=dict(res["profile"]))
            return {"login_id": res.get("login_id") or login_id, "status": "authorized", "account": acc}
        return res

    def submit_telegram_personal_2fa(
        self,
        owner_id: str,
        *,
        login_id: str = "",
        password: str,
    ) -> dict[str, Any]:
        try:
            res = self._tg_personal.submit_2fa_password(owner_id, password=password, login_id=login_id)
        except PlatformPermissionError as exc:
            raise SocialHubConflictError(str(exc)) from exc
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        acc = self.connect_telegram_personal_session(owner_id, profile=dict(res.get("profile") or {}))
        return {"login_id": res.get("login_id") or login_id, "status": "authorized", "account": acc}

    def _get_personal_telegram_account(self, owner_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM connected_accounts
                WHERE owner_id = ? AND platform = 'telegram' AND auth_method IN ('tdlib_user', 'mtproto_user')
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (owner_id,),
            ).fetchone()
            if row is None:
                return None
            caps = self._load_capabilities_map(connection, [row["id"]]).get(row["id"])
        return self._serialize_account(row, caps)

    def connect_telegram_personal_session(
        self,
        owner_id: str,
        *,
        profile: dict[str, Any],
        session_string: str = "",
    ) -> dict[str, object]:
        uid = str(profile.get("external_id") or "").strip()
        if not uid:
            raise SocialHubConflictError("Incomplete Telegram Personal Account profile payload.")
        existing = self._get_personal_telegram_account(owner_id)
        existing_id = str(existing["id"]) if existing else None
        return self._upsert_authenticated_account(
            owner_id=owner_id,
            platform="telegram",
            account_id=existing_id,
            auth_method="tdlib_user",
            profile=profile,
            token_bundle={
                "access_token": session_string or "tdlib_dpapi_managed",
                "refresh_token": "",
                "expires_at": None,
                "scopes": ["tdlib_user", "chats.read", "messages.read", "messages.send", "messages.edit"],
            },
            metadata={
                "external_id": uid,
                "connection_kind": "telegram_personal",
                "phone": str(profile.get("phone") or ""),
            },
            identifier_override=f"user:{uid}",
            skip_credential_store=(not session_string),
        )

    def recover_telegram_personal_on_startup(self, owner_id: str) -> dict[str, object] | None:
        existing = self._get_personal_telegram_account(owner_id)
        if existing is None or existing.get("connection_status") in {"disconnected", "error"}:
            return None
        profile = self._tg_personal.recover_session(owner_id)
        if profile is None:
            return None
        return self.connect_telegram_personal_session(owner_id, profile=profile)

    def shutdown_telegram_personal(self) -> None:
        self._tg_personal.shutdown()

    def list_telegram_personal_chats(
        self,
        owner_id: str,
        *,
        chat_type: str | None = None,
        unread_only: bool = False,
        search: str = "",
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        try:
            return self._tg_personal.list_chats(
                owner_id,
                chat_type=chat_type,
                unread_only=unread_only,
                search=search,
                limit=limit,
            )
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

    def get_telegram_personal_history(
        self,
        owner_id: str,
        chat_id_or_title: int | str,
        *,
        limit: int = 30,
    ) -> dict[str, Any]:
        raw = str(chat_id_or_title).strip()
        target_cid: str = raw
        if not raw.lstrip("-").isdigit():
            matches = self.list_telegram_personal_chats(owner_id, search=raw, limit=5)
            if not matches:
                raise LookupError(f"No Telegram Personal chat matching '{raw}' was found.")
            target_cid = str(matches[0]["chat_id"])
        try:
            hist = self._tg_personal.get_chat_history(owner_id, target_cid, limit=limit)
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        acct = self._get_personal_telegram_account(owner_id)
        if acct is not None and hist.get("messages"):
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for m in hist["messages"]:
                    self._upsert_inbox_item(connection, owner_id, str(acct["id"]), "telegram", m)
                connection.commit()
        return hist

    def search_telegram_personal_messages(
        self,
        owner_id: str,
        query: str = "",
        *,
        contact_or_chat: str = "",
        chat_id: int | str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        try:
            results = self._tg_personal.search_messages(
                owner_id,
                query=query,
                chat_id=chat_id,
                contact_or_chat=contact_or_chat,
                limit=limit,
            )
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        acct = self._get_personal_telegram_account(owner_id)
        if acct is not None and results:
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                for m in results:
                    self._upsert_inbox_item(connection, owner_id, str(acct["id"]), "telegram", m)
                connection.commit()
        return results

    def edit_telegram_personal_message(
        self,
        owner_id: str,
        *,
        chat_id: int | str,
        message_id: int | str,
        text: str,
        user_confirmed: bool,
    ) -> dict[str, Any]:
        if not user_confirmed:
            raise SocialHubConflictError("Explicit owner confirmation is required before editing a Telegram message.")
        try:
            res = self._tg_personal.edit_message(owner_id, chat_id=chat_id, message_id=message_id, text=text)
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE social_inbox_items SET body = ?, updated_at = CURRENT_TIMESTAMP WHERE owner_id = ? AND external_id = ?",
                (text, owner_id, f"td:{chat_id}:{message_id}"),
            )
            self._write_audit(connection, owner_id, "telegram.personal.message_edited", f"td:{chat_id}:{message_id}", "success", {})
            connection.commit()
        return res

    def delete_telegram_personal_messages(
        self,
        owner_id: str,
        *,
        chat_id: int | str,
        message_ids: list[int | str],
        revoke: bool = True,
        user_confirmed: bool,
    ) -> dict[str, Any]:
        if not user_confirmed:
            raise SocialHubConflictError("Explicit owner confirmation is required before deleting Telegram messages.")
        try:
            res = self._tg_personal.delete_messages(owner_id, chat_id=chat_id, message_ids=message_ids, revoke=revoke)
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for mid in message_ids:
                connection.execute(
                    "UPDATE social_inbox_items SET is_archived = 1, updated_at = CURRENT_TIMESTAMP WHERE owner_id = ? AND external_id = ?",
                    (owner_id, f"td:{chat_id}:{mid}"),
                )
            self._write_audit(
                connection,
                owner_id,
                "telegram.personal.message_deleted",
                str(chat_id),
                "success",
                {"count": len(message_ids), "revoke": bool(revoke)},
            )
            connection.commit()
        return res

    def _handle_tdlib_new_message(self, owner_id: str, item: dict[str, Any]) -> None:
        acct = self._get_personal_telegram_account(owner_id)
        if acct is None:
            return
        created = None
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            created = self._upsert_inbox_item(connection, owner_id, str(acct["id"]), "telegram", item)
            connection.commit()
        if created is not None and not item.get("is_outgoing"):
            self._notify_for_inbox_item(owner_id, created)

    def verify_account_connection(
        self,
        owner_id: str,
        account_id: str,
    ) -> dict[str, Any]:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("Social account not found.")

        platform = str(row["platform"])
        if row["connection_status"] == "pending_configuration" and row["auth_method"] == "none":
            return {
                "account_id": account_id,
                "platform": platform,
                "verified": False,
                "connection_status": row["connection_status"],
                "auth_status": row["auth_status"],
                "error": "Account has not been authorized yet.",
            }

        if platform == "gmail" and row["auth_method"] == "gmail_bridge":
            if self._gmail_service is None:
                return {
                    "account_id": account_id,
                    "platform": "gmail",
                    "verified": False,
                    "connection_status": "error",
                    "auth_status": "error",
                    "error": "Gmail service is unavailable.",
                }
            gmail_ver = self._gmail_service.verify_connection()
            ok = bool(gmail_ver.get("verified"))
            err = str(gmail_ver.get("error") or "")
            new_conn = "connected" if ok else "expired"
            new_auth = "authenticated" if ok else "expired"
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = ?, auth_status = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (new_conn, new_auth, err[:500], account_id, owner_id),
                )
                caps = self._registry.get("gmail").discover_capabilities(
                    list(gmail_ver.get("scopes") or []),
                    auth_status=new_auth,
                )
                self._store_capabilities(connection, account_id, caps)
                self._write_audit(
                    connection,
                    owner_id,
                    "social.account.verified",
                    account_id,
                    "success" if ok else "failed",
                    {"platform": "gmail", "verified": ok, "error": err[:200]},
                )
                connection.commit()
            return {
                "account_id": account_id,
                "platform": "gmail",
                "verified": ok,
                "connection_status": new_conn,
                "auth_status": new_auth,
                "email": gmail_ver.get("email"),
                "messages_total": gmail_ver.get("messages_total"),
                "error": err,
            }

        adapter = self._adapter_for(platform)
        meta = self._safe_json_dict(row["metadata_json"])
        try:
            access_token = self._ensure_access_token(owner_id, row)
            extra_info: dict[str, Any] = {}
            if platform == "telegram" and row["auth_method"] in ("tdlib_user", "mtproto_user"):
                profile = self._tg_personal.verify_session(owner_id)
            else:
                profile = self._fetch_adapter_profile(
                    owner_id,
                    adapter,
                    access_token,
                    account_id=account_id,
                    external_id_hint=str(
                        meta.get("phone_number_id")
                        or meta.get("external_id")
                        or row["account_identifier"]
                        or ""
                    ),
                )
                if platform == "telegram" and row["auth_method"] == "bot_token" and hasattr(adapter, "inspect_bot_permissions"):
                    extra_info["bot_permissions"] = adapter.inspect_bot_permissions(
                        access_token,
                        str(meta.get("default_chat_id") or ""),
                    )
            granted = self._safe_json_list(row["granted_scopes"])
            caps = adapter.discover_capabilities(granted, auth_status="authenticated")
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = 'connected',
                        auth_status = 'authenticated',
                        display_name = COALESCE(NULLIF(?, ''), display_name),
                        username = COALESCE(NULLIF(?, ''), username),
                        profile_url = COALESCE(NULLIF(?, ''), profile_url),
                        last_error = '',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (
                        profile.get("display_name", ""),
                        profile.get("username", ""),
                        profile.get("profile_url", ""),
                        account_id,
                        owner_id,
                    ),
                )
                self._store_capabilities(connection, account_id, caps)
                self._write_audit(
                    connection,
                    owner_id,
                    "social.account.verified",
                    account_id,
                    "success",
                    {"platform": platform, "verified": True},
                )
                connection.commit()
            res_payload: dict[str, Any] = {
                "account_id": account_id,
                "platform": platform,
                "connection_kind": self._connection_kind(platform, str(row["auth_method"] or "none")),
                "verified": True,
                "connection_status": "connected",
                "auth_status": "authenticated",
                "display_name": profile.get("display_name", row["display_name"]),
                "username": profile.get("username", row["username"]),
                "error": "",
            }
            res_payload.update(extra_info)
            return res_payload
        except (PlatformAuthError, SocialHubConflictError, SocialHubIntegrationError) as exc:
            err = str(exc)
            caps = adapter.discover_capabilities(self._safe_json_list(row["granted_scopes"]), auth_status="expired")
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET connection_status = 'expired',
                        auth_status = 'expired',
                        last_error = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (err[:500], account_id, owner_id),
                )
                self._store_capabilities(connection, account_id, caps)
                self._write_audit(
                    connection,
                    owner_id,
                    "social.account.verified",
                    account_id,
                    "failed",
                    {"platform": platform, "verified": False, "error": err[:200]},
                )
                connection.commit()
            return {
                "account_id": account_id,
                "platform": platform,
                "verified": False,
                "connection_status": "expired",
                "auth_status": "expired",
                "error": err,
            }
        except PlatformAdapterError as exc:
            err = str(exc)
            with self._database.connect() as connection:
                connection.execute(
                    "UPDATE connected_accounts SET last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND owner_id = ?",
                    (err[:500], account_id, owner_id),
                )
            return {
                "account_id": account_id,
                "platform": platform,
                "verified": False,
                "connection_status": row["connection_status"],
                "auth_status": row["auth_status"],
                "error": err,
            }

    def verify_all_connections(self, owner_id: str) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for acc in self.list_accounts(owner_id):
            if acc["auth_method"] == "none" and acc["connection_status"] == "pending_configuration":
                results.append(
                    {
                        "account_id": acc["id"],
                        "platform": acc["platform"],
                        "verified": False,
                        "connection_status": acc["connection_status"],
                        "auth_status": acc["auth_status"],
                        "error": "Account has not been authorized yet.",
                    }
                )
                continue
            results.append(self.verify_account_connection(owner_id, str(acc["id"])))
        return results

    def connect_gmail_from_service(self, owner_id: str) -> dict[str, object]:
        if self._gmail_service is None:
            raise SocialHubConflictError("Gmail service is not available.")
        status = self._gmail_service.status()
        if not status.get("connected") or not status.get("email"):
            raise SocialHubConflictError("Authorize Gmail OAuth first.")
        email = str(status["email"])
        adapter = self._registry.get("gmail")
        return self._upsert_authenticated_account(
            owner_id=owner_id,
            platform="gmail",
            account_id=None,
            auth_method="gmail_bridge",
            profile={
                "external_id": email,
                "display_name": email,
                "username": email,
                "profile_image_url": "",
                "profile_url": "https://mail.google.com/",
                "followers_count": None,
            },
            token_bundle={
                "access_token": "__gmail_service_managed__",
                "refresh_token": "__gmail_service_managed__",
                "expires_at": None,
                "scopes": list(status.get("scopes") or adapter.default_scopes),
            },
            skip_credential_store=True,
        )

    def connect_gmail_account_with_tokens(
        self,
        owner_id: str,
        *,
        email: str,
        token_bundle: dict[str, Any],
    ) -> dict[str, object]:
        """Connect or update one specific Gmail address with its own encrypted OAuth tokens (supports many Gmail accounts)."""
        clean_email = email.strip()
        if not clean_email or "@" not in clean_email:
            raise SocialHubConflictError("Valid Gmail address is required.")
        adapter = self._registry.get("gmail")
        return self._upsert_authenticated_account(
            owner_id=owner_id,
            platform="gmail",
            account_id=None,
            auth_method="oauth2",
            profile={
                "external_id": clean_email,
                "display_name": clean_email,
                "username": clean_email,
                "profile_image_url": "",
                "profile_url": "https://mail.google.com/",
                "followers_count": None,
            },
            token_bundle={
                "access_token": str(token_bundle.get("access_token") or ""),
                "refresh_token": str(token_bundle.get("refresh_token") or ""),
                "expires_at": token_bundle.get("expires_at"),
                "scopes": list(token_bundle.get("scopes") or adapter.default_scopes),
            },
            identifier_override=clean_email,
        )

    def disconnect_account(self, owner_id: str, account_id: str) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            platform = row["platform"]
            cred_ref = row["credential_ref"]

        if platform == "telegram" and row["auth_method"] in ("tdlib_user", "mtproto_user"):
            self._tg_personal.logout(owner_id)
        if cred_ref:
            tokens = self._read_secret_json(cred_ref)
            if tokens and not (platform == "telegram" and row["auth_method"] in ("tdlib_user", "mtproto_user")):
                app_cfg = self._get_oauth_app_with_secret(owner_id, platform)
                adapter = self._registry.get(platform)
                adapter.revoke_token(
                    token=str(tokens.get("access_token") or ""),
                    client_id=(app_cfg or {}).get("client_id", ""),
                    client_secret=(app_cfg or {}).get("client_secret", ""),
                )
            self._delete_secret(cred_ref)
        if platform == "gmail" and self._gmail_service is not None:
            try:
                self._gmail_service.disconnect()
            except Exception:
                pass

        adapter = self._registry.get(platform)
        caps = adapter.discover_capabilities([], auth_status="unauthenticated")
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE connected_accounts
                SET connection_status = 'disconnected',
                    auth_status = 'revoked',
                    credential_ref = NULL,
                    token_expires_at = NULL,
                    has_refresh_token = 0,
                    granted_scopes = '[]',
                    last_error = '',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (account_id, owner_id),
            )
            self._store_capabilities(connection, account_id, caps)
            self._write_audit(
                connection,
                owner_id,
                "social.account.disconnected",
                account_id,
                "success",
                {"platform": platform},
            )
            connection.commit()
        return self.get_account(owner_id, account_id)

    # ------------------------------------------------------------------
    # Account CRUD (preserves existing local-reference contract)
    # ------------------------------------------------------------------

    def list_accounts(self, owner_id: str) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM connected_accounts
                WHERE owner_id = ?
                ORDER BY platform, account_identifier
                """,
                (owner_id,),
            ).fetchall()
            caps_map = self._load_capabilities_map(connection, [r["id"] for r in rows])
        return [self._serialize_account(row, caps_map.get(row["id"])) for row in rows]

    def create_account(
        self,
        owner_id: str,
        *,
        platform: str,
        account_identifier: str,
        display_name: str,
    ) -> dict[str, object]:
        adapter = self._registry.get(platform)
        account_id = str(uuid4())
        caps = adapter.discover_capabilities([], auth_status="unauthenticated")
        try:
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO connected_accounts
                        (id, owner_id, platform, account_identifier, display_name,
                         username, granted_scopes, connection_status, auth_status,
                         auth_method, api_limitations)
                    VALUES (?, ?, ?, ?, ?, ?, '[]', 'pending_configuration',
                            'unauthenticated', 'none', ?)
                    """,
                    (
                        account_id,
                        owner_id,
                        platform,
                        account_identifier,
                        display_name,
                        account_identifier,
                        json.dumps(list(adapter.api_limitations)),
                    ),
                )
                self._store_capabilities(connection, account_id, caps)
                self._write_audit(
                    connection,
                    owner_id,
                    "social.account_reference.created",
                    account_id,
                    "success",
                    {"platform": platform},
                )
                connection.commit()
        except sqlite3.IntegrityError as exc:
            raise SocialHubConflictError(
                "An account reference with this platform and identifier already exists."
            ) from exc
        account = self.get_account(owner_id, account_id)
        if account is None:
            raise RuntimeError("The account reference could not be read back.")
        return account

    def get_account(
        self,
        owner_id: str,
        account_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            caps_map = self._load_capabilities_map(connection, [account_id])
        return self._serialize_account(row, caps_map.get(account_id))

    def delete_account(self, owner_id: str, account_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT platform, credential_ref FROM connected_accounts
                WHERE id = ? AND owner_id = ?
                """,
                (account_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            cred_ref = row["credential_ref"]
            self._write_audit(
                connection,
                owner_id,
                "social.account_reference.deleted",
                account_id,
                "success",
                {"platform": row["platform"]},
            )
            cursor = connection.execute(
                "DELETE FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            )
            connection.commit()
        if cred_ref:
            self._delete_secret(cred_ref)
        return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # Token management & Synchronization
    # ------------------------------------------------------------------

    def _ensure_access_token(self, owner_id: str, account_row: sqlite3.Row) -> str:
        if account_row["connection_status"] != "connected" or account_row["auth_status"] != "authenticated":
            raise SocialHubConflictError(
                f"Account '{account_row['display_name'] or account_row['account_identifier']}' is not connected ({account_row['connection_status']})."
            )
        platform = account_row["platform"]
        if platform == "gmail" and account_row["auth_method"] == "gmail_bridge":
            return "__gmail_service_managed__"
        if platform == "telegram" and account_row["auth_method"] in ("tdlib_user", "mtproto_user"):
            return "__tdlib_dpapi_managed__"
        cred_ref = account_row["credential_ref"]
        if not cred_ref:
            raise SocialHubConflictError("Account credentials are missing. Reconnect the account.")
        tokens = self._read_secret_json(cred_ref)
        if not tokens or not tokens.get("access_token"):
            raise SocialHubConflictError("Stored access token is missing. Reconnect the account.")

        expires_at_raw = account_row["token_expires_at"] or tokens.get("expires_at")
        needs_refresh = False
        if expires_at_raw:
            try:
                exp_dt = datetime.fromisoformat(str(expires_at_raw))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if exp_dt <= datetime.now(timezone.utc) + timedelta(seconds=60):
                    needs_refresh = True
            except ValueError:
                pass

        if not needs_refresh:
            return str(tokens["access_token"])

        refresh_token = str(tokens.get("refresh_token") or "")
        if not refresh_token:
            self._mark_account_error(owner_id, account_row["id"], "Access token expired and no refresh token is stored.", auth_status="expired")
            raise SocialHubIntegrationError("Access token expired. Reconnect the account.")

        app_cfg = self._get_oauth_app_with_secret(owner_id, platform)
        if app_cfg is None and platform == "gmail" and self._gmail_service is not None:
            gmail_client = self._gmail_service._read_json("gmail.oauth_client")
            if gmail_client and gmail_client.get("client_id") and gmail_client.get("client_secret"):
                app_cfg = {
                    "client_id": str(gmail_client["client_id"]),
                    "client_secret": str(gmail_client["client_secret"]),
                }
        if app_cfg is None:
            raise SocialHubIntegrationError("OAuth client credentials missing for token refresh.")

        adapter = self._adapter_for(platform)
        try:
            refreshed = adapter.refresh_access_token(
                client_id=app_cfg["client_id"],
                client_secret=app_cfg["client_secret"],
                refresh_token=refresh_token,
            )
        except PlatformAdapterError as exc:
            self._mark_account_error(owner_id, account_row["id"], str(exc), auth_status="expired")
            raise SocialHubIntegrationError(str(exc)) from exc

        new_bundle = {
            "access_token": refreshed["access_token"],
            "refresh_token": refreshed.get("refresh_token") or refresh_token,
            "expires_at": refreshed.get("expires_at"),
            "scopes": refreshed.get("scopes") or tokens.get("scopes") or [],
        }
        self._store_secret_json(cred_ref, new_bundle)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE connected_accounts
                SET token_expires_at = ?,
                    has_refresh_token = ?,
                    auth_status = 'authenticated',
                    last_error = '',
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (
                    new_bundle["expires_at"],
                    1 if new_bundle["refresh_token"] else 0,
                    account_row["id"],
                    owner_id,
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.account.token_refreshed",
                account_row["id"],
                "success",
                {"platform": platform},
            )
            connection.commit()
        return str(new_bundle["access_token"])

    def sync_account(self, owner_id: str, account_id: str) -> dict[str, object]:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (account_id, owner_id),
            ).fetchone()
        if row is None:
            raise LookupError("Social account not found.")

        platform = row["platform"]
        sync_id = str(uuid4())
        started_at = datetime.now(timezone.utc).isoformat()
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_sync_runs (id, owner_id, account_id, sync_type, status, started_at)
                VALUES (?, ?, ?, 'full', 'running', ?)
                """,
                (sync_id, owner_id, account_id, started_at),
            )
            connection.commit()

        try:
            access_token = self._ensure_access_token(owner_id, row)
            if platform == "gmail" and row["auth_method"] == "gmail_bridge":
                return self._sync_gmail_account(owner_id, row, sync_id)

            adapter = self._adapter_for(platform)
            account_dict = self._serialize_account(row)
            account_dict["metadata"] = self._safe_json_dict(row["metadata_json"])
            sync_warnings: list[str] = []

            if platform == "telegram" and row["auth_method"] in ("tdlib_user", "mtproto_user"):
                profile, inbox_items = self._tg_personal.sync_dialogs_and_messages(owner_id)
                posts = []
                analytics = None
            else:
                profile = self._fetch_adapter_profile(
                    owner_id,
                    adapter,
                    access_token,
                    account_id=account_id,
                    external_id_hint=str(
                        account_dict["metadata"].get("external_id")
                        or account_dict.get("account_identifier")
                        or ""
                    ),
                )
                posts = self._try_adapter_call(lambda: adapter.sync_posts(access_token, account_dict), default=[], warnings=sync_warnings, label="sync_posts")
                inbox_items = self._try_adapter_call(lambda: adapter.sync_inbox(access_token, account_dict), default=[], warnings=sync_warnings, label="sync_inbox")
                analytics = self._try_adapter_call(
                    lambda: adapter.fetch_analytics(access_token, {**account_dict, "followers_count": profile.get("followers_count")}),
                    default=None,
                    warnings=sync_warnings,
                    label="fetch_analytics",
                )

            items_fetched = len(posts) + len(inbox_items)
            items_new = 0
            new_inbox_records: list[dict[str, Any]] = []

            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                followers = profile.get("followers_count")
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET display_name = COALESCE(NULLIF(?, ''), display_name),
                        username = COALESCE(NULLIF(?, ''), username),
                        profile_image_url = COALESCE(NULLIF(?, ''), profile_image_url),
                        profile_url = COALESCE(NULLIF(?, ''), profile_url),
                        followers_count = COALESCE(?, followers_count),
                        last_synced_at = ?,
                        last_error = '',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (
                        profile.get("display_name", ""),
                        profile.get("username", ""),
                        profile.get("profile_image_url", ""),
                        profile.get("profile_url", ""),
                        followers,
                        datetime.now(timezone.utc).isoformat(),
                        account_id,
                        owner_id,
                    ),
                )

                for post in posts:
                    pid = self._upsert_synced_post(connection, owner_id, account_id, platform, post)
                    if post.get("metrics"):
                        self._record_post_metrics(connection, owner_id, account_id, pid, platform, post["metrics"])

                for raw_item in inbox_items:
                    created_item = self._upsert_inbox_item(connection, owner_id, account_id, platform, raw_item)
                    if created_item is not None:
                        items_new += 1
                        new_inbox_records.append(created_item)

                if analytics is not None:
                    self._upsert_analytics_snapshot(connection, owner_id, account_id, platform, analytics)

                completed_at = datetime.now(timezone.utc).isoformat()
                warning_msg = "; ".join(sync_warnings)[:500]
                connection.execute(
                    """
                    UPDATE social_sync_runs
                    SET status = 'succeeded', items_fetched = ?, items_new = ?, error_message = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (items_fetched, items_new, warning_msg, completed_at, sync_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    "social.account.synced",
                    account_id,
                    "success",
                    {"platform": platform, "items_fetched": items_fetched, "items_new": items_new, "warnings": sync_warnings},
                )
                connection.commit()

            for item in new_inbox_records:
                self._notify_for_inbox_item(owner_id, item)

            return {
                "sync_id": sync_id,
                "account_id": account_id,
                "platform": platform,
                "status": "succeeded",
                "items_fetched": items_fetched,
                "items_new": items_new,
                "rate_limit_reset_at": None,
                "error_message": warning_msg,
                "warnings": sync_warnings,
            }

        except PlatformRateLimitError as exc:
            reset_at = (datetime.now(timezone.utc) + timedelta(seconds=exc.retry_after_seconds)).isoformat()
            self._finish_sync_error(owner_id, account_id, sync_id, "rate_limited", str(exc), rate_limit_reset_at=reset_at)
            return {
                "sync_id": sync_id,
                "account_id": account_id,
                "platform": platform,
                "status": "rate_limited",
                "items_fetched": 0,
                "items_new": 0,
                "rate_limit_reset_at": reset_at,
                "error_message": str(exc),
            }
        except (PlatformAdapterError, SocialHubIntegrationError, SocialHubConflictError) as exc:
            self._finish_sync_error(owner_id, account_id, sync_id, "failed", str(exc))
            raise

    def sync_all_accounts(self, owner_id: str) -> list[dict[str, object]]:
        accounts = self.list_accounts(owner_id)
        results: list[dict[str, object]] = []
        for acc in accounts:
            if acc["connection_status"] != "connected":
                results.append(
                    {
                        "account_id": acc["id"],
                        "platform": acc["platform"],
                        "status": "skipped",
                        "error_message": f"Account status is {acc['connection_status']}.",
                    }
                )
                continue
            try:
                results.append(self.sync_account(owner_id, str(acc["id"])))
            except Exception as exc:
                results.append(
                    {
                        "account_id": acc["id"],
                        "platform": acc["platform"],
                        "status": "failed",
                        "error_message": str(exc),
                    }
                )
        return results

    # ------------------------------------------------------------------
    # Unified Dashboard & Chronological Activity Feed
    # ------------------------------------------------------------------

    def get_dashboard_overview(self, owner_id: str) -> dict[str, object]:
        accounts = self.list_accounts(owner_id)
        connected = [a for a in accounts if a["connection_status"] == "connected"]
        followers = [a["followers_count"] for a in accounts if a.get("followers_count") is not None]
        total_audience = sum(followers) if followers else None

        with self._database.connect() as connection:
            unread_messages = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_inbox_items
                WHERE owner_id = ? AND is_archived = 0 AND is_read = 0
                  AND item_type IN ('direct_message', 'email')
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            pending_comments = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_inbox_items
                WHERE owner_id = ? AND is_archived = 0 AND is_answered = 0
                  AND item_type IN ('comment', 'reply', 'mention')
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            scheduled_posts = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_scheduled_posts
                WHERE owner_id = ? AND status IN ('awaiting_approval', 'scheduled', 'publishing')
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            failed_publishes = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_scheduled_posts
                WHERE owner_id = ? AND status = 'failed'
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            total_unread_inbox = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_inbox_items
                WHERE owner_id = ? AND is_archived = 0 AND is_read = 0
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            pending_responses = connection.execute(
                """
                SELECT COUNT(*) AS cnt FROM social_response_drafts
                WHERE owner_id = ? AND status IN ('draft', 'pending_approval', 'approved')
                """,
                (owner_id,),
            ).fetchone()["cnt"]
            snap_row = connection.execute(
                """
                SELECT COALESCE(SUM(followers_delta), 0) AS growth,
                       COALESCE(SUM(likes), 0) AS likes,
                       COALESCE(SUM(comments_count), 0) AS comments,
                       COALESCE(SUM(shares), 0) AS shares,
                       COALESCE(SUM(impressions), 0) AS impressions,
                       COUNT(*) AS snap_count
                FROM social_analytics_snapshots
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()

        return {
            "total_accounts": len(accounts),
            "connected_accounts": len(connected),
            "total_audience_aggregate": total_audience,
            "total_audience_note": "Simple aggregate of follower/subscriber counts across accounts; does not represent unique people.",
            "new_followers": snap_row["growth"] if snap_row["snap_count"] else None,
            "engagement_stats": {
                "likes": snap_row["likes"] if snap_row["snap_count"] else None,
                "comments": snap_row["comments"] if snap_row["snap_count"] else None,
                "shares": snap_row["shares"] if snap_row["snap_count"] else None,
                "impressions": snap_row["impressions"] if snap_row["snap_count"] else None,
            },
            "pending_comments": pending_comments,
            "unread_messages": unread_messages,
            "total_unread_inbox": total_unread_inbox,
            "pending_responses": pending_responses,
            "scheduled_posts": scheduled_posts,
            "failed_publishing": failed_publishes,
            "accounts": [
                {
                    "id": a["id"],
                    "platform": a["platform"],
                    "display_name": a["display_name"],
                    "username": a["username"],
                    "connection_status": a["connection_status"],
                    "followers_count": a["followers_count"],
                    "last_synced_at": a["last_synced_at"],
                }
                for a in accounts
            ],
        }

    def get_activity_feed(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
        account_id: str | None = None,
        activity_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        is_read: bool | None = None,
        priority: str | None = None,
        requires_response: bool | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []

        if activity_type in (None, "", "comment", "reply", "direct_message", "mention", "notification", "email", "inbox"):
            inbox = self.list_inbox(
                owner_id,
                platform=platform,
                account_id=account_id,
                item_type=None if activity_type in (None, "", "inbox") else activity_type,
                unread=True if is_read is False else None,
                priority=priority,
                requires_response=requires_response,
                date_from=date_from,
                date_to=date_to,
                include_archived=True,
                limit=limit,
            )
            for row in inbox:
                if is_read is True and not row["is_read"]:
                    continue
                items.append(
                    {
                        "id": f"inbox:{row['id']}",
                        "source_id": row["id"],
                        "activity_type": row["item_type"],
                        "platform": row["platform"],
                        "account_id": row["account_id"],
                        "title": f"{row['sender_name']} ({row['item_type'].replace('_', ' ')})",
                        "summary": row["body"],
                        "timestamp": row["received_at"],
                        "is_read": row["is_read"],
                        "priority": row["priority"],
                        "requires_response": row["requires_response"],
                        "status": "answered" if row["is_answered"] else "open",
                        "original_url": row.get("original_url") or "",
                        "html_body": row.get("html_body") or "",
                        "links": row.get("links") or [],
                        "subject": row.get("related_post_excerpt") or "",
                    }
                )

        if activity_type in (None, "", "post", "publish"):
            with self._database.connect() as connection:
                sql = """
                    SELECT p.id, p.account_id, p.platform, p.title, p.content, p.status,
                           COALESCE(p.published_at, p.created_at) AS ts
                    FROM social_posts AS p
                    WHERE p.owner_id = ?
                """
                params: list[Any] = [owner_id]
                if platform:
                    sql += " AND p.platform = ?"
                    params.append(platform)
                if account_id:
                    sql += " AND p.account_id = ?"
                    params.append(account_id)
                if date_from:
                    sql += " AND COALESCE(p.published_at, p.created_at) >= ?"
                    params.append(date_from)
                if date_to:
                    sql += " AND COALESCE(p.published_at, p.created_at) <= ?"
                    params.append(date_to)
                sql += " ORDER BY ts DESC LIMIT ?"
                params.append(limit)
                for p in connection.execute(sql, params).fetchall():
                    if is_read is False or requires_response is True:
                        continue
                    items.append(
                        {
                            "id": f"post:{p['id']}",
                            "source_id": p["id"],
                            "activity_type": "post",
                            "platform": p["platform"],
                            "account_id": p["account_id"],
                            "title": p["title"] or "Published post",
                            "summary": p["content"][:220],
                            "timestamp": p["ts"],
                            "is_read": True,
                            "priority": "normal",
                            "requires_response": False,
                            "status": p["status"],
                        }
                    )

        items.sort(key=lambda x: str(x["timestamp"]), reverse=True)
        return items[:limit]

    # ------------------------------------------------------------------
    # Unified Inbox & AI Response Assistant
    # ------------------------------------------------------------------

    def list_inbox(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
        account_id: str | None = None,
        item_type: str | None = None,
        filter_tag: str | None = None,
        unread: bool | None = None,
        unanswered: bool | None = None,
        priority: str | None = None,
        requires_response: bool | None = None,
        search: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_archived: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT i.*, a.display_name AS account_name, a.username AS account_username
            FROM social_inbox_items AS i
            JOIN connected_accounts AS a ON a.id = i.account_id
            WHERE i.owner_id = ?
        """
        params: list[Any] = [owner_id]

        if filter_tag == "archived":
            sql += " AND i.is_archived = 1"
        elif not include_archived:
            sql += " AND i.is_archived = 0"

        if platform:
            sql += " AND i.platform = ?"
            params.append(platform)
        if account_id:
            sql += " AND i.account_id = ?"
            params.append(account_id)
        if item_type:
            sql += " AND i.item_type = ?"
            params.append(item_type)
        if unread is True or filter_tag == "unread":
            sql += " AND i.is_read = 0"
        if unanswered is True or filter_tag == "unanswered":
            sql += " AND i.is_answered = 0"
        if priority:
            sql += " AND i.priority = ?"
            params.append(priority)
        if requires_response is True:
            sql += " AND i.requires_response = 1"
        if date_from:
            sql += " AND i.received_at >= ?"
            params.append(date_from)
        if date_to:
            sql += " AND i.received_at <= ?"
            params.append(date_to)

        if filter_tag == "comments":
            sql += " AND i.item_type IN ('comment', 'reply')"
        elif filter_tag == "direct_messages":
            sql += " AND i.item_type IN ('direct_message', 'email')"
        elif filter_tag == "mentions":
            sql += " AND i.item_type = 'mention'"
        elif filter_tag == "positive":
            sql += " AND i.sentiment = 'positive'"
        elif filter_tag == "negative":
            sql += " AND i.sentiment IN ('negative', 'harmful')"
        elif filter_tag == "opportunities":
            sql += " AND i.is_opportunity = 1"
        elif filter_tag == "urgent":
            sql += " AND (i.priority = 'urgent' OR i.risk_category != '')"
        elif filter_tag == "questions":
            sql += " AND i.is_question = 1"
        elif filter_tag == "saved":
            sql += " AND i.is_saved = 1"
        elif filter_tag == "flagged":
            sql += " AND i.is_flagged = 1"

        if search and search.strip():
            escaped = self._escape_like(search.strip())
            sql += " AND (i.body LIKE ? ESCAPE '\\' OR i.sender_name LIKE ? ESCAPE '\\' OR i.topic LIKE ? ESCAPE '\\')"
            like_val = f"%{escaped}%"
            params.extend([like_val, like_val, like_val])

        sql += " ORDER BY i.received_at DESC, i.created_at DESC LIMIT ?"
        params.append(limit)

        with self._database.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
            item_ids = [r["id"] for r in rows]
            drafts_by_item = self._load_latest_response_drafts(connection, owner_id, item_ids)

        return [
            self._serialize_inbox_item(row, drafts_by_item.get(row["id"]))
            for row in rows
        ]

    def get_inbox_item(self, owner_id: str, item_id: str) -> dict[str, Any] | None:
        row: sqlite3.Row | None = None
        history: list[dict[str, Any]] = []
        drafts: list[dict[str, Any]] = []
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT i.*, a.display_name AS account_name, a.username AS account_username
                FROM social_inbox_items AS i
                JOIN connected_accounts AS a ON a.id = i.account_id
                WHERE i.id = ? AND i.owner_id = ?
                """,
                (item_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            if (
                row["platform"] == "gmail"
                and row["external_id"]
                and (not row["original_url"] or "html_body" not in self._safe_json_dict(row["analysis_json"]))
            ):
                try:
                    detail: dict[str, Any] | None = None
                    with self._database.connect() as acc_conn:
                        acc_row = acc_conn.execute(
                            "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                            (row["account_id"], owner_id),
                        ).fetchone()
                    if acc_row is not None and acc_row["auth_method"] == "oauth2":
                        tok = self._ensure_access_token(owner_id, acc_row)
                        gmail_adapter = self._adapter_for("gmail")
                        if hasattr(gmail_adapter, "get_message_detail"):
                            detail = gmail_adapter.get_message_detail(tok, str(row["external_id"]))
                    elif self._gmail_service is not None:
                        detail = self._gmail_service.get_message(str(row["external_id"]))
                    if detail is None:
                        raise RuntimeError("No Gmail hydration source.")
                    analysis = self._safe_json_dict(row["analysis_json"])
                    analysis.update(
                        {
                            "thread_id": detail.get("thread_id") or analysis.get("thread_id") or "",
                            "rfc_message_id": detail.get("rfc_message_id") or analysis.get("rfc_message_id") or "",
                            "subject": detail.get("subject") or analysis.get("subject") or "",
                            "to": detail.get("to") or analysis.get("to") or "",
                            "html_body": detail.get("html_body") or "",
                            "links": detail.get("links") or [],
                        }
                    )
                    orig_url = str(detail.get("original_url") or row["original_url"] or f"https://mail.google.com/mail/u/0/#inbox/{row['external_id']}")
                    recv = str(detail.get("internal_date_iso") or row["received_at"])
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        """
                        UPDATE social_inbox_items
                        SET original_url = ?, received_at = ?, analysis_json = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND owner_id = ?
                        """,
                        (orig_url, recv, json.dumps(analysis), item_id, owner_id),
                    )
                    connection.commit()
                    row = connection.execute(
                        """
                        SELECT i.*, a.display_name AS account_name, a.username AS account_username
                        FROM social_inbox_items AS i
                        JOIN connected_accounts AS a ON a.id = i.account_id
                        WHERE i.id = ? AND i.owner_id = ?
                        """,
                        (item_id, owner_id),
                    ).fetchone()
                    assert row is not None
                except Exception:
                    pass
            history = self._load_conversation_history(
                connection,
                owner_id,
                row["account_id"],
                row["conversation_id"],
            )
            drafts = [
                self._serialize_response_draft(d)
                for d in connection.execute(
                    """
                    SELECT * FROM social_response_drafts
                    WHERE inbox_item_id = ? AND owner_id = ?
                    ORDER BY updated_at DESC
                    """,
                    (item_id, owner_id),
                ).fetchall()
            ]
        serialized = self._serialize_inbox_item(row, drafts[0] if drafts else None)
        serialized["conversation_history"] = history
        serialized["response_drafts"] = drafts
        return serialized

    def get_gmail_thread(self, owner_id: str, item_id: str) -> dict[str, Any] | None:
        item = self.get_inbox_item(owner_id, item_id)
        if item is None:
            return None
        if item.get("platform") != "gmail":
            raise SocialHubConflictError("Thread view via Gmail API is only supported for Gmail items.")
        analysis = item.get("analysis") if isinstance(item.get("analysis"), dict) else {}
        thread_id = str(analysis.get("thread_id") or "").strip()
        if not thread_id:
            conv_ext = str(item.get("conversation_external_id") or "")
            if conv_ext.startswith("gmail:"):
                thread_id = conv_ext.split("gmail:", 1)[1].strip()
        if not thread_id:
            thread_id = str(item.get("external_id") or "").strip()
        with self._database.connect() as connection:
            acc_row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (item["account_id"], owner_id),
            ).fetchone()
        if acc_row is None:
            raise SocialHubConflictError("Connected Gmail account not found.")
        try:
            if acc_row["auth_method"] == "oauth2":
                tok = self._ensure_access_token(owner_id, acc_row)
                gmail_adapter = self._adapter_for("gmail")
                return gmail_adapter.get_thread(tok, thread_id)
            if self._gmail_service is not None:
                return self._gmail_service.get_thread(thread_id)
        except Exception as exc:  # noqa: BLE001
            raise SocialHubIntegrationError(str(exc)) from exc
        raise SocialHubConflictError("Gmail service is unavailable.")

    def update_inbox_item(
        self,
        owner_id: str,
        item_id: str,
        updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        allowed = {"is_read", "is_answered", "is_saved", "is_archived", "is_flagged", "priority"}
        filtered = {k: v for k, v in updates.items() if k in allowed and v is not None}
        if not filtered:
            raise SocialHubConflictError("Provide at least one valid inbox item update.")
        set_clauses = []
        values: list[Any] = []
        for k, v in filtered.items():
            set_clauses.append(f"{k} = ?")
            values.append(int(v) if isinstance(v, bool) else v)
        remote_read_sync: dict[str, Any] | None = None
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                """
                SELECT i.platform, i.external_id, i.account_id, a.auth_method, a.connection_status
                FROM social_inbox_items AS i
                JOIN connected_accounts AS a ON a.id = i.account_id
                WHERE i.id = ? AND i.owner_id = ?
                """,
                (item_id, owner_id),
            ).fetchone()
            if existing is None:
                connection.rollback()
                return None
            connection.execute(
                f"""
                UPDATE social_inbox_items
                SET {', '.join(set_clauses)}, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                [*values, item_id, owner_id],
            )
            self._write_audit(
                connection,
                owner_id,
                "social.inbox_item.updated",
                item_id,
                "success",
                {"changed_fields": sorted(filtered)},
            )
            connection.commit()

        if (
            "is_read" in filtered
            and existing["platform"] == "gmail"
            and existing["connection_status"] == "connected"
            and existing["external_id"]
        ):
            target_read = bool(filtered["is_read"])
            try:
                if existing["auth_method"] == "oauth2":
                    with self._database.connect() as connection:
                        acc_row = connection.execute(
                            "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                            (existing["account_id"], owner_id),
                        ).fetchone()
                    if acc_row is not None:
                        tok = self._ensure_access_token(owner_id, acc_row)
                        remote_read_sync = self._adapter_for("gmail").set_message_read_status(
                            tok,
                            str(existing["external_id"]),
                            is_read=target_read,
                        )
                elif self._gmail_service is not None:
                    remote_read_sync = self._gmail_service.set_message_read_status(
                        str(existing["external_id"]),
                        is_read=target_read,
                    )
            except Exception as exc:  # noqa: BLE001
                remote_read_sync = {"synced": False, "reason": str(exc)[:200]}

        updated = self.get_inbox_item(owner_id, item_id)
        if updated is not None and remote_read_sync is not None:
            updated["remote_read_sync"] = remote_read_sync
        return updated

    def react_to_inbox_item(
        self,
        owner_id: str,
        item_id: str,
        *,
        reaction: str = "like",
    ) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT i.*, a.connection_status, a.auth_status, a.auth_method,
                       a.credential_ref, a.token_expires_at, a.account_identifier,
                       a.display_name, a.metadata_json, a.id AS acc_id
                FROM social_inbox_items AS i
                JOIN connected_accounts AS a ON a.id = i.account_id
                WHERE i.id = ? AND i.owner_id = ?
                """,
                (item_id, owner_id),
            ).fetchone()
        if row is None:
            return None

        adapter = self._registry.get(row["platform"])
        with self._database.connect() as connection:
            acc_row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (row["account_id"], owner_id),
            ).fetchone()
        assert acc_row is not None
        access_token = self._ensure_access_token(owner_id, acc_row)
        acc_dict = self._serialize_account(acc_row)
        acc_dict["metadata"] = self._safe_json_dict(acc_row["metadata_json"])
        try:
            adapter.react_to_item(
                access_token,
                acc_dict,
                inbox_item=dict(row),
                reaction=reaction,
            )
        except PlatformAdapterError as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE social_inbox_items SET is_liked = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND owner_id = ?",
                (item_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.inbox_item.reacted",
                item_id,
                "success",
                {"platform": row["platform"], "reaction": reaction},
            )
            connection.commit()
        return self.get_inbox_item(owner_id, item_id)

    def analyze_inbox_item(self, owner_id: str, item_id: str) -> dict[str, Any] | None:
        item = self.get_inbox_item(owner_id, item_id)
        if item is None:
            return None
        analysis = self._intelligence.analyze_interaction(item)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE social_inbox_items
                SET sentiment = ?, intent = ?, topic = ?,
                    requires_response = ?, is_question = ?, is_opportunity = ?,
                    requires_technical = ?, is_spam = ?, priority = ?,
                    risk_category = ?, analysis_json = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (
                    analysis["sentiment"],
                    analysis["intent"],
                    analysis["topic"],
                    int(analysis["requires_response"]),
                    int(analysis["is_question"]),
                    int(analysis["is_opportunity"]),
                    int(analysis["requires_technical"]),
                    int(analysis["is_spam"]),
                    analysis["priority"],
                    analysis["risk_category"],
                    json.dumps(analysis),
                    item_id,
                    owner_id,
                ),
            )
            connection.commit()
        return self.get_inbox_item(owner_id, item_id)

    def create_response_draft(
        self,
        owner_id: str,
        inbox_item_id: str,
        *,
        style: str = "professional",
        reply_mode: str = "public",
        custom_text: str | None = None,
    ) -> dict[str, Any]:
        if style not in RESPONSE_STYLES:
            raise SocialHubConflictError(f"Unsupported response style '{style}'.")
        if reply_mode not in {"public", "private"}:
            raise SocialHubConflictError("Reply mode must be 'public' or 'private'.")
        item = self.get_inbox_item(owner_id, inbox_item_id)
        if item is None:
            raise LookupError("Inbox item not found.")

        if custom_text is not None and custom_text.strip():
            suggested = custom_text.strip()
            context_summary = "Manual response draft created by owner."
        else:
            generated = self._intelligence.generate_response(
                owner_id,
                inbox_item=item,
                conversation_history=item.get("conversation_history"),
                style=style,
            )
            suggested = generated["suggested_content"]
            context_summary = generated["context_summary"]

        draft_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_response_drafts
                    (id, owner_id, inbox_item_id, account_id, platform, reply_mode,
                     style, suggested_content, edited_content, status, context_summary)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?)
                """,
                (
                    draft_id,
                    owner_id,
                    inbox_item_id,
                    item["account_id"],
                    item["platform"],
                    reply_mode,
                    style,
                    suggested,
                    suggested,
                    context_summary,
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.response_draft.created",
                draft_id,
                "success",
                {"platform": item["platform"], "style": style, "reply_mode": reply_mode},
            )
            connection.commit()
        res = self.get_response_draft(owner_id, draft_id)
        assert res is not None
        return res

    def get_response_draft(self, owner_id: str, response_id: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM social_response_drafts WHERE id = ? AND owner_id = ?",
                (response_id, owner_id),
            ).fetchone()
        return None if row is None else self._serialize_response_draft(row)

    def update_response_draft(
        self,
        owner_id: str,
        response_id: str,
        *,
        edited_content: str | None = None,
        style: str | None = None,
        reply_mode: str | None = None,
    ) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM social_response_drafts WHERE id = ? AND owner_id = ?",
                (response_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] == "sent":
                raise SocialHubConflictError("Cannot edit a response that has already been sent.")
            if row["approval_id"]:
                connection.execute(
                    """
                    UPDATE approvals
                    SET state = 'invalidated', decided_at = ?
                    WHERE id = ? AND owner_id = ? AND state IN ('pending', 'approved')
                    """,
                    (self._format_datetime(datetime.now(timezone.utc)), row["approval_id"], owner_id),
                )
            new_content = edited_content.strip() if edited_content is not None else row["edited_content"]
            if not new_content:
                raise SocialHubConflictError("Response content cannot be blank.")
            new_style = style or row["style"]
            new_mode = reply_mode or row["reply_mode"]
            connection.execute(
                """
                UPDATE social_response_drafts
                SET edited_content = ?, style = ?, reply_mode = ?,
                    status = 'draft', approval_id = NULL, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (new_content, new_style, new_mode, response_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.response_draft.updated",
                response_id,
                "success",
                {"invalidated_prior_approval": bool(row["approval_id"])},
            )
            connection.commit()
        return self.get_response_draft(owner_id, response_id)

    def transform_response_draft(
        self,
        owner_id: str,
        response_id: str,
        *,
        action: str,
        style: str | None = None,
    ) -> dict[str, Any] | None:
        current = self.get_response_draft(owner_id, response_id)
        if current is None:
            return None
        item = self.get_inbox_item(owner_id, current["inbox_item_id"])
        variation = int(time.time() * 10) % 7 + 1
        transformed = self._intelligence.transform_response(
            owner_id,
            current_text=current["edited_content"] or current["suggested_content"],
            action=action,
            target_style=style or current["style"],
            inbox_item=item,
            conversation_history=(item or {}).get("conversation_history"),
            variation=variation,
        )
        return self.update_response_draft(
            owner_id,
            response_id,
            edited_content=transformed["suggested_content"],
            style=transformed.get("style") or current["style"],
        )

    def request_response_approval(self, owner_id: str, response_id: str) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        expires_at = self._format_datetime(now + timedelta(hours=12))
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM social_response_drafts WHERE id = ? AND owner_id = ?",
                (response_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] == "sent":
                raise SocialHubConflictError("This response has already been sent.")
            payload = {
                "response_id": response_id,
                "inbox_item_id": row["inbox_item_id"],
                "account_id": row["account_id"],
                "platform": row["platform"],
                "reply_mode": row["reply_mode"],
                "content": row["edited_content"],
            }
            payload_json = self._canonical_json(payload)
            digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            approval_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO approvals
                    (id, action_type, payload_digest, action_payload, state, expires_at, owner_id)
                VALUES (?, 'social.response_send', ?, ?, 'pending', ?, ?)
                """,
                (approval_id, digest, payload_json, expires_at, owner_id),
            )
            connection.execute(
                """
                UPDATE social_response_drafts
                SET status = 'pending_approval', approval_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (approval_id, response_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.response_send.requested",
                response_id,
                "pending",
                {"approval_id": approval_id, "payload_digest": digest},
            )
            connection.commit()
        return self.get_response_draft(owner_id, response_id)

    def decide_response_approval(
        self,
        owner_id: str,
        response_id: str,
        *,
        decision: str,
    ) -> dict[str, Any] | None:
        if decision not in {"approve", "reject"}:
            raise SocialHubConflictError("Decision must be 'approve' or 'reject'.")
        now = datetime.now(timezone.utc)
        now_str = self._format_datetime(now)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM social_response_drafts WHERE id = ? AND owner_id = ?",
                (response_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if decision == "reject" and not row["approval_id"]:
                connection.execute(
                    "UPDATE social_response_drafts SET status = 'rejected', updated_at = CURRENT_TIMESTAMP WHERE id = ? AND owner_id = ?",
                    (response_id, owner_id),
                )
                self._write_audit(connection, owner_id, "social.response_send.rejected", response_id, "rejected", {})
                connection.commit()
                return self.get_response_draft(owner_id, response_id)

            if not row["approval_id"]:
                raise SocialHubConflictError("Request approval before approving a response.")
            app = connection.execute(
                "SELECT * FROM approvals WHERE id = ? AND owner_id = ?",
                (row["approval_id"], owner_id),
            ).fetchone()
            if app is None or app["state"] != "pending":
                raise SocialHubConflictError("This response approval is no longer pending.")
            if datetime.fromisoformat(app["expires_at"]) <= now:
                connection.execute(
                    "UPDATE approvals SET state = 'expired', decided_at = ? WHERE id = ?",
                    (now_str, app["id"]),
                )
                connection.execute(
                    "UPDATE social_response_drafts SET status = 'draft', approval_id = NULL WHERE id = ?",
                    (response_id,),
                )
                connection.commit()
                raise SocialHubConflictError("This response approval has expired.")

            expected_payload = self._canonical_json(
                {
                    "response_id": response_id,
                    "inbox_item_id": row["inbox_item_id"],
                    "account_id": row["account_id"],
                    "platform": row["platform"],
                    "reply_mode": row["reply_mode"],
                    "content": row["edited_content"],
                }
            )
            if hashlib.sha256(expected_payload.encode("utf-8")).hexdigest() != app["payload_digest"]:
                connection.execute(
                    "UPDATE approvals SET state = 'invalidated', decided_at = ? WHERE id = ?",
                    (now_str, app["id"]),
                )
                connection.execute(
                    "UPDATE social_response_drafts SET status = 'draft', approval_id = NULL WHERE id = ?",
                    (response_id,),
                )
                connection.commit()
                raise SocialHubConflictError("Response content changed after approval was requested.")

            new_state = "approved" if decision == "approve" else "rejected"
            connection.execute(
                "UPDATE approvals SET state = ?, decided_at = ? WHERE id = ?",
                (new_state, now_str, app["id"]),
            )
            connection.execute(
                "UPDATE social_response_drafts SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_state, response_id),
            )
            self._write_audit(
                connection,
                owner_id,
                f"social.response_send.{new_state}",
                response_id,
                new_state,
                {"approval_id": app["id"]},
            )
            connection.commit()
        return self.get_response_draft(owner_id, response_id)

    def list_response_drafts(
        self,
        owner_id: str,
        *,
        status: str | None = None,
        platform: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if platform:
            clauses.append("platform = ?")
            params.append(platform)
        capped = max(1, min(int(limit), 200))
        with self._database.connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM social_response_drafts
                WHERE {' AND '.join(clauses)}
                ORDER BY updated_at DESC, created_at DESC
                LIMIT ?
                """,
                [*params, capped],
            ).fetchall()
        return [dict(r) for r in rows]

    def send_approved_response(
        self,
        owner_id: str,
        response_id: str,
        *,
        approve_now: bool = False,
    ) -> dict[str, Any] | None:
        current = self.get_response_draft(owner_id, response_id)
        if current is None:
            return None
        if current["status"] == "sent":
            return current
        if approve_now and current["status"] in {"draft", "pending_approval"}:
            if current["status"] == "draft":
                self.request_response_approval(owner_id, response_id)
            self.decide_response_approval(owner_id, response_id, decision="approve")
            current = self.get_response_draft(owner_id, response_id)
            assert current is not None

        if current["status"] != "approved" or not current.get("approval_id"):
            raise SocialHubConflictError(
                "Explicit owner approval is required before sending any response."
            )

        with self._database.connect() as connection:
            app = connection.execute(
                "SELECT * FROM approvals WHERE id = ? AND owner_id = ?",
                (current["approval_id"], owner_id),
            ).fetchone()
            item_row = connection.execute(
                "SELECT * FROM social_inbox_items WHERE id = ? AND owner_id = ?",
                (current["inbox_item_id"], owner_id),
            ).fetchone()
            acc_row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (current["account_id"], owner_id),
            ).fetchone()

        if app is None or app["state"] != "approved":
            raise SocialHubConflictError("Approval record is invalid or already consumed.")
        if item_row is None or acc_row is None:
            raise SocialHubConflictError("Target inbox item or account no longer exists.")

        platform = acc_row["platform"]
        if platform == "gmail" and acc_row["auth_method"] == "gmail_bridge":
            if self._gmail_service is None:
                raise SocialHubIntegrationError("Gmail service is unavailable.")
            recipient = item_row["sender_handle"] or item_row["sender_external_id"]
            raw_subj = str(item_row["related_post_excerpt"] or "Your message").strip()
            subject = raw_subj if raw_subj.lower().startswith("re:") else f"Re: {raw_subj}"
            meta = self._safe_json_dict(item_row["analysis_json"])
            gmail_thread_id = str(meta.get("thread_id") or "").strip()
            rfc_msg_id = str(meta.get("rfc_message_id") or "").strip()
            try:
                send_req = self._gmail_service.create_send_request(
                    owner_id,
                    recipient,
                    subject[:200],
                    current["edited_content"],
                    thread_id=gmail_thread_id,
                    in_reply_to=rfc_msg_id,
                    references=rfc_msg_id,
                )
            except TypeError:
                send_req = self._gmail_service.create_send_request(
                    owner_id,
                    recipient,
                    subject[:200],
                    current["edited_content"],
                )
            self._gmail_service.decide_send_request(owner_id, str(send_req["id"]), "approve")
            sent_res = self._gmail_service.send_approved_request(owner_id, str(send_req["id"]))
            ext_reply_id = str((sent_res or {}).get("message_id") or send_req["id"])
            delivery_verification = (
                dict(sent_res["delivery_verification"])
                if isinstance(sent_res, dict) and isinstance(sent_res.get("delivery_verification"), dict)
                else None
            )
        else:
            delivery_verification = None
            access_token = self._ensure_access_token(owner_id, acc_row)
            adapter = self._adapter_for(platform)
            acc_dict = self._serialize_account(acc_row)
            acc_dict["metadata"] = self._safe_json_dict(acc_row["metadata_json"])
            try:
                if platform == "telegram" and acc_row["auth_method"] in ("tdlib_user", "mtproto_user"):
                    ext = str(item_row["external_id"] or "")
                    peer_id = str(item_row["sender_external_id"] or "")
                    reply_mid: int | None = None
                    if ext.startswith("td:") or ext.startswith("peer:"):
                        parts = ext.split(":", 2)
                        if len(parts) == 3:
                            peer_id = parts[1]
                            if parts[2].lstrip("-").isdigit():
                                reply_mid = int(parts[2])
                    res = self._tg_personal.send_message(
                        owner_id,
                        chat_id=peer_id,
                        text=current["edited_content"],
                        reply_to_message_id=reply_mid,
                    )
                    delivery_verification = {
                        "verified": bool(res.get("verified")),
                        "delivery_state": res.get("delivery_state"),
                        "message_id": res.get("message_id"),
                        "chat_id": res.get("chat_id"),
                    }
                else:
                    res = adapter.reply_to_item(
                        access_token,
                        acc_dict,
                        inbox_item=dict(item_row),
                        reply_text=current["edited_content"],
                        reply_mode=current["reply_mode"],
                    )
                ext_reply_id = str(res.get("external_reply_id") or "sent")
                if platform == "gmail" and hasattr(adapter, "verify_sent_message"):
                    delivery_verification = adapter.verify_sent_message(
                        access_token,
                        ext_reply_id,
                        expected_thread_id=str(res.get("thread_id") or ""),
                    )
            except PlatformAdapterError as exc:
                with self._database.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        """
                        UPDATE social_response_drafts
                        SET status = 'failed', error_message = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND owner_id = ?
                        """,
                        (str(exc), response_id, owner_id),
                    )
                    self._write_audit(
                        connection,
                        owner_id,
                        "social.response_send.failed",
                        response_id,
                        "failed",
                        {"platform": platform, "error": str(exc)},
                    )
                    connection.commit()
                raise SocialHubIntegrationError(str(exc)) from exc

        idempotency_key = f"resp:{response_id}:{current['approval_id']}"
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE approvals SET state = 'consumed', decided_at = ? WHERE id = ?",
                (self._format_datetime(datetime.now(timezone.utc)), current["approval_id"]),
            )
            connection.execute(
                """
                UPDATE social_response_drafts
                SET status = 'sent', idempotency_key = ?, external_reply_id = ?,
                    error_message = '', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (idempotency_key, ext_reply_id, response_id, owner_id),
            )
            connection.execute(
                """
                UPDATE social_inbox_items
                SET is_answered = 1, is_read = 1, requires_response = 0, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (current["inbox_item_id"], owner_id),
            )
            audit_details: dict[str, Any] = {"platform": platform, "external_reply_id": ext_reply_id}
            if delivery_verification is not None:
                audit_details["delivery_verified"] = bool(delivery_verification.get("verified"))
                if delivery_verification.get("thread_id"):
                    audit_details["thread_id"] = str(delivery_verification["thread_id"])
            self._write_audit(
                connection,
                owner_id,
                "social.response_send.sent",
                response_id,
                "success",
                audit_details,
            )
            connection.commit()
        resp_out = self.get_response_draft(owner_id, response_id)
        if resp_out is not None and delivery_verification is not None:
            resp_out["delivery_verification"] = delivery_verification
        return resp_out

    # ------------------------------------------------------------------
    # Content Studio: Drafts, Versioning, Duplicate Detection, Adaptation
    # ------------------------------------------------------------------

    def list_drafts(self, owner_id: str) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                self._draft_query()
                + """
                WHERE d.owner_id = ?
                ORDER BY d.updated_at DESC, d.id
                """,
                (owner_id,),
            ).fetchall()
        return [self._serialize_draft(row) for row in rows]

    def get_draft(
        self,
        owner_id: str,
        draft_id: str,
    ) -> dict[str, object] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                self._draft_query() + "WHERE d.owner_id = ? AND d.id = ?",
                (owner_id, draft_id),
            ).fetchone()
        return None if row is None else self._serialize_draft(row)

    def create_draft(
        self,
        owner_id: str,
        *,
        platform: str,
        title: str,
        content: str,
        account_id: str | None = None,
        content_type: str = "text",
        media: list[dict[str, Any]] | None = None,
        hashtags: list[str] | None = None,
        mentions: list[str] | None = None,
        link_url: str = "",
        source_note_id: str | None = None,
    ) -> dict[str, object]:
        self._registry.get(platform)
        draft_id = str(uuid4())
        media_list = media or []
        hashtag_list = hashtags or []
        mention_list = mentions or []
        c_hash = self._intelligence.content_hash(title, content)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            duplicate = connection.execute(
                "SELECT id, title FROM social_drafts WHERE owner_id = ? AND content_hash = ? LIMIT 1",
                (owner_id, c_hash),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO social_drafts
                    (id, owner_id, platform, title, content, account_id, content_type,
                     media_json, hashtags_json, mentions_json, link_url, source_note_id,
                     version, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    draft_id,
                    owner_id,
                    platform,
                    title,
                    content,
                    account_id,
                    content_type,
                    json.dumps(media_list),
                    json.dumps(hashtag_list),
                    json.dumps(mention_list),
                    link_url,
                    source_note_id,
                    c_hash,
                ),
            )
            self._insert_draft_version(
                connection,
                draft_id=draft_id,
                owner_id=owner_id,
                version=1,
                platform=platform,
                title=title,
                content=content,
                media=media_list,
                hashtags=hashtag_list,
                mentions=mention_list,
                link_url=link_url,
            )
            self._write_audit(
                connection,
                owner_id,
                "social.draft.created",
                draft_id,
                "success",
                {"platform": platform, "duplicate_of": duplicate["id"] if duplicate else None},
            )
            connection.commit()
        draft = self.get_draft(owner_id, draft_id)
        if draft is None:
            raise RuntimeError("The created social draft could not be read back.")
        if duplicate is not None:
            draft["duplicate_warning"] = f"Matches existing draft '{duplicate['title']}'."
        return draft

    def update_draft(
        self,
        owner_id: str,
        draft_id: str,
        updates: dict[str, object],
    ) -> dict[str, object] | None:
        if not updates or not set(updates).issubset(_DRAFT_FIELDS):
            raise SocialHubConflictError("Provide valid social draft fields.")
        column_map = {
            "media": ("media_json", lambda v: json.dumps(v or [])),
            "hashtags": ("hashtags_json", lambda v: json.dumps(v or [])),
            "mentions": ("mentions_json", lambda v: json.dumps(v or [])),
        }
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM social_drafts WHERE id = ? AND owner_id = ?",
                (draft_id, owner_id),
            ).fetchone()
            if existing is None:
                connection.rollback()
                return None
            invalidated = self._invalidate_reviews(connection, owner_id, draft_id)

            new_title = str(updates.get("title", existing["title"]))
            new_content = str(updates.get("content", existing["content"]))
            new_platform = str(updates.get("platform", existing["platform"]))
            new_version = int(existing["version"] or 1) + 1
            new_hash = self._intelligence.content_hash(new_title, new_content)

            set_parts = ["version = ?", "content_hash = ?", "status = 'draft'", "updated_at = CURRENT_TIMESTAMP"]
            values: list[Any] = [new_version, new_hash]
            for field, val in updates.items():
                if field in column_map:
                    col, encoder = column_map[field]
                    set_parts.append(f"{col} = ?")
                    values.append(encoder(val))
                else:
                    set_parts.append(f"{field} = ?")
                    values.append(val)

            connection.execute(
                f"UPDATE social_drafts SET {', '.join(set_parts)} WHERE id = ? AND owner_id = ?",
                [*values, draft_id, owner_id],
            )
            self._insert_draft_version(
                connection,
                draft_id=draft_id,
                owner_id=owner_id,
                version=new_version,
                platform=new_platform,
                title=new_title,
                content=new_content,
                media=updates.get("media", self._safe_json_list(existing["media_json"])),  # type: ignore[arg-type]
                hashtags=updates.get("hashtags", self._safe_json_list(existing["hashtags_json"])),  # type: ignore[arg-type]
                mentions=updates.get("mentions", self._safe_json_list(existing["mentions_json"])),  # type: ignore[arg-type]
                link_url=str(updates.get("link_url", existing["link_url"] or "")),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.draft.updated",
                draft_id,
                "success",
                {"changed_fields": sorted(updates), "version": new_version},
            )
            for approval_id in invalidated:
                self._write_audit(
                    connection,
                    owner_id,
                    "social.draft.review.invalidated",
                    draft_id,
                    "invalidated",
                    {"approval_id": approval_id},
                )
            connection.commit()
        return self.get_draft(owner_id, draft_id)

    def delete_draft(self, owner_id: str, draft_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            exists = connection.execute(
                "SELECT 1 FROM social_drafts WHERE id = ? AND owner_id = ?",
                (draft_id, owner_id),
            ).fetchone()
            if exists is None:
                connection.rollback()
                return False
            invalidated = self._invalidate_reviews(connection, owner_id, draft_id)
            self._write_audit(
                connection,
                owner_id,
                "social.draft.deleted",
                draft_id,
                "success",
                {"invalidated_approvals": len(invalidated)},
            )
            for approval_id in invalidated:
                self._write_audit(
                    connection,
                    owner_id,
                    "social.draft.review.invalidated",
                    draft_id,
                    "invalidated",
                    {"approval_id": approval_id},
                )
            connection.execute(
                "DELETE FROM social_drafts WHERE id = ? AND owner_id = ?",
                (draft_id, owner_id),
            )
            connection.commit()
        return True

    def list_draft_versions(self, owner_id: str, draft_id: str) -> list[dict[str, Any]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM social_draft_versions
                WHERE draft_id = ? AND owner_id = ?
                ORDER BY version DESC
                """,
                (draft_id, owner_id),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "draft_id": r["draft_id"],
                "version": r["version"],
                "platform": r["platform"],
                "title": r["title"],
                "content": r["content"],
                "media": self._safe_json_list(r["media_json"]),
                "hashtags": self._safe_json_list(r["hashtags_json"]),
                "mentions": self._safe_json_list(r["mentions_json"]),
                "link_url": r["link_url"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def validate_draft_for_platform(
        self,
        owner_id: str,
        draft_id: str,
        *,
        platform: str | None = None,
    ) -> dict[str, object] | None:
        draft = self.get_draft(owner_id, draft_id)
        if draft is None:
            return None
        target = platform or str(draft["platform"])
        adapter = self._registry.get(target)
        res = adapter.validate_content(
            title=str(draft["title"]),
            content=str(draft["content"]),
            content_type=str(draft.get("content_type") or "text"),
            media=draft.get("media"),  # type: ignore[arg-type]
            hashtags=draft.get("hashtags"),  # type: ignore[arg-type]
            link_url=str(draft.get("link_url") or ""),
        )
        res["duplicate_detected"] = self._has_duplicate_published_post(
            owner_id,
            target,
            str(draft["content"]),
        )
        return res

    def preview_draft(
        self,
        owner_id: str,
        draft_id: str,
        *,
        platforms: list[str] | None = None,
    ) -> dict[str, Any] | None:
        draft = self.get_draft(owner_id, draft_id)
        if draft is None:
            return None
        target_platforms = platforms or [str(draft["platform"])]
        previews: dict[str, Any] = {}
        for plat in target_platforms:
            adapter = self._registry.get(plat)
            adapted = self._intelligence.adapt_for_platforms(
                title=str(draft["title"]),
                content=str(draft["content"]),
                target_platforms=[plat],
                hashtags=draft.get("hashtags"),  # type: ignore[arg-type]
            )[plat]
            validation = adapter.validate_content(
                title=adapted["title"],
                content=adapted["content"],
                content_type=str(draft.get("content_type") or "text"),
                media=draft.get("media"),  # type: ignore[arg-type]
                hashtags=adapted["hashtags"],
                link_url=str(draft.get("link_url") or ""),
            )
            previews[plat] = {
                "platform": plat,
                "display_name": adapter.display_name,
                "title": adapted["title"],
                "content": adapted["content"],
                "hashtags": adapted["hashtags"],
                "validation": validation,
            }
        return {"draft_id": draft_id, "previews": previews}

    def adapt_draft_for_platforms(
        self,
        owner_id: str,
        draft_id: str,
        target_platforms: list[str],
    ) -> dict[str, dict[str, Any]]:
        draft = self.get_draft(owner_id, draft_id)
        if draft is None:
            raise LookupError("Social draft not found.")
        return self._intelligence.adapt_for_platforms(
            title=str(draft["title"]),
            content=str(draft["content"]),
            target_platforms=target_platforms,
            hashtags=draft.get("hashtags"),  # type: ignore[arg-type]
        )

    def assist_content(
        self,
        owner_id: str,
        *,
        mode: str,
        topic: str = "",
        draft_title: str = "",
        draft_content: str = "",
        platform: str = "linkedin",
        source_note_id: str | None = None,
        tone: str = "professional",
        gemini_agent: Any | None = None,
    ) -> dict[str, Any]:
        base_out = self._intelligence.assist_content(
            owner_id,
            mode=mode,
            topic=topic,
            draft_title=draft_title,
            draft_content=draft_content,
            platform=platform,
            source_note_id=source_note_id,
        )
        base_out["ai_powered"] = False
        if mode not in {"draft", "rewrite", "linkedin_post", "headline", "ideas", "cta", "summarize", "from_note", "video_metadata"}:
            return base_out

        if gemini_agent is None or (hasattr(gemini_agent, "is_configured") and not gemini_agent.is_configured()):
            return base_out

        profile = self.get_owner_profile(owner_id)
        note_ctx = base_out.get("source_note") or {}
        note_snippet = f"\nReference note ({note_ctx.get('title', '')}): {str(note_ctx.get('body') or note_ctx.get('excerpt') or '')[:1200]}" if note_ctx else ""
        chosen_tone = tone if tone in RESPONSE_STYLES else str(profile.get("default_tone") or "professional")
        bio = str(profile.get("professional_bio") or "").strip()
        prompt = (
            f"Generate authentic, ready-to-publish {platform.upper()} content for mode='{mode}' in a '{chosen_tone}' tone.\n"
            "Respond ONLY with valid JSON containing keys:\n"
            '- "title": short compelling headline (<= 110 chars)\n'
            '- "content": polished post text tailored to the platform (no markdown fences, no placeholder brackets)\n'
            '- "hashtags": list of 3-6 concise hashtags (strings starting with #)\n\n'
            f"Topic: {topic or draft_title}\n"
            + (f"Owner bio/voice: {bio}\n" if bio else "")
            + (f"Existing draft content: {draft_content[:1800]}\n" if draft_content else "")
            + note_snippet
        )
        txt = _invoke_gemini_text(
            gemini_agent,
            prompt=prompt,
            system_instruction="You are MARDA's social content writer. Output clean, publication-ready JSON only. Never invent fake metrics or links.",
            response_mime_type="application/json",
        )
        if txt and "{" in txt and "}" in txt:
            try:
                parsed = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
                if isinstance(parsed, dict) and str(parsed.get("content") or "").strip():
                    out_title = str(parsed.get("title") or base_out.get("title") or topic or draft_title).strip()[:200]
                    out_content = str(parsed["content"]).strip()
                    raw_tags = parsed.get("hashtags")
                    out_tags = (
                        [str(t).strip() for t in raw_tags if str(t).strip()][:8]
                        if isinstance(raw_tags, list)
                        else list(base_out.get("hashtags") or [])
                    )
                    return {
                        **base_out,
                        "title": out_title,
                        "result": out_content,
                        "hashtags": out_tags,
                        "ai_powered": True,
                    }
            except ValueError as exc:
                logger.warning("Gemini content assist JSON parse failed: %s", exc)
        return base_out

    def _uploads_dir(self) -> Path:
        base = (self._data_dir or Path("data")).resolve()
        d = base / "social_media_uploads"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _classify_media_kind(filename: str, mime_type: str = "") -> tuple[str, str]:
        ext = Path(str(filename or "")).suffix.lower()
        guessed_mime = (mime_type or "").strip() or (mimetypes.guess_type(filename)[0] or "application/octet-stream")
        if ext in {".mp3", ".wav", ".m4a", ".ogg", ".aac", ".flac"} or guessed_mime.startswith("audio/"):
            return ("audio", guessed_mime if guessed_mime != "application/octet-stream" else "audio/mpeg")
        if ext in {".mp4", ".webm", ".mov", ".mkv", ".avi"} or guessed_mime.startswith("video/"):
            return ("video", guessed_mime if guessed_mime != "application/octet-stream" else "video/mp4")
        if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"} or guessed_mime.startswith("image/"):
            return ("image", guessed_mime if guessed_mime != "application/octet-stream" else "image/jpeg")
        return ("document", guessed_mime)

    def save_uploaded_media(
        self,
        owner_id: str,
        filename: str,
        raw_bytes: bytes,
        *,
        mime_type: str = "",
    ) -> dict[str, Any]:
        if not raw_bytes:
            raise SocialHubConflictError("Uploaded file is empty.")
        if len(raw_bytes) > 50 * 1024 * 1024:
            raise SocialHubConflictError("File exceeds 50 MB upload limit.")
        orig = Path(str(filename or "attachment.bin")).name
        ext = Path(orig).suffix.lower()
        if not re.match(r"^\.[a-z0-9]{1,8}$", ext):
            ext = ".bin"
        stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(orig).stem).strip("_")[:48] or "file"
        safe_name = f"{stem}_{uuid4().hex[:8]}{ext}"
        kind, eff_mime = self._classify_media_kind(orig, mime_type)
        target = self._uploads_dir() / safe_name
        target.write_bytes(raw_bytes)
        if kind == "video" and ext == ".webm":
            try:
                from backend.services.personal.video_studio import transcode_to_mp4

                mp4_name = f"{stem}_{uuid4().hex[:8]}.mp4"
                mp4_target = self._uploads_dir() / mp4_name
                if transcode_to_mp4(target, mp4_target):
                    target.unlink(missing_ok=True)
                    target = mp4_target
                    safe_name = mp4_name
                    eff_mime = "video/mp4"
                    raw_bytes = mp4_target.read_bytes()
            except Exception:  # noqa: BLE001
                pass
        return {
            "id": safe_name,
            "filename": safe_name,
            "original_name": orig[:140],
            "kind": kind,
            "mime_type": eff_mime,
            "size_bytes": len(raw_bytes),
            "path": str(target),
            "url": f"/api/v1/social-hub/media/uploads/{safe_name}",
            "source": "upload",
        }

    def resolve_uploaded_media(self, filename: str) -> Path | None:
        clean = str(filename or "").strip()
        if not re.match(r"^[A-Za-z0-9_.\-]{3,140}$", clean):
            return None
        base = self._uploads_dir().resolve()
        cand = (base / clean).resolve()
        try:
            cand.relative_to(base)
        except ValueError:
            return None
        return cand if cand.is_file() else None

    def list_publishable_media_library(self, owner_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        # 1. Direct uploads
        up_dir = self._uploads_dir()
        for fp in sorted(up_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:40]:
            if not fp.is_file():
                continue
            kind, mime = self._classify_media_kind(fp.name)
            items.append(
                {
                    "id": fp.name,
                    "filename": fp.name,
                    "original_name": fp.name,
                    "kind": kind,
                    "mime_type": mime,
                    "size_bytes": fp.stat().st_size,
                    "path": str(fp),
                    "url": f"/api/v1/social-hub/media/uploads/{fp.name}",
                    "source": "upload",
                }
            )
        # 2. Video Studio rendered videos & narration audio
        vs_root = (self._data_dir / "video_studio") if self._data_dir is not None else None
        if vs_root is not None and vs_root.is_dir():
            try:
                with self._database.connect() as conn:
                    rows = conn.execute(
                        "SELECT id, title, rendered_video_filename, storyboard_json FROM video_studio_projects WHERE owner_id = ? ORDER BY created_at DESC LIMIT 20",
                        (owner_id,),
                    ).fetchall()
                for row in rows:
                    pid = str(row["id"])
                    title = str(row["title"] or pid)
                    vid_fn = str(row["rendered_video_filename"] or "")
                    if vid_fn:
                        vp = vs_root / pid / vid_fn
                        if vp.is_file():
                            kind, mime = self._classify_media_kind(vid_fn)
                            items.append(
                                {
                                    "id": f"vs:{pid}:{vid_fn}",
                                    "filename": vid_fn,
                                    "original_name": f"{title} ({vid_fn})",
                                    "kind": kind,
                                    "mime_type": mime,
                                    "size_bytes": vp.stat().st_size,
                                    "path": str(vp),
                                    "url": f"/api/v1/personal/video-studio/projects/{pid}/assets/{vid_fn}",
                                    "source": "video_studio",
                                }
                            )
                    for sc in self._safe_json_list(row["storyboard_json"]):
                        if not isinstance(sc, dict):
                            continue
                        afn = str(sc.get("audio_filename") or "")
                        if afn:
                            ap = vs_root / pid / afn
                            if ap.is_file():
                                items.append(
                                    {
                                        "id": f"vs:{pid}:{afn}",
                                        "filename": afn,
                                        "original_name": f"{title} — Scene {int(sc.get('index') or 0) + 1} Audio",
                                        "kind": "audio",
                                        "mime_type": "audio/mpeg",
                                        "size_bytes": ap.stat().st_size,
                                        "path": str(ap),
                                        "url": f"/api/v1/personal/video-studio/projects/{pid}/assets/{afn}",
                                        "source": "video_studio",
                                    }
                                )
            except sqlite3.Error:
                pass
        return items

    def _hydrate_publication_media(self, media_list: list[Any]) -> list[dict[str, Any]]:
        hydrated: list[dict[str, Any]] = []
        vs_root = (self._data_dir / "video_studio") if self._data_dir is not None else None
        for raw in media_list or []:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            cur_path = str(item.get("path") or "").strip()
            if cur_path and Path(cur_path).is_file():
                kind, mime = self._classify_media_kind(str(item.get("original_name") or item.get("filename") or cur_path), str(item.get("mime_type") or ""))
                item.setdefault("kind", kind)
                item.setdefault("mime_type", mime)
                hydrated.append(item)
                continue
            url = str(item.get("url") or "")
            fn = str(item.get("filename") or "")
            resolved: Path | None = None
            if url.startswith("/api/v1/social-hub/media/uploads/"):
                resolved = self.resolve_uploaded_media(url.rsplit("/", 1)[-1])
            elif fn:
                resolved = self.resolve_uploaded_media(fn)
            if resolved is None and vs_root is not None and "/api/v1/personal/video-studio/projects/" in url and "/assets/" in url:
                m = re.search(r"/projects/([A-Za-z0-9\-]+)/assets/([A-Za-z0-9_.\-]+)$", url)
                if m:
                    cand = (vs_root / m.group(1) / m.group(2)).resolve()
                    try:
                        cand.relative_to(vs_root.resolve())
                        if cand.is_file():
                            resolved = cand
                    except ValueError:
                        pass
            if resolved is not None:
                item["path"] = str(resolved)
                kind, mime = self._classify_media_kind(str(item.get("original_name") or resolved.name), str(item.get("mime_type") or ""))
                item["kind"] = item.get("kind") or kind
                item["mime_type"] = item.get("mime_type") or mime
            hydrated.append(item)
        return hydrated

    def forward_to_website(
        self,
        owner_id: str,
        *,
        company_id: str = "",
        website_url: str = "",
        brand_name: str = "",
        title: str = "",
        content: str = "",
        media: list[dict[str, Any]] | None = None,
        hashtags: list[str] | None = None,
        webhook_url: str = "",
        company_desk: Any | None = None,
    ) -> dict[str, Any]:
        eff_url = str(website_url or "").strip()
        eff_brand = str(brand_name or "").strip()
        if company_id and company_desk is not None:
            comp = company_desk.get_company(owner_id, company_id)
            if comp:
                eff_url = eff_url or str(comp.get("website_url") or "").strip()
                eff_brand = eff_brand or str(comp.get("name") or "").strip()
        if not eff_url:
            raise SocialHubConflictError("Provide a website URL or select a connected personal/company website.")
        if not eff_url.startswith(("http://", "https://")):
            eff_url = "https://" + eff_url
        parts = urlsplit(eff_url)
        slug = re.sub(r"[^a-z0-9]+", "_", (title or content or "post").lower()).strip("_")[:28] or "post"
        hydrated_media = self._hydrate_publication_media(media or [])
        primary_kind = str(hydrated_media[0].get("kind") or "post") if hydrated_media else "post"
        q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
        q.extend([("utm_source", "marda_forward"), ("utm_medium", primary_kind), ("utm_campaign", f"marda_{slug}")])
        tracked_url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))

        safe_title = (title or eff_brand or "MARDA Update").replace('"', "&quot;")
        tags_str = " ".join(str(t) for t in (hashtags or []) if str(t).strip())
        media_blocks: list[str] = []
        for m in hydrated_media:
            murl = str(m.get("url") or "")
            mkind = str(m.get("kind") or "document")
            mname = str(m.get("original_name") or m.get("filename") or "Attachment")
            if mkind == "video" and murl:
                media_blocks.append(f'  <video controls preload="metadata" width="100%" src="{murl}"></video>')
            elif mkind == "audio" and murl:
                media_blocks.append(f'  <audio controls src="{murl}"></audio>')
            elif mkind == "image" and murl:
                media_blocks.append(f'  <img src="{murl}" alt="{mname}" loading="lazy">')
            elif murl:
                media_blocks.append(f'  <p><a href="{murl}" download>Download {mname}</a></p>')

        body_html = "\n".join(media_blocks)
        byline = f"<small>Published via {eff_brand or 'MARDA'}</small>"
        embed_html = (
            f'<article class="marda-forwarded-post">\n'
            f'  <h3>{safe_title}</h3>\n'
            f'  <p>{content.strip()}</p>\n'
            + (f"{body_html}\n" if body_html else "")
            + (f'  <p>{tags_str}</p>\n' if tags_str else "")
            + f'  <footer>{byline} · <a href="{tracked_url}" rel="noopener">View source</a></footer>\n'
            f'</article>'
        )

        webhook_delivered = False
        webhook_status: int | None = None
        webhook_error = ""
        clean_hook = str(webhook_url or "").strip()
        if clean_hook:
            if not clean_hook.startswith(("http://", "https://")):
                raise SocialHubConflictError("Webhook URL must start with http:// or https://.")
            try:
                import httpx

                resp = httpx.post(
                    clean_hook,
                    json={
                        "brand_name": eff_brand,
                        "website_url": eff_url,
                        "tracked_url": tracked_url,
                        "title": title,
                        "content": content,
                        "hashtags": list(hashtags or []),
                        "media": [
                            {k: m.get(k) for k in ("original_name", "kind", "mime_type", "url", "size_bytes")}
                            for m in hydrated_media
                        ],
                    },
                    timeout=10.0,
                )
                webhook_status = resp.status_code
                webhook_delivered = 200 <= resp.status_code < 300
                if not webhook_delivered:
                    webhook_error = f"Webhook returned HTTP {resp.status_code}"
            except Exception as exc:  # noqa: BLE001
                webhook_error = str(exc)

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_audit(
                connection,
                owner_id,
                "social.website.forwarded",
                company_id or slug,
                "delivered" if webhook_delivered else "embed_ready",
                {"website_url": eff_url, "tracked_url": tracked_url, "media_count": len(hydrated_media)},
            )
            connection.commit()

        return {
            "ok": True,
            "brand_name": eff_brand,
            "website_url": eff_url,
            "tracked_url": tracked_url,
            "embed_html": embed_html,
            "media_count": len(hydrated_media),
            "webhook_delivered": webhook_delivered,
            "webhook_status": webhook_status,
            "webhook_error": webhook_error,
        }

    def ai_generate_and_stage_post(
        self,
        owner_id: str,
        *,
        topic: str,
        tone: str = "professional",
        account_ids: list[str],
        scheduled_at: str | None = None,
        timezone_name: str = "UTC",
        source_note_id: str | None = None,
        media: list[dict[str, Any]] | None = None,
        link_url: str = "",
        adapt_per_platform: bool = True,
        gemini_agent: Any | None = None,
    ) -> dict[str, Any]:
        if not account_ids:
            raise SocialHubConflictError("Select at least one target account.")
        accounts = [a for a in self.list_accounts(owner_id) if str(a["id"]) in set(account_ids)]
        if not accounts:
            raise LookupError("Selected social accounts were not found.")
        primary_platform = str(accounts[0].get("platform") or "linkedin")
        gen = self.assist_content(
            owner_id,
            mode="draft",
            topic=topic.strip(),
            platform=primary_platform,
            source_note_id=source_note_id,
            tone=tone,
            gemini_agent=gemini_agent,
        )
        title = str(gen.get("title") or topic.strip())[:200]
        content = str(gen.get("result") or topic.strip()).strip()
        hashtags = list(gen.get("hashtags") or [])
        publications = self.stage_publication(
            owner_id,
            account_ids=[str(a["id"]) for a in accounts],
            title=title,
            content=content,
            media=self._hydrate_publication_media(media or []),
            hashtags=hashtags,
            link_url=link_url or "",
            scheduled_at=scheduled_at or None,
            timezone_name=timezone_name or "UTC",
            adapt_per_platform=adapt_per_platform,
        )
        return {
            "ai_powered": bool(gen.get("ai_powered")),
            "generated": {
                "title": title,
                "content": content,
                "hashtags": hashtags,
                "primary_platform": primary_platform,
            },
            "publications": publications,
        }

    def request_review(
        self,
        owner_id: str,
        draft_id: str,
    ) -> dict[str, object] | None:
        now = datetime.now(timezone.utc)
        now_value = self._format_datetime(now)
        expires_at = self._format_datetime(now + _REVIEW_LIFETIME)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            draft = connection.execute(
                """
                SELECT id, platform, title, content, status
                FROM social_drafts
                WHERE id = ? AND owner_id = ?
                """,
                (draft_id, owner_id),
            ).fetchone()
            if draft is None:
                connection.rollback()
                return None
            latest = connection.execute(
                """
                SELECT a.id, a.state, a.expires_at
                FROM social_draft_approvals AS da
                JOIN approvals AS a ON a.id = da.approval_id
                WHERE da.draft_id = ?
                ORDER BY da.sequence DESC
                LIMIT 1
                """,
                (draft_id,),
            ).fetchone()
            if latest is not None and latest["state"] == "pending":
                if datetime.fromisoformat(latest["expires_at"]) > now:
                    raise SocialHubConflictError("A review request is already pending.")
                connection.execute(
                    """
                    UPDATE approvals
                    SET state = 'expired', decided_at = ?
                    WHERE id = ? AND owner_id = ? AND state = 'pending'
                    """,
                    (now_value, latest["id"], owner_id),
                )
                connection.execute(
                    """
                    UPDATE social_drafts
                    SET status = 'draft', updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (draft_id, owner_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    "social.draft.review.expired",
                    draft_id,
                    "expired",
                    {"approval_id": latest["id"]},
                )
            if draft["status"] == "approved":
                raise SocialHubConflictError(
                    "Edit an approved draft before requesting another review."
                )

            payload = self._review_payload(draft)
            payload_json = self._canonical_json(payload)
            payload_digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            approval_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO approvals
                    (id, action_type, payload_digest, action_payload, state,
                     expires_at, owner_id)
                VALUES (?, 'social.draft_review', ?, ?, 'pending', ?, ?)
                """,
                (approval_id, payload_digest, payload_json, expires_at, owner_id),
            )
            connection.execute(
                "INSERT INTO social_draft_approvals (draft_id, approval_id) VALUES (?, ?)",
                (draft_id, approval_id),
            )
            connection.execute(
                """
                UPDATE social_drafts
                SET status = 'pending_review', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (draft_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.draft.review.requested",
                draft_id,
                "pending",
                {"approval_id": approval_id, "payload_digest": payload_digest},
            )
            connection.commit()
        result = self.get_draft(owner_id, draft_id)
        if result is None:
            raise RuntimeError("The reviewed social draft could not be read back.")
        return result

    def decide_review(
        self,
        owner_id: str,
        draft_id: str,
        approval_id: str,
        *,
        decision: str,
    ) -> dict[str, object] | None:
        if decision not in {"approve", "reject"}:
            raise SocialHubConflictError("Review decision must be approve or reject.")
        now = datetime.now(timezone.utc)
        now_value = self._format_datetime(now)
        failure: str | None = None
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT a.id, a.state, a.expires_at, a.action_payload,
                       a.payload_digest, d.id AS draft_id, d.platform,
                       d.title, d.content
                FROM approvals AS a
                JOIN social_draft_approvals AS da ON da.approval_id = a.id
                JOIN social_drafts AS d ON d.id = da.draft_id
                WHERE a.id = ? AND da.draft_id = ? AND a.owner_id = ?
                  AND d.owner_id = ? AND a.action_type = 'social.draft_review'
                """,
                (approval_id, draft_id, owner_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["state"] != "pending":
                raise SocialHubConflictError("This draft review is no longer pending.")
            payload = self._review_payload(row)
            payload_json = self._canonical_json(payload)
            digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            if datetime.fromisoformat(row["expires_at"]) <= now:
                failure = "This review request has expired."
                new_state = "expired"
            elif digest != row["payload_digest"]:
                failure = "The draft changed after this review was requested."
                new_state = "invalidated"
            else:
                new_state = "approved" if decision == "approve" else "rejected"

            if failure is not None:
                connection.execute(
                    """
                    UPDATE approvals
                    SET state = ?, decided_at = ?
                    WHERE id = ? AND owner_id = ? AND state = 'pending'
                    """,
                    (new_state, now_value, approval_id, owner_id),
                )
                connection.execute(
                    """
                    UPDATE social_drafts
                    SET status = 'draft', updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ? AND status = 'pending_review'
                    """,
                    (draft_id, owner_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    f"social.draft.review.{new_state}",
                    draft_id,
                    new_state,
                    {"approval_id": approval_id},
                )
            else:
                connection.execute(
                    """
                    UPDATE approvals
                    SET state = ?, decided_at = ?
                    WHERE id = ? AND owner_id = ? AND state = 'pending'
                    """,
                    (new_state, now_value, approval_id, owner_id),
                )
                connection.execute(
                    """
                    UPDATE social_drafts
                    SET status = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (new_state, draft_id, owner_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    f"social.draft.review.{new_state}",
                    draft_id,
                    new_state,
                    {"approval_id": approval_id, "payload_digest": digest},
                )
            connection.commit()
        if failure is not None:
            raise SocialHubConflictError(failure)
        return self.get_draft(owner_id, draft_id)

    # ------------------------------------------------------------------
    # Multi-Platform Publishing, Scheduling & Calendar
    # ------------------------------------------------------------------

    def stage_publication(
        self,
        owner_id: str,
        *,
        account_ids: list[str],
        draft_id: str | None = None,
        title: str = "",
        content: str = "",
        media: list[dict[str, Any]] | None = None,
        hashtags: list[str] | None = None,
        mentions: list[str] | None = None,
        link_url: str = "",
        scheduled_at: str | None = None,
        timezone_name: str = "UTC",
        adapt_per_platform: bool = True,
    ) -> list[dict[str, Any]]:
        if not account_ids:
            raise SocialHubConflictError("Select at least one target account.")
        base_title = title.strip()
        base_content = content.strip()
        base_media = media or []
        base_hashtags = hashtags or []
        base_mentions = mentions or []
        base_link = link_url.strip()

        if draft_id:
            draft = self.get_draft(owner_id, draft_id)
            if draft is None:
                raise LookupError("Source draft not found.")
            base_title = base_title or str(draft["title"])
            base_content = base_content or str(draft["content"])
            base_media = base_media or list(draft.get("media") or [])  # type: ignore[arg-type]
            base_hashtags = base_hashtags or list(draft.get("hashtags") or [])  # type: ignore[arg-type]
            base_mentions = base_mentions or list(draft.get("mentions") or [])  # type: ignore[arg-type]
            base_link = base_link or str(draft.get("link_url") or "")

        scheduled_iso: str | None = None
        if scheduled_at and scheduled_at.strip():
            dt = datetime.fromisoformat(scheduled_at.strip())
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            scheduled_iso = dt.astimezone(timezone.utc).isoformat()

        staged: list[dict[str, Any]] = []
        for acc_id in account_ids:
            account = self.get_account(owner_id, acc_id)
            if account is None:
                raise LookupError(f"Target account '{acc_id}' not found.")
            platform = str(account["platform"])
            adapter = self._registry.get(platform)
            if adapt_per_platform:
                adapted = self._intelligence.adapt_for_platforms(
                    title=base_title,
                    content=base_content,
                    target_platforms=[platform],
                    hashtags=base_hashtags,
                )[platform]
                eff_title = adapted["title"]
                eff_content = adapted["content"]
                eff_tags = list(adapted["hashtags"])[: max(0, int(adapter.rules.max_hashtags))]
            else:
                eff_title = base_title
                eff_content = base_content
                eff_tags = list(base_hashtags)[: max(0, int(adapter.rules.max_hashtags))]

            validation = adapter.validate_content(
                title=eff_title,
                content=eff_content,
                media=base_media,
                hashtags=eff_tags,
                link_url=base_link,
            )
            if not validation["valid"]:
                raise SocialHubConflictError(
                    f"{adapter.display_name} validation failed: {'; '.join(validation['errors'])}"  # type: ignore[arg-type]
                )

            pub_id = str(uuid4())
            approval_id = str(uuid4())
            idem_key = f"pub:{owner_id}:{acc_id}:{uuid4().hex[:16]}"
            payload = {
                "publication_id": pub_id,
                "account_id": acc_id,
                "platform": platform,
                "title": eff_title,
                "content": eff_content,
                "scheduled_at": scheduled_iso or "immediate",
                "idempotency_key": idem_key,
            }
            payload_json = self._canonical_json(payload)
            digest = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            expires_at = self._format_datetime(datetime.now(timezone.utc) + timedelta(days=30))
            manual_note = str(validation.get("manual_instructions") or "")

            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO approvals
                        (id, action_type, payload_digest, action_payload, state, expires_at, owner_id)
                    VALUES (?, 'social.publish', ?, ?, 'pending', ?, ?)
                    """,
                    (approval_id, digest, payload_json, expires_at, owner_id),
                )
                connection.execute(
                    """
                    INSERT INTO social_scheduled_posts
                        (id, owner_id, draft_id, account_id, platform, adapted_title,
                         adapted_content, media_json, hashtags_json, mentions_json,
                         link_url, scheduled_at, timezone, status, approval_id,
                         idempotency_key, manual_workflow_note)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_approval', ?, ?, ?)
                    """,
                    (
                        pub_id,
                        owner_id,
                        draft_id,
                        acc_id,
                        platform,
                        eff_title,
                        eff_content,
                        json.dumps(base_media),
                        json.dumps(eff_tags),
                        json.dumps(base_mentions),
                        base_link,
                        scheduled_iso,
                        timezone_name,
                        approval_id,
                        idem_key,
                        manual_note,
                    ),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    "social.publication.staged",
                    pub_id,
                    "awaiting_approval",
                    {"platform": platform, "account_id": acc_id, "scheduled_at": scheduled_iso},
                )
                connection.commit()
            pub = self.get_publication(owner_id, pub_id)
            assert pub is not None
            staged.append(pub)
        return staged

    def list_publications(
        self,
        owner_id: str,
        *,
        status: str | None = None,
        platform: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT sp.*, a.display_name AS account_name, a.username AS account_username
            FROM social_scheduled_posts AS sp
            JOIN connected_accounts AS a ON a.id = sp.account_id
            WHERE sp.owner_id = ?
        """
        params: list[Any] = [owner_id]
        if status:
            sql += " AND sp.status = ?"
            params.append(status)
        if platform:
            sql += " AND sp.platform = ?"
            params.append(platform)
        sql += " ORDER BY COALESCE(sp.scheduled_at, sp.created_at) DESC"
        with self._database.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [self._serialize_publication(r) for r in rows]

    def get_publication(self, owner_id: str, publication_id: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT sp.*, a.display_name AS account_name, a.username AS account_username
                FROM social_scheduled_posts AS sp
                JOIN connected_accounts AS a ON a.id = sp.account_id
                WHERE sp.id = ? AND sp.owner_id = ?
                """,
                (publication_id, owner_id),
            ).fetchone()
        return None if row is None else self._serialize_publication(row)

    def decide_publication(
        self,
        owner_id: str,
        publication_id: str,
        *,
        decision: str,
    ) -> dict[str, Any] | None:
        if decision not in {"approve", "reject"}:
            raise SocialHubConflictError("Decision must be 'approve' or 'reject'.")
        now_str = self._format_datetime(datetime.now(timezone.utc))
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM social_scheduled_posts WHERE id = ? AND owner_id = ?",
                (publication_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "awaiting_approval":
                raise SocialHubConflictError("Only publications awaiting approval can be decided.")
            app = connection.execute(
                "SELECT * FROM approvals WHERE id = ? AND owner_id = ?",
                (row["approval_id"], owner_id),
            ).fetchone()
            if app is None or app["state"] != "pending":
                raise SocialHubConflictError("Publication approval is no longer pending.")
            new_app_state = "approved" if decision == "approve" else "cancelled"
            new_pub_status = "scheduled" if (decision == "approve" and row["scheduled_at"]) else ("awaiting_approval" if decision == "approve" else "cancelled")
            if decision == "approve":
                new_pub_status = "scheduled"
            connection.execute(
                "UPDATE approvals SET state = ?, decided_at = ? WHERE id = ?",
                ("approved" if decision == "approve" else "rejected", now_str, app["id"]),
            )
            connection.execute(
                "UPDATE social_scheduled_posts SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (new_pub_status, publication_id),
            )
            self._write_audit(
                connection,
                owner_id,
                f"social.publication.{decision}d",
                publication_id,
                new_app_state,
                {"platform": row["platform"]},
            )
            connection.commit()
        return self.get_publication(owner_id, publication_id)

    def approve_and_publish(
        self,
        owner_id: str,
        publication_id: str,
    ) -> dict[str, Any] | None:
        approved = self.decide_publication(owner_id, publication_id, decision="approve")
        if approved is None:
            return None
        sched_raw = approved.get("scheduled_at")
        if sched_raw:
            try:
                sched_dt = datetime.fromisoformat(str(sched_raw).replace("Z", "+00:00"))
                if sched_dt.tzinfo is None:
                    sched_dt = sched_dt.replace(tzinfo=timezone.utc)
                if sched_dt.astimezone(timezone.utc) > datetime.now(timezone.utc):
                    return {**approved, "auto_publish_scheduled": True}
            except ValueError:
                pass
        published = self.execute_publication(owner_id, publication_id)
        return {**(published or approved), "auto_publish_scheduled": False}

    def execute_publication(
        self,
        owner_id: str,
        publication_id: str,
    ) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM social_scheduled_posts WHERE id = ? AND owner_id = ?",
                (publication_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            if row["status"] == "published":
                return self.get_publication(owner_id, publication_id)
            if row["status"] in {"cancelled", "awaiting_approval", "draft"}:
                raise SocialHubConflictError(
                    "Explicit owner approval is required before publishing."
                )
            app = connection.execute(
                "SELECT * FROM approvals WHERE id = ? AND owner_id = ?",
                (row["approval_id"], owner_id),
            ).fetchone()
            if app is None or app["state"] != "approved":
                raise SocialHubConflictError("Publication lacks a valid owner approval record.")
            acc_row = connection.execute(
                "SELECT * FROM connected_accounts WHERE id = ? AND owner_id = ?",
                (row["account_id"], owner_id),
            ).fetchone()
            if acc_row is None:
                raise SocialHubConflictError("Target account no longer exists.")

        platform = row["platform"]
        adapter = self._registry.get(platform)

        if not adapter.rules.supports_direct_publish:
            msg = (
                adapter.rules.manual_publish_instructions
                or f"{adapter.display_name} does not support direct API publishing; complete manually."
            )
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE social_scheduled_posts
                    SET status = 'failed', manual_workflow_note = ?, last_error = ?,
                        attempts = attempts + 1, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (msg, msg, publication_id, owner_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    "social.publication.manual_required",
                    publication_id,
                    "manual_required",
                    {"platform": platform},
                )
                connection.commit()
            raise SocialHubIntegrationError(msg)

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE social_scheduled_posts SET status = 'publishing', attempts = attempts + 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (publication_id,),
            )
            connection.commit()

        try:
            access_token = self._ensure_access_token(owner_id, acc_row)
            acc_dict = self._serialize_account(acc_row)
            acc_dict["metadata"] = self._safe_json_dict(acc_row["metadata_json"])
            if platform == "telegram" and acc_row["auth_method"] in ("tdlib_user", "mtproto_user"):
                target = str(
                    acc_dict["metadata"].get("default_chat_id")
                    or acc_dict["metadata"].get("phone")
                    or ""
                ).strip()
                if not target:
                    raise PlatformPermissionError(
                        "Specify a target Telegram chat ID or reply directly to a conversation for Telegram Personal sends."
                    )
                text_body = f"{row['adapted_content']}\n{row['link_url']}".strip() if row["link_url"] else str(row["adapted_content"])
                send_res = self._tg_personal.send_message(owner_id, chat_id=target, text=text_body)
                res = {
                    "external_post_id": send_res["external_reply_id"],
                    "external_url": "",
                    "published_at": datetime.now(timezone.utc).isoformat(),
                }
            else:
                res = adapter.publish_post(
                    access_token,
                    acc_dict,
                    title=row["adapted_title"],
                    content=row["adapted_content"],
                    media=self._hydrate_publication_media(self._safe_json_list(row["media_json"])),
                    link_url=row["link_url"],
                    idempotency_key=row["idempotency_key"],
                )
        except Exception as exc:
            with self._database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    UPDATE social_scheduled_posts
                    SET status = 'failed', last_error = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (str(exc), publication_id, owner_id),
                )
                self._write_audit(
                    connection,
                    owner_id,
                    "social.publication.failed",
                    publication_id,
                    "failed",
                    {"platform": platform, "error": str(exc)},
                )
                connection.commit()
            self._create_notification(
                owner_id,
                account_id=row["account_id"],
                platform=platform,
                category="publish_status",
                priority="high",
                title=f"Publishing failed on {adapter.display_name}",
                body=str(exc),
                event_key=f"pub_fail:{publication_id}:{row['attempts'] + 1}",
                reference_type="publication",
                reference_id=publication_id,
            )
            raise SocialHubIntegrationError(str(exc)) from exc

        published_at = str(res.get("published_at") or datetime.now(timezone.utc).isoformat())
        ext_post_id = str(res.get("external_post_id") or "")
        ext_url = str(res.get("external_url") or "")

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE approvals SET state = 'consumed', decided_at = ? WHERE id = ?",
                (self._format_datetime(datetime.now(timezone.utc)), row["approval_id"]),
            )
            connection.execute(
                """
                UPDATE social_scheduled_posts
                SET status = 'published', external_post_id = ?, external_url = ?,
                    published_at = ?, last_error = '', updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (ext_post_id, ext_url, published_at, publication_id, owner_id),
            )
            connection.execute(
                """
                INSERT INTO social_posts
                    (id, owner_id, account_id, draft_id, external_post_id, platform,
                     title, content, media_json, hashtags_json, mentions_json,
                     link_url, status, idempotency_key, external_url, published_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'published', ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    str(uuid4()),
                    owner_id,
                    row["account_id"],
                    row["draft_id"],
                    ext_post_id or publication_id,
                    platform,
                    row["adapted_title"],
                    row["adapted_content"],
                    row["media_json"],
                    row["hashtags_json"],
                    row["mentions_json"],
                    row["link_url"],
                    row["idempotency_key"],
                    ext_url,
                    published_at,
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.publication.published",
                publication_id,
                "success",
                {"platform": platform, "external_post_id": ext_post_id},
            )
            connection.commit()

        self._create_notification(
            owner_id,
            account_id=row["account_id"],
            platform=platform,
            category="publish_status",
            priority="normal",
            title=f"Published to {adapter.display_name}",
            body=row["adapted_title"] or row["adapted_content"][:120],
            event_key=f"pub_ok:{publication_id}",
            reference_type="publication",
            reference_id=publication_id,
        )
        return self.get_publication(owner_id, publication_id)

    def cancel_publication(self, owner_id: str, publication_id: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM social_scheduled_posts WHERE id = ? AND owner_id = ?",
                (publication_id, owner_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] == "published":
                raise SocialHubConflictError("Cannot cancel a post that is already published.")
            connection.execute(
                "UPDATE social_scheduled_posts SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (publication_id,),
            )
            if row["approval_id"]:
                connection.execute(
                    "UPDATE approvals SET state = 'invalidated', decided_at = ? WHERE id = ? AND state IN ('pending', 'approved')",
                    (self._format_datetime(datetime.now(timezone.utc)), row["approval_id"]),
                )
            self._write_audit(connection, owner_id, "social.publication.cancelled", publication_id, "cancelled", {})
            connection.commit()
        return self.get_publication(owner_id, publication_id)

    def process_due_scheduled_posts(
        self,
        owner_id: str,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        now_iso = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        with self._database.connect() as connection:
            due_rows = connection.execute(
                """
                SELECT sp.id
                FROM social_scheduled_posts AS sp
                JOIN approvals AS a ON a.id = sp.approval_id
                WHERE sp.owner_id = ?
                  AND sp.status = 'scheduled'
                  AND a.state = 'approved'
                  AND sp.scheduled_at IS NOT NULL
                  AND sp.scheduled_at <= ?
                ORDER BY sp.scheduled_at ASC
                """,
                (owner_id, now_iso),
            ).fetchall()
        processed: list[dict[str, Any]] = []
        for row in due_rows:
            try:
                res = self.execute_publication(owner_id, row["id"])
                if res:
                    processed.append(res)
            except Exception:
                res = self.get_publication(owner_id, row["id"])
                if res:
                    processed.append(res)
        return processed

    def get_calendar_view(
        self,
        owner_id: str,
        *,
        view: str = "weekly",
        anchor_date: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        anchor = datetime.fromisoformat(anchor_date) if anchor_date else now
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)
        if view == "daily":
            start = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        elif view == "monthly":
            start = anchor.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = (start + timedelta(days=32)).replace(day=1)
        else:
            start = (anchor - timedelta(days=anchor.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=7)

        publications = self.list_publications(owner_id)
        drafts = self.list_drafts(owner_id)
        scheduled = [p for p in publications if p["status"] in {"scheduled", "awaiting_approval", "publishing"}]
        published = [p for p in publications if p["status"] == "published"]
        failed = [p for p in publications if p["status"] == "failed"]

        return {
            "view": view,
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "scheduled": scheduled,
            "published": published,
            "failed": failed,
            "drafts": drafts,
        }

    # ------------------------------------------------------------------
    # Analytics & AI Performance Intelligence
    # ------------------------------------------------------------------

    def get_analytics_overview(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        accounts = self.list_accounts(owner_id)
        if platform:
            accounts = [a for a in accounts if a["platform"] == platform]
        if account_id:
            accounts = [a for a in accounts if a["id"] == account_id]

        with self._database.connect() as connection:
            post_sql = """
                SELECT p.id, p.account_id, p.platform, p.title, p.content, p.external_url,
                       p.published_at, m.impressions, m.reach, m.likes, m.comments_count,
                       m.shares, m.views, m.watch_time_seconds, m.clicks, m.engagement_rate
                FROM social_posts AS p
                LEFT JOIN social_post_metrics AS m
                  ON m.id = (
                      SELECT id FROM social_post_metrics
                      WHERE post_id = p.id
                      ORDER BY measured_at DESC LIMIT 1
                  )
                WHERE p.owner_id = ?
            """
            params: list[Any] = [owner_id]
            if platform:
                post_sql += " AND p.platform = ?"
                params.append(platform)
            if account_id:
                post_sql += " AND p.account_id = ?"
                params.append(account_id)
            post_sql += " ORDER BY COALESCE(p.published_at, p.created_at) DESC"
            posts = [dict(r) for r in connection.execute(post_sql, params).fetchall()]

            snap_sql = "SELECT * FROM social_analytics_snapshots WHERE owner_id = ?"
            snap_params: list[Any] = [owner_id]
            if platform:
                snap_sql += " AND platform = ?"
                snap_params.append(platform)
            if account_id:
                snap_sql += " AND account_id = ?"
                snap_params.append(account_id)
            snap_sql += " ORDER BY snapshot_date ASC"
            snapshots = [dict(r) for r in connection.execute(snap_sql, snap_params).fetchall()]

        followers = [a["followers_count"] for a in accounts if a.get("followers_count") is not None]
        def _sum_opt(rows: list[dict[str, Any]], key: str) -> int | None:
            vals = [r[key] for r in rows if r.get(key) is not None]
            return sum(vals) if vals else None

        scored_posts = sorted(
            posts,
            key=lambda p: (p.get("likes") or 0) + (p.get("comments_count") or 0) * 2 + (p.get("shares") or 0) * 3,
            reverse=True,
        )

        return {
            "accounts_count": len(accounts),
            "simple_aggregate_audience": sum(followers) if followers else None,
            "audience_note": "Simple aggregate across selected accounts; does not represent unique people.",
            "totals": {
                "impressions": _sum_opt(posts, "impressions") or _sum_opt(snapshots, "impressions"),
                "reach": _sum_opt(posts, "reach") or _sum_opt(snapshots, "reach"),
                "likes": _sum_opt(posts, "likes") or _sum_opt(snapshots, "likes"),
                "comments": _sum_opt(posts, "comments_count") or _sum_opt(snapshots, "comments_count"),
                "shares": _sum_opt(posts, "shares") or _sum_opt(snapshots, "shares"),
                "views": _sum_opt(posts, "views") or _sum_opt(snapshots, "views"),
                "watch_time_seconds": _sum_opt(posts, "watch_time_seconds") or _sum_opt(snapshots, "watch_time_seconds"),
                "clicks": _sum_opt(posts, "clicks") or _sum_opt(snapshots, "clicks"),
                "follower_growth": _sum_opt(snapshots, "followers_delta"),
            },
            "posts": posts,
            "best_posts": scored_posts[:5],
            "lowest_posts": list(reversed(scored_posts[-5:])) if len(scored_posts) > 1 else [],
            "trends": snapshots,
        }

    def get_ai_performance_analysis(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
    ) -> dict[str, Any]:
        overview = self.get_analytics_overview(owner_id, platform=platform)
        return self._intelligence.analyze_performance(
            overview["posts"],
            overview["trends"],
        )

    # ------------------------------------------------------------------
    # Audience Intelligence (Traceable to Real Interactions)
    # ------------------------------------------------------------------

    def generate_audience_insights(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
    ) -> list[dict[str, Any]]:
        items = self.list_inbox(owner_id, platform=platform, include_archived=True, limit=200)
        generated = self._intelligence.generate_audience_insights(items)
        saved: list[dict[str, Any]] = []
        now = datetime.now(timezone.utc).isoformat()
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for ins in generated:
                ins_id = str(uuid4())
                connection.execute(
                    """
                    INSERT INTO social_audience_insights
                        (id, owner_id, platform, insight_type, title, summary,
                         recommended_action, source_item_ids_json, evidence_count,
                         period_start, period_end)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ins_id,
                        owner_id,
                        ins["platform"],
                        ins["insight_type"],
                        ins["title"],
                        ins["summary"],
                        ins["recommended_action"],
                        json.dumps(ins["source_item_ids"]),
                        ins["evidence_count"],
                        items[-1]["received_at"] if items else now,
                        items[0]["received_at"] if items else now,
                    ),
                )
                saved.append({**ins, "id": ins_id, "created_at": now})
            self._write_audit(
                connection,
                owner_id,
                "social.audience_insights.generated",
                "audience",
                "success",
                {"count": len(saved), "interactions_analyzed": len(items)},
            )
            connection.commit()
        return saved

    def list_audience_insights(self, owner_id: str, limit: int = 30) -> list[dict[str, Any]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM social_audience_insights
                WHERE owner_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (owner_id, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "platform": r["platform"],
                "insight_type": r["insight_type"],
                "title": r["title"],
                "summary": r["summary"],
                "recommended_action": r["recommended_action"],
                "source_item_ids": self._safe_json_list(r["source_item_ids_json"]),
                "evidence_count": r["evidence_count"],
                "period_start": r["period_start"],
                "period_end": r["period_end"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Notifications, Preferences & Follow-up Reminders
    # ------------------------------------------------------------------

    def list_notifications(
        self,
        owner_id: str,
        *,
        unread_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM social_notifications WHERE owner_id = ?"
        params: list[Any] = [owner_id]
        if unread_only:
            sql += " AND is_read = 0"
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._database.connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            {
                "id": r["id"],
                "account_id": r["account_id"],
                "platform": r["platform"],
                "category": r["category"],
                "priority": r["priority"],
                "title": r["title"],
                "body": r["body"],
                "reference_type": r["reference_type"],
                "reference_id": r["reference_id"],
                "is_read": bool(r["is_read"]),
                "follow_up_reminder_id": r["follow_up_reminder_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def mark_notification_read(self, owner_id: str, notification_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE social_notifications SET is_read = 1 WHERE id = ? AND owner_id = ?",
                (notification_id, owner_id),
            )
            connection.commit()
        return cursor.rowcount == 1

    def mark_all_notifications_read(self, owner_id: str) -> int:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "UPDATE social_notifications SET is_read = 1 WHERE owner_id = ? AND is_read = 0",
                (owner_id,),
            )
            connection.commit()
        return cursor.rowcount

    def get_notification_preferences(self, owner_id: str) -> dict[str, Any]:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM social_notification_preferences WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
        if row is None:
            return {
                "enabled_categories": [
                    "new_comment", "new_message", "mention", "important_reply",
                    "collaboration_request", "publish_status", "unanswered_enquiry",
                    "engagement_anomaly", "publish_reminder",
                ],
                "min_priority": "low",
                "desktop_notifications": True,
                "sound_enabled": False,
                "quiet_hours_start": "",
                "quiet_hours_end": "",
                "frequency": "realtime",
            }
        return {
            "enabled_categories": self._safe_json_list(row["enabled_categories_json"]),
            "min_priority": row["min_priority"],
            "desktop_notifications": bool(row["desktop_notifications"]),
            "sound_enabled": bool(row["sound_enabled"]),
            "quiet_hours_start": row["quiet_hours_start"],
            "quiet_hours_end": row["quiet_hours_end"],
            "frequency": row["frequency"],
            "updated_at": row["updated_at"],
        }

    def update_notification_preferences(
        self,
        owner_id: str,
        prefs: dict[str, Any],
    ) -> dict[str, Any]:
        current = self.get_notification_preferences(owner_id)
        merged = {**current, **{k: v for k, v in prefs.items() if v is not None}}
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_notification_preferences
                    (owner_id, enabled_categories_json, min_priority, desktop_notifications,
                     sound_enabled, quiet_hours_start, quiet_hours_end, frequency, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(owner_id) DO UPDATE SET
                    enabled_categories_json = excluded.enabled_categories_json,
                    min_priority = excluded.min_priority,
                    desktop_notifications = excluded.desktop_notifications,
                    sound_enabled = excluded.sound_enabled,
                    quiet_hours_start = excluded.quiet_hours_start,
                    quiet_hours_end = excluded.quiet_hours_end,
                    frequency = excluded.frequency,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    owner_id,
                    json.dumps(merged["enabled_categories"]),
                    merged["min_priority"],
                    int(bool(merged["desktop_notifications"])),
                    int(bool(merged["sound_enabled"])),
                    str(merged.get("quiet_hours_start") or ""),
                    str(merged.get("quiet_hours_end") or ""),
                    merged["frequency"],
                ),
            )
            connection.commit()
        return self.get_notification_preferences(owner_id)

    def create_followup_reminder(
        self,
        owner_id: str,
        inbox_item_id: str,
        *,
        scheduled_at: datetime,
        timezone_name: str = "UTC",
        title: str | None = None,
    ) -> dict[str, object]:
        if self._reminder_service is None:
            raise SocialHubConflictError("Reminder service is not attached.")
        item = self.get_inbox_item(owner_id, inbox_item_id)
        if item is None:
            raise LookupError("Inbox item not found.")
        reminder_title = (title or f"Follow up: {item['sender_name']} on {item['platform']}")[:200]
        reminder = self._reminder_service.create_reminder(
            owner_id,
            title=reminder_title,
            description=str(item["body"])[:500],
            scheduled_at=scheduled_at,
            timezone_name=timezone_name,
        )
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE social_inbox_items SET is_flagged = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND owner_id = ?",
                (inbox_item_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.followup_reminder.created",
                inbox_item_id,
                "success",
                {"reminder_id": reminder["id"]},
            )
            connection.commit()
        return reminder

    # ------------------------------------------------------------------
    # Reports & Exports
    # ------------------------------------------------------------------

    def generate_report(
        self,
        owner_id: str,
        *,
        period_type: str = "weekly",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        payload = self._reports.build_report_payload(
            owner_id,
            period_type=period_type,
            date_from=date_from,
            date_to=date_to,
        )
        report_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_reports
                    (id, owner_id, period_type, date_from, date_to,
                     data_sources_json, unavailable_metrics_json, report_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    owner_id,
                    period_type,
                    payload["date_from"],
                    payload["date_to"],
                    json.dumps(payload["data_sources"]),
                    json.dumps(payload["unavailable_metrics"]),
                    json.dumps(payload),
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.report.generated",
                report_id,
                "success",
                {"period_type": period_type},
            )
            connection.commit()
        return {"id": report_id, **payload}

    def list_reports(self, owner_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM social_reports WHERE owner_id = ? ORDER BY created_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "period_type": r["period_type"],
                "date_from": r["date_from"],
                "date_to": r["date_to"],
                "data_sources": self._safe_json_list(r["data_sources_json"]),
                "unavailable_metrics": self._safe_json_list(r["unavailable_metrics_json"]),
                **self._safe_json_dict(r["report_json"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def get_report(self, owner_id: str, report_id: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            r = connection.execute(
                "SELECT * FROM social_reports WHERE id = ? AND owner_id = ?",
                (report_id, owner_id),
            ).fetchone()
        if r is None:
            return None
        return {
            "id": r["id"],
            "period_type": r["period_type"],
            "date_from": r["date_from"],
            "date_to": r["date_to"],
            "data_sources": self._safe_json_list(r["data_sources_json"]),
            "unavailable_metrics": self._safe_json_list(r["unavailable_metrics_json"]),
            **self._safe_json_dict(r["report_json"]),
            "created_at": r["created_at"],
        }

    def export_report(
        self,
        owner_id: str,
        report_id: str,
        fmt: str,
    ) -> tuple[bytes, str, str] | None:
        report = self.get_report(owner_id, report_id)
        if report is None:
            return None
        normalized = fmt.lower().strip()
        if normalized == "csv":
            return self._reports.export_csv(report), "text/csv; charset=utf-8", f"marda-social-report-{report_id[:8]}.csv"
        if normalized in {"xlsx", "excel"}:
            return (
                self._reports.export_xlsx(report),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                f"marda-social-report-{report_id[:8]}.xlsx",
            )
        if normalized == "pdf":
            return self._reports.export_pdf(report), "application/pdf", f"marda-social-report-{report_id[:8]}.pdf"
        raise SocialHubConflictError("Export format must be pdf, csv, or xlsx.")

    # ------------------------------------------------------------------
    # Automation Policies, Owner Profile & AI Manager Agent
    # ------------------------------------------------------------------

    def list_automation_policies(self, owner_id: str) -> list[dict[str, Any]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM social_automation_policies WHERE owner_id = ? ORDER BY platform, account_id",
                (owner_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "account_id": r["account_id"],
                "platform": r["platform"],
                "enabled": bool(r["enabled"]),
                "permitted_categories": self._safe_json_list(r["permitted_categories_json"]),
                "blocked_categories": list(HARD_BLOCKED_RISK_CATEGORIES),
                "require_owner_review": bool(r["require_owner_review"]),
                "max_replies_per_hour": r["max_replies_per_hour"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def upsert_automation_policy(
        self,
        owner_id: str,
        *,
        platform: str,
        account_id: str = "*",
        enabled: bool = False,
        permitted_categories: list[str] | None = None,
        require_owner_review: bool = True,
        max_replies_per_hour: int = 5,
    ) -> dict[str, Any]:
        self._registry.get(platform)
        # Never permit any hard-blocked high-risk category in automation rules.
        safe_permitted = [
            c for c in (permitted_categories or [])
            if c not in HARD_BLOCKED_RISK_CATEGORIES
        ]
        policy_id = str(uuid4())
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_automation_policies
                    (id, owner_id, account_id, platform, enabled, permitted_categories_json,
                     blocked_categories_json, require_owner_review, max_replies_per_hour, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(owner_id, platform, account_id) DO UPDATE SET
                    enabled = excluded.enabled,
                    permitted_categories_json = excluded.permitted_categories_json,
                    blocked_categories_json = excluded.blocked_categories_json,
                    require_owner_review = excluded.require_owner_review,
                    max_replies_per_hour = excluded.max_replies_per_hour,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    policy_id,
                    owner_id,
                    account_id,
                    platform,
                    int(enabled),
                    json.dumps(safe_permitted),
                    json.dumps(list(HARD_BLOCKED_RISK_CATEGORIES)),
                    int(require_owner_review),
                    max(1, min(max_replies_per_hour, 50)),
                ),
            )
            self._write_audit(
                connection,
                owner_id,
                "social.automation_policy.updated",
                f"{platform}:{account_id}",
                "success",
                {"enabled": enabled, "permitted_categories": safe_permitted},
            )
            connection.commit()
        return next(
            p for p in self.list_automation_policies(owner_id)
            if p["platform"] == platform and p["account_id"] == account_id
        )

    def revoke_automation_policy(self, owner_id: str, policy_id: str) -> bool:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE social_automation_policies
                SET enabled = 0, require_owner_review = 1, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (policy_id, owner_id),
            )
            if cursor.rowcount:
                self._write_audit(
                    connection,
                    owner_id,
                    "social.automation_policy.revoked",
                    policy_id,
                    "revoked",
                    {},
                )
            connection.commit()
        return cursor.rowcount == 1

    def can_auto_reply(self, owner_id: str, inbox_item: dict[str, Any]) -> tuple[bool, str]:
        risk = str(inbox_item.get("risk_category") or "")
        if risk or inbox_item.get("intent") == "high_risk":
            return False, f"Hard-blocked high-risk category ({risk or 'high_risk'}); escalated to owner."
        policies = [
            p for p in self.list_automation_policies(owner_id)
            if p["platform"] == inbox_item.get("platform")
            and p["account_id"] in {inbox_item.get("account_id"), "*"}
            and p["enabled"]
            and not p["require_owner_review"]
        ]
        if not policies:
            return False, "Owner explicit approval is required (no active auto-reply policy)."
        policy = policies[0]
        intent = str(inbox_item.get("intent") or "general")
        if intent not in policy["permitted_categories"]:
            return False, f"Intent '{intent}' is not in permitted low-risk categories."
        return True, "Permitted by explicit low-risk automation policy."

    def get_owner_profile(self, owner_id: str) -> dict[str, Any]:
        return self._intelligence.get_owner_profile(owner_id)

    def update_owner_profile(
        self,
        owner_id: str,
        *,
        professional_bio: str = "",
        expertise_topics: list[str] | None = None,
        default_tone: str = "professional",
        platform_tones: dict[str, str] | None = None,
        signature_notes: str = "",
    ) -> dict[str, Any]:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO social_owner_profile
                    (owner_id, professional_bio, expertise_topics_json, default_tone,
                     platform_tones_json, signature_notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(owner_id) DO UPDATE SET
                    professional_bio = excluded.professional_bio,
                    expertise_topics_json = excluded.expertise_topics_json,
                    default_tone = excluded.default_tone,
                    platform_tones_json = excluded.platform_tones_json,
                    signature_notes = excluded.signature_notes,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    owner_id,
                    professional_bio.strip(),
                    json.dumps(expertise_topics or []),
                    default_tone if default_tone in RESPONSE_STYLES else "professional",
                    json.dumps(platform_tones or {}),
                    signature_notes.strip(),
                ),
            )
            self._write_audit(connection, owner_id, "social.owner_profile.updated", owner_id, "success", {})
            connection.commit()
        return self.get_owner_profile(owner_id)

    def get_communication_digest(
        self,
        owner_id: str,
        *,
        period: str = "morning",
        platform: str | None = None,
        account_id: str | None = None,
        sync_first: bool = False,
        tz_name: str = "UTC",
    ) -> dict[str, Any]:
        """Summarize messages & filter urgent items separately per connected social/email account."""
        chosen_period = period if period in {"morning", "day_long", "all_unread"} else "morning"
        sync_warnings: list[str] = []
        accounts = self.list_accounts(owner_id)
        matching_accounts = [
            a for a in accounts
            if (not platform or str(a.get("platform")).lower() == platform.lower())
            and (not account_id or str(a.get("id")) == account_id)
        ]
        if sync_first:
            for acc in matching_accounts:
                if acc.get("connection_status") == "connected":
                    try:
                        res = self.sync_account(owner_id, str(acc["id"]))
                        for w in res.get("warnings") or []:
                            sync_warnings.append(f"{acc['display_name']} ({acc['platform']}): {w}")
                    except Exception as exc:  # noqa: BLE001
                        sync_warnings.append(f"{acc['display_name']} ({acc['platform']}): {exc}")
            accounts = self.list_accounts(owner_id)
            matching_accounts = [
                a for a in accounts
                if (not platform or str(a.get("platform")).lower() == platform.lower())
                and (not account_id or str(a.get("id")) == account_id)
            ]

        zone = get_zone(tz_name)
        now_local = datetime.now(zone)
        today_local = now_local.date()
        if chosen_period == "morning":
            since_local = datetime.combine(today_local - timedelta(days=1), datetime.min.time(), tzinfo=zone) + timedelta(hours=18)
            since_iso = since_local.astimezone(timezone.utc).isoformat()
        elif chosen_period == "day_long":
            since_local = datetime.combine(today_local, datetime.min.time(), tzinfo=zone)
            since_iso = since_local.astimezone(timezone.utc).isoformat()
        else:
            since_iso = ""

        all_items = self.list_inbox(
            owner_id,
            platform=platform,
            account_id=account_id,
            unread=True if chosen_period == "all_unread" else None,
            limit=400,
        )

        def _is_automated_bulk(it: dict[str, Any]) -> bool:
            sender = f"{it.get('sender_name') or ''} {it.get('sender_handle') or ''} {it.get('sender_external_id') or ''}".lower()
            body = str(it.get("body") or "").lower()
            bulk_senders = (
                "noreply",
                "no-reply",
                "donotreply",
                "facebookmail.com",
                "notifications@",
                "mailer-daemon",
                "newsletter",
                "mail.consensus.app",
                "communitymatrimony.com",
            )
            if any(tok in sender for tok in bulk_senders):
                return True
            if "unsubscribe" in body and str(it.get("priority") or "normal").lower() == "normal":
                return True
            return False

        def _is_urgent(it: dict[str, Any]) -> bool:
            prio = str(it.get("priority") or "").lower()
            if prio in {"urgent", "high"}:
                return True
            if _is_automated_bulk(it):
                return False
            return (
                bool(it.get("escalated_to_owner"))
                or (bool(it.get("requires_response")) and not bool(it.get("is_answered")) and not bool(it.get("is_read")))
            )

        def _in_period(it: dict[str, Any]) -> bool:
            if chosen_period == "all_unread":
                return not bool(it.get("is_read")) or not bool(it.get("is_answered"))
            recv = str(it.get("received_at") or "")
            if recv >= since_iso:
                return True
            return _is_urgent(it) and not bool(it.get("is_answered"))

        by_acc_items: dict[str, list[dict[str, Any]]] = {}
        for it in all_items:
            if _in_period(it):
                by_acc_items.setdefault(str(it["account_id"]), []).append(it)

        by_account: list[dict[str, Any]] = []
        all_urgent: list[dict[str, Any]] = []
        total_msgs = 0
        total_unread = 0

        for acc in matching_accounts:
            aid = str(acc["id"])
            acc_items = by_acc_items.get(aid, [])
            acc_items.sort(
                key=lambda x: (_PRIORITY_RANK.get(str(x.get("priority") or "normal"), 1), str(x.get("received_at") or "")),
                reverse=True,
            )
            urgent_list = [x for x in acc_items if _is_urgent(x)]
            unread_count = sum(1 for x in acc_items if not x.get("is_read"))
            unanswered_count = sum(1 for x in acc_items if not x.get("is_answered"))
            high_count = sum(1 for x in acc_items if str(x.get("priority")) in {"urgent", "high"})

            total_msgs += len(acc_items)
            total_unread += unread_count

            def _compact(x: dict[str, Any]) -> dict[str, Any]:
                return {
                    "id": x["id"],
                    "account_id": aid,
                    "account_name": acc.get("display_name") or acc.get("account_identifier"),
                    "platform": x["platform"],
                    "item_type": x["item_type"],
                    "sender_name": x.get("sender_name") or "",
                    "sender_handle": x.get("sender_handle") or "",
                    "subject": x.get("related_post_excerpt") or "",
                    "body_preview": str(x.get("body") or "")[:240],
                    "received_at": x.get("received_at") or "",
                    "priority": x.get("priority") or "normal",
                    "intent": x.get("intent") or "general",
                    "is_read": bool(x.get("is_read")),
                    "is_answered": bool(x.get("is_answered")),
                    "requires_response": bool(x.get("requires_response")),
                    "original_url": x.get("original_url") or "",
                    "links": (x.get("links") or [])[:5],
                }

            compact_urgent = [_compact(u) for u in urgent_list]
            all_urgent.extend(compact_urgent)
            top_topics = []
            for m in acc_items[:3]:
                lbl = m.get("related_post_excerpt") or str(m.get("body") or "").splitlines()[0][:60]
                if lbl and lbl not in top_topics:
                    top_topics.append(lbl)
            summary_txt = (
                f"{len(acc_items)} message(s) ({unread_count} unread, {len(urgent_list)} urgent/actionable)"
                + (f": {'; '.join(top_topics[:2])}" if top_topics else ".")
            )
            by_account.append(
                {
                    "account_id": aid,
                    "platform": acc["platform"],
                    "display_name": acc.get("display_name") or acc.get("account_identifier"),
                    "account_identifier": acc.get("account_identifier"),
                    "connection_status": acc.get("connection_status"),
                    "total_messages": len(acc_items),
                    "unread_count": unread_count,
                    "unanswered_count": unanswered_count,
                    "urgent_count": len(urgent_list),
                    "high_priority_count": high_count,
                    "urgent_items": compact_urgent[:15],
                    "recent_items": [_compact(r) for r in acc_items[:8]],
                    "summary": summary_txt,
                }
            )

        all_urgent.sort(
            key=lambda x: (_PRIORITY_RANK.get(str(x.get("priority") or "normal"), 1), str(x.get("received_at") or "")),
            reverse=True,
        )
        return {
            "period": chosen_period,
            "date": today_local.isoformat(),
            "timezone": tz_name,
            "accounts_total": len(matching_accounts),
            "accounts_connected": sum(1 for a in matching_accounts if a.get("connection_status") == "connected"),
            "total_messages": total_msgs,
            "total_unread": total_unread,
            "total_urgent": len(all_urgent),
            "urgent_items": all_urgent[:30],
            "by_account": by_account,
            "sync_warnings": sync_warnings,
        }

    def ai_assess_inbox_item(
        self,
        owner_id: str,
        item_id: str,
        *,
        gemini_agent: Any | None = None,
        style: str = "professional",
    ) -> dict[str, Any] | None:
        """Assess urgency, extract action points, and draft a reply using Gemini when available."""
        item = self.get_inbox_item(owner_id, item_id)
        if item is None:
            return None
        chosen_style = style if style in RESPONSE_STYLES else "professional"
        profile = self.get_owner_profile(owner_id)
        assessment: dict[str, Any] = {
            "urgency_level": str(item.get("priority") or "normal"),
            "urgency_reason": (
                f"Intent: {item.get('intent')}, requires_response={item.get('requires_response')}, sentiment={item.get('sentiment')}"
            ),
            "summary": str(item.get("body") or "")[:320],
            "key_actions": ["Review message and approve reply" if item.get("requires_response") else "Mark read or archive"],
            "ai_powered": False,
        }
        custom_draft: str | None = None

        if gemini_agent is not None:
            prompt = (
                "Analyze this real incoming message and respond ONLY with JSON containing keys: "
                '"urgency_level" (low|normal|high|urgent), "urgency_reason" (1 sentence), '
                '"summary" (2 concise sentences), "key_actions" (list of 1-3 short action strings), '
                '"recommended_reply_draft" (polite grounded reply draft in style ' + chosen_style + ").\n\n"
                f"Platform: {item['platform']} | Account: {item['account_name']}\n"
                f"From: {item['sender_name']} ({item.get('sender_handle') or ''})\n"
                f"Subject/Context: {item.get('related_post_excerpt') or ''}\n"
                f"Message:\n{str(item.get('body') or '')[:3500]}"
            )
            txt = _invoke_gemini_text(
                gemini_agent,
                prompt=prompt,
                system_instruction="You are MARDA's communication assistant. Be accurate, never invent facts, output valid JSON only.",
                response_mime_type="application/json",
            )
            if txt and "{" in txt and "}" in txt:
                try:
                    parsed = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
                    if isinstance(parsed, dict):
                        assessment["urgency_level"] = str(parsed.get("urgency_level") or assessment["urgency_level"]).lower()
                        assessment["urgency_reason"] = str(parsed.get("urgency_reason") or assessment["urgency_reason"])
                        assessment["summary"] = str(parsed.get("summary") or assessment["summary"])
                        if isinstance(parsed.get("key_actions"), list):
                            assessment["key_actions"] = [str(a) for a in parsed["key_actions"][:4] if str(a).strip()]
                        if parsed.get("recommended_reply_draft"):
                            custom_draft = str(parsed["recommended_reply_draft"]).strip()
                        assessment["ai_powered"] = True
                except ValueError as exc:
                    logger.warning("Gemini inbox assessment JSON parse failed: %s", exc)

        reply_mode = "private" if item.get("item_type") in {"direct_message", "email"} else "public"
        draft = self.create_response_draft(
            owner_id,
            item_id,
            style=chosen_style,
            reply_mode=reply_mode,
            custom_text=custom_draft,
        )
        return {
            "inbox_item_id": item_id,
            "account_name": item.get("account_name"),
            "platform": item.get("platform"),
            "assessment": assessment,
            "response_draft": draft,
            "owner_profile_tone": profile.get("default_tone"),
        }

    def execute_manager_command(self, owner_id: str, command: str) -> dict[str, Any]:
        res = self._agent.execute_command(owner_id, command)
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_audit(
                connection,
                owner_id,
                "social.assistant.command",
                "agent",
                "success",
                {"command": command[:160]},
            )
            connection.commit()
        return res

    # ------------------------------------------------------------------
    # Audit History
    # ------------------------------------------------------------------

    def list_audit_events(
        self,
        owner_id: str,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, event_type, subject, outcome, details, created_at
                FROM audit_events
                WHERE owner_id = ? AND event_type LIKE 'social.%'
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (owner_id, limit),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "event_type": row["event_type"],
                "subject": row["subject"],
                "outcome": row["outcome"],
                "details": json.loads(row["details"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # Private Helpers
    # ------------------------------------------------------------------

    def _adapter_for(self, platform: str) -> Any:
        adapter = self._registry.get(platform)
        if (
            platform == "gmail"
            and getattr(adapter, "_http_transport", None) is None
            and self._gmail_service is not None
            and getattr(self._gmail_service, "_http_transport", None) is not None
        ):
            adapter._http_transport = self._gmail_service._http_transport
        return adapter

    def _fetch_adapter_profile(
        self,
        owner_id: str,
        adapter: Any,
        access_token: str,
        *,
        account_id: str | None = None,
        external_id_hint: str = "",
    ) -> dict[str, Any]:
        if adapter.platform == "whatsapp":
            return adapter.fetch_profile(access_token, phone_number_id_hint=external_id_hint)
        try:
            return adapter.fetch_profile(access_token)
        except PlatformAdapterError:
            if adapter.platform != "youtube" or not hasattr(adapter, "fetch_channel_by_id"):
                raise
            candidate = external_id_hint.strip() if external_id_hint.strip().startswith("UC") else ""
            if not candidate:
                with self._database.connect() as connection:
                    if account_id:
                        row = connection.execute(
                            "SELECT account_identifier, metadata_json FROM connected_accounts WHERE id = ? AND owner_id = ?",
                            (account_id, owner_id),
                        ).fetchone()
                        if row is not None:
                            meta = self._safe_json_dict(row["metadata_json"])
                            for val in (meta.get("external_id"), row["account_identifier"]):
                                s = str(val or "").strip()
                                if s.startswith("UC"):
                                    candidate = s
                                    break
                    if not candidate:
                        rows = connection.execute(
                            """
                            SELECT account_identifier, metadata_json
                            FROM connected_accounts
                            WHERE platform = 'youtube' AND owner_id = ?
                            ORDER BY updated_at DESC
                            """,
                            (owner_id,),
                        ).fetchall()
                        for row in rows:
                            meta = self._safe_json_dict(row["metadata_json"])
                            for val in (meta.get("external_id"), row["account_identifier"]):
                                s = str(val or "").strip()
                                if s.startswith("UC"):
                                    candidate = s
                                    break
                            if candidate:
                                break
            if not candidate:
                raise
            return adapter.fetch_channel_by_id(access_token, candidate)

    def _upsert_authenticated_account(
        self,
        *,
        owner_id: str,
        platform: str,
        account_id: str | None,
        auth_method: str,
        profile: dict[str, Any],
        token_bundle: dict[str, Any],
        metadata: dict[str, Any] | None = None,
        identifier_override: str | None = None,
        skip_credential_store: bool = False,
    ) -> dict[str, object]:
        adapter = self._registry.get(platform)
        ext_id = str(profile.get("external_id") or identifier_override or "")
        identifier = str(identifier_override or profile.get("username") or ext_id or platform)
        display_name = str(profile.get("display_name") or identifier)
        scopes = list(token_bundle.get("scopes") or adapter.default_scopes)
        merged_meta = {"external_id": ext_id, **(metadata or {})}
        caps = adapter.discover_capabilities(scopes, auth_status="authenticated")

        with self._database.connect() as connection:
            existing = None
            if account_id:
                existing = connection.execute(
                    "SELECT id FROM connected_accounts WHERE id = ? AND owner_id = ?",
                    (account_id, owner_id),
                ).fetchone()
            if existing is None:
                existing = connection.execute(
                    "SELECT id FROM connected_accounts WHERE platform = ? AND account_identifier = ? AND owner_id = ?",
                    (platform, identifier, owner_id),
                ).fetchone()
            if existing is None and ext_id and ext_id != identifier:
                existing = connection.execute(
                    "SELECT id FROM connected_accounts WHERE platform = ? AND account_identifier = ? AND owner_id = ?",
                    (platform, ext_id, owner_id),
                ).fetchone()

            target_id = existing["id"] if existing else (account_id or str(uuid4()))
            cred_ref = f"social.account_tokens.{owner_id}.{target_id}"

        if not skip_credential_store:
            self._store_secret_json(cred_ref, token_bundle)

        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if existing is None:
                connection.execute(
                    """
                    INSERT INTO connected_accounts
                        (id, owner_id, platform, account_identifier, display_name,
                         username, profile_image_url, profile_url, granted_scopes,
                         connection_status, auth_status, auth_method, credential_ref,
                         token_expires_at, has_refresh_token, followers_count,
                         api_limitations, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'connected', 'authenticated', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_id,
                        owner_id,
                        platform,
                        identifier,
                        display_name,
                        str(profile.get("username") or identifier),
                        str(profile.get("profile_image_url") or ""),
                        str(profile.get("profile_url") or ""),
                        json.dumps(scopes),
                        auth_method,
                        None if skip_credential_store else cred_ref,
                        token_bundle.get("expires_at"),
                        1 if token_bundle.get("refresh_token") else 0,
                        profile.get("followers_count"),
                        json.dumps(list(adapter.api_limitations)),
                        json.dumps(merged_meta),
                    ),
                )
            else:
                connection.execute(
                    """
                    UPDATE connected_accounts
                    SET display_name = ?, username = ?, profile_image_url = ?,
                        profile_url = ?, granted_scopes = ?, connection_status = 'connected',
                        auth_status = 'authenticated', auth_method = ?, credential_ref = ?,
                        token_expires_at = ?, has_refresh_token = ?,
                        followers_count = COALESCE(?, followers_count),
                        last_error = '', api_limitations = ?, metadata_json = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ? AND owner_id = ?
                    """,
                    (
                        display_name,
                        str(profile.get("username") or identifier),
                        str(profile.get("profile_image_url") or ""),
                        str(profile.get("profile_url") or ""),
                        json.dumps(scopes),
                        auth_method,
                        None if skip_credential_store else cred_ref,
                        token_bundle.get("expires_at"),
                        1 if token_bundle.get("refresh_token") else 0,
                        profile.get("followers_count"),
                        json.dumps(list(adapter.api_limitations)),
                        json.dumps(merged_meta),
                        target_id,
                        owner_id,
                    ),
                )
            self._store_capabilities(connection, target_id, caps)
            self._write_audit(
                connection,
                owner_id,
                "social.account.connected",
                target_id,
                "success",
                {"platform": platform, "auth_method": auth_method},
            )
            connection.commit()

        acc = self.get_account(owner_id, target_id)
        assert acc is not None
        return acc

    def _sync_gmail_account(
        self,
        owner_id: str,
        row: sqlite3.Row,
        sync_id: str,
    ) -> dict[str, object]:
        if self._gmail_service is None:
            raise SocialHubConflictError("Gmail service is unavailable.")
        messages = self._gmail_service.list_messages(limit=25)
        new_items: list[dict[str, Any]] = []
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for msg in messages:
                detail = self._gmail_service.get_message(msg["id"])
                thread_id = str(detail.get("thread_id") or msg.get("thread_id") or msg["id"])
                received_at = str(
                    detail.get("internal_date_iso")
                    or msg.get("internal_date_iso")
                    or datetime.now(timezone.utc).isoformat()
                )
                orig_url = str(
                    detail.get("original_url")
                    or msg.get("original_url")
                    or f"https://mail.google.com/mail/u/0/#inbox/{msg['id']}"
                )
                is_read = bool(detail.get("is_read")) if "is_read" in detail else bool(msg.get("is_read", False))
                created = self._upsert_inbox_item(
                    connection,
                    owner_id,
                    row["id"],
                    "gmail",
                    {
                        "item_type": "email",
                        "conversation_type": "email_thread",
                        "external_id": msg["id"],
                        "external_thread_id": f"gmail:{thread_id}",
                        "related_post_excerpt": detail.get("subject") or msg.get("subject") or "",
                        "sender_external_id": msg.get("from", ""),
                        "sender_name": msg.get("from", "Gmail Sender"),
                        "sender_handle": self._extract_email(msg.get("from", "")),
                        "body": f"{detail.get('subject', '')}\n\n{detail.get('body', msg.get('snippet', ''))}".strip(),
                        "received_at": received_at,
                        "original_url": orig_url,
                        "is_read": is_read,
                        "extra_metadata": {
                            "thread_id": thread_id,
                            "rfc_message_id": detail.get("rfc_message_id") or msg.get("rfc_message_id") or "",
                            "subject": detail.get("subject") or msg.get("subject") or "",
                            "to": detail.get("to") or msg.get("to") or "",
                            "html_body": detail.get("html_body") or "",
                            "links": detail.get("links") or [],
                        },
                    },
                )
                if created is not None:
                    new_items.append(created)
            now_iso = datetime.now(timezone.utc).isoformat()
            connection.execute(
                "UPDATE connected_accounts SET last_synced_at = ?, last_error = '', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (now_iso, row["id"]),
            )
            connection.execute(
                "UPDATE social_sync_runs SET status = 'succeeded', items_fetched = ?, items_new = ?, completed_at = ? WHERE id = ?",
                (len(messages), len(new_items), now_iso, sync_id),
            )
            connection.commit()
        for it in new_items:
            self._notify_for_inbox_item(owner_id, it)
        return {
            "sync_id": sync_id,
            "account_id": row["id"],
            "platform": "gmail",
            "status": "succeeded",
            "items_fetched": len(messages),
            "items_new": len(new_items),
            "rate_limit_reset_at": None,
            "error_message": "",
            "warnings": [],
        }

    def _upsert_synced_post(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        account_id: str,
        platform: str,
        post: dict[str, Any],
    ) -> str:
        ext_id = str(post["external_post_id"])
        existing = connection.execute(
            "SELECT id FROM social_posts WHERE account_id = ? AND external_post_id = ?",
            (account_id, ext_id),
        ).fetchone()
        if existing is not None:
            connection.execute(
                """
                UPDATE social_posts
                SET title = ?, content = ?, external_url = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (post.get("title", ""), post.get("content", ""), post.get("external_url", ""), existing["id"]),
            )
            return existing["id"]
        pid = str(uuid4())
        connection.execute(
            """
            INSERT INTO social_posts
                (id, owner_id, account_id, external_post_id, platform, title, content,
                 status, idempotency_key, external_url, published_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'published', ?, ?, ?)
            """,
            (
                pid,
                owner_id,
                account_id,
                ext_id,
                platform,
                post.get("title", ""),
                post.get("content", ""),
                f"sync:{account_id}:{ext_id}",
                post.get("external_url", ""),
                post.get("published_at"),
            ),
        )
        return pid

    def _record_post_metrics(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        account_id: str,
        post_id: str,
        platform: str,
        metrics: dict[str, Any],
    ) -> None:
        likes = metrics.get("likes")
        comments_count = metrics.get("comments_count")
        shares = metrics.get("shares")
        impressions = metrics.get("impressions")
        views = metrics.get("views")
        denom = impressions or views
        eng_rate = metrics.get("engagement_rate")
        if eng_rate is None and denom and (likes is not None or comments_count is not None or shares is not None):
            eng_rate = round(((likes or 0) + (comments_count or 0) + (shares or 0)) / denom * 100.0, 2)
        connection.execute(
            """
            INSERT INTO social_post_metrics
                (id, owner_id, account_id, post_id, platform, impressions, reach,
                 likes, comments_count, shares, views, watch_time_seconds, clicks, engagement_rate)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                owner_id,
                account_id,
                post_id,
                platform,
                impressions,
                metrics.get("reach"),
                likes,
                comments_count,
                shares,
                views,
                metrics.get("watch_time_seconds"),
                metrics.get("clicks"),
                eng_rate,
            ),
        )

    def _upsert_inbox_item(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        account_id: str,
        platform: str,
        raw: dict[str, Any],
    ) -> dict[str, Any] | None:
        ext_id = str(raw["external_id"])
        existing = connection.execute(
            "SELECT id, original_url, analysis_json, body FROM social_inbox_items WHERE account_id = ? AND external_id = ?",
            (account_id, ext_id),
        ).fetchone()
        if existing is not None:
            extra = raw.get("extra_metadata") if isinstance(raw.get("extra_metadata"), dict) else {}
            cur_analysis = self._safe_json_dict(existing["analysis_json"])
            needs_backfill = (
                (bool(raw.get("original_url")) and not existing["original_url"])
                or ("html_body" not in cur_analysis and "html_body" in extra)
                or ("links" not in cur_analysis and "links" in extra)
            )
            if needs_backfill:
                merged_analysis = {**cur_analysis, **extra}
                next_url = str(raw.get("original_url") or existing["original_url"] or "")
                next_recv = str(raw.get("received_at") or "")
                if next_recv:
                    connection.execute(
                        """
                        UPDATE social_inbox_items
                        SET original_url = ?, received_at = ?, analysis_json = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (next_url, next_recv, json.dumps(merged_analysis), existing["id"]),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE social_inbox_items
                        SET original_url = ?, analysis_json = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE id = ?
                        """,
                        (next_url, json.dumps(merged_analysis), existing["id"]),
                    )
            return None

        thread_id = str(raw.get("external_thread_id") or f"{platform}:{account_id}:{ext_id}")
        conv = connection.execute(
            "SELECT id FROM social_conversations WHERE account_id = ? AND external_thread_id = ?",
            (account_id, thread_id),
        ).fetchone()
        if conv is None:
            conv_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO social_conversations
                    (id, owner_id, account_id, platform, external_thread_id, conversation_type,
                     participant_external_id, participant_name, participant_handle,
                     participant_profile_url, related_post_id, subject, last_message_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conv_id,
                    owner_id,
                    account_id,
                    platform,
                    thread_id,
                    raw.get("conversation_type") or raw.get("item_type", "comment"),
                    raw.get("sender_external_id", ""),
                    raw.get("sender_name", ""),
                    raw.get("sender_handle", ""),
                    raw.get("sender_profile_url", ""),
                    raw.get("related_post_id"),
                    raw.get("related_post_excerpt", "")[:160],
                    raw.get("received_at") or datetime.now(timezone.utc).isoformat(),
                ),
            )
        else:
            conv_id = conv["id"]
            connection.execute(
                "UPDATE social_conversations SET last_message_at = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (raw.get("received_at") or datetime.now(timezone.utc).isoformat(), conv_id),
            )

        analysis = self._intelligence.analyze_interaction({**raw, "platform": platform})
        if isinstance(raw.get("extra_metadata"), dict):
            analysis.update(raw["extra_metadata"])
        item_id = str(uuid4())
        received_at = str(raw.get("received_at") or datetime.now(timezone.utc).isoformat())
        is_read_flag = 1 if raw.get("is_read") else 0
        connection.execute(
            """
            INSERT INTO social_inbox_items
                (id, owner_id, account_id, conversation_id, platform, item_type,
                 external_id, parent_external_id, related_post_id, related_post_excerpt,
                 sender_external_id, sender_name, sender_handle, sender_profile_url,
                 body, received_at, original_url, is_read, priority, sentiment, intent, topic,
                 requires_response, is_question, is_opportunity, requires_technical,
                 is_spam, risk_category, analysis_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                owner_id,
                account_id,
                conv_id,
                platform,
                raw.get("item_type", "comment"),
                ext_id,
                raw.get("parent_external_id", ""),
                raw.get("related_post_id"),
                raw.get("related_post_excerpt", ""),
                raw.get("sender_external_id", ""),
                raw.get("sender_name", ""),
                raw.get("sender_handle", ""),
                raw.get("sender_profile_url", ""),
                raw.get("body", ""),
                received_at,
                raw.get("original_url", ""),
                is_read_flag,
                analysis["priority"],
                analysis["sentiment"],
                analysis["intent"],
                analysis["topic"],
                int(analysis["requires_response"]),
                int(analysis["is_question"]),
                int(analysis["is_opportunity"]),
                int(analysis["requires_technical"]),
                int(analysis["is_spam"]),
                analysis["risk_category"],
                json.dumps(analysis),
            ),
        )
        return {
            "id": item_id,
            "account_id": account_id,
            "platform": platform,
            "item_type": raw.get("item_type", "comment"),
            "sender_name": raw.get("sender_name", ""),
            "body": raw.get("body", ""),
            "priority": analysis["priority"],
            "intent": analysis["intent"],
            "is_opportunity": analysis["is_opportunity"],
            "risk_category": analysis["risk_category"],
        }

    def _upsert_analytics_snapshot(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        account_id: str,
        platform: str,
        analytics: dict[str, Any],
    ) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        connection.execute(
            """
            INSERT INTO social_analytics_snapshots
                (id, owner_id, account_id, platform, snapshot_date, followers_count,
                 followers_delta, impressions, reach, likes, comments_count, shares,
                 views, watch_time_seconds, clicks, engagement_rate, unavailable_metrics_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_id, snapshot_date) DO UPDATE SET
                followers_count = COALESCE(excluded.followers_count, social_analytics_snapshots.followers_count),
                impressions = COALESCE(excluded.impressions, social_analytics_snapshots.impressions),
                reach = COALESCE(excluded.reach, social_analytics_snapshots.reach),
                likes = COALESCE(excluded.likes, social_analytics_snapshots.likes),
                comments_count = COALESCE(excluded.comments_count, social_analytics_snapshots.comments_count),
                shares = COALESCE(excluded.shares, social_analytics_snapshots.shares),
                views = COALESCE(excluded.views, social_analytics_snapshots.views),
                watch_time_seconds = COALESCE(excluded.watch_time_seconds, social_analytics_snapshots.watch_time_seconds),
                clicks = COALESCE(excluded.clicks, social_analytics_snapshots.clicks),
                engagement_rate = COALESCE(excluded.engagement_rate, social_analytics_snapshots.engagement_rate),
                unavailable_metrics_json = excluded.unavailable_metrics_json,
                captured_at = CURRENT_TIMESTAMP
            """,
            (
                str(uuid4()),
                owner_id,
                account_id,
                platform,
                today,
                analytics.get("followers_count"),
                analytics.get("followers_delta"),
                analytics.get("impressions"),
                analytics.get("reach"),
                analytics.get("likes"),
                analytics.get("comments_count"),
                analytics.get("shares"),
                analytics.get("views"),
                analytics.get("watch_time_seconds"),
                analytics.get("clicks"),
                analytics.get("engagement_rate"),
                json.dumps(analytics.get("unavailable_metrics") or []),
            ),
        )

    def _notify_for_inbox_item(self, owner_id: str, item: dict[str, Any]) -> None:
        if item.get("is_opportunity"):
            category = "collaboration_request"
        elif item.get("item_type") in {"direct_message", "email"}:
            category = "new_message"
        elif item.get("item_type") == "mention":
            category = "mention"
        else:
            category = "new_comment"

        self._create_notification(
            owner_id,
            account_id=item.get("account_id"),
            platform=str(item.get("platform") or "system"),
            category=category,
            priority=str(item.get("priority") or "normal"),
            title=f"New {str(item.get('item_type', 'item')).replace('_', ' ')} on {item.get('platform')}",
            body=f"{item.get('sender_name', 'Someone')}: {str(item.get('body', ''))[:140]}",
            event_key=f"inbox:{item['id']}",
            reference_type="inbox_item",
            reference_id=str(item["id"]),
        )

    def _create_notification(
        self,
        owner_id: str,
        *,
        account_id: str | None,
        platform: str,
        category: str,
        priority: str,
        title: str,
        body: str,
        event_key: str,
        reference_type: str = "",
        reference_id: str = "",
    ) -> None:
        prefs = self.get_notification_preferences(owner_id)
        if category not in prefs["enabled_categories"]:
            return
        if _PRIORITY_RANK.get(priority, 1) < _PRIORITY_RANK.get(prefs["min_priority"], 0):
            return

        notif_id = str(uuid4())
        inserted = False
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT INTO social_notifications
                    (id, owner_id, account_id, platform, category, priority,
                     title, body, event_key, reference_type, reference_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_key) DO NOTHING
                """,
                (
                    notif_id,
                    owner_id,
                    account_id,
                    platform,
                    category,
                    priority,
                    title,
                    body,
                    event_key,
                    reference_type,
                    reference_id,
                ),
            )
            inserted = cursor.rowcount == 1
            connection.commit()

        if inserted and self._event_broker is not None and not self._is_quiet_hours(prefs):
            self._event_broker.publish_all(
                "social.notification",
                {
                    "id": notif_id,
                    "platform": platform,
                    "category": category,
                    "priority": priority,
                    "title": title,
                    "body": body,
                    "reference_type": reference_type,
                    "reference_id": reference_id,
                },
            )

    @staticmethod
    def _is_quiet_hours(prefs: dict[str, Any]) -> bool:
        start = str(prefs.get("quiet_hours_start") or "").strip()
        end = str(prefs.get("quiet_hours_end") or "").strip()
        if not start or not end or ":" not in start or ":" not in end:
            return False
        now_hhmm = datetime.now().strftime("%H:%M")
        if start <= end:
            return start <= now_hhmm <= end
        return now_hhmm >= start or now_hhmm <= end

    def _finish_sync_error(
        self,
        owner_id: str,
        account_id: str,
        sync_id: str,
        status: str,
        message: str,
        *,
        rate_limit_reset_at: str | None = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE social_sync_runs
                SET status = ?, error_message = ?, rate_limit_reset_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (status, message, rate_limit_reset_at, now_iso, sync_id),
            )
            connection.execute(
                """
                UPDATE connected_accounts
                SET last_error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (message, account_id, owner_id),
            )
            self._write_audit(
                connection,
                owner_id,
                f"social.account.sync_{status}",
                account_id,
                status,
                {"error": message, "rate_limit_reset_at": rate_limit_reset_at},
            )
            connection.commit()

    def _mark_account_error(
        self,
        owner_id: str,
        account_id: str,
        message: str,
        *,
        auth_status: str = "error",
    ) -> None:
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE connected_accounts
                SET connection_status = 'expired', auth_status = ?, last_error = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND owner_id = ?
                """,
                (auth_status, message, account_id, owner_id),
            )
            connection.commit()

    def _get_oauth_app_with_secret(self, owner_id: str, platform: str) -> dict[str, Any] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT * FROM social_oauth_apps WHERE owner_id = ? AND platform = ?",
                (owner_id, platform),
            ).fetchone()
        if row is None:
            return None
        secret_data = self._read_secret_json(row["credential_ref"])
        if not secret_data or not secret_data.get("client_secret"):
            return None
        return {
            "client_id": row["client_id"],
            "client_secret": str(secret_data["client_secret"]),
            "redirect_uri": row["redirect_uri"],
            "scopes": self._safe_json_list(row["scopes_json"]),
        }

    def _store_capabilities(
        self,
        connection: sqlite3.Connection,
        account_id: str,
        capabilities: list[dict[str, str]],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        for cap in capabilities:
            connection.execute(
                """
                INSERT INTO social_account_capabilities
                    (id, account_id, capability, support_status, required_scope, notes, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, capability) DO UPDATE SET
                    support_status = excluded.support_status,
                    required_scope = excluded.required_scope,
                    notes = excluded.notes,
                    checked_at = excluded.checked_at
                """,
                (
                    str(uuid4()),
                    account_id,
                    cap["name"],
                    cap["status"],
                    cap.get("required_scope", ""),
                    cap.get("notes", ""),
                    now_iso,
                ),
            )

    def _load_capabilities_map(
        self,
        connection: sqlite3.Connection,
        account_ids: list[str],
    ) -> dict[str, list[dict[str, str]]]:
        if not account_ids:
            return {}
        placeholders = ", ".join("?" for _ in account_ids)
        rows = connection.execute(
            f"""
            SELECT account_id, capability, support_status, required_scope, notes
            FROM social_account_capabilities
            WHERE account_id IN ({placeholders})
            ORDER BY capability
            """,
            account_ids,
        ).fetchall()
        grouped: dict[str, list[dict[str, str]]] = {}
        for r in rows:
            grouped.setdefault(r["account_id"], []).append(
                {
                    "name": r["capability"],
                    "status": r["support_status"],
                    "required_scope": r["required_scope"],
                    "notes": r["notes"],
                }
            )
        return grouped

    def _load_conversation_history(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        account_id: str,
        conversation_id: str | None,
    ) -> list[dict[str, Any]]:
        if not conversation_id:
            return []
        rows = connection.execute(
            """
            SELECT id, sender_name, sender_handle, body, item_type, received_at, is_answered
            FROM social_inbox_items
            WHERE owner_id = ? AND account_id = ? AND conversation_id = ?
            ORDER BY received_at ASC
            LIMIT 30
            """,
            (owner_id, account_id, conversation_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def _load_latest_response_drafts(
        self,
        connection: sqlite3.Connection,
        owner_id: str,
        item_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        if not item_ids:
            return {}
        placeholders = ", ".join("?" for _ in item_ids)
        rows = connection.execute(
            f"""
            SELECT * FROM social_response_drafts
            WHERE owner_id = ? AND inbox_item_id IN ({placeholders})
            ORDER BY updated_at DESC
            """,
            [owner_id, *item_ids],
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            iid = r["inbox_item_id"]
            if iid not in latest:
                latest[iid] = self._serialize_response_draft(r)
        return latest

    def _has_duplicate_published_post(
        self,
        owner_id: str,
        platform: str,
        content: str,
    ) -> bool:
        target_norm = " ".join(content.lower().split())
        if not target_norm:
            return False
        with self._database.connect() as connection:
            rows = connection.execute(
                "SELECT content FROM social_posts WHERE owner_id = ? AND platform = ? LIMIT 50",
                (owner_id, platform),
            ).fetchall()
        return any(" ".join(str(r["content"]).lower().split()) == target_norm for r in rows)

    @staticmethod
    def _insert_draft_version(
        connection: sqlite3.Connection,
        *,
        draft_id: str,
        owner_id: str,
        version: int,
        platform: str,
        title: str,
        content: str,
        media: list[Any],
        hashtags: list[Any],
        mentions: list[Any],
        link_url: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO social_draft_versions
                (id, draft_id, owner_id, version, platform, title, content,
                 media_json, hashtags_json, mentions_json, link_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(uuid4()),
                draft_id,
                owner_id,
                version,
                platform,
                title,
                content,
                json.dumps(media),
                json.dumps(hashtags),
                json.dumps(mentions),
                link_url,
            ),
        )

    # ------------------------------------------------------------------
    # Platform Access Notices, Channel Activity & WhatsApp Webhooks
    # ------------------------------------------------------------------

    def get_platform_access_notices(
        self,
        owner_id: str,
        platform: str | None = None,
    ) -> list[str]:
        accounts = self.list_accounts(owner_id)
        if platform:
            accounts = [a for a in accounts if str(a.get("platform")) == platform]
        notices: list[str] = []
        for acc in accounts:
            plat = str(acc.get("platform") or "")
            name = str(acc.get("display_name") or plat)
            if acc.get("connection_status") != "connected":
                notices.append(f"{name} ({plat}): {acc.get('connection_status')} — {acc.get('connection_note')}")
                continue
            restricted = [
                f"{c['name']} ({c['status']}: {c['notes']})"
                for c in (acc.get("capabilities") or [])
                if isinstance(c, dict)
                and c.get("name") in {"messages.read", "comments.read", "posts.read", "analytics.read"}
                and c.get("status") != "supported_operational"
            ]
            if restricted:
                notices.append(f"{name} ({plat}) restricted capabilities: " + "; ".join(restricted[:3]))
        return notices

    def get_channel_activity(
        self,
        owner_id: str,
        *,
        platform: str | None = None,
        account_id: str | None = None,
        sync_first: bool = False,
    ) -> dict[str, Any]:
        accounts = self.list_accounts(owner_id)
        filtered = [
            a for a in accounts
            if (not platform or str(a.get("platform")).lower() == platform.lower())
            and (not account_id or str(a.get("id")) == account_id)
        ]
        sync_warnings: list[str] = []
        if sync_first:
            for acc in filtered:
                if acc.get("connection_status") == "connected":
                    try:
                        res = self.sync_account(owner_id, str(acc["id"]))
                        for w in (res.get("warnings") or []):
                            sync_warnings.append(f"{acc['display_name']}: {w}")
                    except Exception as exc:  # noqa: BLE001
                        sync_warnings.append(f"{acc['display_name']}: {exc}")
            accounts = self.list_accounts(owner_id)
            filtered = [
                a for a in accounts
                if (not platform or str(a.get("platform")).lower() == platform.lower())
                and (not account_id or str(a.get("id")) == account_id)
            ]

        channels: list[dict[str, Any]] = []
        with self._database.connect() as connection:
            for acc in filtered:
                aid = str(acc["id"])
                posts = connection.execute(
                    """
                    SELECT p.id, p.external_post_id, p.title, p.content, p.external_url,
                           p.published_at, p.status,
                           m.views, m.likes, m.comments_count, m.shares
                    FROM social_posts AS p
                    LEFT JOIN social_post_metrics AS m
                      ON m.post_id = p.id
                     AND m.measured_at = (
                         SELECT MAX(m2.measured_at) FROM social_post_metrics AS m2 WHERE m2.post_id = p.id
                     )
                    WHERE p.account_id = ? AND p.owner_id = ?
                    ORDER BY COALESCE(p.published_at, p.created_at) DESC
                    LIMIT 15
                    """,
                    (aid, owner_id),
                ).fetchall()
                analytics_row = connection.execute(
                    """
                    SELECT snapshot_date, followers_count, followers_delta, views,
                           watch_time_seconds, likes, comments_count, shares, impressions, reach
                    FROM social_analytics_snapshots
                    WHERE account_id = ? AND owner_id = ?
                    ORDER BY snapshot_date DESC, captured_at DESC
                    LIMIT 1
                    """,
                    (aid, owner_id),
                ).fetchone()
                recent_comments = connection.execute(
                    """
                    SELECT id, item_type, sender_name, body, received_at, original_url, is_read, priority
                    FROM social_inbox_items
                    WHERE account_id = ? AND owner_id = ? AND is_archived = 0
                    ORDER BY received_at DESC
                    LIMIT 10
                    """,
                    (aid, owner_id),
                ).fetchall()
                channels.append(
                    {
                        "account_id": aid,
                        "platform": acc["platform"],
                        "connection_kind": acc.get("connection_kind"),
                        "display_name": acc["display_name"],
                        "username": acc.get("username"),
                        "connection_status": acc["connection_status"],
                        "auth_status": acc["auth_status"],
                        "followers_count": acc.get("followers_count"),
                        "last_synced_at": acc.get("last_synced_at"),
                        "api_limitations": acc.get("api_limitations") or [],
                        "analytics": dict(analytics_row) if analytics_row is not None else None,
                        "recent_posts": [dict(p) for p in posts],
                        "recent_interactions": [dict(c) for c in recent_comments],
                    }
                )
        return {
            "channel_count": len(channels),
            "channels": channels,
            "sync_warnings": sync_warnings,
        }

    def get_whatsapp_webhook_config(self, owner_id: str) -> dict[str, Any]:
        cfg = self._read_secret_json(f"whatsapp.webhook.{owner_id}") or {}
        return {
            "configured": bool(str(cfg.get("verify_token") or "").strip()),
            "has_app_secret": bool(str(cfg.get("app_secret") or "").strip()),
            "webhook_path": "/api/v1/social-hub/webhooks/whatsapp",
        }

    def configure_whatsapp_webhook(
        self,
        owner_id: str,
        *,
        verify_token: str,
        app_secret: str = "",
    ) -> dict[str, Any]:
        clean_token = verify_token.strip()
        if len(clean_token) < 6:
            raise SocialHubConflictError("WhatsApp webhook verify token must be at least 6 characters.")
        self._store_secret_json(
            f"whatsapp.webhook.{owner_id}",
            {
                "verify_token": clean_token,
                "app_secret": app_secret.strip(),
            },
        )
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._write_audit(
                connection,
                owner_id,
                "social.whatsapp.webhook_configured",
                owner_id,
                "success",
                {"has_app_secret": bool(app_secret.strip())},
            )
            connection.commit()
        return self.get_whatsapp_webhook_config(owner_id)

    def verify_whatsapp_webhook(
        self,
        owner_id: str,
        *,
        mode: str,
        verify_token: str,
        challenge: str,
    ) -> str:
        cfg = self._read_secret_json(f"whatsapp.webhook.{owner_id}") or {}
        expected = str(cfg.get("verify_token") or "")
        if not expected:
            raise SocialHubConflictError("WhatsApp Business webhook verify token is not configured.")
        if mode != "subscribe" or not hmac.compare_digest(verify_token, expected):
            raise SocialHubConflictError("Invalid WhatsApp webhook verification token.")
        return challenge

    def ingest_whatsapp_webhook(
        self,
        owner_id: str,
        *,
        raw_body: bytes,
        signature_header: str = "",
    ) -> dict[str, Any]:
        cfg = self._read_secret_json(f"whatsapp.webhook.{owner_id}") or {}
        if not cfg.get("verify_token"):
            raise SocialHubConflictError("WhatsApp Business webhook is not configured.")
        app_secret = str(cfg.get("app_secret") or "").strip()
        if app_secret:
            expected_sig = "sha256=" + hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
            if not signature_header or not hmac.compare_digest(signature_header.strip(), expected_sig):
                raise SocialHubConflictError("Invalid X-Hub-Signature-256 webhook signature.")
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SocialHubConflictError("Invalid WhatsApp webhook JSON payload.") from exc

        ingested_messages = 0
        delivery_updates = 0
        new_inbox_items: list[dict[str, Any]] = []
        with self._database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            wa_accounts = connection.execute(
                """
                SELECT * FROM connected_accounts
                WHERE owner_id = ? AND platform = 'whatsapp' AND connection_status = 'connected'
                """,
                (owner_id,),
            ).fetchall()
            for entry in (payload.get("entry") or []):
                for change in (entry.get("changes") or []):
                    value = change.get("value") or {}
                    meta = value.get("metadata") or {}
                    phone_num_id = str(meta.get("phone_number_id") or "").strip()
                    target_acc = None
                    for acc in wa_accounts:
                        acc_meta = self._safe_json_dict(acc["metadata_json"])
                        if phone_num_id and (
                            acc_meta.get("phone_number_id") == phone_num_id
                            or acc["account_identifier"] == phone_num_id
                        ):
                            target_acc = acc
                            break
                    if target_acc is None and len(wa_accounts) == 1:
                        target_acc = wa_accounts[0]

                    contacts = {
                        str(c.get("wa_id") or ""): str(((c.get("profile") or {}).get("name")) or "")
                        for c in (value.get("contacts") or [])
                        if isinstance(c, dict)
                    }
                    if target_acc is not None:
                        for msg in (value.get("messages") or []):
                            if not isinstance(msg, dict) or not msg.get("id"):
                                continue
                            sender_id = str(msg.get("from") or "")
                            text_obj = msg.get("text") or {}
                            body = str(text_obj.get("body") or msg.get("type") or "[WhatsApp message]").strip()
                            ts_raw = msg.get("timestamp")
                            try:
                                recv_at = datetime.fromtimestamp(int(ts_raw), tz=timezone.utc).isoformat()
                            except (TypeError, ValueError):
                                recv_at = datetime.now(timezone.utc).isoformat()
                            created = self._upsert_inbox_item(
                                connection,
                                owner_id,
                                str(target_acc["id"]),
                                "whatsapp",
                                {
                                    "item_type": "direct_message",
                                    "conversation_type": "direct_message",
                                    "external_id": str(msg["id"]),
                                    "external_thread_id": f"wa:{target_acc['id']}:{sender_id}",
                                    "related_post_excerpt": "WhatsApp Business Cloud",
                                    "sender_external_id": sender_id,
                                    "sender_name": contacts.get(sender_id) or sender_id or "WhatsApp Contact",
                                    "sender_handle": sender_id,
                                    "body": body,
                                    "received_at": recv_at,
                                    "original_url": "",
                                    "is_read": False,
                                },
                            )
                            ingested_messages += 1
                            if created is not None:
                                new_inbox_items.append(created)

                    for st in (value.get("statuses") or []):
                        if not isinstance(st, dict) or not st.get("id"):
                            continue
                        wamid = str(st["id"])
                        status_val = str(st.get("status") or "unknown")
                        recipient_id = str(st.get("recipient_id") or "")
                        self._write_audit(
                            connection,
                            owner_id,
                            "whatsapp.delivery_status",
                            wamid,
                            status_val,
                            {
                                "message_id": wamid,
                                "status": status_val,
                                "recipient_id": recipient_id,
                                "timestamp": str(st.get("timestamp") or ""),
                                "errors": st.get("errors") or [],
                            },
                        )
                        delivery_updates += 1
            connection.commit()

        for item in new_inbox_items:
            self._notify_for_inbox_item(owner_id, item)
        return {
            "ok": True,
            "ingested_messages": ingested_messages,
            "delivery_updates": delivery_updates,
        }

    def list_whatsapp_delivery_statuses(self, owner_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT subject, outcome, details, created_at
                FROM audit_events
                WHERE owner_id = ? AND event_type = 'whatsapp.delivery_status'
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (owner_id, capped),
            ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            det = self._safe_json_dict(r["details"])
            results.append(
                {
                    "message_id": r["subject"],
                    "status": r["outcome"],
                    "recipient_id": det.get("recipient_id", ""),
                    "timestamp": det.get("timestamp", ""),
                    "errors": det.get("errors", []),
                    "recorded_at": r["created_at"],
                }
            )
        return results

    @staticmethod
    def _connection_kind(platform: str, auth_method: str) -> str:
        if platform == "telegram":
            return "telegram_personal" if auth_method in {"tdlib_user", "mtproto_user"} else (
                "telegram_bot" if auth_method == "bot_token" else "telegram_unconfigured"
            )
        if platform == "whatsapp":
            return "whatsapp_business_cloud" if auth_method in {"access_token", "oauth2", "oauth2_token"} else "whatsapp_unconfigured"
        return f"{platform}_{auth_method or 'none'}"

    def _serialize_account(
        self,
        row: sqlite3.Row,
        stored_caps: list[dict[str, str]] | None = None,
    ) -> dict[str, object]:
        keys = set(row.keys())
        display_name = row["display_name"] or row["account_identifier"]
        conn_status = row["connection_status"] if "connection_status" in keys else "pending_configuration"
        if conn_status not in {"pending_configuration", "connected", "disconnected", "error", "expired"}:
            conn_status = "pending_configuration"
        auth_status = row["auth_status"] if "auth_status" in keys else "unauthenticated"
        auth_method = row["auth_method"] if "auth_method" in keys else "none"
        granted_scopes = self._safe_json_list(row["granted_scopes"]) if "granted_scopes" in keys else []
        adapter = self._registry.get(row["platform"])
        caps = stored_caps or adapter.discover_capabilities(granted_scopes, auth_status=auth_status)
        conn_kind = self._connection_kind(row["platform"], str(auth_method or "none"))

        if conn_status == "pending_configuration":
            note = (
                "This is a local account reference only; live authentication "
                "and platform access have not been verified."
            )
        elif conn_status == "connected":
            if conn_kind == "telegram_bot":
                note = "Connected Telegram Bot (Bot API) — handles bot chats and admin channels, separate from a personal Telegram account."
            elif conn_kind == "telegram_personal":
                note = "Connected Telegram Personal Account (Official TDLib encrypted session) — authorized for personal chats, groups, and channels."
            elif conn_kind == "whatsapp_business_cloud":
                note = "Connected WhatsApp Business Cloud API — official Meta Business messaging via phone_number_id & webhooks, NOT a personal WhatsApp client."
            else:
                note = f"Connected via {auth_method} ({len(granted_scopes)} scope(s) granted)."
        elif conn_status == "expired":
            note = row["last_error"] or "Authentication expired; reconnect this account."
        elif conn_status == "disconnected":
            note = "Account disconnected and local tokens revoked."
        else:
            note = row["last_error"] or "Connection issue detected."

        return {
            "id": row["id"],
            "platform": row["platform"],
            "account_identifier": row["account_identifier"],
            "display_name": display_name,
            "username": row["username"] if "username" in keys and row["username"] else row["account_identifier"],
            "profile_image_url": row["profile_image_url"] if "profile_image_url" in keys else "",
            "profile_url": row["profile_url"] if "profile_url" in keys else "",
            "connection_status": conn_status,
            "connection_kind": conn_kind,
            "auth_status": auth_status,
            "auth_method": auth_method,
            "granted_scopes": granted_scopes,
            "last_synced_at": row["last_synced_at"] if "last_synced_at" in keys else None,
            "token_expires_at": row["token_expires_at"] if "token_expires_at" in keys else None,
            "has_refresh_token": bool(row["has_refresh_token"]) if "has_refresh_token" in keys else False,
            "followers_count": row["followers_count"] if "followers_count" in keys else None,
            "last_error": row["last_error"] if "last_error" in keys else "",
            "api_limitations": (
                self._safe_json_list(row["api_limitations"])
                if "api_limitations" in keys and row["api_limitations"]
                else list(adapter.api_limitations)
            ),
            "capabilities": caps,
            "connection_note": note,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _serialize_draft(self, row: sqlite3.Row) -> dict[str, object]:
        keys = set(row.keys())
        return {
            "id": row["id"],
            "platform": row["platform"],
            "title": row["title"],
            "content": row["content"],
            "status": row["status"],
            "account_id": row["account_id"] if "account_id" in keys else None,
            "content_type": row["content_type"] if "content_type" in keys else "text",
            "media": self._safe_json_list(row["media_json"]) if "media_json" in keys else [],
            "hashtags": self._safe_json_list(row["hashtags_json"]) if "hashtags_json" in keys else [],
            "mentions": self._safe_json_list(row["mentions_json"]) if "mentions_json" in keys else [],
            "link_url": row["link_url"] if "link_url" in keys else "",
            "source_note_id": row["source_note_id"] if "source_note_id" in keys else None,
            "version": row["version"] if "version" in keys else 1,
            "approval_id": row["approval_id"],
            "approval_status": row["approval_status"],
            "approval_expires_at": row["approval_expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _serialize_inbox_item(
        row: sqlite3.Row,
        latest_response: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        analysis = SocialHubService._safe_json_dict(row["analysis_json"])
        orig_url = str(row["original_url"] or "")
        if not orig_url and row["platform"] == "gmail" and row["external_id"]:
            orig_url = f"https://mail.google.com/mail/u/0/#inbox/{row['external_id']}"
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "account_username": row["account_username"],
            "conversation_id": row["conversation_id"],
            "platform": row["platform"],
            "item_type": row["item_type"],
            "external_id": row["external_id"],
            "related_post_id": row["related_post_id"],
            "related_post_excerpt": row["related_post_excerpt"],
            "sender_external_id": row["sender_external_id"],
            "sender_name": row["sender_name"],
            "sender_handle": row["sender_handle"],
            "sender_profile_url": row["sender_profile_url"],
            "body": row["body"],
            "html_body": str(analysis.get("html_body") or ""),
            "links": list(analysis.get("links") or []) if isinstance(analysis.get("links"), list) else [],
            "received_at": row["received_at"],
            "original_url": orig_url,
            "is_read": bool(row["is_read"]),
            "is_answered": bool(row["is_answered"]),
            "is_saved": bool(row["is_saved"]),
            "is_archived": bool(row["is_archived"]),
            "is_flagged": bool(row["is_flagged"]),
            "is_liked": bool(row["is_liked"]),
            "priority": row["priority"],
            "sentiment": row["sentiment"],
            "intent": row["intent"],
            "topic": row["topic"],
            "requires_response": bool(row["requires_response"]),
            "is_question": bool(row["is_question"]),
            "is_opportunity": bool(row["is_opportunity"]),
            "requires_technical": bool(row["requires_technical"]),
            "is_spam": bool(row["is_spam"]),
            "risk_category": row["risk_category"],
            "escalated_to_owner": bool(row["risk_category"]),
            "analysis": analysis,
            "latest_response": latest_response,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _serialize_response_draft(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "inbox_item_id": row["inbox_item_id"],
            "account_id": row["account_id"],
            "platform": row["platform"],
            "reply_mode": row["reply_mode"],
            "style": row["style"],
            "suggested_content": row["suggested_content"],
            "edited_content": row["edited_content"],
            "status": row["status"],
            "approval_id": row["approval_id"],
            "external_reply_id": row["external_reply_id"],
            "error_message": row["error_message"],
            "context_summary": row["context_summary"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _serialize_publication(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "draft_id": row["draft_id"],
            "account_id": row["account_id"],
            "account_name": row["account_name"],
            "account_username": row["account_username"],
            "platform": row["platform"],
            "adapted_title": row["adapted_title"],
            "adapted_content": row["adapted_content"],
            "media": self._safe_json_list(row["media_json"]),
            "hashtags": self._safe_json_list(row["hashtags_json"]),
            "mentions": self._safe_json_list(row["mentions_json"]),
            "link_url": row["link_url"],
            "scheduled_at": row["scheduled_at"],
            "timezone": row["timezone"],
            "status": row["status"],
            "approval_id": row["approval_id"],
            "external_post_id": row["external_post_id"],
            "external_url": row["external_url"],
            "manual_workflow_note": row["manual_workflow_note"],
            "attempts": row["attempts"],
            "last_error": row["last_error"],
            "published_at": row["published_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _store_secret_json(self, key: str, payload: dict[str, Any]) -> None:
        try:
            self._credentials.set(
                key,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            )
        except CredentialStoreUnavailable as exc:
            raise SocialHubIntegrationError(str(exc)) from exc

    def _read_secret_json(self, key: str) -> dict[str, Any] | None:
        try:
            raw = self._credentials.get(key)
        except CredentialStoreUnavailable as exc:
            raise SocialHubIntegrationError(str(exc)) from exc
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _delete_secret(self, key: str) -> None:
        try:
            self._credentials.delete(key)
        except CredentialStoreUnavailable:
            pass

    def _default_redirect_uri(self, platform: str) -> str:
        if platform == "gmail":
            return f"http://127.0.0.1:{self._port}/api/v1/social-hub/gmail/oauth/callback"
        if platform == "telegram":
            return ""
        return f"http://127.0.0.1:{self._port}/api/v1/social-hub/oauth/{platform}/callback"

    def _prune_oauth_states(self) -> None:
        now = time.monotonic()
        for st, val in list(self._oauth_states.items()):
            if val["expires_at"] <= now:
                self._oauth_states.pop(st, None)

    @staticmethod
    def _try_adapter_call(fn, default, *, warnings: list[str] | None = None, label: str = ""):
        try:
            return fn()
        except (PlatformPermissionError, NotImplementedError) as exc:
            if warnings is not None:
                warnings.append(f"{label}: {exc}" if label else str(exc))
            return default
        except (PlatformRateLimitError, PlatformAuthError):
            raise
        except PlatformAdapterError as exc:
            if warnings is not None:
                warnings.append(f"{label}: {exc}" if label else str(exc))
            # Optional data (posts/comments/analytics) may be unavailable for this app's
            # API access tier; do not fail the whole sync.
            return default

    @staticmethod
    def _safe_json_list(raw: str | None) -> list[Any]:
        if not raw:
            return []
        try:
            val = json.loads(raw)
            return val if isinstance(val, list) else []
        except (json.JSONDecodeError, TypeError):
            return []

    @staticmethod
    def _safe_json_dict(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    @staticmethod
    def _extract_email(sender: str) -> str:
        if "<" in sender and ">" in sender:
            return sender.split("<", 1)[1].split(">", 1)[0].strip()
        return sender.strip()

    @staticmethod
    def _escape_like(text: str) -> str:
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _canonical_json(payload: dict[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _draft_query() -> str:
        return """
            SELECT d.id, d.owner_id, d.platform, d.title, d.content,
                   d.account_id, d.content_type, d.media_json, d.hashtags_json,
                   d.mentions_json, d.link_url, d.source_note_id, d.version,
                   d.status, d.created_at, d.updated_at,
                   a.id AS approval_id, a.state AS approval_status,
                   a.expires_at AS approval_expires_at
            FROM social_drafts AS d
            LEFT JOIN social_draft_approvals AS da
              ON da.sequence = (
                  SELECT MAX(latest.sequence)
                  FROM social_draft_approvals AS latest
                  WHERE latest.draft_id = d.id
              )
            LEFT JOIN approvals AS a ON a.id = da.approval_id
        """

    @staticmethod
    def _review_payload(row: sqlite3.Row) -> dict[str, str]:
        return {
            "draft_id": row["draft_id"] if "draft_id" in row.keys() else row["id"],
            "platform": row["platform"],
            "title": row["title"],
            "content": row["content"],
        }

    @staticmethod
    def _invalidate_reviews(
        connection: sqlite3.Connection,
        owner_id: str,
        draft_id: str,
    ) -> list[str]:
        rows = connection.execute(
            """
            SELECT a.id
            FROM approvals AS a
            JOIN social_draft_approvals AS da ON da.approval_id = a.id
            WHERE da.draft_id = ? AND a.owner_id = ?
              AND a.state IN ('pending', 'approved')
            """,
            (draft_id, owner_id),
        ).fetchall()
        approval_ids = [row["id"] for row in rows]
        if approval_ids:
            placeholders = ", ".join("?" for _ in approval_ids)
            connection.execute(
                f"""
                UPDATE approvals
                SET state = 'invalidated', decided_at = ?
                WHERE id IN ({placeholders}) AND owner_id = ?
                """,
                [
                    SocialHubService._format_datetime(datetime.now(timezone.utc)),
                    *approval_ids,
                    owner_id,
                ],
            )
        return approval_ids

    @staticmethod
    def _write_audit(
        connection: sqlite3.Connection,
        owner_id: str,
        event_type: str,
        subject: str,
        outcome: str,
        details: dict[str, object],
    ) -> None:
        redacted = {
            k: ("[REDACTED]" if k.lower() in _SENSITIVE_AUDIT_KEYS else v)
            for k, v in details.items()
        }
        connection.execute(
            """
            INSERT INTO audit_events (owner_id, event_type, subject, outcome, details)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                owner_id,
                event_type,
                subject,
                outcome,
                json.dumps(redacted, sort_keys=True, separators=(",", ":")),
            ),
        )

    @staticmethod
    def _format_datetime(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")

    def clear_inbox_history(self, owner_id: str, *, scope: str = "read_or_archived") -> int:
        with self._database.connect() as connection:
            if scope == "all":
                cur = connection.execute(
                    "DELETE FROM social_inbox_items WHERE owner_id = ?",
                    (owner_id,),
                )
            else:
                cur = connection.execute(
                    "DELETE FROM social_inbox_items WHERE owner_id = ? AND (is_read = 1 OR is_archived = 1)",
                    (owner_id,),
                )
            connection.commit()
        return int(cur.rowcount)

    def clear_publication_history(self, owner_id: str) -> int:
        with self._database.connect() as connection:
            cur = connection.execute(
                "DELETE FROM social_scheduled_posts WHERE owner_id = ? AND status IN ('published', 'cancelled', 'failed')",
                (owner_id,),
            )
            connection.commit()
        return int(cur.rowcount)

    def clear_reports(self, owner_id: str) -> int:
        with self._database.connect() as connection:
            cur = connection.execute(
                "DELETE FROM social_reports WHERE owner_id = ?",
                (owner_id,),
            )
            connection.commit()
        return int(cur.rowcount)

    def clear_audit_log(self, owner_id: str) -> int:
        with self._database.connect() as connection:
            cur = connection.execute(
                "DELETE FROM audit_events WHERE owner_id = ? AND event_type LIKE 'social.%'",
                (owner_id,),
            )
            connection.commit()
        return int(cur.rowcount)
