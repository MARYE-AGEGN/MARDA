from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


def _resolve_local_media(media: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for item in media or []:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or "").strip()
        if not raw_path:
            continue
        p = Path(raw_path)
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        kind = str(item.get("kind") or "").lower()
        if not kind:
            if ext in {".mp3", ".wav", ".m4a", ".ogg", ".aac", ".flac"}:
                kind = "audio"
            elif ext in {".mp4", ".webm", ".mov", ".mkv"}:
                kind = "video"
            elif ext in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
                kind = "image"
            else:
                kind = "document"
        resolved.append(
            {
                "path": p,
                "kind": kind,
                "mime_type": str(item.get("mime_type") or "application/octet-stream"),
                "filename": str(item.get("original_name") or item.get("filename") or p.name),
            }
        )
    return resolved

from backend.services.social_media.base import (
    BasePlatformAdapter,
    CapabilitySpec,
    PlatformAdapterError,
    PlatformAuthError,
    PlatformPermissionError,
    PlatformRules,
)


class LinkedInAdapter(BasePlatformAdapter):
    platform = "linkedin"
    display_name = "LinkedIn"
    auth_method = "oauth2"
    oauth_auth_url = "https://www.linkedin.com/oauth/v2/authorization"
    oauth_token_url = "https://www.linkedin.com/oauth/v2/accessToken"
    default_scopes = ("openid", "profile", "email", "w_member_social")
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=200,
        max_content_length=3000,
        max_hashtags=10,
        supports_documents=True,
        supports_links=True,
        supports_private_reply=False,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=1400,
    )
    api_limitations = (
        "Direct messages (LinkedIn Messaging API) are unavailable to standard developer apps.",
        "Reading/replying to organization post comments and detailed page analytics require LinkedIn Community Management API approval (r_organization_social / w_organization_social).",
        "Native post scheduling is not offered by the Posts API; MARDA handles scheduled publishing locally while running.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("openid", "profile"), notes="Reads OpenID Connect profile."),
        "posts.read": CapabilitySpec(
            "posts.read",
            ("r_member_social",),
            requires_developer_approval=True,
            notes="Reading member/organization posts requires r_member_social or Community Management API approval; profile/w_member_social alone cannot read posts.",
        ),
        "posts.publish": CapabilitySpec("posts.publish", ("w_member_social",), notes="Publishes member posts via REST Posts API."),
        "comments.read": CapabilitySpec(
            "comments.read",
            ("r_organization_social",),
            requires_developer_approval=True,
            notes="Requires LinkedIn Community Management API approval for organization comments.",
        ),
        "comments.reply": CapabilitySpec(
            "comments.reply",
            ("w_organization_social",),
            requires_developer_approval=True,
            notes="Requires LinkedIn Community Management API approval.",
        ),
        "messages.read": CapabilitySpec("messages.read", (), unavailable_via_api=True, notes="LinkedIn Messaging API is closed to general third-party apps."),
        "messages.send": CapabilitySpec("messages.send", (), unavailable_via_api=True, notes="LinkedIn Messaging API is closed to general third-party apps."),
        "analytics.read": CapabilitySpec(
            "analytics.read",
            ("r_organization_social",),
            requires_developer_approval=True,
            notes="Member post analytics require r_member_postAnalytics or Community Management API.",
        ),
        "content.schedule": CapabilitySpec("content.schedule", ("w_member_social",), notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("w_member_social",), notes="Supports image/document initialization via LinkedIn Assets/Images API."),
        "reactions.write": CapabilitySpec("reactions.write", ("w_member_social",), notes="Likes/reactions on posts where URN access is permitted."),
    }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://api.linkedin.com/v2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read LinkedIn profile.",
        )
        sub = str(data.get("sub") or "")
        return {
            "external_id": sub,
            "display_name": str(data.get("name") or sub or "LinkedIn Member"),
            "username": str(data.get("email") or sub),
            "profile_image_url": str(data.get("picture") or ""),
            "profile_url": f"https://www.linkedin.com/in/{sub}" if sub else "",
            "followers_count": data.get("followers_count"),
        }

    @staticmethod
    def _linkedin_scope_error(account: dict[str, Any]) -> PlatformPermissionError:
        granted = sorted({str(s).strip() for s in (account.get("granted_scopes") or []) if str(s).strip()})
        return PlatformPermissionError(
            "LinkedIn rejected reading posts/comments (granted scopes: "
            + (", ".join(granted) or "none")
            + "). OpenID profile auth and member post publishing (`w_member_social`) do NOT grant post/comment reading or LinkedIn Messaging DMs (requires Community Management API approval / closed Messaging API)."
        )

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        ext_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "")
        author_urn = ext_id if ext_id.startswith("urn:") else f"urn:li:person:{ext_id}"
        try:
            data = self._http_request(
                "GET",
                "https://api.linkedin.com/rest/posts",
                params={"author": author_urn, "q": "author", "count": "20"},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "LinkedIn-Version": "202611",
                    "X-Restli-Protocol-Version": "2.0.0",
                },
                failure_message="Could not synchronize LinkedIn posts.",
            )
        except PlatformPermissionError as exc:
            raise self._linkedin_scope_error(account) from exc
        items = data.get("elements", [])
        if not isinstance(items, list):
            return []
        posts: list[dict[str, Any]] = []
        for item in items:
            post_id = str(item.get("id") or "")
            if not post_id:
                continue
            posts.append(
                {
                    "external_post_id": post_id,
                    "title": str(item.get("commentary", "")).splitlines()[0][:120] if item.get("commentary") else "LinkedIn post",
                    "content": str(item.get("commentary") or ""),
                    "external_url": f"https://www.linkedin.com/feed/update/{post_id}",
                    "published_at": str(item.get("publishedAt") or datetime.now(timezone.utc).isoformat()),
                    "metrics": item.get("metrics") or {},
                }
            )
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        posts = self.sync_posts(access_token, account)
        items: list[dict[str, Any]] = []
        for post in posts[:10]:
            post_urn = post["external_post_id"]
            try:
                data = self._http_request(
                    "GET",
                    f"https://api.linkedin.com/rest/socialActions/{post_urn}/comments",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "LinkedIn-Version": "202611",
                        "X-Restli-Protocol-Version": "2.0.0",
                    },
                    failure_message="Could not read LinkedIn comments.",
                )
            except PlatformPermissionError as exc:
                raise self._linkedin_scope_error(account) from exc
            for comment in data.get("elements", []) or []:
                cid = str(comment.get("id") or comment.get("$URN") or "")
                if not cid:
                    continue
                msg = comment.get("message", {})
                text = msg.get("text", "") if isinstance(msg, dict) else str(msg)
                items.append(
                    {
                        "item_type": "comment",
                        "external_id": cid,
                        "external_thread_id": f"post:{post_urn}:comment:{cid}",
                        "related_post_id": post_urn,
                        "related_post_excerpt": post["content"][:220],
                        "sender_external_id": str(comment.get("actor") or ""),
                        "sender_name": str(comment.get("actorName") or comment.get("actor") or "LinkedIn User"),
                        "sender_handle": str(comment.get("actor") or ""),
                        "body": text,
                        "received_at": str(comment.get("createdAt") or datetime.now(timezone.utc).isoformat()),
                        "original_url": post["external_url"],
                    }
                )
        return items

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
        author_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "")
        author_urn = author_id if author_id.startswith("urn:") else f"urn:li:person:{author_id}"
        text = content.strip()
        if link_url.strip():
            text = f"{text}\n\n{link_url.strip()}".strip()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "LinkedIn-Version": "202611",
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "author": author_urn,
            "commentary": text,
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        local_media = _resolve_local_media(media)
        temp_transcoded: Path | None = None
        if local_media:
            primary = local_media[0]
            kind = primary["kind"]
            fpath: Path = primary["path"]
            mime_type = primary["mime_type"]
            if kind == "audio":
                raise PlatformAdapterError(
                    "LinkedIn does not support standalone audio files. Convert to an MP4 video in AI Video Studio or attach a PDF/image/link instead."
                )
            if kind == "video" and fpath.suffix.lower() != ".mp4":
                from backend.services.personal.video_studio import transcode_to_mp4

                tmp_mp4 = Path(tempfile.gettempdir()) / f"marda_li_{fpath.stem}.mp4"
                if transcode_to_mp4(fpath, tmp_mp4):
                    fpath = tmp_mp4
                    temp_transcoded = tmp_mp4
                    mime_type = "video/mp4"
                else:
                    raise PlatformAdapterError("LinkedIn requires H.264 MP4 video; automatic conversion failed.")
            raw_bytes = fpath.read_bytes()
            try:
                if kind == "image":
                    init = self._http_request(
                        "POST",
                        "https://api.linkedin.com/rest/images?action=initializeUpload",
                        json_body={"initializeUploadRequest": {"owner": author_urn}},
                        headers=headers,
                        failure_message="Could not initialize LinkedIn image upload.",
                        max_retries=0,
                    )
                    val = init.get("value") or {}
                    upload_instructions = [{"uploadUrl": str(val.get("uploadUrl") or ""), "firstByte": 0, "lastByte": len(raw_bytes) - 1}]
                    media_urn = str(val.get("image") or "")
                    upload_token = ""
                elif kind == "document":
                    init = self._http_request(
                        "POST",
                        "https://api.linkedin.com/rest/documents?action=initializeUpload",
                        json_body={"initializeUploadRequest": {"owner": author_urn}},
                        headers=headers,
                        failure_message="Could not initialize LinkedIn document upload.",
                        max_retries=0,
                    )
                    val = init.get("value") or {}
                    upload_instructions = [{"uploadUrl": str(val.get("uploadUrl") or ""), "firstByte": 0, "lastByte": len(raw_bytes) - 1}]
                    media_urn = str(val.get("document") or "")
                    upload_token = ""
                else:
                    init = self._http_request(
                        "POST",
                        "https://api.linkedin.com/rest/videos?action=initializeUpload",
                        json_body={
                            "initializeUploadRequest": {
                                "owner": author_urn,
                                "fileSizeBytes": len(raw_bytes),
                                "uploadCaptions": False,
                                "uploadThumbnail": False,
                            }
                        },
                        headers=headers,
                        failure_message="Could not initialize LinkedIn video upload.",
                        max_retries=0,
                    )
                    val = init.get("value") or {}
                    upload_instructions = list(val.get("uploadInstructions") or [])
                    media_urn = str(val.get("video") or "")
                    upload_token = str(val.get("uploadToken") or "")

                if not upload_instructions or not upload_instructions[0].get("uploadUrl") or not media_urn:
                    raise PlatformAdapterError("LinkedIn did not return a valid upload URL for the attached file.")

                etags: list[str] = []
                with httpx.Client(transport=self._http_transport, timeout=120.0) as client:
                    for inst in upload_instructions:
                        u_url = str(inst.get("uploadUrl") or "")
                        fb = int(inst.get("firstByte") or 0)
                        lb = int(inst.get("lastByte") if inst.get("lastByte") is not None else len(raw_bytes) - 1)
                        chunk = raw_bytes[fb : lb + 1] if kind == "video" else raw_bytes
                        put_headers = {"Content-Type": mime_type}
                        host = (urlsplit(u_url).hostname or "").lower()
                        if host.endswith("linkedin.com"):
                            put_headers["Authorization"] = f"Bearer {access_token}"
                        up = client.put(u_url, content=chunk, headers=put_headers)
                        if up.status_code >= 400:
                            raise PlatformAdapterError(f"LinkedIn media binary upload failed (HTTP {up.status_code}).")
                        etag = (up.headers.get("etag") or "").strip()
                        if etag:
                            etags.append(etag)

                    if kind == "video":
                        fin = client.post(
                            "https://api.linkedin.com/rest/videos?action=finalizeUpload",
                            json={
                                "finalizeUploadRequest": {
                                    "video": media_urn,
                                    "uploadToken": upload_token,
                                    "uploadedPartIds": etags,
                                }
                            },
                            headers=headers,
                        )
                        if fin.status_code >= 400:
                            raise PlatformAdapterError(
                                f"LinkedIn video finalize failed (HTTP {fin.status_code}): {fin.text[:240]}"
                            )
                        # Wait briefly for LinkedIn video processing (skip wait if mock returns 404/AVAILABLE)
                        poll_url = f"https://api.linkedin.com/rest/videos/{quote(media_urn, safe='')}"
                        for _ in range(20):
                            st_resp = client.get(poll_url, headers=headers)
                            if st_resp.status_code == 404:
                                break
                            if st_resp.status_code == 200:
                                st_val = str((st_resp.json() or {}).get("status") or "").upper()
                                if st_val == "AVAILABLE":
                                    break
                                if st_val in {"PROCESSING_FAILED", "DELETED"}:
                                    raise PlatformAdapterError(f"LinkedIn video processing failed ({st_val}).")
                            time.sleep(2.0)
            finally:
                if temp_transcoded is not None:
                    temp_transcoded.unlink(missing_ok=True)
            payload["content"] = {"media": {"title": (title or primary["filename"])[:200], "id": media_urn}}
        data = self._http_request(
            "POST",
            "https://api.linkedin.com/rest/posts",
            json_body=payload,
            headers=headers,
            failure_message="Could not publish post to LinkedIn.",
            max_retries=0,
        )
        post_id = str(data.get("id") or f"urn:li:share:{idempotency_key[:12]}")
        return {
            "external_post_id": post_id,
            "external_url": f"https://www.linkedin.com/feed/update/{post_id}",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        if reply_mode == "private":
            raise PlatformPermissionError(
                "LinkedIn API does not allow automated private DMs from comments."
            )
        post_urn = inbox_item.get("related_post_id") or inbox_item.get("external_id")
        author_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "")
        actor = author_id if author_id.startswith("urn:") else f"urn:li:person:{author_id}"
        data = self._http_request(
            "POST",
            f"https://api.linkedin.com/rest/socialActions/{post_urn}/comments",
            json_body={"actor": actor, "message": {"text": reply_text}},
            headers={
                "Authorization": f"Bearer {access_token}",
                "LinkedIn-Version": "202611",
                "X-Restli-Protocol-Version": "2.0.0",
                "Content-Type": "application/json",
            },
            failure_message="Could not post LinkedIn comment reply.",
            max_retries=0,
        )
        return {"external_reply_id": str(data.get("id") or "replied")}

    def react_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reaction: str = "like",
    ) -> dict[str, Any]:
        target = inbox_item.get("related_post_id") or inbox_item.get("external_id")
        author_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "")
        actor = author_id if author_id.startswith("urn:") else f"urn:li:person:{author_id}"
        self._http_request(
            "POST",
            f"https://api.linkedin.com/rest/reactions",
            params={"actor": actor},
            json_body={"root": target, "reactionType": "LIKE"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "LinkedIn-Version": "202611",
                "Content-Type": "application/json",
            },
            failure_message="Could not react on LinkedIn.",
            max_retries=0,
        )
        return {"liked": True}


