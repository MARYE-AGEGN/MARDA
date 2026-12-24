from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from backend.application.social_hub import SocialHubService


_PLATFORMS = ("linkedin", "facebook", "instagram", "youtube", "tiktok", "x", "telegram", "gmail", "whatsapp", "threads", "reddit")


class SocialMediaManagerAgent:
    """Executes natural-language owner commands against real Social Hub services and SQLite data."""

    def __init__(self, social_hub: SocialHubService) -> None:
        self._hub = social_hub

    @staticmethod
    def is_social_command(text: str) -> bool:
        lower = text.lower()
        social_terms = (
            "social media", "linkedin", "instagram", "facebook", "youtube",
            "tiktok", "telegram", "gmail", "whatsapp", "threads", "reddit",
            "unread messages", "comments",
            "business enquiries", "business inquiries", "schedule this content",
            "draft replies", "negative feedback", "unanswered questions",
            "social hub", "my posts", "recent posts performed",
        )
        return any(term in lower for term in social_terms)

    def execute_command(self, owner_id: str, command: str) -> dict[str, Any]:
        text = command.strip()
        lower = text.lower()
        accounts = self._hub.list_accounts(owner_id)
        accounts_checked = [
            f"{a['platform']}:{a['display_name']} ({a['connection_status']})"
            for a in accounts
        ]
        limitations: list[str] = []
        disconnected = [a for a in accounts if a["connection_status"] != "connected"]
        if not accounts:
            limitations.append("No social media accounts have been added or connected yet.")
        elif disconnected:
            limitations.append(
                "Some accounts are not connected: "
                + ", ".join(f"{a['platform']}:{a['display_name']} ({a['connection_status']})" for a in disconnected)
            )

        mentioned_platforms = [p for p in _PLATFORMS if re.search(rf"\b{re.escape(p)}\b", lower)]
        actions_performed: list[str] = []
        pending_items: list[str] = []
        retrieved: dict[str, Any] = {}

        # 1. Draft replies to latest N comments
        if "draft repl" in lower or ("reply" in lower and "comment" in lower):
            count_match = re.search(r"\b(\d+)\b", lower)
            limit = min(int(count_match.group(1)) if count_match else 5, 20)
            target_platform = mentioned_platforms[0] if mentioned_platforms else None
            items = self._hub.list_inbox(
                owner_id,
                platform=target_platform,
                item_type="comment",
                unanswered=True,
                limit=limit,
            )
            created_drafts = []
            for item in items:
                draft = self._hub.create_response_draft(
                    owner_id,
                    item["id"],
                    style="professional",
                )
                created_drafts.append(draft)
            retrieved["comments_found"] = len(items)
            retrieved["response_drafts"] = created_drafts
            actions_performed.append(
                f"Prepared {len(created_drafts)} context-aware reply draft(s) (awaiting explicit owner approval before sending)."
            )
            if created_drafts:
                pending_items.append(f"{len(created_drafts)} response draft(s) await owner approval.")
            summary = (
                f"Checked {len(accounts)} account(s). Found {len(items)} unanswered comment(s) "
                f"and generated {len(created_drafts)} reply draft(s) for your review."
            )
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        # 2. Adapt a post across platforms
        if "adapt" in lower and ("for " in lower or mentioned_platforms):
            drafts = self._hub.list_drafts(owner_id)
            if not drafts:
                summary = "No saved draft exists to adapt yet. Create a draft in Content Studio first."
                limitations.append("No source draft found in local database.")
                return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)
            source_draft = drafts[0]
            targets = [p for p in mentioned_platforms if p != source_draft["platform"]] or ["facebook", "x"]
            adapted = self._hub.adapt_draft_for_platforms(owner_id, str(source_draft["id"]), targets)
            retrieved["adapted_versions"] = adapted
            actions_performed.append(f"Adapted draft '{source_draft['title']}' for {', '.join(targets)}.")
            summary = f"Adapted '{source_draft['title']}' for {', '.join(targets)} respecting platform length and tone rules."
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        # 3. Prepare / write a post about topic
        if any(phrase in lower for phrase in ("prepare a post", "write a post", "draft a post", "create a post")):
            topic_match = re.search(r"about\s+(.+)$", text, re.IGNORECASE)
            topic = topic_match.group(1).strip().rstrip(".") if topic_match else text
            platform = mentioned_platforms[0] if mentioned_platforms else "linkedin"
            assisted = self._hub.assist_content(owner_id, mode="draft", topic=topic, platform=platform)
            draft = self._hub.create_draft(
                owner_id,
                platform=platform,
                title=str(assisted.get("title") or topic)[:180],
                content=str(assisted.get("result") or ""),
                hashtags=list(assisted.get("hashtags") or []),
            )
            retrieved["draft"] = draft
            actions_performed.append(f"Created local {platform} draft '{draft['title']}'.")
            pending_items.append("Review and approve draft before scheduling or publishing.")
            summary = f"Created a {platform} draft on '{topic}' in Content Studio."
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        # 4. Schedule content
        if "schedule" in lower:
            drafts = self._hub.list_drafts(owner_id)
            if not drafts:
                summary = "No draft available to schedule. Create a post in Content Studio first."
                return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)
            pending_items.append(
                f"Draft '{drafts[0]['title']}' is ready in Content Studio; select target accounts and scheduled time in Publishing Calendar to stage it for approval."
            )
            retrieved["latest_draft"] = drafts[0]
            summary = f"Located latest draft '{drafts[0]['title']}' ready for scheduling after owner approval."
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        # 5. Reports / performance / comparison
        if "report" in lower:
            period = "daily" if "daily" in lower else "monthly" if "monthly" in lower else "weekly"
            report = self._hub.generate_report(owner_id, period_type=period)
            retrieved["report"] = report
            actions_performed.append(f"Generated {period} performance report from stored SQLite metrics.")
            summary = (
                f"Generated {period} report covering {report['summary']['published_posts']} published post(s) "
                f"and {report['summary']['inbox_items_total']} inbox interaction(s)."
            )
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        if "performed best" in lower or "best" in lower or "compare" in lower or "performance" in lower:
            analysis = self._hub.get_ai_performance_analysis(owner_id)
            overview = self._hub.get_analytics_overview(owner_id)
            retrieved["analytics"] = overview
            retrieved["analysis"] = analysis
            actions_performed.append("Evaluated stored analytics and post performance metrics.")
            top = analysis["measured_results"].get("top_post")
            summary = (
                f"Top measured post: '{top['title']}' on {top['platform']}."
                if top
                else "No measured post metrics are stored yet. Connect and synchronize accounts to retrieve real performance data."
            )
            return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

        # 6. Inbox queries (unread, negative, questions, business enquiries, attention, summary)
        inbox_kwargs: dict[str, Any] = {"limit": 25}
        if len(mentioned_platforms) == 1:
            inbox_kwargs["platform"] = mentioned_platforms[0]
        if "unread" in lower:
            inbox_kwargs["unread"] = True
        if "unanswered" in lower or "question" in lower:
            inbox_kwargs["unanswered"] = True
        if "question" in lower:
            inbox_kwargs["filter_tag"] = "questions"
        elif "negative" in lower or "complaint" in lower:
            inbox_kwargs["filter_tag"] = "negative"
        elif "business" in lower or "enquir" in lower or "inquir" in lower or "opportunity" in lower:
            inbox_kwargs["filter_tag"] = "opportunities"
        elif "comment" in lower:
            inbox_kwargs["item_type"] = "comment"
        elif "message" in lower or "dm" in lower:
            inbox_kwargs["item_type"] = "direct_message"

        items = self._hub.list_inbox(owner_id, **inbox_kwargs)
        if len(mentioned_platforms) > 1:
            items = [it for it in items if it["platform"] in mentioned_platforms]

        dashboard = self._hub.get_dashboard_overview(owner_id)
        retrieved["inbox_items"] = items
        retrieved["dashboard"] = dashboard
        actions_performed.append("Queried unified Social Hub database and inbox records.")
        if dashboard["pending_comments"] or dashboard["unread_messages"]:
            pending_items.append(
                f"{dashboard['unread_messages']} unread message(s) and {dashboard['pending_comments']} pending comment(s)."
            )
        summary = (
            f"Checked {len(accounts)} configured account(s) across {', '.join(mentioned_platforms) if mentioned_platforms else 'all platforms'}. "
            f"Found {len(items)} matching inbox item(s). "
            f"Overall: {dashboard['unread_messages']} unread, {dashboard['pending_comments']} pending comments, "
            f"{dashboard['scheduled_posts']} scheduled posts."
        )
        return self._result(text, summary, retrieved, accounts_checked, actions_performed, pending_items, limitations)

    @staticmethod
    def _result(
        command: str,
        summary: str,
        retrieved: dict[str, Any],
        accounts_checked: list[str],
        actions_performed: list[str],
        pending_items: list[str],
        limitations: list[str],
    ) -> dict[str, Any]:
        return {
            "handled": True,
            "command": command,
            "summary": summary,
            "retrieved": retrieved,
            "accounts_checked": accounts_checked,
            "actions_performed": actions_performed,
            "pending_items": pending_items,
            "limitations": limitations,
        }
