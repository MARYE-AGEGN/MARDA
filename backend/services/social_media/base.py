from __future__ import annotations

import base64
import hashlib
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

import httpx


CAPABILITY_NAMES = (
    "profile.read",
    "posts.publish",
    "comments.read",
    "comments.reply",
    "messages.read",
    "messages.send",
    "analytics.read",
    "content.schedule",
    "media.upload",
    "reactions.write",
)

SUPPORT_STATUSES = (
    "supported_operational",
    "requires_additional_permissions",
    "requires_developer_approval",
    "unavailable_via_api",
    "requires_manual_action",
)


class PlatformAdapterError(RuntimeError):
    pass


class PlatformAuthError(PlatformAdapterError):
    pass


class PlatformPermissionError(PlatformAdapterError):
    pass


class PlatformRateLimitError(PlatformAdapterError):
    def __init__(self, message: str, *, retry_after_seconds: int = 60) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(retry_after_seconds, 1)


@dataclass(frozen=True)
class CapabilitySpec:
    name: str
    required_scopes: tuple[str, ...] = ()
    requires_developer_approval: bool = False
    unavailable_via_api: bool = False
    requires_manual_action: bool = False
    notes: str = ""

    def evaluate(
        self,
        *,
        granted_scopes: set[str],
        auth_status: str,
    ) -> dict[str, str]:
        if self.unavailable_via_api:
            return {
                "name": self.name,
                "status": "unavailable_via_api",
                "required_scope": ", ".join(self.required_scopes),
                "notes": self.notes,
            }
        if self.requires_manual_action:
            return {
                "name": self.name,
                "status": "requires_manual_action",
                "required_scope": ", ".join(self.required_scopes),
                "notes": self.notes,
            }
        if self.requires_developer_approval:
            # If the platform has explicitly granted the restricted scope, mark operational.
            if (
                auth_status == "authenticated"
                and self.required_scopes
                and set(self.required_scopes).issubset(granted_scopes)
            ):
                return {
                    "name": self.name,
                    "status": "supported_operational",
                    "required_scope": ", ".join(self.required_scopes),
                    "notes": self.notes,
                }
            return {
                "name": self.name,
                "status": "requires_developer_approval",
                "required_scope": ", ".join(self.required_scopes),
                "notes": self.notes,
            }
        if auth_status != "authenticated":
            return {
                "name": self.name,
                "status": "requires_additional_permissions",
                "required_scope": ", ".join(self.required_scopes),
                "notes": self.notes or "Authenticate account to check granted permissions.",
            }
        if self.required_scopes and not set(self.required_scopes).issubset(granted_scopes):
            missing = ", ".join(
                sorted(set(self.required_scopes) - granted_scopes)
            )
            return {
                "name": self.name,
                "status": "requires_additional_permissions",
                "required_scope": ", ".join(self.required_scopes),
                "notes": f"{self.notes} Missing scopes: {missing}".strip(),
            }
        return {
            "name": self.name,
            "status": "supported_operational",
            "required_scope": ", ".join(self.required_scopes),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class PlatformRules:
    max_title_length: int = 200
    max_content_length: int = 3000
    max_hashtags: int = 30
    requires_media: bool = False
    requires_video: bool = False
    requires_title: bool = False
    supports_documents: bool = False
    supports_links: bool = True
    supports_private_reply: bool = False
    supports_native_scheduling: bool = False
    supports_direct_publish: bool = True
    manual_publish_instructions: str = ""
    char_warning_threshold: int = 0


class BasePlatformAdapter:
    platform: str = ""
    display_name: str = ""
    auth_method: str = "oauth2"  # oauth2 | bot_token | gmail_bridge
    oauth_auth_url: str = ""
    oauth_token_url: str = ""
    oauth_revoke_url: str = ""
    default_scopes: tuple[str, ...] = ()
    uses_pkce: bool = True
    client_id_param: str = "client_id"
    use_basic_auth_for_token: bool = False
    rules: PlatformRules = field(default_factory=PlatformRules)
    capability_specs: dict[str, CapabilitySpec] = {}
    api_limitations: tuple[str, ...] = ()

    def __init__(self, http_transport: httpx.BaseTransport | None = None) -> None:
        self._http_transport = http_transport

    def set_transport(self, transport: httpx.BaseTransport | None) -> None:
        self._http_transport = transport

    def platform_summary(self) -> dict[str, object]:
        caps = self.discover_capabilities([], auth_status="unauthenticated")
        return {
            "platform": self.platform,
            "display_name": self.display_name,
            "adapter_status": "configured_adapter",
            "auth_method": self.auth_method,
            "default_scopes": list(self.default_scopes),
            "api_limitations": list(self.api_limitations),
            "rules": {
                "max_title_length": self.rules.max_title_length,
                "max_content_length": self.rules.max_content_length,
                "max_hashtags": self.rules.max_hashtags,
                "requires_media": self.rules.requires_media,
                "requires_video": self.rules.requires_video,
                "requires_title": self.rules.requires_title,
                "supports_documents": self.rules.supports_documents,
                "supports_links": self.rules.supports_links,
                "supports_private_reply": self.rules.supports_private_reply,
                "supports_native_scheduling": self.rules.supports_native_scheduling,
                "supports_direct_publish": self.rules.supports_direct_publish,
            },
            "capabilities": caps,
        }

    def discover_capabilities(
        self,
        granted_scopes: list[str],
        *,
        auth_status: str = "unauthenticated",
    ) -> list[dict[str, str]]:
        scope_set = {s.strip() for s in granted_scopes if s and s.strip()}
        results: list[dict[str, str]] = []
        for cap_name in CAPABILITY_NAMES:
            spec = self.capability_specs.get(cap_name)
            if spec is None:
                results.append(
                    {
                        "name": cap_name,
                        "status": "unavailable_via_api",
                        "required_scope": "",
                        "notes": f"{self.display_name} official API does not expose {cap_name}.",
                    }
                )
            else:
                results.append(
                    spec.evaluate(granted_scopes=scope_set, auth_status=auth_status)
                )
        for extra_name, spec in self.capability_specs.items():
            if extra_name not in CAPABILITY_NAMES:
                results.append(
                    spec.evaluate(granted_scopes=scope_set, auth_status=auth_status)
                )
        return results

    def validate_content(
        self,
        *,
        title: str,
        content: str,
        content_type: str = "text",
        media: list[dict[str, Any]] | None = None,
        hashtags: list[str] | None = None,
        link_url: str = "",
    ) -> dict[str, object]:
        media = media or []
        hashtags = hashtags or []
        errors: list[str] = []
        warnings: list[str] = []
        trimmed_title = title.strip()
        trimmed_content = content.strip()
        combined_len = len(trimmed_content)

        if self.rules.requires_title and not trimmed_title:
            errors.append(f"{self.display_name} requires a title.")
        if len(trimmed_title) > self.rules.max_title_length:
            errors.append(
                f"Title exceeds {self.display_name} limit ({len(trimmed_title)}/{self.rules.max_title_length})."
            )
        if not trimmed_content and not media and not link_url.strip():
            errors.append("Post must contain text, media, or a link.")
        if combined_len > self.rules.max_content_length:
            errors.append(
                f"Content exceeds {self.display_name} limit ({combined_len}/{self.rules.max_content_length} characters)."
            )
        if (
            self.rules.char_warning_threshold > 0
            and combined_len > self.rules.char_warning_threshold
            and combined_len <= self.rules.max_content_length
        ):
            warnings.append(
                f"Content length ({combined_len}) may be truncated in feeds after {self.rules.char_warning_threshold} characters."
            )
        if len(hashtags) > self.rules.max_hashtags:
            errors.append(
                f"Too many hashtags for {self.display_name} ({len(hashtags)}/{self.rules.max_hashtags})."
            )
        if self.rules.requires_media and not media:
            errors.append(f"{self.display_name} feed publishing requires at least one image or video attachment.")
        if self.rules.requires_video and not any(
            str(item.get("media_type", "")).lower() == "video" for item in media
        ):
            errors.append(f"{self.display_name} publishing requires a video attachment.")
        if content_type == "document" and not self.rules.supports_documents:
            warnings.append(f"{self.display_name} does not support native document carousels; attach a link or convert to images.")
        if link_url.strip() and not self.rules.supports_links:
            warnings.append(f"{self.display_name} does not render clickable links in captions.")

        manual_required = not self.rules.supports_direct_publish
        if manual_required:
            warnings.append(
                self.rules.manual_publish_instructions
                or f"{self.display_name} requires manual publishing confirmation on the platform."
            )

        return {
            "platform": self.platform,
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "char_count": combined_len,
            "char_limit": self.rules.max_content_length,
            "manual_workflow_required": manual_required,
            "manual_instructions": self.rules.manual_publish_instructions if manual_required else "",
        }

    def build_authorization_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_verifier: str,
        scopes: list[str] | None = None,
    ) -> str:
        if not self.oauth_auth_url:
            raise PlatformAdapterError(
                f"{self.display_name} does not use OAuth 2.0 browser authorization."
            )
        scope_list = scopes or list(self.default_scopes)
        params: dict[str, str] = {
            "response_type": "code",
            self.client_id_param: client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": self._format_scopes(scope_list),
        }
        if self.uses_pkce:
            params["code_challenge"] = self._code_challenge(code_verifier)
            params["code_challenge_method"] = "S256"
        params.update(self._extra_auth_params())
        return f"{self.oauth_auth_url}?{urlencode(params)}"

    def exchange_code(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> dict[str, Any]:
        if not self.oauth_token_url:
            raise PlatformAdapterError(
                f"{self.display_name} does not support OAuth code exchange."
            )
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            self.client_id_param: client_id,
        }
        headers = {"Accept": "application/json"}
        if self.use_basic_auth_for_token and client_secret:
            creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        else:
            form["client_secret"] = client_secret
        if self.uses_pkce:
            form["code_verifier"] = code_verifier
        data = self._http_request(
            "POST",
            self.oauth_token_url,
            data=form,
            headers=headers,
            failure_message=f"{self.display_name} OAuth code exchange failed.",
        )
        return self._normalize_token_response(data)

    def refresh_access_token(
        self,
        *,
        client_id: str,
        client_secret: str,
        refresh_token: str,
    ) -> dict[str, Any]:
        if not self.oauth_token_url:
            raise PlatformAdapterError(
                f"{self.display_name} does not support OAuth token refresh."
            )
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            self.client_id_param: client_id,
        }
        headers = {"Accept": "application/json"}
        if self.use_basic_auth_for_token and client_secret:
            creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {creds}"
        else:
            form["client_secret"] = client_secret
        data = self._http_request(
            "POST",
            self.oauth_token_url,
            data=form,
            headers=headers,
            failure_message=f"{self.display_name} token refresh failed.",
        )
        return self._normalize_token_response(data)

    def revoke_token(self, *, token: str, client_id: str = "", client_secret: str = "") -> None:
        if not self.oauth_revoke_url or not token:
            return
        try:
            self._http_request(
                "POST",
                self.oauth_revoke_url,
                data={"token": token, "client_id": client_id, "client_secret": client_secret},
                failure_message=f"{self.display_name} token revocation failed.",
                max_retries=0,
            )
        except PlatformAdapterError:
            # Local revocation must still succeed even if upstream revoke endpoint fails.
            return

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        raise NotImplementedError

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    def fetch_analytics(self, access_token: str, account: dict[str, Any]) -> dict[str, Any]:
        return {
            "followers_count": account.get("followers_count"),
            "followers_delta": None,
            "impressions": None,
            "reach": None,
            "likes": None,
            "comments_count": None,
            "shares": None,
            "views": None,
            "watch_time_seconds": None,
            "clicks": None,
            "engagement_rate": None,
            "unavailable_metrics": [
                "impressions",
                "reach",
                "views",
                "watch_time_seconds",
                "clicks",
            ],
            "post_metrics": [],
        }

    def publish_post(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        title: str,
        content: str,
        media: list[dict[str, Any]] | None = None,
        link_url: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        raise PlatformPermissionError(
            f"Direct publishing is not available for {self.display_name}."
        )

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        raise PlatformPermissionError(
            f"Replying via API is not supported for {self.display_name}."
        )

    def react_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reaction: str = "like",
    ) -> dict[str, Any]:
        raise PlatformPermissionError(
            f"Reactions via API are not supported for {self.display_name}."
        )

    def _http_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        failure_message: str,
        max_retries: int = 2,
    ) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(max_retries + 1):
            try:
                with httpx.Client(
                    transport=self._http_transport,
                    timeout=15,
                    follow_redirects=False,
                ) as client:
                    response = client.request(
                        method,
                        url,
                        params=params,
                        data=data,
                        json=json_body,
                        headers=headers,
                    )
                if response.status_code == 429:
                    retry_after = self._parse_retry_after(response.headers.get("Retry-After"))
                    raise PlatformRateLimitError(
                        f"{self.display_name} API rate limit exceeded. Retry after {retry_after}s.",
                        retry_after_seconds=retry_after,
                    )
                if response.status_code == 401:
                    raise PlatformAuthError(
                        f"{self.display_name} authentication expired or was revoked."
                    )
                if response.status_code == 403:
                    raise PlatformPermissionError(
                        f"{self.display_name} rejected the request due to missing permissions or API tier restrictions."
                    )
                if response.status_code >= 500 and attempt < max_retries:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                response.raise_for_status()
                if not response.content:
                    restli_id = response.headers.get("x-restli-id")
                    return {"id": restli_id} if restli_id else {}
                parsed = response.json()
                return parsed if isinstance(parsed, dict) else {"items": parsed}
            except (PlatformRateLimitError, PlatformAuthError, PlatformPermissionError):
                raise
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(0.05 * (attempt + 1))
                    continue
                raise PlatformAdapterError(f"{failure_message} (network error)") from exc
            except (httpx.HTTPError, ValueError) as exc:
                raise PlatformAdapterError(failure_message) from exc
        raise PlatformAdapterError(failure_message) from last_exc

    def _normalize_token_response(self, data: dict[str, Any]) -> dict[str, Any]:
        access_token = str(data.get("access_token") or "")
        if not access_token:
            raise PlatformAuthError(
                f"{self.display_name} did not return an access token."
            )
        raw_scope = data.get("scope", "")
        if isinstance(raw_scope, str):
            scopes = [s for s in raw_scope.replace(",", " ").split() if s]
        elif isinstance(raw_scope, list):
            scopes = [str(s) for s in raw_scope if s]
        else:
            scopes = list(self.default_scopes)
        expires_in = int(data.get("expires_in", 3600) or 3600)
        expires_at = datetime.fromtimestamp(
            datetime.now(timezone.utc).timestamp() + max(expires_in, 60),
            tz=timezone.utc,
        ).isoformat()
        return {
            "access_token": access_token,
            "refresh_token": str(data.get("refresh_token") or ""),
            "expires_in": expires_in,
            "expires_at": expires_at,
            "scopes": scopes or list(self.default_scopes),
        }

    def _extra_auth_params(self) -> dict[str, str]:
        return {}

    def _format_scopes(self, scopes: list[str]) -> str:
        return " ".join(scopes)

    @staticmethod
    def _code_challenge(verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")

    @staticmethod
    def _parse_retry_after(value: str | None) -> int:
        if not value:
            return 60
        try:
            return max(int(value.strip()), 1)
        except ValueError:
            return 60