class FacebookAdapter(BasePlatformAdapter):
    platform = "facebook"
    display_name = "Facebook"
    auth_method = "oauth2"
    oauth_auth_url = "https://www.facebook.com/v21.0/dialog/oauth"
    oauth_token_url = "https://graph.facebook.com/v21.0/oauth/access_token"
    default_scopes = (
        "pages_show_list",
        "pages_read_engagement",
        "pages_manage_posts",
        "pages_messaging",
        "read_insights",
    )
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=200,
        max_content_length=63206,
        max_hashtags=20,
        supports_documents=False,
        supports_links=True,
        supports_private_reply=True,
        supports_native_scheduling=True,
        supports_direct_publish=True,
        char_warning_threshold=500,
    )
    api_limitations = (
        "Facebook Graph API supports Facebook Pages only; personal profiles cannot be read or published to via API.",
        "pages_manage_posts, pages_read_engagement, and pages_messaging require Meta App Review for live multi-user operation.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("pages_show_list",), notes="Reads managed Facebook Page profile."),
        "posts.publish": CapabilitySpec("posts.publish", ("pages_manage_posts",), requires_developer_approval=True, notes="Requires Meta App Review for live Pages."),
        "comments.read": CapabilitySpec("comments.read", ("pages_read_engagement",), requires_developer_approval=True, notes="Reads Page post comments."),
        "comments.reply": CapabilitySpec("comments.reply", ("pages_manage_engagement",), requires_developer_approval=True, notes="Replies to Page comments."),
        "messages.read": CapabilitySpec("messages.read", ("pages_messaging",), requires_developer_approval=True, notes="Reads Page Messenger conversations."),
        "messages.send": CapabilitySpec("messages.send", ("pages_messaging",), requires_developer_approval=True, notes="Sends Page Messenger replies within Meta 24h messaging window."),
        "analytics.read": CapabilitySpec("analytics.read", ("read_insights",), requires_developer_approval=True, notes="Reads Page insights."),
        "content.schedule": CapabilitySpec("content.schedule", ("pages_manage_posts",), requires_developer_approval=True, notes="Supports native scheduled_publish_time or MARDA scheduling."),
        "media.upload": CapabilitySpec("media.upload", ("pages_manage_posts",), requires_developer_approval=True, notes="Uploads photos/videos to Page."),
        "reactions.write": CapabilitySpec("reactions.write", ("pages_manage_engagement",), requires_developer_approval=True, notes="Likes Page comments."),
    }

    def _format_scopes(self, scopes: list[str]) -> str:
        return ",".join(scopes)

    def fetch_granted_permissions(self, access_token: str) -> list[str]:
        try:
            data = self._http_request(
                "GET",
                "https://graph.facebook.com/v21.0/me/permissions",
                params={"access_token": access_token},
                failure_message="Could not inspect Facebook granted permissions.",
                max_retries=0,
            )
            return [
                str(row.get("permission") or "").strip()
                for row in (data.get("data") or [])
                if isinstance(row, dict) and row.get("status") == "granted" and row.get("permission")
            ]
        except PlatformAdapterError:
            return []

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        try:
            pages = self._http_request(
                "GET",
                "https://graph.facebook.com/v21.0/me/accounts",
                params={
                    "fields": "id,name,username,access_token,followers_count,picture{url},link",
                    "access_token": access_token,
                },
                failure_message="Could not list managed Facebook Pages.",
                max_retries=0,
            )
            page_list = pages.get("data") or []
            if page_list:
                page = page_list[0]
                pic = page.get("picture", {})
                pic_url = pic.get("data", {}).get("url", "") if isinstance(pic, dict) else ""
                result: dict[str, Any] = {
                    "external_id": str(page.get("id") or ""),
                    "display_name": str(page.get("name") or "Facebook Page"),
                    "username": str(page.get("username") or page.get("id") or ""),
                    "profile_image_url": str(pic_url or ""),
                    "profile_url": str(page.get("link") or ""),
                    "followers_count": page.get("followers_count"),
                }
                if page.get("access_token"):
                    result["page_access_token"] = str(page["access_token"])
                return result
        except PlatformAdapterError:
            pass

        data = self._http_request(
            "GET",
            "https://graph.facebook.com/v21.0/me",
            params={
                "fields": "id,name,username,followers_count,picture{url},link",
                "access_token": access_token,
            },
            failure_message="Could not read Facebook Page profile.",
        )
        picture = data.get("picture", {})
        pic_url = picture.get("data", {}).get("url", "") if isinstance(picture, dict) else ""
        return {
            "external_id": str(data.get("id") or ""),
            "display_name": str(data.get("name") or "Facebook Page"),
            "username": str(data.get("username") or data.get("id") or ""),
            "profile_image_url": str(pic_url or ""),
            "profile_url": str(data.get("link") or ""),
            "followers_count": data.get("followers_count"),
        }

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        page_id = str(account.get("metadata", {}).get("external_id") or "me")
        data = self._http_request(
            "GET",
            f"https://graph.facebook.com/v21.0/{page_id}/posts",
            params={
                "fields": "id,message,created_time,permalink_url,shares,likes.summary(true),comments.summary(true)",
                "limit": "20",
                "access_token": access_token,
            },
            failure_message="Could not synchronize Facebook Page posts.",
        )
        posts: list[dict[str, Any]] = []
        for item in data.get("data", []) or []:
            pid = str(item.get("id") or "")
            if not pid:
                continue
            msg = str(item.get("message") or "")
            posts.append(
                {
                    "external_post_id": pid,
                    "title": (msg.splitlines()[0][:120] if msg else "Facebook post"),
                    "content": msg,
                    "external_url": str(item.get("permalink_url") or ""),
                    "published_at": str(item.get("created_time") or datetime.now(timezone.utc).isoformat()),
                    "metrics": {
                        "likes": (item.get("likes") or {}).get("summary", {}).get("total_count"),
                        "comments_count": (item.get("comments") or {}).get("summary", {}).get("total_count"),
                        "shares": (item.get("shares") or {}).get("count"),
                    },
                }
            )
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        page_id = str(account.get("metadata", {}).get("external_id") or "me")
        items: list[dict[str, Any]] = []
        posts = self.sync_posts(access_token, account)
        for post in posts[:10]:
            pid = post["external_post_id"]
            comments_data = self._http_request(
                "GET",
                f"https://graph.facebook.com/v21.0/{pid}/comments",
                params={
                    "fields": "id,from,message,created_time,permalink_url",
                    "access_token": access_token,
                },
                failure_message="Could not read Facebook Page comments.",
            )
            for c in comments_data.get("data", []) or []:
                cid = str(c.get("id") or "")
                sender = c.get("from") or {}
                items.append(
                    {
                        "item_type": "comment",
                        "external_id": cid,
                        "external_thread_id": f"fb:comment:{cid}",
                        "related_post_id": pid,
                        "related_post_excerpt": post["content"][:220],
                        "sender_external_id": str(sender.get("id") or ""),
                        "sender_name": str(sender.get("name") or "Facebook User"),
                        "sender_handle": str(sender.get("id") or ""),
                        "body": str(c.get("message") or ""),
                        "received_at": str(c.get("created_time") or datetime.now(timezone.utc).isoformat()),
                        "original_url": str(c.get("permalink_url") or post["external_url"]),
                    }
                )
        convos = self._http_request(
            "GET",
            f"https://graph.facebook.com/v21.0/{page_id}/conversations",
            params={
                "fields": "id,updated_time,messages.limit(5){id,from,message,created_time}",
                "access_token": access_token,
            },
            failure_message="Could not read Facebook Page messages.",
        )
        for conv in convos.get("data", []) or []:
            conv_id = str(conv.get("id") or "")
            for msg in (conv.get("messages") or {}).get("data", []) or []:
                mid = str(msg.get("id") or "")
                sender = msg.get("from") or {}
                items.append(
                    {
                        "item_type": "direct_message",
                        "external_id": mid,
                        "external_thread_id": f"fb:dm:{conv_id}",
                        "sender_external_id": str(sender.get("id") or ""),
                        "sender_name": str(sender.get("name") or "Messenger User"),
                        "sender_handle": str(sender.get("email") or sender.get("id") or ""),
                        "body": str(msg.get("message") or ""),
                        "received_at": str(msg.get("created_time") or datetime.now(timezone.utc).isoformat()),
                    }
                )
        return items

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
        page_id = str(account.get("metadata", {}).get("external_id") or "me")
        local_media = _resolve_local_media(media)
        if local_media:
            primary = local_media[0]
            kind = primary["kind"]
            if kind in {"audio", "document"}:
                raise PlatformAdapterError(
                    "Facebook Pages API supports Photos, Videos, and Links (not raw audio/documents). Share a hosted website link or export as video."
                )
            endpoint = "photos" if kind == "image" else "videos"
            form_data: dict[str, str] = {"access_token": access_token}
            if kind == "image":
                form_data["message"] = content
            else:
                form_data["title"] = (title or primary["filename"])[:200]
                form_data["description"] = content
            with httpx.Client(transport=self._http_transport, timeout=60.0) as client:
                with primary["path"].open("rb") as fh:
                    resp = client.post(
                        f"https://graph.facebook.com/v21.0/{page_id}/{endpoint}",
                        data=form_data,
                        files={"source": (primary["filename"], fh, primary["mime_type"])},
                    )
            if resp.status_code >= 400:
                raise PlatformAdapterError(f"Could not upload {kind} to Facebook Page (HTTP {resp.status_code}).")
            data = resp.json() if resp.content else {}
            pid = str(data.get("post_id") or data.get("id") or "")
            return {
                "external_post_id": pid,
                "external_url": f"https://www.facebook.com/{pid}" if pid else "",
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
        body: dict[str, Any] = {"message": content, "access_token": access_token}
        if link_url.strip():
            body["link"] = link_url.strip()
        data = self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{page_id}/feed",
            data=body,
            failure_message="Could not publish post to Facebook Page.",
            max_retries=0,
        )
        pid = str(data.get("id") or "")
        return {
            "external_post_id": pid,
            "external_url": f"https://www.facebook.com/{pid}" if pid else "",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        if inbox_item.get("item_type") == "direct_message" or reply_mode == "private":
            page_id = str(account.get("metadata", {}).get("external_id") or "me")
            data = self._http_request(
                "POST",
                f"https://graph.facebook.com/v21.0/{page_id}/messages",
                json_body={
                    "recipient": {"id": inbox_item.get("sender_external_id")},
                    "message": {"text": reply_text},
                },
                params={"access_token": access_token},
                failure_message="Could not send Facebook Messenger reply.",
                max_retries=0,
            )
            return {"external_reply_id": str(data.get("message_id") or "sent")}
        target = inbox_item["external_id"]
        data = self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{target}/comments",
            data={"message": reply_text, "access_token": access_token},
            failure_message="Could not reply to Facebook comment.",
            max_retries=0,
        )
        return {"external_reply_id": str(data.get("id") or "replied")}

    def react_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reaction: str = "like",
    ) -> dict[str, Any]:
        target = inbox_item["external_id"]
        self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{target}/likes",
            data={"access_token": access_token},
            failure_message="Could not like Facebook item.",
            max_retries=0,
        )
        return {"liked": True}


class InstagramAdapter(BasePlatformAdapter):
    platform = "instagram"
    display_name = "Instagram"
    auth_method = "oauth2"
    oauth_auth_url = "https://www.facebook.com/v21.0/dialog/oauth"
    oauth_token_url = "https://graph.facebook.com/v21.0/oauth/access_token"
    default_scopes = (
        "instagram_basic",
        "instagram_content_publish",
        "instagram_manage_comments",
        "instagram_manage_messages",
        "instagram_manage_insights",
        "pages_show_list",
    )
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=200,
        max_content_length=2200,
        max_hashtags=30,
        requires_media=True,
        supports_documents=False,
        supports_links=False,
        supports_private_reply=True,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=125,
    )
    api_limitations = (
        "Instagram Graph API supports Instagram Business or Creator accounts linked to a Facebook Page; personal accounts are unsupported.",
        "Feed posts require an image or video URL (text-only posts are rejected by Instagram).",
        "Links inside Instagram captions are not clickable.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("instagram_basic",), notes="Reads IG Business/Creator profile."),
        "posts.publish": CapabilitySpec("posts.publish", ("instagram_content_publish",), requires_developer_approval=True, notes="Requires media container + publish permissions."),
        "comments.read": CapabilitySpec("comments.read", ("instagram_manage_comments",), requires_developer_approval=True, notes="Reads media comments."),
        "comments.reply": CapabilitySpec("comments.reply", ("instagram_manage_comments",), requires_developer_approval=True, notes="Replies to media comments."),
        "messages.read": CapabilitySpec("messages.read", ("instagram_manage_messages",), requires_developer_approval=True, notes="Reads IG Direct messages."),
        "messages.send": CapabilitySpec("messages.send", ("instagram_manage_messages",), requires_developer_approval=True, notes="Sends IG Direct replies within 24h window."),
        "analytics.read": CapabilitySpec("analytics.read", ("instagram_manage_insights",), requires_developer_approval=True, notes="Reads IG account and media insights."),
        "content.schedule": CapabilitySpec("content.schedule", ("instagram_content_publish",), requires_developer_approval=True, notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("instagram_content_publish",), requires_developer_approval=True, notes="Creates media containers from publicly reachable media URLs."),
        "reactions.write": CapabilitySpec("reactions.write", (), unavailable_via_api=True, notes="Instagram Graph API does not allow liking comments/media programmatically."),
    }

    def _format_scopes(self, scopes: list[str]) -> str:
        return ",".join(scopes)

    def fetch_granted_permissions(self, access_token: str) -> list[str]:
        try:
            data = self._http_request(
                "GET",
                "https://graph.facebook.com/v21.0/me/permissions",
                params={"access_token": access_token},
                failure_message="Could not inspect Instagram/Meta granted permissions.",
                max_retries=0,
            )
            return [
                str(row.get("permission") or "").strip()
                for row in (data.get("data") or [])
                if isinstance(row, dict) and row.get("status") == "granted" and row.get("permission")
            ]
        except PlatformAdapterError:
            return []

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        try:
            pages = self._http_request(
                "GET",
                "https://graph.facebook.com/v21.0/me/accounts",
                params={
                    "fields": "id,name,instagram_business_account{id,username,name,followers_count,profile_picture_url}",
                    "access_token": access_token,
                },
                failure_message="Could not read linked Instagram Business accounts.",
                max_retries=0,
            )
            for page in pages.get("data") or []:
                ig = page.get("instagram_business_account")
                if isinstance(ig, dict) and ig.get("id"):
                    uname = str(ig.get("username") or ig.get("id") or "")
                    return {
                        "external_id": str(ig["id"]),
                        "display_name": str(ig.get("name") or uname or "Instagram Account"),
                        "username": f"@{uname.lstrip('@')}" if uname else "",
                        "profile_image_url": str(ig.get("profile_picture_url") or ""),
                        "profile_url": f"https://www.instagram.com/{uname.lstrip('@')}/" if uname else "",
                        "followers_count": ig.get("followers_count"),
                    }
        except PlatformAdapterError:
            pass

        data = self._http_request(
            "GET",
            "https://graph.facebook.com/v21.0/me",
            params={
                "fields": "id,username,name,followers_count,profile_picture_url",
                "access_token": access_token,
            },
            failure_message="Could not read Instagram Business profile.",
        )
        username = str(data.get("username") or data.get("id") or "")
        return {
            "external_id": str(data.get("id") or ""),
            "display_name": str(data.get("name") or username or "Instagram Account"),
            "username": f"@{username.lstrip('@')}" if username else "",
            "profile_image_url": str(data.get("profile_picture_url") or ""),
            "profile_url": f"https://www.instagram.com/{username.lstrip('@')}/" if username else "",
            "followers_count": data.get("followers_count"),
        }

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        ig_id = str(account.get("metadata", {}).get("external_id") or "me")
        data = self._http_request(
            "GET",
            f"https://graph.facebook.com/v21.0/{ig_id}/media",
            params={
                "fields": "id,caption,timestamp,permalink,like_count,comments_count,media_type",
                "limit": "20",
                "access_token": access_token,
            },
            failure_message="Could not synchronize Instagram media.",
        )
        posts: list[dict[str, Any]] = []
        for item in data.get("data", []) or []:
            mid = str(item.get("id") or "")
            if not mid:
                continue
            caption = str(item.get("caption") or "")
            posts.append(
                {
                    "external_post_id": mid,
                    "title": (caption.splitlines()[0][:120] if caption else "Instagram media"),
                    "content": caption,
                    "external_url": str(item.get("permalink") or ""),
                    "published_at": str(item.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                    "metrics": {
                        "likes": item.get("like_count"),
                        "comments_count": item.get("comments_count"),
                    },
                }
            )
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        posts = self.sync_posts(access_token, account)
        for post in posts[:10]:
            mid = post["external_post_id"]
            c_data = self._http_request(
                "GET",
                f"https://graph.facebook.com/v21.0/{mid}/comments",
                params={"fields": "id,username,text,timestamp", "access_token": access_token},
                failure_message="Could not read Instagram comments.",
            )
            for c in c_data.get("data", []) or []:
                cid = str(c.get("id") or "")
                uname = str(c.get("username") or "instagram_user")
                items.append(
                    {
                        "item_type": "comment",
                        "external_id": cid,
                        "external_thread_id": f"ig:comment:{cid}",
                        "related_post_id": mid,
                        "related_post_excerpt": post["content"][:220],
                        "sender_external_id": uname,
                        "sender_name": uname,
                        "sender_handle": f"@{uname}",
                        "body": str(c.get("text") or ""),
                        "received_at": str(c.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                        "original_url": post["external_url"],
                    }
                )
        return items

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
        if not media:
            raise PlatformPermissionError(
                "Instagram publishing requires a media URL (image or video)."
            )
        ig_id = str(account.get("metadata", {}).get("external_id") or "me")
        first_media = media[0]
        container_params: dict[str, Any] = {
            "caption": content,
            "access_token": access_token,
        }
        if str(first_media.get("media_type", "")).lower() == "video":
            container_params["media_type"] = "REELS"
            container_params["video_url"] = first_media.get("url", "")
        else:
            container_params["image_url"] = first_media.get("url", "")
        container = self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{ig_id}/media",
            data=container_params,
            failure_message="Could not create Instagram media container.",
            max_retries=0,
        )
        creation_id = container.get("id")
        published = self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{ig_id}/media_publish",
            data={"creation_id": creation_id, "access_token": access_token},
            failure_message="Could not publish Instagram media container.",
            max_retries=0,
        )
        pid = str(published.get("id") or creation_id or "")
        return {
            "external_post_id": pid,
            "external_url": account.get("profile_url") or "https://www.instagram.com/",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        cid = inbox_item["external_id"]
        data = self._http_request(
            "POST",
            f"https://graph.facebook.com/v21.0/{cid}/replies",
            data={"message": reply_text, "access_token": access_token},
            failure_message="Could not post Instagram comment reply.",
            max_retries=0,
        )
        return {"external_reply_id": str(data.get("id") or "replied")}


class YouTubeAdapter(BasePlatformAdapter):
    platform = "youtube"
    display_name = "YouTube"
    auth_method = "oauth2"
    oauth_auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
    oauth_token_url = "https://oauth2.googleapis.com/token"
    oauth_revoke_url = "https://oauth2.googleapis.com/revoke"
    default_scopes = (
        "https://www.googleapis.com/auth/youtube.readonly",
        "https://www.googleapis.com/auth/youtube.force-ssl",
        "https://www.googleapis.com/auth/yt-analytics.readonly",
    )
    uses_pkce = True
    rules = PlatformRules(
        max_title_length=100,
        max_content_length=5000,
        max_hashtags=15,
        requires_video=True,
        requires_title=True,
        supports_documents=False,
        supports_links=True,
        supports_private_reply=False,
        supports_native_scheduling=True,
        supports_direct_publish=False,
        manual_publish_instructions="YouTube Data API requires uploading a video binary via YouTube Studio or resumable upload; text-only Community posts are not exposed via the official API.",
    )
    api_limitations = (
        "YouTube has no Direct Messaging API.",
        "Community tab text/image posts cannot be created through the official YouTube Data API.",
        "Video uploads require a local video file and YouTube Data API upload quota.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("https://www.googleapis.com/auth/youtube.readonly",), notes="Reads channel metadata and subscriber count."),
        "posts.publish": CapabilitySpec("posts.publish", (), requires_manual_action=True, notes="YouTube video binary upload or Community post creation requires YouTube Studio / file upload workflow."),
        "comments.read": CapabilitySpec("comments.read", ("https://www.googleapis.com/auth/youtube.readonly",), notes="Reads channel video commentThreads."),
        "comments.reply": CapabilitySpec("comments.reply", ("https://www.googleapis.com/auth/youtube.force-ssl",), notes="Publishes replies to YouTube comments."),
        "messages.read": CapabilitySpec("messages.read", (), unavailable_via_api=True, notes="YouTube provides no direct message API."),
        "messages.send": CapabilitySpec("messages.send", (), unavailable_via_api=True, notes="YouTube provides no direct message API."),
        "analytics.read": CapabilitySpec("analytics.read", ("https://www.googleapis.com/auth/yt-analytics.readonly",), notes="Reads views, watch time, and channel statistics."),
        "content.schedule": CapabilitySpec("content.schedule", (), requires_manual_action=True, notes="Stages video titles/descriptions/publishAt metadata for YouTube Studio."),
        "media.upload": CapabilitySpec("media.upload", ("https://www.googleapis.com/auth/youtube.upload",), notes="Supports video metadata & resumable upload when youtube.upload scope is granted."),
        "reactions.write": CapabilitySpec("reactions.write", ("https://www.googleapis.com/auth/youtube.force-ssl",), notes="Rates videos via YouTube Data API."),
    }

    def _extra_auth_params(self) -> dict[str, str]:
        return {"access_type": "offline", "prompt": "select_account consent"}

    @staticmethod
    def _parse_channel_profile(ch: dict[str, Any]) -> dict[str, Any]:
        snippet = ch.get("snippet") or {}
        stats = ch.get("statistics") or {}
        subs = stats.get("subscriberCount")
        return {
            "external_id": str(ch.get("id") or ""),
            "display_name": str(snippet.get("title") or "YouTube Channel"),
            "username": str(snippet.get("customUrl") or ch.get("id") or ""),
            "profile_image_url": str(((snippet.get("thumbnails") or {}).get("default") or {}).get("url") or ""),
            "profile_url": f"https://www.youtube.com/channel/{ch.get('id')}" if ch.get("id") else "",
            "followers_count": int(subs) if subs is not None else None,
        }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet,statistics", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read YouTube channel profile.",
        )
        items = data.get("items") or []
        if not items:
            raise PlatformAdapterError("No YouTube channel found for this Google account.")
        return self._parse_channel_profile(items[0])

    def fetch_channel_by_id(self, access_token: str, channel_id: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet,statistics", "id": channel_id},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message=f"Could not read YouTube channel '{channel_id}'.",
        )
        items = data.get("items") or []
        if not items:
            raise PlatformAdapterError(f"YouTube channel '{channel_id}' was not found or is inaccessible.")
        return self._parse_channel_profile(items[0])

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._http_request(
            "GET",
            "https://www.googleapis.com/youtube/v3/search",
            params={"part": "snippet", "forMine": "true", "type": "video", "maxResults": "20"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not list YouTube channel videos.",
        )
        raw_items = data.get("items") or []
        if not raw_items:
            ch_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "").strip()
            if ch_id.startswith("UC"):
                data = self._http_request(
                    "GET",
                    "https://www.googleapis.com/youtube/v3/search",
                    params={"part": "snippet", "channelId": ch_id, "type": "video", "order": "date", "maxResults": "20"},
                    headers={"Authorization": f"Bearer {access_token}"},
                    failure_message="Could not list YouTube channel videos.",
                )
                raw_items = data.get("items") or []
        posts: list[dict[str, Any]] = []
        video_ids: list[str] = []
        for item in raw_items:
            vid = str((item.get("id") or {}).get("videoId") or "")
            if not vid:
                continue
            video_ids.append(vid)
            snippet = item.get("snippet") or {}
            posts.append(
                {
                    "external_post_id": vid,
                    "title": str(snippet.get("title") or "YouTube video"),
                    "content": str(snippet.get("description") or ""),
                    "external_url": f"https://www.youtube.com/watch?v={vid}",
                    "published_at": str(snippet.get("publishedAt") or datetime.now(timezone.utc).isoformat()),
                    "metrics": {},
                }
            )
        if video_ids:
            try:
                vdata = self._http_request(
                    "GET",
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "snippet,statistics,status", "id": ",".join(video_ids[:50])},
                    headers={"Authorization": f"Bearer {access_token}"},
                    failure_message="Could not enrich YouTube video statistics.",
                    max_retries=0,
                )
                stats_by_id = {str(v.get("id") or ""): v for v in (vdata.get("items") or []) if isinstance(v, dict)}
                for post in posts:
                    vinfo = stats_by_id.get(post["external_post_id"])
                    if not vinfo:
                        continue
                    vstats = vinfo.get("statistics") or {}
                    vstatus = vinfo.get("status") or {}
                    vsnip = vinfo.get("snippet") or {}
                    if vsnip.get("description"):
                        post["content"] = str(vsnip["description"])
                    post["metrics"] = {
                        "views": int(vstats["viewCount"]) if "viewCount" in vstats else None,
                        "likes": int(vstats["likeCount"]) if "likeCount" in vstats else None,
                        "comments_count": int(vstats["commentCount"]) if "commentCount" in vstats else None,
                        "privacy_status": str(vstatus.get("privacyStatus") or ""),
                    }
            except PlatformAdapterError:
                pass
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        ch_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "").strip()
        if not ch_id:
            return []
        data = self._http_request(
            "GET",
            "https://www.googleapis.com/youtube/v3/commentThreads",
            params={"part": "snippet", "allThreadsRelatedToChannelId": ch_id, "maxResults": "30"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read YouTube channel comments.",
        )
        items: list[dict[str, Any]] = []
        for thread in data.get("items") or []:
            top = ((thread.get("snippet") or {}).get("topLevelComment") or {})
            cid = str(top.get("id") or thread.get("id") or "")
            cs = top.get("snippet") or {}
            vid = str(cs.get("videoId") or "")
            items.append(
                {
                    "item_type": "comment",
                    "external_id": cid,
                    "external_thread_id": f"yt:thread:{thread.get('id') or cid}",
                    "related_post_id": vid,
                    "related_post_excerpt": f"YouTube Video {vid}",
                    "sender_external_id": str(cs.get("authorChannelId", {}).get("value") or cs.get("authorDisplayName") or ""),
                    "sender_name": str(cs.get("authorDisplayName") or "YouTube Viewer"),
                    "sender_handle": str(cs.get("authorDisplayName") or ""),
                    "body": str(cs.get("textOriginal") or cs.get("textDisplay") or ""),
                    "received_at": str(cs.get("publishedAt") or datetime.now(timezone.utc).isoformat()),
                    "original_url": f"https://www.youtube.com/watch?v={vid}&lc={cid}" if vid else "",
                }
            )
        return items

    def fetch_analytics(self, access_token: str, account: dict[str, Any]) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "statistics", "mine": "true"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read YouTube channel statistics.",
        )
        items = data.get("items") or []
        if not items:
            ch_id = str(account.get("metadata", {}).get("external_id") or account.get("account_identifier") or "").strip()
            if ch_id.startswith("UC"):
                data = self._http_request(
                    "GET",
                    "https://www.googleapis.com/youtube/v3/channels",
                    params={"part": "statistics", "id": ch_id},
                    headers={"Authorization": f"Bearer {access_token}"},
                    failure_message="Could not read YouTube channel statistics.",
                )
                items = data.get("items") or []
        stats = (items[0].get("statistics") or {}) if items else {}
        views_total = int(stats["viewCount"]) if "viewCount" in stats else None
        likes_28d: int | None = None
        watch_mins_28d: int | None = None
        subs_gained_28d: int | None = None
        analytics_api_verified = False
        analytics_warning = ""
        try:
            end_dt = datetime.now(timezone.utc).date()
            start_dt = end_dt - timedelta(days=28)
            rep = self._http_request(
                "GET",
                "https://youtubeanalytics.googleapis.com/v2/reports",
                params={
                    "ids": "channel==MINE",
                    "startDate": start_dt.isoformat(),
                    "endDate": end_dt.isoformat(),
                    "metrics": "views,estimatedMinutesWatched,likes,comments,subscribersGained",
                },
                headers={"Authorization": f"Bearer {access_token}"},
                failure_message="YouTube Analytics API v2 unavailable.",
                max_retries=0,
            )
            rows = rep.get("rows") or []
            if rows and isinstance(rows[0], list) and len(rows[0]) >= 5:
                watch_mins_28d = int(rows[0][1])
                likes_28d = int(rows[0][2])
                subs_gained_28d = int(rows[0][4])
                analytics_api_verified = True
        except PlatformAdapterError as exc:
            analytics_warning = str(exc)

        return {
            "followers_count": int(stats["subscriberCount"]) if "subscriberCount" in stats else account.get("followers_count"),
            "followers_delta": subs_gained_28d,
            "impressions": None,
            "reach": None,
            "likes": likes_28d,
            "comments_count": int(stats["commentCount"]) if "commentCount" in stats else None,
            "shares": None,
            "views": views_total,
            "watch_time_seconds": (watch_mins_28d * 60) if watch_mins_28d is not None else None,
            "clicks": None,
            "engagement_rate": None,
            "analytics_api_verified": analytics_api_verified,
            "analytics_warning": analytics_warning,
            "unavailable_metrics": ["impressions", "reach", "clicks"],
            "post_metrics": [],
        }

    def update_video_metadata(
        self,
        access_token: str,
        video_id: str,
        *,
        title: str,
        description: str,
        category_id: str = "22",
    ) -> dict[str, Any]:
        data = self._http_request(
            "PUT",
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "snippet"},
            json_body={
                "id": video_id,
                "snippet": {
                    "title": title[:100],
                    "description": description[:5000],
                    "categoryId": category_id,
                },
            },
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not update YouTube video metadata.",
            max_retries=0,
        )
        return {"video_id": str(data.get("id") or video_id), "updated": True}

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        if reply_mode == "private":
            raise PlatformPermissionError("YouTube does not support private replies to comments.")
        data = self._http_request(
            "POST",
            "https://www.googleapis.com/youtube/v3/comments",
            params={"part": "snippet"},
            json_body={
                "snippet": {
                    "parentId": inbox_item["external_id"],
                    "textOriginal": reply_text,
                }
            },
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not post YouTube comment reply.",
            max_retries=0,
        )
        return {"external_reply_id": str(data.get("id") or "replied")}


class TikTokAdapter(BasePlatformAdapter):
    platform = "tiktok"
    display_name = "TikTok"
    auth_method = "oauth2"
    oauth_auth_url = "https://www.tiktok.com/v2/auth/authorize/"
    oauth_token_url = "https://open.tiktokapis.com/v2/oauth/token/"
    oauth_revoke_url = "https://open.tiktokapis.com/v2/oauth/revoke/"
    default_scopes = ("user.info.basic", "user.info.stats", "video.list")
    uses_pkce = True
    client_id_param = "client_key"
    rules = PlatformRules(
        max_title_length=150,
        max_content_length=2200,
        max_hashtags=20,
        requires_video=True,
        supports_documents=False,
        supports_links=False,
        supports_private_reply=False,
        supports_native_scheduling=False,
        supports_direct_publish=False,
        manual_publish_instructions="TikTok Content Posting API (video.publish) requires TikTok developer audit approval and a video asset; use TikTok Studio for manual publishing until approved.",
    )
    api_limitations = (
        "TikTok Direct Messages are unavailable via the official TikTok Open API.",
        "Comment reading/replying requires specialized Research or Business Partner API approval.",
        "Direct video publishing (video.publish) requires TikTok app audit approval; unapproved apps can only upload drafts to creator inbox or use manual workflow.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("user.info.basic",), notes="Reads TikTok display name and avatar."),
        "posts.publish": CapabilitySpec("posts.publish", ("video.publish",), requires_developer_approval=True, notes="Requires TikTok Content Posting API audit approval."),
        "comments.read": CapabilitySpec("comments.read", (), unavailable_via_api=True, notes="Not available in standard TikTok Login/Content API."),
        "comments.reply": CapabilitySpec("comments.reply", (), unavailable_via_api=True, notes="Not available in standard TikTok Login/Content API."),
        "messages.read": CapabilitySpec("messages.read", (), unavailable_via_api=True, notes="TikTok Direct Messages are not available via official API."),
        "messages.send": CapabilitySpec("messages.send", (), unavailable_via_api=True, notes="TikTok Direct Messages are not available via official API."),
        "analytics.read": CapabilitySpec("analytics.read", ("user.info.stats", "video.list"), notes="Reads follower count and per-video view/like/comment/share counts."),
        "content.schedule": CapabilitySpec("content.schedule", (), requires_manual_action=True, notes="Prepares caption, hashtags, and video checklist for manual TikTok upload."),
        "media.upload": CapabilitySpec("media.upload", ("video.upload",), requires_developer_approval=True, notes="Uploads video draft to TikTok creator inbox."),
        "reactions.write": CapabilitySpec("reactions.write", (), unavailable_via_api=True, notes="Programmatic likes are not supported."),
    }

    def _format_scopes(self, scopes: list[str]) -> str:
        return ",".join(scopes)

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://open.tiktokapis.com/v2/user/info/",
            params={"fields": "open_id,union_id,avatar_url,display_name,follower_count,profile_deep_link"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read TikTok user profile.",
        )
        user = (data.get("data") or {}).get("user") or {}
        oid = str(user.get("open_id") or "")
        return {
            "external_id": oid,
            "display_name": str(user.get("display_name") or "TikTok Creator"),
            "username": oid,
            "profile_image_url": str(user.get("avatar_url") or ""),
            "profile_url": str(user.get("profile_deep_link") or ""),
            "followers_count": user.get("follower_count"),
        }

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._http_request(
            "POST",
            "https://open.tiktokapis.com/v2/video/list/",
            params={"fields": "id,title,video_description,create_time,share_url,like_count,comment_count,share_count,view_count"},
            json_body={"max_count": 20},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not list TikTok videos.",
        )
        posts: list[dict[str, Any]] = []
        for item in ((data.get("data") or {}).get("videos") or []):
            vid = str(item.get("id") or "")
            if not vid:
                continue
            posts.append(
                {
                    "external_post_id": vid,
                    "title": str(item.get("title") or "TikTok video"),
                    "content": str(item.get("video_description") or item.get("title") or ""),
                    "external_url": str(item.get("share_url") or ""),
                    "published_at": datetime.fromtimestamp(int(item.get("create_time") or 0), tz=timezone.utc).isoformat()
                    if item.get("create_time")
                    else datetime.now(timezone.utc).isoformat(),
                    "metrics": {
                        "views": item.get("view_count"),
                        "likes": item.get("like_count"),
                        "comments_count": item.get("comment_count"),
                        "shares": item.get("share_count"),
                    },
                }
            )
        return posts


class XAdapter(BasePlatformAdapter):
    platform = "x"
    display_name = "X"
    auth_method = "oauth2"
    oauth_auth_url = "https://x.com/i/oauth2/authorize"
    oauth_token_url = "https://api.x.com/2/oauth2/token"
    oauth_revoke_url = "https://api.x.com/2/oauth2/revoke"
    default_scopes = ("tweet.read", "tweet.write", "users.read", "offline.access")
    uses_pkce = True
    use_basic_auth_for_token = True
    rules = PlatformRules(
        max_title_length=120,
        max_content_length=280,
        max_hashtags=5,
        supports_documents=False,
        supports_links=True,
        supports_private_reply=False,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=260,
    )
    api_limitations = (
        "X API Free tier allows posting tweets (tweet.write) and basic profile read, while timeline/mention reads and DM access require X Basic or Pro API access.",
        "Standard post length is 280 characters.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("users.read",), notes="Reads authenticated X account profile and public_metrics."),
        "posts.publish": CapabilitySpec("posts.publish", ("tweet.write", "users.read"), notes="Publishes posts (tweets) via X API v2 POST /2/tweets."),
        "comments.read": CapabilitySpec("comments.read", ("tweet.read", "users.read"), notes="Reads mentions & replies (requires X Basic/Pro read tier)."),
        "comments.reply": CapabilitySpec("comments.reply", ("tweet.write",), notes="Publishes reply tweets with in_reply_to_tweet_id."),
        "messages.read": CapabilitySpec("messages.read", ("dm.read", "users.read"), notes="Reads DM events when dm.read scope and Basic/Pro tier are enabled."),
        "messages.send": CapabilitySpec("messages.send", ("dm.write",), notes="Sends Direct Messages via /2/dm_conversations/with/{id}/messages."),
        "analytics.read": CapabilitySpec("analytics.read", ("tweet.read", "users.read"), notes="Reads public_metrics; non_public_metrics require organic user context."),
        "content.schedule": CapabilitySpec("content.schedule", ("tweet.write",), notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("tweet.write",), notes="Media upload uses v1.1 media/upload or v2 media endpoints."),
        "reactions.write": CapabilitySpec("reactions.write", ("like.write", "users.read"), notes="Likes tweets when like.write scope is granted."),
    }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://api.twitter.com/2/users/me",
            params={"user.fields": "id,name,username,profile_image_url,public_metrics"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read X account profile.",
        )
        user = data.get("data") or {}
        uname = str(user.get("username") or "")
        metrics = user.get("public_metrics") or {}
        return {
            "external_id": str(user.get("id") or ""),
            "display_name": str(user.get("name") or uname or "X Account"),
            "username": f"@{uname.lstrip('@')}" if uname else "",
            "profile_image_url": str(user.get("profile_image_url") or ""),
            "profile_url": f"https://x.com/{uname.lstrip('@')}" if uname else "",
            "followers_count": metrics.get("followers_count"),
        }

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        uid = str(account.get("metadata", {}).get("external_id") or "")
        if not uid:
            profile = self.fetch_profile(access_token)
            uid = profile["external_id"]
        data = self._http_request(
            "GET",
            f"https://api.twitter.com/2/users/{uid}/tweets",
            params={"tweet.fields": "created_at,public_metrics", "max_results": "20"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not synchronize X posts.",
        )
        uname = str(account.get("username") or "").lstrip("@")
        posts: list[dict[str, Any]] = []
        for t in data.get("data") or []:
            tid = str(t.get("id") or "")
            if not tid:
                continue
            pm = t.get("public_metrics") or {}
            text = str(t.get("text") or "")
            posts.append(
                {
                    "external_post_id": tid,
                    "title": text[:80] or "X post",
                    "content": text,
                    "external_url": f"https://x.com/{uname or 'i'}/status/{tid}",
                    "published_at": str(t.get("created_at") or datetime.now(timezone.utc).isoformat()),
                    "metrics": {
                        "impressions": pm.get("impression_count"),
                        "likes": pm.get("like_count"),
                        "comments_count": pm.get("reply_count"),
                        "shares": pm.get("retweet_count"),
                    },
                }
            )
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        uid = str(account.get("metadata", {}).get("external_id") or "")
        if not uid:
            uid = self.fetch_profile(access_token)["external_id"]
        data = self._http_request(
            "GET",
            f"https://api.twitter.com/2/users/{uid}/mentions",
            params={
                "tweet.fields": "created_at,author_id,conversation_id,in_reply_to_user_id",
                "expansions": "author_id",
                "user.fields": "name,username",
                "max_results": "20",
            },
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read X mentions.",
        )
        users_by_id = {
            str(u.get("id")): u
            for u in ((data.get("includes") or {}).get("users") or [])
        }
        items: list[dict[str, Any]] = []
        for t in data.get("data") or []:
            tid = str(t.get("id") or "")
            author_id = str(t.get("author_id") or "")
            author = users_by_id.get(author_id, {})
            uname = str(author.get("username") or author_id)
            items.append(
                {
                    "item_type": "mention",
                    "external_id": tid,
                    "external_thread_id": f"x:conv:{t.get('conversation_id') or tid}",
                    "sender_external_id": author_id,
                    "sender_name": str(author.get("name") or uname or "X User"),
                    "sender_handle": f"@{uname.lstrip('@')}" if uname else "",
                    "body": str(t.get("text") or ""),
                    "received_at": str(t.get("created_at") or datetime.now(timezone.utc).isoformat()),
                    "original_url": f"https://x.com/{uname or 'i'}/status/{tid}",
                }
            )
        return items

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
        text = content.strip()
        if link_url.strip() and link_url.strip() not in text:
            text = f"{text} {link_url.strip()}".strip()
        data = self._http_request(
            "POST",
            "https://api.twitter.com/2/tweets",
            json_body={"text": text},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not publish post to X.",
            max_retries=0,
        )
        tid = str((data.get("data") or {}).get("id") or "")
        uname = str(account.get("username") or "").lstrip("@") or "i"
        return {
            "external_post_id": tid,
            "external_url": f"https://x.com/{uname}/status/{tid}" if tid else "",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        if reply_mode == "private" and inbox_item.get("sender_external_id"):
            pid = inbox_item["sender_external_id"]
            data = self._http_request(
                "POST",
                f"https://api.twitter.com/2/dm_conversations/with/{pid}/messages",
                json_body={"text": reply_text},
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                failure_message="Could not send X direct message.",
                max_retries=0,
            )
            return {"external_reply_id": str((data.get("data") or {}).get("dm_event_id") or "sent")}
        data = self._http_request(
            "POST",
            "https://api.twitter.com/2/tweets",
            json_body={
                "text": reply_text,
                "reply": {"in_reply_to_tweet_id": inbox_item["external_id"]},
            },
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not publish X reply.",
            max_retries=0,
        )
        return {"external_reply_id": str((data.get("data") or {}).get("id") or "replied")}

    def react_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reaction: str = "like",
    ) -> dict[str, Any]:
        uid = str(account.get("metadata", {}).get("external_id") or "")
        self._http_request(
            "POST",
            f"https://api.twitter.com/2/users/{uid}/likes",
            json_body={"tweet_id": inbox_item["external_id"]},
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not like X post.",
            max_retries=0,
        )
        return {"liked": True}


class TelegramAdapter(BasePlatformAdapter):
    platform = "telegram"
    display_name = "Telegram"
    auth_method = "bot_token"
    default_scopes = ("bot_api", "send_message", "get_updates")
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=200,
        max_content_length=4096,
        max_hashtags=20,
        supports_documents=True,
        supports_links=True,
        supports_private_reply=True,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=3500,
    )
    api_limitations = (
        "Bot API connection (`bot_token`) operates only on chats/channels where the bot interacts or holds admin rights.",
        "Personal Telegram account access requires separate Official MTProto authorization (`mtproto_user`) via QR login or phone OTP.",
        "Channel publishing via bot requires adding the bot as an administrator of the target channel/chat ID.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("bot_api",), notes="Verifies bot identity via getMe."),
        "posts.publish": CapabilitySpec("posts.publish", ("send_message",), notes="Publishes to configured default channel/chat ID via sendMessage."),
        "comments.read": CapabilitySpec("comments.read", ("get_updates",), notes="Reads incoming messages & group comments via getUpdates."),
        "comments.reply": CapabilitySpec("comments.reply", ("send_message",), notes="Replies to messages using reply_to_message_id."),
        "messages.read": CapabilitySpec("messages.read", ("get_updates",), notes="Reads incoming bot direct messages via getUpdates."),
        "messages.send": CapabilitySpec("messages.send", ("send_message",), notes="Sends direct messages to Telegram chats."),
        "analytics.read": CapabilitySpec("analytics.read", (), unavailable_via_api=True, notes="Telegram Bot API does not provide post impressions or click analytics."),
        "content.schedule": CapabilitySpec("content.schedule", ("send_message",), notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("send_message",), notes="Supports sendPhoto/sendDocument."),
        "reactions.write": CapabilitySpec("reactions.write", ("send_message",), notes="Supports setMessageReaction where bot permissions allow."),
    }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            f"https://api.telegram.org/bot{access_token}/getMe",
            failure_message="Could not verify Telegram bot token.",
        )
        if not data.get("ok"):
            raise PlatformAuthError("Telegram Bot API rejected the token.")
        bot = data.get("result") or {}
        uname = str(bot.get("username") or "")
        return {
            "external_id": str(bot.get("id") or ""),
            "display_name": str(bot.get("first_name") or uname or "Telegram Bot"),
            "username": f"@{uname.lstrip('@')}" if uname else "",
            "profile_image_url": "",
            "profile_url": f"https://t.me/{uname.lstrip('@')}" if uname else "",
            "followers_count": None,
        }

    def inspect_bot_permissions(self, access_token: str, chat_id: str = "") -> dict[str, Any]:
        me = self._http_request(
            "GET",
            f"https://api.telegram.org/bot{access_token}/getMe",
            failure_message="Could not inspect Telegram bot.",
        ).get("result") or {}
        bot_id = me.get("id")
        info: dict[str, Any] = {
            "bot_id": str(bot_id or ""),
            "username": f"@{str(me.get('username') or '').lstrip('@')}",
            "can_join_groups": bool(me.get("can_join_groups", False)),
            "can_read_all_group_messages": bool(me.get("can_read_all_group_messages", False)),
            "supports_inline_queries": bool(me.get("supports_inline_queries", False)),
            "target_chat_checked": chat_id.strip(),
            "target_chat": None,
            "bot_member_status": None,
            "can_post_messages": None,
        }
        target = chat_id.strip()
        if target and bot_id:
            try:
                chat_res = self._http_request(
                    "GET",
                    f"https://api.telegram.org/bot{access_token}/getChat",
                    params={"chat_id": target},
                    failure_message="Could not inspect target Telegram chat.",
                    max_retries=0,
                ).get("result") or {}
                info["target_chat"] = {
                    "id": str(chat_res.get("id") or ""),
                    "type": str(chat_res.get("type") or ""),
                    "title": str(chat_res.get("title") or ""),
                    "username": str(chat_res.get("username") or ""),
                }
                mem_res = self._http_request(
                    "GET",
                    f"https://api.telegram.org/bot{access_token}/getChatMember",
                    params={"chat_id": target, "user_id": str(bot_id)},
                    failure_message="Could not check bot membership in target chat.",
                    max_retries=0,
                ).get("result") or {}
                info["bot_member_status"] = str(mem_res.get("status") or "")
                info["can_post_messages"] = bool(
                    mem_res.get("can_post_messages")
                    or mem_res.get("status") in {"creator", "administrator"}
                )
            except PlatformAdapterError as exc:
                info["target_chat_error"] = str(exc)
        return info

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._http_request(
            "GET",
            f"https://api.telegram.org/bot{access_token}/getUpdates",
            params={"limit": "50"},
            failure_message="Could not read Telegram bot updates.",
        )
        items: list[dict[str, Any]] = []
        for upd in data.get("result") or []:
            msg = (
                upd.get("message")
                or upd.get("edited_message")
                or upd.get("channel_post")
                or upd.get("edited_channel_post")
                or upd.get("business_message")
                or {}
            )
            if not msg:
                continue
            mid = str(msg.get("message_id") or upd.get("update_id") or "")
            chat = msg.get("chat") or {}
            sender = msg.get("from") or chat
            chat_id = str(chat.get("id") or "")
            chat_type = str(chat.get("type") or "private")
            chat_title = str(chat.get("title") or "").strip()
            chat_username = str(chat.get("username") or "").lstrip("@")
            is_channel = "channel_post" in upd or "edited_channel_post" in upd or chat_type == "channel"
            item_type = "direct_message" if chat_type == "private" else ("reply" if msg.get("reply_to_message") else "comment")
            conv_type = (
                "direct_message"
                if chat_type == "private"
                else ("channel_post" if is_channel else "group_discussion")
            )
            first = str(sender.get("first_name") or "")
            last = str(sender.get("last_name") or "")
            full_name = (
                f"{first} {last}".strip()
                or chat_title
                or str(sender.get("username") or "Telegram User")
            )
            uname = str(sender.get("username") or "")
            reply_msg = msg.get("reply_to_message") or {}
            reply_excerpt = str(reply_msg.get("text") or reply_msg.get("caption") or "").strip()[:220]
            if not reply_excerpt and chat_title:
                reply_excerpt = f"Chat: {chat_title}"
            ts = msg.get("date")
            received_at = (
                datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
                if ts
                else datetime.now(timezone.utc).isoformat()
            )
            original_url = f"https://t.me/{chat_username}/{mid}" if chat_username and mid.isdigit() else ""
            items.append(
                {
                    "item_type": item_type,
                    "conversation_type": conv_type,
                    "external_id": f"{chat_id}:{mid}",
                    "external_thread_id": f"tg:chat:{chat_id}",
                    "related_post_id": chat_id,
                    "related_post_excerpt": reply_excerpt,
                    "sender_external_id": str(sender.get("id") or chat_id),
                    "sender_name": full_name,
                    "sender_handle": f"@{uname}" if uname else chat_id,
                    "body": str(msg.get("text") or msg.get("caption") or ""),
                    "received_at": received_at,
                    "original_url": original_url,
                }
            )
        return items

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
        chat_id = str(
            account.get("metadata", {}).get("default_chat_id")
            or account.get("account_identifier")
            or ""
        )
        if not chat_id:
            raise PlatformPermissionError("Configure a target Telegram channel/chat ID on the account first.")
        text = f"{content.strip()}\n{link_url.strip()}".strip() if link_url.strip() else content.strip()
        local_media = _resolve_local_media(media)
        if local_media:
            last_mid = ""
            with httpx.Client(transport=self._http_transport, timeout=60.0) as client:
                for idx, item in enumerate(local_media):
                    kind = item["kind"]
                    if kind == "video":
                        method, field_name = "sendVideo", "video"
                    elif kind == "audio":
                        method, field_name = "sendAudio", "audio"
                    elif kind == "image":
                        method, field_name = "sendPhoto", "photo"
                    else:
                        method, field_name = "sendDocument", "document"
                    form: dict[str, str] = {"chat_id": chat_id}
                    if idx == 0 and text:
                        form["caption"] = text[:1024]
                    if kind == "audio" and title:
                        form["title"] = title[:120]
                    with item["path"].open("rb") as fh:
                        resp = client.post(
                            f"https://api.telegram.org/bot{access_token}/{method}",
                            data=form,
                            files={field_name: (item["filename"], fh, item["mime_type"])},
                        )
                    payload = resp.json() if resp.content else {}
                    if resp.status_code >= 400 or not payload.get("ok"):
                        raise PlatformAdapterError(
                            str(payload.get("description") or f"Telegram {method} failed (HTTP {resp.status_code}).")
                        )
                    last_mid = str((payload.get("result") or {}).get("message_id") or last_mid)
            ext_url = f"https://t.me/{chat_id.lstrip('@')}/{last_mid}" if chat_id.startswith("@") and last_mid else ""
            return {
                "external_post_id": f"{chat_id}:{last_mid}" if last_mid else "",
                "external_url": ext_url,
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
        data = self._http_request(
            "POST",
            f"https://api.telegram.org/bot{access_token}/sendMessage",
            json_body={"chat_id": chat_id, "text": text},
            failure_message="Could not send message via Telegram Bot API.",
            max_retries=0,
        )
        if not data.get("ok"):
            raise PlatformAdapterError(str(data.get("description") or "Telegram rejected sendMessage."))
        res = data.get("result") or {}
        mid = str(res.get("message_id") or "")
        ext_url = f"https://t.me/{chat_id.lstrip('@')}/{mid}" if chat_id.startswith("@") and mid else ""
        return {
            "external_post_id": f"{chat_id}:{mid}" if mid else "",
            "external_url": ext_url,
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        ext = str(inbox_item.get("external_id") or "")
        chat_id, _, raw_mid = ext.partition(":")
        if not chat_id:
            chat_id = str(inbox_item.get("sender_external_id") or "")
        payload: dict[str, Any] = {"chat_id": chat_id, "text": reply_text}
        if raw_mid.isdigit():
            payload["reply_to_message_id"] = int(raw_mid)
        data = self._http_request(
            "POST",
            f"https://api.telegram.org/bot{access_token}/sendMessage",
            json_body=payload,
            failure_message="Could not send Telegram reply.",
            max_retries=0,
        )
        res = data.get("result") or {}
        return {"external_reply_id": str(res.get("message_id") or "sent")}


class GmailAdapter(BasePlatformAdapter):
    platform = "gmail"
    display_name = "Gmail"
    auth_method = "gmail_bridge"
    oauth_auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
    oauth_token_url = "https://oauth2.googleapis.com/token"
    default_scopes = (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/gmail.modify",
    )
    uses_pkce = True
    rules = PlatformRules(
        max_title_length=998,
        max_content_length=50000,
        max_hashtags=0,
        requires_title=True,
        supports_documents=False,
        supports_links=True,
        supports_private_reply=True,
        supports_native_scheduling=False,
        supports_direct_publish=False,
        manual_publish_instructions="Gmail is an email communication channel; use Unified Inbox replies or Gmail Send Requests rather than social feed posts.",
    )
    api_limitations = (
        "Gmail is an email channel: social posts, comments, followers, and social post analytics do not apply.",
        "Sending emails requires explicit owner approval via MARDA's protected Gmail approval workflow.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("https://www.googleapis.com/auth/gmail.readonly",), notes="Reads connected Gmail address."),
        "posts.publish": CapabilitySpec("posts.publish", (), unavailable_via_api=True, notes="Gmail does not have public social posts."),
        "comments.read": CapabilitySpec("comments.read", (), unavailable_via_api=True, notes="Gmail does not have public comments."),
        "comments.reply": CapabilitySpec("comments.reply", (), unavailable_via_api=True, notes="Use messages.send for email replies."),
        "messages.read": CapabilitySpec("messages.read", ("https://www.googleapis.com/auth/gmail.readonly",), notes="Synchronizes Gmail INBOX emails into Unified Inbox."),
        "messages.send": CapabilitySpec("messages.send", ("https://www.googleapis.com/auth/gmail.send",), notes="Sends approved email replies via Gmail API."),
        "analytics.read": CapabilitySpec("analytics.read", (), unavailable_via_api=True, notes="Social analytics do not apply to Gmail."),
        "content.schedule": CapabilitySpec("content.schedule", (), unavailable_via_api=True, notes="Social scheduling does not apply to Gmail."),
        "media.upload": CapabilitySpec("media.upload", (), unavailable_via_api=True, notes="Social media upload does not apply to Gmail."),
        "reactions.write": CapabilitySpec("reactions.write", (), unavailable_via_api=True, notes="Reactions do not apply to Gmail."),
    }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://gmail.googleapis.com/gmail/v1/users/me/profile",
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read Gmail profile.",
        )
        email = str(data.get("emailAddress") or "")
        return {
            "external_id": email,
            "display_name": email or "Gmail Account",
            "username": email,
            "profile_image_url": "",
            "profile_url": "https://mail.google.com/",
            "followers_count": None,
            "messages_total": data.get("messagesTotal"),
            "threads_total": data.get("threadsTotal"),
        }

    def get_message_detail(self, access_token: str, message_id: str) -> dict[str, Any]:
        from backend.application.gmail import GmailService

        raw_msg = self._http_request(
            "GET",
            f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
            params={"format": "full"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read Gmail message detail.",
        )
        return GmailService._message_detail(raw_msg)

    def get_thread(self, access_token: str, thread_id: str) -> dict[str, Any]:
        from backend.application.gmail import GmailService

        thread = self._http_request(
            "GET",
            f"https://gmail.googleapis.com/gmail/v1/users/me/threads/{thread_id}",
            params={"format": "full"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read Gmail thread.",
        )
        raw_messages = thread.get("messages") or []
        return {
            "thread_id": str(thread.get("id") or thread_id),
            "messages": [GmailService._message_detail(m) for m in raw_messages if isinstance(m, dict)],
        }

    def set_message_read_status(self, access_token: str, message_id: str, *, is_read: bool = True) -> dict[str, Any]:
        body = {"removeLabelIds": ["UNREAD"]} if is_read else {"addLabelIds": ["UNREAD"]}
        try:
            res = self._http_request(
                "POST",
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}/modify",
                json_body=body,
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                failure_message="Could not update Gmail read/unread status.",
                max_retries=0,
            )
            labels = [str(x) for x in (res.get("labelIds") or [])] if isinstance(res.get("labelIds"), list) else []
            return {
                "synced": True,
                "message_id": str(res.get("id") or message_id),
                "is_read": "UNREAD" not in labels if labels else is_read,
                "label_ids": labels,
            }
        except PlatformAdapterError as exc:
            err = str(exc)
            reason = (
                "missing_gmail_modify_scope"
                if any(k in err.lower() for k in ("403", "insufficient", "scope", "permission"))
                else err[:200]
            )
            return {"synced": False, "reason": reason}

    def verify_sent_message(self, access_token: str, message_id: str, *, expected_thread_id: str = "") -> dict[str, Any]:
        try:
            res = self._http_request(
                "GET",
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{message_id}",
                params={"format": "metadata"},
                headers={"Authorization": f"Bearer {access_token}"},
                failure_message="Could not verify sent Gmail message.",
                max_retries=0,
            )
            labels = [str(x) for x in (res.get("labelIds") or [])] if isinstance(res.get("labelIds"), list) else []
            actual_thread = str(res.get("threadId") or "")
            return {
                "verified": ("SENT" in labels) or bool(res.get("id")),
                "message_id": str(res.get("id") or message_id),
                "thread_id": actual_thread,
                "label_ids": labels,
                "thread_matched": (actual_thread == expected_thread_id) if expected_thread_id else True,
                "original_url": f"https://mail.google.com/mail/u/0/#sent/{message_id}",
            }
        except PlatformAdapterError as exc:
            return {"verified": False, "error": str(exc)[:240]}

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        listed = self._http_request(
            "GET",
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            params={"maxResults": "25", "labelIds": "INBOX"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not synchronize Gmail inbox.",
        )
        items: list[dict[str, Any]] = []
        for ref in (listed.get("messages") or [])[:25]:
            mid = str((ref or {}).get("id") or "").strip()
            if not mid:
                continue
            detail = self.get_message_detail(access_token, mid)
            thread_id = str(detail.get("thread_id") or mid)
            sender = str(detail.get("from") or "Gmail Sender")
            handle = sender.split("<", 1)[1].split(">", 1)[0].strip() if "<" in sender and ">" in sender else sender.strip()
            items.append(
                {
                    "item_type": "email",
                    "conversation_type": "email_thread",
                    "external_id": mid,
                    "external_thread_id": f"gmail:{thread_id}",
                    "related_post_excerpt": str(detail.get("subject") or ""),
                    "sender_external_id": sender,
                    "sender_name": sender,
                    "sender_handle": handle,
                    "body": f"{detail.get('subject', '')}\n\n{detail.get('body', '')}".strip(),
                    "received_at": str(detail.get("internal_date_iso") or datetime.now(timezone.utc).isoformat()),
                    "original_url": str(detail.get("original_url") or f"https://mail.google.com/mail/u/0/#inbox/{mid}"),
                    "is_read": bool(detail.get("is_read", False)),
                    "extra_metadata": {
                        "thread_id": thread_id,
                        "rfc_message_id": detail.get("rfc_message_id") or "",
                        "subject": detail.get("subject") or "",
                        "to": detail.get("to") or "",
                        "html_body": detail.get("html_body") or "",
                        "links": detail.get("links") or [],
                    },
                }
            )
        return items

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "private",
    ) -> dict[str, Any]:
        import base64
        import json
        from email.message import EmailMessage
        from email.policy import SMTP

        recipient = str(inbox_item.get("sender_handle") or inbox_item.get("sender_external_id") or "").strip()
        if not recipient:
            raise PlatformPermissionError("No valid email recipient on this inbox item.")
        raw_subj = str(inbox_item.get("related_post_excerpt") or "Your message").strip()
        subject = raw_subj if raw_subj.lower().startswith("re:") else f"Re: {raw_subj}"
        try:
            meta = json.loads(str(inbox_item.get("analysis_json") or "{}"))
            if not isinstance(meta, dict):
                meta = {}
        except ValueError:
            meta = {}
        gmail_thread_id = str(meta.get("thread_id") or "").strip()
        rfc_msg_id = str(meta.get("rfc_message_id") or "").strip()

        msg = EmailMessage(policy=SMTP)
        msg["To"] = recipient
        msg["Subject"] = subject[:200]
        if rfc_msg_id:
            msg["In-Reply-To"] = rfc_msg_id
            msg["References"] = rfc_msg_id
        msg.set_content(reply_text)
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        send_body: dict[str, Any] = {"raw": raw_b64}
        if gmail_thread_id:
            send_body["threadId"] = gmail_thread_id
        res = self._http_request(
            "POST",
            "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
            json_body=send_body,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Gmail rejected the reply send request.",
            max_retries=0,
        )
        return {
            "external_reply_id": str(res.get("id") or "sent"),
            "thread_id": str(res.get("threadId") or gmail_thread_id),
        }


class WhatsAppAdapter(BasePlatformAdapter):
    platform = "whatsapp"
    display_name = "WhatsApp"
    auth_method = "access_token"
    default_scopes = ("whatsapp_business_messaging", "whatsapp_business_management")
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=120,
        max_content_length=4096,
        max_hashtags=0,
        supports_documents=True,
        supports_links=True,
        supports_private_reply=True,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=3000,
    )
    api_limitations = (
        "Official WhatsApp Business Cloud API requires a Meta Business Phone Number ID and permanent/system-user access token.",
        "Inbound WhatsApp messages arrive via Meta Cloud API webhooks; MARDA cannot pull historical personal WhatsApp chats directly.",
        "Initiating conversations outside the 24-hour customer service window requires Meta-approved message templates.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec(
            "profile.read",
            ("whatsapp_business_management",),
            notes="Verifies Business Phone Number metadata via Graph API.",
        ),
        "posts.publish": CapabilitySpec(
            "posts.publish",
            (),
            unavailable_via_api=True,
            notes="WhatsApp is a direct messaging channel rather than a public feed.",
        ),
        "comments.read": CapabilitySpec(
            "comments.read",
            (),
            unavailable_via_api=True,
            notes="WhatsApp does not have public post comments.",
        ),
        "comments.reply": CapabilitySpec(
            "comments.reply",
            (),
            unavailable_via_api=True,
            notes="Use messages.send for WhatsApp replies.",
        ),
        "messages.read": CapabilitySpec(
            "messages.read",
            ("whatsapp_business_messaging",),
            requires_manual_action=True,
            notes="Inbound Cloud API messages require a webhook endpoint; local inbound history can be viewed once ingested.",
        ),
        "messages.send": CapabilitySpec(
            "messages.send",
            ("whatsapp_business_messaging",),
            notes="Sends text messages via Meta WhatsApp Business Cloud API /{phone_number_id}/messages.",
        ),
        "analytics.read": CapabilitySpec("analytics.read", (), unavailable_via_api=True, notes="Conversation analytics require Business Management UI."),
        "content.schedule": CapabilitySpec("content.schedule", ("whatsapp_business_messaging",), notes="Scheduled delivery to configured default recipient via MARDA scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("whatsapp_business_messaging",), notes="Supports /{phone_number_id}/media upload."),
        "reactions.write": CapabilitySpec("reactions.write", ("whatsapp_business_messaging",), notes="Supports WhatsApp reaction messages when message_id is available."),
    }

    def fetch_profile(self, access_token: str, phone_number_id_hint: str = "") -> dict[str, Any]:
        phone_id = phone_number_id_hint.strip()
        if not phone_id:
            raise PlatformPermissionError(
                "WhatsApp Business Cloud API requires a Phone Number ID alongside the access token."
            )
        data = self._http_request(
            "GET",
            f"https://graph.facebook.com/v20.0/{phone_id}",
            params={"fields": "id,display_phone_number,verified_name,quality_rating"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not verify WhatsApp Business Phone Number ID.",
        )
        verified_name = str(data.get("verified_name") or "WhatsApp Business")
        display_num = str(data.get("display_phone_number") or phone_id)
        return {
            "external_id": str(data.get("id") or phone_id),
            "display_name": f"{verified_name} ({display_num})".strip(),
            "username": display_num,
            "profile_image_url": "",
            "profile_url": "",
            "followers_count": None,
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
        meta = account.get("metadata") or {}
        phone_id = str(meta.get("phone_number_id") or meta.get("external_id") or account.get("account_identifier") or "").strip()
        recipient = str(meta.get("default_recipient") or "").strip()
        if not phone_id:
            raise PlatformPermissionError("Configure a WhatsApp Business Phone Number ID on the account first.")
        if not recipient:
            raise PlatformPermissionError("Configure a target WhatsApp recipient phone number on the account or reply to an inbound message.")
        body_text = f"{content.strip()}\n{link_url.strip()}".strip() if link_url.strip() else content.strip()
        data = self._http_request(
            "POST",
            f"https://graph.facebook.com/v20.0/{phone_id}/messages",
            json_body={
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "text",
                "text": {"preview_url": bool(link_url.strip()), "body": body_text},
            },
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not send WhatsApp Cloud API message.",
            max_retries=0,
        )
        msgs = data.get("messages") or []
        mid = str(msgs[0].get("id") or "") if msgs and isinstance(msgs[0], dict) else ""
        return {
            "external_post_id": mid,
            "external_url": "",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "private",
    ) -> dict[str, Any]:
        meta = account.get("metadata") or {}
        phone_id = str(meta.get("phone_number_id") or meta.get("external_id") or account.get("account_identifier") or "").strip()
        recipient = str(
            inbox_item.get("sender_external_id")
            or inbox_item.get("sender_handle")
            or meta.get("default_recipient")
            or ""
        ).strip()
        if not phone_id or not recipient:
            raise PlatformPermissionError("Missing WhatsApp Business Phone Number ID or recipient phone number.")
        payload: dict[str, Any] = {
            "messaging_product": "whatsapp",
            "to": recipient,
            "type": "text",
            "text": {"body": reply_text},
        }
        ext_id = str(inbox_item.get("external_id") or "").strip()
        if ext_id.startswith("wamid."):
            payload["context"] = {"message_id": ext_id}
        data = self._http_request(
            "POST",
            f"https://graph.facebook.com/v20.0/{phone_id}/messages",
            json_body=payload,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
            failure_message="Could not send WhatsApp reply.",
            max_retries=0,
        )
        msgs = data.get("messages") or []
        mid = str(msgs[0].get("id") or "sent") if msgs and isinstance(msgs[0], dict) else "sent"
        return {"external_reply_id": mid}


class ThreadsAdapter(BasePlatformAdapter):
    platform = "threads"
    display_name = "Threads"
    auth_method = "oauth2"
    oauth_auth_url = "https://threads.net/oauth/authorize"
    oauth_token_url = "https://graph.threads.net/oauth/access_token"
    default_scopes = (
        "threads_basic",
        "threads_content_publish",
        "threads_manage_replies",
        "threads_read_replies",
    )
    uses_pkce = False
    rules = PlatformRules(
        max_title_length=120,
        max_content_length=500,
        max_hashtags=10,
        supports_links=True,
        supports_private_reply=False,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=450,
    )
    api_limitations = (
        "Threads text posts are limited to 500 characters.",
        "Threads Direct Messaging is not exposed via the public Threads API.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("threads_basic",), notes="Reads Threads profile via graph.threads.net."),
        "posts.publish": CapabilitySpec("posts.publish", ("threads_content_publish",), notes="Publishes text/link posts via 2-step container + publish API."),
        "comments.read": CapabilitySpec("comments.read", ("threads_read_replies",), notes="Reads replies on published Threads posts."),
        "comments.reply": CapabilitySpec("comments.reply", ("threads_manage_replies",), notes="Publishes public replies to Threads comments."),
        "messages.read": CapabilitySpec("messages.read", (), unavailable_via_api=True, notes="Threads API does not expose direct messages."),
        "messages.send": CapabilitySpec("messages.send", (), unavailable_via_api=True, notes="Threads API does not expose direct messages."),
        "analytics.read": CapabilitySpec("analytics.read", ("threads_manage_insights",), requires_developer_approval=True, notes="Requires threads_manage_insights approval."),
        "content.schedule": CapabilitySpec("content.schedule", ("threads_content_publish",), notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", ("threads_content_publish",), notes="Supports IMAGE/VIDEO media_type URLs."),
        "reactions.write": CapabilitySpec("reactions.write", (), unavailable_via_api=True, notes="Threads API does not expose like creation."),
    }

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://graph.threads.net/v1.0/me",
            params={"fields": "id,username,name,threads_profile_picture_url"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read Threads profile.",
        )
        uname = str(data.get("username") or "")
        return {
            "external_id": str(data.get("id") or ""),
            "display_name": str(data.get("name") or uname or "Threads Account"),
            "username": f"@{uname.lstrip('@')}" if uname else "",
            "profile_image_url": str(data.get("threads_profile_picture_url") or ""),
            "profile_url": f"https://www.threads.net/@{uname.lstrip('@')}" if uname else "",
            "followers_count": None,
        }

    def sync_posts(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._http_request(
            "GET",
            "https://graph.threads.net/v1.0/me/threads",
            params={"fields": "id,text,permalink,timestamp,media_type", "limit": "20"},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not read Threads posts.",
        )
        posts: list[dict[str, Any]] = []
        for item in data.get("data") or []:
            pid = str(item.get("id") or "")
            if not pid:
                continue
            text = str(item.get("text") or "")
            posts.append(
                {
                    "external_post_id": pid,
                    "title": text.splitlines()[0][:120] if text else "Threads post",
                    "content": text,
                    "external_url": str(item.get("permalink") or ""),
                    "published_at": str(item.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                    "metrics": {},
                }
            )
        return posts

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        granted = {str(s).strip() for s in (account.get("granted_scopes") or []) if str(s).strip()}
        if granted and not granted.intersection({"r_member_social", "r_organization_social", "rw_organization_admin"}):
            raise PlatformPermissionError(
                "LinkedIn Messaging API (DMs) is closed to standard apps and reading post comments requires "
                "LinkedIn Community Management API (`r_organization_social` / `r_member_social`), which is not in granted scopes."
            )
        posts = self.sync_posts(access_token, account)
        items: list[dict[str, Any]] = []
        for post in posts[:10]:
            pid = post["external_post_id"]
            data = self._http_request(
                "GET",
                f"https://graph.threads.net/v1.0/{pid}/replies",
                params={"fields": "id,text,username,timestamp,permalink"},
                headers={"Authorization": f"Bearer {access_token}"},
                failure_message="Could not read Threads replies.",
            )
            for rep in data.get("data") or []:
                rid = str(rep.get("id") or "")
                if not rid:
                    continue
                uname = str(rep.get("username") or "threads_user")
                items.append(
                    {
                        "item_type": "reply",
                        "external_id": rid,
                        "external_thread_id": f"threads:{pid}:reply:{rid}",
                        "related_post_id": pid,
                        "related_post_excerpt": post["content"][:220],
                        "sender_external_id": uname,
                        "sender_name": f"@{uname.lstrip('@')}",
                        "sender_handle": f"@{uname.lstrip('@')}",
                        "body": str(rep.get("text") or ""),
                        "received_at": str(rep.get("timestamp") or datetime.now(timezone.utc).isoformat()),
                        "original_url": str(rep.get("permalink") or post["external_url"]),
                    }
                )
        return items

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
        uid = str(account.get("metadata", {}).get("external_id") or "me")
        text = f"{content.strip()}\n{link_url.strip()}".strip() if link_url.strip() else content.strip()
        container = self._http_request(
            "POST",
            f"https://graph.threads.net/v1.0/{uid}/threads",
            params={"media_type": "TEXT", "text": text},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not create Threads post container.",
            max_retries=0,
        )
        creation_id = str(container.get("id") or "")
        pub = self._http_request(
            "POST",
            f"https://graph.threads.net/v1.0/{uid}/threads_publish",
            params={"creation_id": creation_id},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not publish Threads post.",
            max_retries=0,
        )
        post_id = str(pub.get("id") or creation_id)
        return {
            "external_post_id": post_id,
            "external_url": "",
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        uid = str(account.get("metadata", {}).get("external_id") or "me")
        container = self._http_request(
            "POST",
            f"https://graph.threads.net/v1.0/{uid}/threads",
            params={"media_type": "TEXT", "text": reply_text, "reply_to_id": str(inbox_item["external_id"])},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not create Threads reply container.",
            max_retries=0,
        )
        pub = self._http_request(
            "POST",
            f"https://graph.threads.net/v1.0/{uid}/threads_publish",
            params={"creation_id": str(container.get("id") or "")},
            headers={"Authorization": f"Bearer {access_token}"},
            failure_message="Could not publish Threads reply.",
            max_retries=0,
        )
        return {"external_reply_id": str(pub.get("id") or "replied")}


class RedditAdapter(BasePlatformAdapter):
    platform = "reddit"
    display_name = "Reddit"
    auth_method = "oauth2"
    oauth_auth_url = "https://www.reddit.com/api/v1/authorize"
    oauth_token_url = "https://www.reddit.com/api/v1/access_token"
    default_scopes = ("identity", "read", "privatemessages", "submit", "history")
    uses_pkce = False
    use_basic_auth_for_token = True
    _user_agent = "MARDA-Local-Assistant/1.0"
    rules = PlatformRules(
        max_title_length=300,
        max_content_length=40000,
        max_hashtags=0,
        requires_title=True,
        supports_links=True,
        supports_private_reply=True,
        supports_native_scheduling=False,
        supports_direct_publish=True,
        char_warning_threshold=10000,
    )
    api_limitations = (
        "Reddit submissions require a target subreddit (`r/name` saved in account metadata or passed in `u/<username>` profile posting).",
        "OAuth requests require a compliant User-Agent and granted `identity`, `read`, `privatemessages`, and `submit` scopes.",
    )
    capability_specs = {
        "profile.read": CapabilitySpec("profile.read", ("identity",), notes="Reads Reddit /api/v1/me profile."),
        "posts.publish": CapabilitySpec("posts.publish", ("submit",), notes="Submits posts to a subreddit or user profile via /api/submit."),
        "comments.read": CapabilitySpec("comments.read", ("read", "privatemessages"), notes="Reads comment replies and username mentions via /message/inbox."),
        "comments.reply": CapabilitySpec("comments.reply", ("submit",), notes="Posts replies via /api/comment."),
        "messages.read": CapabilitySpec("messages.read", ("privatemessages",), notes="Reads direct private messages via /message/inbox."),
        "messages.send": CapabilitySpec("messages.send", ("privatemessages", "submit"), notes="Replies to direct messages or sends via /api/compose."),
        "analytics.read": CapabilitySpec("analytics.read", (), unavailable_via_api=True, notes="Reddit OAuth API does not expose detailed post impression analytics."),
        "content.schedule": CapabilitySpec("content.schedule", ("submit",), notes="Scheduled via MARDA background scheduler."),
        "media.upload": CapabilitySpec("media.upload", (), requires_manual_action=True, notes="External image/video media should be uploaded or linked by URL."),
        "reactions.write": CapabilitySpec("reactions.write", ("vote",), notes="Requires 'vote' OAuth scope."),
    }

    def _extra_auth_params(self) -> dict[str, str]:
        return {"duration": "permanent"}

    def _headers(self, access_token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token}", "User-Agent": self._user_agent}

    def fetch_profile(self, access_token: str) -> dict[str, Any]:
        data = self._http_request(
            "GET",
            "https://oauth.reddit.com/api/v1/me",
            headers=self._headers(access_token),
            failure_message="Could not read Reddit profile.",
        )
        uname = str(data.get("name") or "")
        return {
            "external_id": str(data.get("id") or uname),
            "display_name": f"u/{uname}" if uname else "Reddit User",
            "username": uname,
            "profile_image_url": str(data.get("icon_img") or "").split("?")[0],
            "profile_url": f"https://www.reddit.com/user/{uname}" if uname else "",
            "followers_count": None,
        }

    def sync_inbox(self, access_token: str, account: dict[str, Any]) -> list[dict[str, Any]]:
        data = self._http_request(
            "GET",
            "https://oauth.reddit.com/message/inbox",
            params={"limit": "25", "raw_json": "1"},
            headers=self._headers(access_token),
            failure_message="Could not read Reddit inbox.",
        )
        items: list[dict[str, Any]] = []
        children = (data.get("data") or {}).get("children") or []
        for child in children:
            kind = str(child.get("kind") or "")
            d = child.get("data") or {}
            fullname = str(d.get("name") or "")
            if not fullname:
                continue
            is_comment = kind == "t1" or bool(d.get("was_comment"))
            subj = str(d.get("subject") or "")
            item_type = (
                "mention"
                if "mention" in subj.lower()
                else ("comment" if is_comment else "direct_message")
            )
            author = str(d.get("author") or "reddit_user")
            ts = d.get("created_utc")
            received_at = (
                datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
                if ts
                else datetime.now(timezone.utc).isoformat()
            )
            ctx = str(d.get("context") or "")
            orig_url = f"https://www.reddit.com{ctx}" if ctx.startswith("/") else "https://www.reddit.com/message/inbox"
            items.append(
                {
                    "item_type": item_type,
                    "conversation_type": "comment_thread" if is_comment else "direct_message",
                    "external_id": fullname,
                    "external_thread_id": f"reddit:{d.get('first_message_name') or d.get('parent_id') or fullname}",
                    "related_post_id": str(d.get("parent_id") or ""),
                    "related_post_excerpt": str(d.get("link_title") or subj or "")[:220],
                    "sender_external_id": author,
                    "sender_name": f"u/{author}",
                    "sender_handle": author,
                    "body": str(d.get("body") or ""),
                    "received_at": received_at,
                    "original_url": orig_url,
                    "is_read": not bool(d.get("new", True)),
                }
            )
        return items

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
        meta = account.get("metadata") or {}
        username = str(account.get("username") or "").lstrip("u/").strip()
        sr = str(meta.get("default_subreddit") or (f"u_{username}" if username else "")).strip()
        if not sr:
            raise PlatformPermissionError("Configure a target subreddit (`default_subreddit`) on the Reddit account.")
        form: dict[str, Any] = {
            "api_type": "json",
            "sr": sr,
            "title": title.strip() or content.strip()[:120],
            "kind": "link" if link_url.strip() and not content.strip() else "self",
        }
        if link_url.strip():
            form["url"] = link_url.strip()
        if content.strip():
            form["text"] = content.strip()
        data = self._http_request(
            "POST",
            "https://oauth.reddit.com/api/submit",
            data=form,
            headers=self._headers(access_token),
            failure_message="Could not publish Reddit submission.",
            max_retries=0,
        )
        res_data = (data.get("json") or {}).get("data") or {}
        return {
            "external_post_id": str(res_data.get("name") or res_data.get("id") or ""),
            "external_url": str(res_data.get("url") or ""),
            "published_at": datetime.now(timezone.utc).isoformat(),
        }

    def reply_to_item(
        self,
        access_token: str,
        account: dict[str, Any],
        *,
        inbox_item: dict[str, Any],
        reply_text: str,
        reply_mode: str = "public",
    ) -> dict[str, Any]:
        thing_id = str(inbox_item.get("external_id") or "").strip()
        if reply_mode == "private" and not thing_id.startswith("t4_"):
            to_user = str(inbox_item.get("sender_handle") or inbox_item.get("sender_external_id") or "").lstrip("u/")
            subj = str(inbox_item.get("related_post_excerpt") or "Reply from MARDA")[:100]
            self._http_request(
                "POST",
                "https://oauth.reddit.com/api/compose",
                data={"api_type": "json", "to": to_user, "subject": subj, "text": reply_text},
                headers=self._headers(access_token),
                failure_message="Could not send Reddit private message.",
                max_retries=0,
            )
            return {"external_reply_id": f"pm:{to_user}"}
        data = self._http_request(
            "POST",
            "https://oauth.reddit.com/api/comment",
            data={"api_type": "json", "thing_id": thing_id, "text": reply_text},
            headers=self._headers(access_token),
            failure_message="Could not post Reddit reply.",
            max_retries=0,
        )
        things = ((data.get("json") or {}).get("data") or {}).get("things") or []
        rid = str((things[0].get("data") or {}).get("name") or "replied") if things and isinstance(things[0], dict) else "replied"
        return {"external_reply_id": rid}


class PlatformRegistry:
    """Extensible registry of platform adapters."""

    def __init__(self) -> None:
        self._adapters: dict[str, BasePlatformAdapter] = {}

    def register(self, adapter: BasePlatformAdapter) -> None:
        self._adapters[adapter.platform] = adapter

    def get(self, platform: str) -> BasePlatformAdapter:
        adapter = self._adapters.get(platform)
        if adapter is None:
            raise PlatformAdapterError(f"Unsupported social platform: {platform}")
        return adapter

    def all(self) -> list[BasePlatformAdapter]:
        return list(self._adapters.values())

    def set_transport(self, platform: str, transport: httpx.BaseTransport | None) -> None:
        self.get(platform).set_transport(transport)


def create_default_registry(
    http_transport: httpx.BaseTransport | None = None,
) -> PlatformRegistry:
    registry = PlatformRegistry()
    for cls in (
        LinkedInAdapter,
        FacebookAdapter,
        InstagramAdapter,
        YouTubeAdapter,
        TikTokAdapter,
        XAdapter,
        TelegramAdapter,
        GmailAdapter,
        WhatsAppAdapter,
        ThreadsAdapter,
        RedditAdapter,
    ):
        registry.register(cls(http_transport=http_transport))
    return registry
