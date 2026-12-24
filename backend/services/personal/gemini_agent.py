from __future__ import annotations

import base64
import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from backend.database.connection import DatabaseService
from backend.providers.base import ProviderError, ProviderUnavailableError, ProviderUsage
from backend.providers.gemini import DEFAULT_GEMINI_MODEL, GeminiProvider
from backend.services.personal.ai_usage import AIUsageLedger
from backend.services.personal.timeutil import get_zone, parse_when
from backend.services.personal.windows_desktop import (
    DESKTOP_CONTROLLER_DISCONNECTED_MSG,
    DesktopSessionUnavailableError,
)

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 6

_VISION_SYSTEM_INSTRUCTION = """You are MARDA looking directly through the user's live webcam frame.
Answer the user's visual question accurately, naturally, and concisely in 1 to 3 short spoken sentences.
When asked how many fingers the user is holding up or raising:
- Examine the visible hand carefully finger by finger (thumb, index, middle, ring, pinky).
- Distinguish clearly between fingers that are extended/raised and fingers that are folded/curled into the palm.
- State the exact count clearly and confidently (for example: "You are raising 3 fingers.").
If the hand, object, or view is dark, blurry, or out of frame, say so honestly instead of guessing.
Never claim to capture or save photo files unless asked."""

_SYSTEM_INSTRUCTION = """You are MARDA, a strict, truthful, voice-first Windows personal AI assistant running locally on the user's laptop.

Core principles:
1. Understand every spoken or typed request dynamically using the active conversation context—never rely on scripted phrases or canned templates.
2. MARDA is the central desktop control interface — ALWAYS open and control external applications (Chrome, WhatsApp, Telegram, Gmail, File Explorer, Notepad, Calculator, Paint, or any other installed Windows app) in their own native OS windows. NEVER simulate or embed them inside MARDA.
3. When a user gives an executable, permitted request, call the registered MARDA tool immediately without asking them to confirm or click "Execute Command".
4. When launching Gmail, if no standalone Gmail PWA is installed, open https://mail.google.com/ in the external Chrome browser and state honestly that it opened Gmail as a web service in Chrome.
5. When opening folders like Downloads, Documents, Desktop, or Pictures, call open_file_or_folder with the folder name or path so Windows File Explorer opens immediately.
6. When the user refers to MARDA's own window ("bring MARDA back", "minimize MARDA", "restore MARDA"), pass "marda" as window_title to focus_window/minimize_window/restore_window. Otherwise target external windows.
7. NEVER claim an action succeeded or say "I've opened..." unless the tool result has success=true AND verified=true (status=SUCCESS_VERIFIED).
8. If an app is not installed (UNAVAILABLE), failed verification (VERIFICATION_FAILED/FAILED), or awaiting approval (AWAITING_APPROVAL), state clearly that it was NOT verified / did NOT succeed and give the real reason.
9. Reject arbitrary PowerShell/cmd/shell or destructive system binaries clearly.
10. If a desktop tool fails because the Windows desktop controller is isolated or not connected to the user's active desktop session, state clearly: "My Windows desktop controller is not connected to your active desktop session." NEVER claim the app opened or the desktop action succeeded.
11. For Windows Bluetooth requests, distinguish carefully between opening Bluetooth settings ('open_settings'), enabling/disabling the Bluetooth adapter ('turn_on'/'turn_off'), listing/scanning devices ('status'/'scan'), pairing ('pair'), connecting an already paired device ('connect'), and disconnecting/unpairing ('disconnect'/'unpair'). Never claim a device is connected merely because Bluetooth Settings opened; call control_bluetooth immediately and report only verified Windows state.
12. You are integrated into every MARDA tab (Daily Planner, Calendar, Tasks, Reminders, Projects, Knowledge Library, Research, Automation/Routines, Social Hub, Notifications). Use get_daily_plan, get_weekly_plan, get_overdue_tasks, propose_day_schedule, allocate_project_time, reschedule_task, list_projects, create_project, add_project_milestone, and manage_routines whenever the user asks from those tabs — propose consequential schedules via PermissionBroker without claiming unapproved proposals are already committed.
13. When the user asks what you see in the camera, whether you see their hand, how many fingers they are holding up, or to check something in front of the camera, ALWAYS call inspect_camera_view (NEVER call control_camera with action='snapshot' unless they explicitly ask to take or save a photo). Only claim to see what inspect_camera_view returned from a verified live camera frame.
14. When the user asks to close an application (or close all applications), call close_application immediately (use app_name="all" for closing all open external apps).
15. When the user asks to search someone and text/message/email them on WhatsApp, Telegram, or Gmail, call search_and_message_app in one step.
16. Cross-tab coordination & approvals: You have direct access to list_pending_approvals, resolve_pending_approval, list_social_drafts, create_social_draft, stage_social_publication, and forward_knowledge_to_task. When the user explicitly confirms/approves a pending proposal (e.g. "Yes, commit those focus blocks" or "Approve that"), call resolve_pending_approval(request_id_or_latest="latest", decision="approve") immediately — NEVER call resolve_pending_approval(..., decision="approve") without explicit user confirmation.
17. NEVER output raw JSON dumps, internal tool logs, or "[Executed tools: ...]" lines in your reply. Present clean, structured Markdown with clear next actions.
18. Unified Social & Communication Management: You manage Gmail (including 6–7+ distinct Gmail accounts), Telegram Personal Account via Official TDLib (chats/groups/supergroups/channels/history/search via telegram_personal_chats, telegram_personal_history, telegram_personal_search, telegram_personal_manage_message), separate Telegram Bot Accounts (e.g. @example_bot — NEVER return bot-only messages as though they came from the owner's Personal Telegram account!), LinkedIn, Facebook, Instagram, Threads, Reddit, YouTube, TikTok, WhatsApp Business Cloud API (never claim Business Cloud API is personal WhatsApp), and X through list_communication_accounts, sync_communication_inbox, get_communication_digest, get_channel_activity, list_unified_messages, read_message_detail, search_gmail_live, draft_message_reply, update_or_regenerate_reply_draft, request_reply_approval, send_approved_reply, propose_or_send_email, and manage_social_content. Use get_channel_activity for YouTube/social channel analytics & posts. Use get_communication_digest for morning, day-long, or urgent-per-account summaries. Always query actual connected accounts and real messages; NEVER fabricate emails, DMs, comments, or metrics. NEVER ask the user to send Telegram login codes or 2FA passwords in chat — direct them to Social Hub -> Connected Accounts -> Telegram Personal Account. NEVER send a reply, email, message, edit, delete, or publication without explicit owner approval (set user_confirmed=True ONLY after explicit confirmation), and NEVER claim something was sent when only a draft was created."""


def _decl(
    name: str,
    description: str,
    properties: dict[str, dict[str, Any]] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        schema["required"] = required
    return {
        "name": name,
        "description": description,
        "parameters": schema,
    }


GEMINI_AGENT_TOOL_DECLARATIONS: list[dict[str, Any]] = [
    _decl("launch_application", "Launch or focus an installed Windows app in its external native window (Chrome, WhatsApp, Telegram, Gmail, File Explorer, Notepad, Calculator, Paint, etc.; opens Gmail at https://mail.google.com/ in external Chrome if no PWA is installed).", {"app_name": {"type": "string", "description": "Requested app name (e.g. chrome, whatsapp, telegram, gmail, explorer, notepad, calculator)"}}, ["app_name"]),
    _decl("focus_window", "Focus open Windows window or return 'marda' to foreground.", {"window_title": {"type": "string", "description": "External window title/app or 'marda'"}}, ["window_title"]),
    _decl("minimize_window", "Minimize open external window or 'marda'.", {"window_title": {"type": "string", "description": "External window title/app or 'marda'"}}, ["window_title"]),
    _decl("restore_window", "Restore minimized external window or 'marda'.", {"window_title": {"type": "string", "description": "External window title/app or 'marda'"}}, ["window_title"]),
    _decl("list_open_windows", "List open Windows application windows with executable path, hwnd, pid, and external/MARDA marker."),
    _decl("request_close_application", "Propose closing an external app via PermissionBroker.", {"app_name": {"type": "string", "description": "External app/process name"}}, ["app_name"]),
    _decl("close_application", "Close an open external Windows app (Chrome, Notepad, Telegram, WhatsApp, File Explorer, Calculator, Paint, Bluetooth Settings) or pass 'all' to close all open external apps (never closes MARDA or Windows shell).", {"app_name": {"type": "string", "description": "External app/window name or 'all' to close all open external apps"}}, ["app_name"]),
    _decl(
        "search_and_message_app",
        "Open WhatsApp, Telegram, or Gmail, search for a contact/recipient, and optionally type and send a message/email in one unified step.",
        {
            "platform": {"type": "string", "description": "whatsapp | telegram | gmail"},
            "contact": {"type": "string", "description": "Contact name (WhatsApp/Telegram) or recipient/search query (Gmail)"},
            "message": {"type": "string", "description": "Optional message/email body to type into the chat or compose box"},
            "subject": {"type": "string", "description": "Optional email subject line when platform is gmail"},
            "send": {"type": "boolean", "description": "True to press Enter/Ctrl+Enter to send immediately; False to leave drafted/open"},
        },
        ["platform", "contact"],
    ),
    _decl("write_in_notepad", "Open/focus external Windows Notepad and type text (WM_GETTEXT verified).", {"text": {"type": "string", "description": "Text to type"}}, ["text"]),
    _decl("type_text", "Type text into a focused external Windows application (or target window_title) via SendInput/WM_GETTEXT.", {"text": {"type": "string", "description": "Text to type"}, "window_title": {"type": "string", "description": "Optional external window title or app (e.g. notepad)"}}, ["text"]),
    _decl("capture_screen", "Capture real Windows desktop screenshot or specific external window.", {"window_target": {"type": "string", "description": "Optional window title or app name to capture"}}),
    _decl("search_files", "Search Desktop, Documents, Downloads for files/folders.", {"query": {"type": "string", "description": "Search term"}, "limit": {"type": "integer", "description": "Max hits"}}, ["query"]),
    _decl("open_file_or_folder", "Open a permitted folder immediately in Windows File Explorer (e.g. 'Downloads', 'my Documents', 'Desktop', 'Pictures') or propose opening a local file via PermissionBroker.", {"path": {"type": "string", "description": "Folder alias/name or local path"}}, ["path"]),
    _decl("chrome_list_tabs", "List open external Chrome tabs."),
    _decl("chrome_open_url", "Open HTTP/HTTPS URL in external Chrome tab.", {"url": {"type": "string", "description": "Target URL"}}, ["url"]),
    _decl("chrome_google_search", "Google search in external Chrome and return top results.", {"query": {"type": "string", "description": "Query"}}, ["query"]),
    _decl("chrome_open_search_result", "Open external Chrome search result by index ('1','2',...) or title.", {"index_or_title": {"type": "string", "description": "1-based index or title"}}, ["index_or_title"]),
    _decl("chrome_switch_tab", "Switch active external Chrome tab.", {"tab_id_or_title": {"type": "string", "description": "Tab ID, index, or title"}}, ["tab_id_or_title"]),
    _decl("chrome_close_tab", "Close an external Chrome tab.", {"tab_id_or_title": {"type": "string", "description": "Tab ID, index, or title"}}, ["tab_id_or_title"]),
    _decl("chrome_navigate_back", "Navigate backward in active external Chrome tab history."),
    _decl("chrome_navigate_forward", "Navigate forward in active external Chrome tab history."),
    _decl("chrome_read_current_page", "Read text from active external Chrome page."),
    _decl("get_device_status", "Check mic, speaker, SAPI5 voice, and camera status."),
    _decl("test_speaker", "Speak a short test phrase.", {"text": {"type": "string", "description": "Phrase"}}, ["text"]),
    _decl("control_camera", "Control browser camera hardware state or save a photo snapshot (status, open, close, snapshot — use inspect_camera_view for live visual questions).", {"action": {"type": "string", "description": "status|open|close|snapshot"}, "save_permanently": {"type": "boolean", "description": "Optional: true only if user explicitly asked to save the photo permanently (default false = temporary preview)"}}, ["action"]),
    _decl("inspect_camera_view", "Look through the user's live webcam right now and answer a visual question (such as counting raised fingers or identifying what is in view) without saving a snapshot file.", {"question": {"type": "string", "description": "Visual question to answer from the live camera view"}}, ["question"]),
    _decl(
        "control_bluetooth",
        "Control Windows Bluetooth: open Bluetooth settings ('open_settings'), check status/paired devices ('status'), turn Bluetooth on ('turn_on') or off ('turn_off'), scan nearby devices ('scan'), pair a nearby device ('pair'), connect a paired device ('connect'), disconnect a connected device ('disconnect'), or unpair/remove/discontinue a paired device ('unpair').",
        {
            "action": {
                "type": "string",
                "description": "open_settings|status|turn_on|turn_off|scan|pair|connect|disconnect|unpair|discontinue",
            },
            "device": {
                "type": "string",
                "description": "Optional Bluetooth device name or MAC address (required for pair/connect/disconnect/unpair).",
            },
            "pin": {
                "type": "string",
                "description": "Optional pairing PIN if requested by the device.",
            },
        },
        ["action"],
    ),
    _decl("create_task", "Create workspace task (PermissionBroker checked).", {"title": {"type": "string", "description": "Title"}, "description": {"type": "string", "description": "Details"}, "priority": {"type": "string", "description": "low|normal|high"}, "due_at": {"type": "string", "description": "Due date/time"}}, ["title"]),
    _decl("list_tasks", "List workspace tasks.", {"query": {"type": "string", "description": "Keyword"}, "status": {"type": "string", "description": "todo|in_progress|completed"}, "limit": {"type": "integer", "description": "Max items"}}),
    _decl("create_reminder", "Create scheduled reminder (PermissionBroker checked).", {"title": {"type": "string", "description": "Reminder title"}, "when": {"type": "string", "description": "When (e.g. 'tomorrow 9am', 'in 2 hours')"}, "description": {"type": "string", "description": "Details"}}, ["title", "when"]),
    _decl("list_calendar_events", "List calendar events.", {"day_offset": {"type": "integer", "description": "Days from today"}, "days": {"type": "integer", "description": "Days span"}}),
    _decl("create_calendar_event", "Propose calendar event with conflict check.", {"title": {"type": "string", "description": "Event title"}, "starts_at": {"type": "string", "description": "Start time"}, "ends_at": {"type": "string", "description": "End time"}, "description": {"type": "string", "description": "Details"}}, ["title", "starts_at"]),
    _decl("search_knowledge", "Search Knowledge Library via FTS5/BM25.", {"query": {"type": "string", "description": "Keywords"}, "limit": {"type": "integer", "description": "Max items"}}, ["query"]),
    _decl("save_to_knowledge", "Save note, article, paper, or summary to Knowledge Library.", {"title": {"type": "string", "description": "Title"}, "content": {"type": "string", "description": "Content"}, "url": {"type": "string", "description": "Source URL"}, "kind": {"type": "string", "description": "note|article|paper|link|idea"}}, ["title", "content"]),
    _decl("list_notifications", "List recent notifications.", {"unread_only": {"type": "boolean", "description": "Unread only"}, "priority": {"type": "string", "description": "urgent|high|normal|low"}, "limit": {"type": "integer", "description": "Max items"}}),
    _decl("summarize_notifications", "Summarize notifications and priority alerts.", {"unread_only": {"type": "boolean", "description": "Unread only"}, "today_only": {"type": "boolean", "description": "Today only"}}),
    _decl("notification_to_task", "Create follow-up task from notification ID.", {"notification_id": {"type": "string", "description": "Notification ID"}}, ["notification_id"]),
    _decl("save_latest_capture", "Promote latest temporary screenshot or camera photo into persistent Saved Media.", {"title": {"type": "string", "description": "Optional saved title"}, "media_type": {"type": "string", "description": "screenshot|camera_photo"}}),
    _decl("remember_fact", "Store an explicit user preference, project detail, workflow, or decision into Long-Term Memory.", {"content": {"type": "string", "description": "Fact to remember"}, "topic": {"type": "string", "description": "Topic tag"}, "origin_type": {"type": "string", "description": "confirmed_user_fact|project_decision|workflow_rule"}}, ["content"]),
    _decl("recall_memories", "Search Long-Term Memory for facts or preferences.", {"query": {"type": "string", "description": "Search query"}, "topic": {"type": "string", "description": "Optional topic"}}),
    _decl("forget_memory_topic", "Delete Long-Term Memory items matching a topic or keyword.", {"topic": {"type": "string", "description": "Topic or keyword to forget"}}, ["topic"]),
    _decl("get_daily_plan", "Inspect the Daily Planner schedule, tasks, events, reminders, and free blocks for a date.", {"day": {"type": "string", "description": "Optional ISO date YYYY-MM-DD (defaults to today)"}}),
    _decl("get_weekly_plan", "Inspect the 7-day Weekly Planner overview of scheduled events and tasks."),
    _decl("get_overdue_tasks", "List overdue workspace tasks needing rescheduling.", {"this_week_only": {"type": "boolean", "description": "Only overdue tasks from this week"}}),
    _decl("propose_day_schedule", "Generate free-time focus blocks for tasks on a date (queued for approval before creating calendar events).", {"day": {"type": "string", "description": "Optional ISO date YYYY-MM-DD (defaults to today)"}, "block_minutes": {"type": "integer", "description": "Focus block duration in minutes (e.g. 60)"}}),
    _decl("allocate_project_time", "Propose dedicated focus hours for a project across free slots (requires approval).", {"project_id_or_name": {"type": "string", "description": "Project ID or name"}, "hours": {"type": "number", "description": "Total hours to allocate (default 3)"}, "days": {"type": "integer", "description": "Day window (default 5)"}}, ["project_id_or_name"]),
    _decl("reschedule_task", "Propose moving an existing task to a new due date/time (requires approval).", {"task_query": {"type": "string", "description": "Task title or ID"}, "new_due": {"type": "string", "description": "New due date/time (e.g. 'tomorrow 2pm' or ISO)"}}, ["task_query", "new_due"]),
    _decl("list_projects", "List personal workspace projects, goals, priority, stage, and progress."),
    _decl("create_project", "Create a structured personal project with optional goals, priority, stage, and deadline.", {"name": {"type": "string", "description": "Project name"}, "description": {"type": "string", "description": "Project summary"}, "goals": {"type": "string", "description": "Semicolon or comma separated goals"}, "priority": {"type": "string", "description": "low|normal|high"}, "stage": {"type": "string", "description": "idea|planning|in_progress|on_hold|completed"}, "deadline": {"type": "string", "description": "Optional ISO date YYYY-MM-DD"}}, ["name"]),
    _decl("add_project_milestone", "Add a milestone to an existing project.", {"project_id_or_name": {"type": "string", "description": "Project ID or name"}, "title": {"type": "string", "description": "Milestone title"}, "description": {"type": "string", "description": "Milestone details"}, "due_at": {"type": "string", "description": "Optional ISO due date/datetime"}}, ["project_id_or_name", "title"]),
    _decl("manage_routines", "List, run now, enable, or disable scheduled Automation routines.", {"action": {"type": "string", "description": "list|run|enable|disable"}, "routine_name_or_kind": {"type": "string", "description": "Routine name, kind, or ID (required for run/enable/disable)"}}, ["action"]),
    _decl("list_pending_approvals", "List pending PermissionBroker proposals awaiting user approval (e.g., focus schedule blocks, calendar events, tasks, reminders)."),
    _decl("resolve_pending_approval", "Approve or deny a pending PermissionBroker proposal ONLY after explicit user confirmation.", {"request_id_or_latest": {"type": "string", "description": "Pending request ID, summary keyword, or 'latest'"}, "decision": {"type": "string", "description": "approve|deny"}}, ["decision"]),
    _decl("list_social_drafts", "List Social Hub content drafts and staged/scheduled publications across platforms."),
    _decl("create_social_draft", "Create and persist a Social Hub draft post ready for review, scheduling, or publishing.", {"platform": {"type": "string", "description": "linkedin|facebook|instagram|threads|youtube|tiktok|x|telegram|whatsapp|reddit"}, "title": {"type": "string", "description": "Short draft headline"}, "content": {"type": "string", "description": "Full post body"}, "hashtags": {"type": "string", "description": "Optional comma-separated hashtags"}}, ["title", "content"]),
    _decl("stage_social_publication", "Stage or schedule an existing Social Hub draft for publication on connected accounts.", {"draft_id_or_title": {"type": "string", "description": "Draft ID or title substring (or 'latest')"}, "schedule_at": {"type": "string", "description": "Optional ISO datetime or relative time (omit for immediate approval stage)"}}, ["draft_id_or_title"]),
    _decl("forward_knowledge_to_task", "Convert a saved Knowledge Library item into an actionable Workspace Task (PermissionBroker checked).", {"knowledge_query": {"type": "string", "description": "Knowledge item title/keyword to forward"}, "priority": {"type": "string", "description": "low|normal|high"}, "due_at": {"type": "string", "description": "Optional due date/time"}}, ["knowledge_query"]),
    _decl("list_communication_accounts", "List all connected and configured social/communication accounts (Gmail, Telegram, LinkedIn, WhatsApp, Facebook, Instagram, Threads, Reddit, YouTube, X, TikTok), scopes, and API capability boundaries.", {"verify_live": {"type": "boolean", "description": "Set true to actively probe tokens/credentials against platform APIs and detect expired auth."}}),
    _decl("sync_communication_inbox", "Synchronize real inbox messages, emails, comments, and replies from connected communication accounts.", {"platform": {"type": "string", "description": "Optional platform filter (e.g. gmail, telegram, linkedin, reddit, threads, x) or empty for all connected accounts."}, "account_id": {"type": "string", "description": "Optional specific account ID to sync."}}),
    _decl("list_unified_messages", "Search, filter, group, and prioritize real messages across connected platforms or specific accounts (DMs, emails, mentions, comments, replies, notifications).", {"platform": {"type": "string", "description": "Optional platform filter (gmail, telegram, linkedin, whatsapp, threads, reddit, facebook, instagram, youtube, x)"}, "connection_kind": {"type": "string", "description": "Optional: telegram_personal|telegram_bot|whatsapp_business_cloud (keeps Personal Telegram strictly separate from Bot API)"}, "account_id": {"type": "string", "description": "Optional specific account ID when user has multiple Gmail/Telegram/social accounts"}, "item_type": {"type": "string", "description": "Optional: direct_message|email|comment|reply|mention|notification"}, "unread_only": {"type": "boolean", "description": "Only return unread messages"}, "unanswered_only": {"type": "boolean", "description": "Only return unanswered messages"}, "priority": {"type": "string", "description": "Optional: low|normal|high|urgent"}, "requires_response": {"type": "boolean", "description": "Only return messages needing owner attention/reply"}, "search": {"type": "string", "description": "Topic/sender/keyword query across messages"}, "date_from": {"type": "string", "description": "Optional ISO date/datetime floor (e.g. today's date YYYY-MM-DD)"}, "limit": {"type": "integer", "description": "Max items (default 20, max 50)"}, "sync_first": {"type": "boolean", "description": "Set true to pull latest data from connected APIs before listing."}}),
    _decl("telegram_personal_chats", "List chats, private conversations, groups, supergroups, channels, and unread counts from the owner's official TDLib Telegram Personal Account (never returns bot-only chats).", {"chat_type": {"type": "string", "description": "all|private|group|supergroup|channel"}, "unread_only": {"type": "boolean", "description": "Only return unread chats"}, "search": {"type": "string", "description": "Optional contact or chat title filter"}, "limit": {"type": "integer", "description": "Max chats (default 30, max 100)"}}),
    _decl("telegram_personal_history", "Open a specific personal Telegram conversation or group/channel by chat_id or title/contact name and retrieve real incoming/outgoing messages, reply context, and media metadata.", {"chat_id_or_title": {"type": "string", "description": "Telegram numeric chat ID or chat/contact title (e.g. 'Research Group' or 'Alice')"}, "limit": {"type": "integer", "description": "Max messages to load (default 25, max 100)"}}, ["chat_id_or_title"]),
    _decl("telegram_personal_search", "Search across accessible personal Telegram conversations or messages from a specific contact using official TDLib.", {"query": {"type": "string", "description": "Keyword or phrase to search (e.g. 'biomedical engineering')"}, "contact_or_chat": {"type": "string", "description": "Optional contact name or group/channel title to narrow search"}, "limit": {"type": "integer", "description": "Max messages (default 25, max 50)"}}),
    _decl("telegram_personal_manage_message", "Edit or delete a sent message in the owner's Telegram Personal Account via TDLib. ONLY execute with user_confirmed=true after explicit owner approval.", {"action": {"type": "string", "description": "edit|delete"}, "chat_id": {"type": "string", "description": "Target Telegram chat_id"}, "message_id": {"type": "string", "description": "Target TDLib message_id"}, "new_text": {"type": "string", "description": "New text (required when action='edit')"}, "user_confirmed": {"type": "boolean", "description": "Must be true ONLY after explicit owner approval."}}, ["action", "chat_id", "message_id", "user_confirmed"]),
    _decl("get_communication_digest", "Generate a morning, day-long, or all-unread summary and filtered urgent message list broken down per respective connected account (supports multiple Gmail, Telegram Bot/Personal, WhatsApp Business, LinkedIn accounts).", {"period": {"type": "string", "description": "morning|day_long|all_unread"}, "platform": {"type": "string", "description": "Optional platform filter"}, "account_id": {"type": "string", "description": "Optional specific account ID"}, "sync_first": {"type": "boolean", "description": "Set true to sync connected accounts first before building the digest"}}),
    _decl("get_channel_activity", "Inspect live or synced channel activity: YouTube channel info, subscriber/view analytics, recent videos & comments, or social page posts/metrics and API restrictions.", {"platform": {"type": "string", "description": "Optional: youtube|linkedin|facebook|instagram|threads|x|tiktok|telegram"}, "account_id": {"type": "string", "description": "Optional specific account ID"}, "sync_first": {"type": "boolean", "description": "Set true to sync connected accounts before returning channel activity"}}),
    _decl("read_message_detail", "Read the full body, sender, timestamp, source link, thread info, and existing reply drafts for an inbox item or Gmail message ID.", {"inbox_item_id": {"type": "string", "description": "Unified Inbox item ID"}, "gmail_message_id": {"type": "string", "description": "Optional raw Gmail message ID"}}),
    _decl("search_gmail_live", "Query the owner's live connected Gmail account directly using Gmail search syntax or unread filter.", {"query": {"type": "string", "description": "Gmail search query (e.g. 'biomedical engineering', 'from:alice', 'newer_than:1d', or empty for inbox)"}, "unread_only": {"type": "boolean", "description": "Filter to unread emails only"}, "limit": {"type": "integer", "description": "Max emails to retrieve (default 15, max 30)"}, "sync_to_inbox": {"type": "boolean", "description": "Also persist fetched inbox items into MARDA Unified Inbox (default true)"}}),
    _decl("draft_message_reply", "Generate and store a reply draft for a specific Unified Inbox message/email/comment (does NOT send — requires explicit owner approval).", {"inbox_item_id": {"type": "string", "description": "Target Unified Inbox item ID"}, "style": {"type": "string", "description": "professional|friendly|concise|detailed|technical|appreciative|diplomatic|business"}, "custom_text": {"type": "string", "description": "Optional specific wording written by Gemini/owner for this reply draft"}, "reply_mode": {"type": "string", "description": "public|private (auto-adjusted for email/DM)"}}, ["inbox_item_id"]),
    _decl("update_or_regenerate_reply_draft", "Edit an existing reply draft or regenerate it in a different tone/length.", {"response_id": {"type": "string", "description": "Response draft ID"}, "edited_content": {"type": "string", "description": "Optional edited reply text"}, "action": {"type": "string", "description": "Optional transform: shorter|warmer|formal|regenerate"}, "style": {"type": "string", "description": "Optional tone: professional|friendly|concise|detailed|technical|appreciative|diplomatic|business"}}, ["response_id"]),
    _decl("request_reply_approval", "Submit an existing reply draft for owner approval before sending.", {"response_id": {"type": "string", "description": "Response draft ID"}}, ["response_id"]),
    _decl("send_approved_reply", "Send an approved reply draft through its verified platform API and return delivery ID. ONLY call with user_confirmed=true after explicit user confirmation.", {"response_id": {"type": "string", "description": "Response draft ID"}, "user_confirmed": {"type": "boolean", "description": "Must be true ONLY when the user explicitly approved sending this reply."}}, ["response_id", "user_confirmed"]),
    _decl("propose_or_send_email", "Propose a new Gmail email for owner approval (action='propose') OR send a proposed email ONLY when explicitly confirmed (action='send', user_confirmed=true).", {"action": {"type": "string", "description": "propose|send"}, "recipient": {"type": "string", "description": "Recipient email address (required for propose)"}, "subject": {"type": "string", "description": "Email subject (required for propose)"}, "body": {"type": "string", "description": "Email body (required for propose)"}, "approval_id": {"type": "string", "description": "Pending Gmail send approval ID (required for send)"}, "user_confirmed": {"type": "boolean", "description": "True ONLY after user explicitly confirmed sending."}}, ["action"]),
    _decl("manage_social_content", "Edit, preview, adapt across platforms, list staged publications, or publish an approved draft ONLY when explicitly confirmed.", {"action": {"type": "string", "description": "edit_draft|preview_draft|adapt_draft|list_publications|approve_and_publish"}, "draft_id": {"type": "string", "description": "Social draft ID"}, "publication_id": {"type": "string", "description": "Staged publication ID (for approve_and_publish)"}, "title": {"type": "string", "description": "Updated title (for edit_draft)"}, "content": {"type": "string", "description": "Updated content (for edit_draft)"}, "target_platforms": {"type": "string", "description": "Comma-separated platforms (for preview_draft / adapt_draft)"}, "user_confirmed": {"type": "boolean", "description": "True ONLY after user explicitly confirmed publishing (for approve_and_publish)."}}, ["action"]),
    _decl("get_system_metrics", "Read live Windows system vitals: CPU %, memory usage, disk free/used, network download/upload KB/s, battery level/health/cycles, and keep-awake status.", {}),
    _decl("get_weather", "Fetch live current weather, 12-hour forecast, and 7-day temperature range using Open-Meteo.", {"city": {"type": "string", "description": "Optional city name (defaults to owner's saved city)"}, "unit": {"type": "string", "description": "Optional unit: C or F"}}),
    _decl("control_media_playback", "Control Windows media playback or system volume.", {"action": {"type": "string", "description": "play_pause|next|prev|volume_up|volume_down|volume_mute"}}, ["action"]),
    _decl("set_keep_awake", "Enable or disable Keep-Awake (Caffeine mode) to prevent Windows display and system sleep.", {"enabled": {"type": "boolean", "description": "True to keep awake, false to allow normal sleep"}}, ["enabled"]),
    _decl("manage_clipboard_and_focus", "Query local clipboard history, clean tracking parameters from a URL, inspect the 16-week AI/productivity consistency pulse, or fetch workspace analytics.", {"action": {"type": "string", "description": "list_clipboard|clean_link|ai_pulse|analytics"}, "query": {"type": "string", "description": "Optional search text for list_clipboard"}, "url": {"type": "string", "description": "URL to clean when action='clean_link'"}, "period": {"type": "string", "description": "today|7d|30d for analytics or today|7d for ai_pulse"}}, ["action"]),
    _decl("get_now_playing_and_lyrics", "Read the real-time song/media currently playing on Windows (SMTC) and fetch synced lyrics from LRCLIB when available.", {"include_lyrics": {"type": "boolean", "description": "Fetch synced/plain lyrics for the current track (default true)"}}),
    _decl("get_screen_time_and_recent_files", "Inspect live Windows per-app screen time usage and/or currently open windows and recently opened files.", {"mode": {"type": "string", "description": "both|screen_time|files (default both)"}, "period": {"type": "string", "description": "today|7d (for screen_time)"}}),
    _decl("get_founder_dashboard", "Inspect Founder Mode metrics: Stripe/Polar revenue (if configured), Plausible/Umami website analytics (if configured), and AI/Claude Code token usage & consistency pulse.", {"period": {"type": "string", "description": "today|7d|30d"}, "ai_source": {"type": "string", "description": "combined|marda|claude_code"}}),
    _decl("list_companies_and_desk_summary", "List the owner's tracked companies (e.g., Biomedical Horizon Networks) with open customer desk tickets, urgent count, review count, average star rating, linked social accounts count, and latest website check status.", {}),
    _decl("list_company_inquiries_and_reviews", "List customer chat inquiries, contact form messages, and website reviews for a company or across all companies, filtered by status, channel, or priority.", {"company_name_or_id": {"type": "string", "description": "Optional company name or ID"}, "status": {"type": "string", "description": "Optional: open|pending|snoozed|resolved|all"}, "channel": {"type": "string", "description": "Optional: website_chat|website_review|website_form|email|social"}, "priority": {"type": "string", "description": "Optional: low|normal|high|urgent"}, "limit": {"type": "integer", "description": "Max items (default 20)"}}),
    _decl("analyze_company_customer_and_social_intelligence", "Run a combined executive analysis of a company's customer inquiries, review star ratings, sentiment, website health check, and linked social media account activity.", {"company_name_or_id": {"type": "string", "description": "Company name or ID to analyze"}}, ["company_name_or_id"]),
    _decl("get_security_and_activity_status", "Inspect MARDA Security & Activity Guard: posture score, Defender/firewall status, open suspicious alerts, Windows login/unlock history, apps opened, and social media activity.", {"category": {"type": "string", "description": "all|login|app|social|security"}, "hours": {"type": "integer", "description": "Lookback hours (default 24)"}, "include_alerts": {"type": "boolean", "description": "Include open suspicious alerts (default true)"}}),
    _decl("control_security_guard", "Control MARDA Security & Activity Guard: arm/disarm Away Watch Mode, run a live security & integrity scan, trigger Windows Defender Quick Scan, trust an app, or clear activity history.", {"action": {"type": "string", "description": "arm_away|disarm_away|scan_now|defender_quick_scan|trust_app|clear_history"}, "app_name": {"type": "string", "description": "Process name to trust when action=trust_app"}}, ["action"]),
    _decl("generate_explainer_video", "Create an animated medical-equipment or concept explainer video project with Gemini AI visuals, neural voiceover, synchronized subtitles (.srt), social caption, and UTM-tracked website/company brand attribution.", {"topic": {"type": "string", "description": "Medical equipment or technology concept to explain"}, "domain": {"type": "string", "description": "medical_tech|biomedical_engineering|healthcare_ai|general (default medical_tech)"}, "aspect_ratio": {"type": "string", "description": "16:9|9:16|1:1 (default 16:9)"}, "visual_style": {"type": "string", "description": "realistic_3d_medical|dark_clinical_tech|blueprint_engineering|clean_white_studio"}, "scene_count": {"type": "integer", "description": "Number of scenes 3-7 (default 5)"}, "company_name_or_id": {"type": "string", "description": "Optional company name or ID to attribute video branding & website links"}, "brand_website": {"type": "string", "description": "Optional personal or company website URL for UTM attribution"}, "cta_text": {"type": "string", "description": "Optional call-to-action for the end card"}}, ["topic"]),
]

AI_WRITE_FORM_SCHEMAS: dict[str, dict[str, Any]] = {
    "workspace-task-form": {
        "label": "Create Task",
        "fields": {
            "title": "Short clear task title (max 150 chars)",
            "description": "Actionable steps, checklist, or details",
            "priority": "low | normal | high",
            "due_at": "Optional ISO 8601 datetime in user's timezone (YYYY-MM-DDTHH:MM)",
            "recurrence": "Optional: '' | daily | weekly | monthly",
        },
    },
    "calendar-event-form": {
        "label": "Calendar Event",
        "fields": {
            "title": "Event title",
            "description": "Agenda, objectives, or preparation notes",
            "starts_at": "ISO 8601 local datetime YYYY-MM-DDTHH:MM",
            "ends_at": "ISO 8601 local datetime YYYY-MM-DDTHH:MM",
        },
    },
    "reminder-form": {
        "label": "Reminder",
        "fields": {
            "title": "Reminder headline",
            "description": "Helpful context or checklist",
            "scheduled_at": "ISO 8601 local datetime YYYY-MM-DDTHH:MM",
            "recurrence": "Optional: '' | daily | weekly | monthly",
        },
    },
    "pi-project-form": {
        "label": "New Project",
        "fields": {
            "name": "Project name",
            "description": "Concise project scope & objective",
            "goals": "Semicolon-separated measurable goals (e.g. Goal 1; Goal 2; Goal 3)",
            "priority": "low | normal | high",
            "stage": "idea | planning | in_progress | on_hold | completed",
            "deadline": "Optional ISO date YYYY-MM-DD",
        },
    },
    "pi-kl-form": {
        "label": "Knowledge Library Item",
        "fields": {
            "title": "Knowledge item title",
            "kind": "note | paper | article | idea | decision | lesson | explanation | opportunity | link | document",
            "topic": "Short topic tag",
            "content": "Well-structured summary, abstract, or core explanation",
            "notes": "Key takeaway / why this matters",
            "tags": "Comma-separated lowercase tags",
        },
    },
    "note-form": {
        "label": "Quick Note",
        "fields": {
            "title": "Note title",
            "body": "Well-organized note body",
            "tags": "Comma-separated tags",
        },
    },
    "pi-research-source-form": {
        "label": "Research Source",
        "fields": {
            "kind": "arxiv | rss",
            "label": "Human-readable feed label",
            "target": "arXiv query like all:wearable+sensors or RSS feed URL",
            "topic": "Topic tag",
        },
    },
    "social-publish-form": {
        "label": "Scheduled Social Post",
        "fields": {
            "title": "Short post headline",
            "content": "Engaging, concise post copy tailored for the topic",
        },
    },
    "social-draft-form": {
        "label": "Social Draft Studio",
        "fields": {
            "title": "Draft headline / hook",
            "content": "Complete draft post content",
            "hashtags": "Comma-separated relevant hashtags",
        },
    },
    "cd-add-company-form": {
        "label": "Company Profile",
        "fields": {
            "name": "Official company or brand name",
            "website_url": "Company website URL starting with https:// (leave empty if unknown)",
            "industry": "Concise industry category (e.g. Biomedical Technology, Healthcare, SaaS)",
            "brand_color": "Hex brand color code like #0f766e or #4f46e5",
            "description": "Clear 2-4 sentence summary of what the company offers, products/services, target audience, and customer support posture for grounded AI replies",
        },
    },
    "cd-canned-form": {
        "label": "Canned Support Reply Template",
        "fields": {
            "short_code": "Short lowercase slug without spaces (e.g. pricing, refund, onboarding)",
            "title": "Short descriptive template title",
            "content": "Polite, reusable customer support reply template ready for quick insertion",
        },
    },
    "cd-sim-intake-form": {
        "label": "Sample Customer Inquiry or Review",
        "fields": {
            "channel": "website_chat | website_review | website_form",
            "rating": "1 | 2 | 3 | 4 | 5 (used when channel is website_review)",
            "sender_name": "Realistic sample customer name",
            "sender_email": "Sample customer email address",
            "body": "Realistic customer question, partnership inquiry, or product review",
        },
    },
}


def _resolve_api_key() -> str:
    return (
        os.getenv("GEMINI_API_KEY", "")
        or os.getenv("GOOGLE_API_KEY", "")
        or os.getenv("Gemini_API_Key", "")
    ).strip()


def _resolve_model() -> str:
    return (
        os.getenv("AI_DEEP_MODEL", "")
        or os.getenv("GEMINI_MODEL", "")
        or DEFAULT_GEMINI_MODEL
    ).strip()


class GeminiAgentOrchestrator:
    """Central Gemini-powered reasoning, function-calling, and persistent memory orchestrator for MARDA."""

    def __init__(
        self,
        *,
        database: DatabaseService,
        usage_ledger: AIUsageLedger,
        windows_desktop: Any,
        voice_media: Any,
        desktop_service: Any,
        broker: Any,
        planner: Any,
        tasks: Any,
        reminders: Any,
        events: Any,
        knowledge: Any,
        notifications: Any,
        settings: Any,
        provider: GeminiProvider | None = None,
        provider_factory: Callable[[], GeminiProvider | None] | None = None,
        event_broker: Any | None = None,
        storage_manager: Any | None = None,
        projects: Any | None = None,
        routines: Any | None = None,
        research: Any | None = None,
        social_hub: Any | None = None,
        gmail_service: Any | None = None,
        command_notch: Any | None = None,
        company_desk: Any | None = None,
        security_guard: Any | None = None,
        video_studio: Any | None = None,
    ) -> None:
        self._db = database
        self._usage = usage_ledger
        self._win = windows_desktop
        self._voice = voice_media
        self._desktop = desktop_service
        self._broker = broker
        self._planner = planner
        self._tasks = tasks
        self._reminders = reminders
        self._events = events
        self._knowledge = knowledge
        self._notifications = notifications
        self._settings = settings
        self._provider = provider
        self._provider_factory = provider_factory
        self._events_broker = event_broker
        self._storage = storage_manager
        self._projects = projects
        self._routines = routines
        self._research = research
        self._social = social_hub
        self._gmail = gmail_service
        self._notch = command_notch
        self._company_desk = company_desk
        self._security_guard = security_guard
        self._video_studio = video_studio
        self._last_status_cache: tuple[float, dict[str, Any]] | None = None
        if self._broker is not None:
            self._broker.register(
                "desktop.path.open",
                lambda _owner, p: self._win.open_folder_or_file(str(p.get("path") or "")),
            )

    @staticmethod
    def _normalize_social_platform(raw: Any) -> str:
        text = str(raw or "").strip().lower()
        if not text:
            return ""
        aliases = {
            "twitter": "x",
            "x.com": "x",
            "ln": "linkedin",
            "ig": "instagram",
            "fb": "facebook",
            "yt": "youtube",
            "tg": "telegram",
            "wa": "whatsapp",
            "whatsapp business": "whatsapp",
            "mail": "gmail",
            "email": "gmail",
            "google mail": "gmail",
            "th": "threads",
            "rd": "reddit",
        }
        return aliases.get(text, text)

    def _emit_voice_state(self, owner_id: str, state: str, **detail: Any) -> None:
        if self._events_broker is None:
            return
        try:
            self._events_broker.publish(
                owner_id,
                None,
                "voice.state",
                {"state": state, **detail},
            )
        except Exception:  # noqa: BLE001
            pass

    def is_configured(self) -> bool:
        return bool(self._provider is not None or _resolve_api_key())

    def _get_provider(self) -> GeminiProvider:
        if self._provider is not None:
            return self._provider
        if self._provider_factory is not None:
            built = self._provider_factory()
            if isinstance(built, GeminiProvider):
                self._provider = built
                return built
        key = _resolve_api_key()
        if not key:
            raise ProviderUnavailableError(
                "Gemini API key is not configured in .env (GEMINI_API_KEY / Gemini_API_Key)."
            )
        self._provider = GeminiProvider(key, model=_resolve_model())
        return self._provider

    def generate_text(
        self,
        *,
        prompt: str,
        system_instruction: str = "",
        temperature: float = 0.25,
        max_output_tokens: int = 1200,
        response_mime_type: str | None = None,
    ) -> str:
        """Run a synchronous text/JSON generation call via Gemini (or test stub provider)."""
        if not self.is_configured():
            return ""
        provider = self._get_provider()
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
        return ""

    def status(self, *, live_probe: bool = False) -> dict[str, Any]:
        """Return Gemini orchestrator configuration and optional live connectivity check."""
        now_mono = time.monotonic()
        if not live_probe and self._last_status_cache and (now_mono - self._last_status_cache[0]) < 30.0:
            cached = dict(self._last_status_cache[1])
            cached["tools_registered"] = len(GEMINI_AGENT_TOOL_DECLARATIONS)
            cached["tool_names"] = [t["name"] for t in GEMINI_AGENT_TOOL_DECLARATIONS]
            return cached
        try:
            provider = self._get_provider()
        except ProviderUnavailableError as exc:
            return {
                "configured": False,
                "connected": False,
                "configured_model": _resolve_model(),
                "active_model": _resolve_model(),
                "endpoint": "none",
                "tools_registered": len(GEMINI_AGENT_TOOL_DECLARATIONS),
                "tool_names": [t["name"] for t in GEMINI_AGENT_TOOL_DECLARATIONS],
                "error": str(exc),
            }
        if not live_probe and self._last_status_cache is None:
            # First quick status check probes live connectivity so UI reflects real state.
            live_probe = True
        if live_probe:
            res = provider.check_connectivity()
            res["tools_registered"] = len(GEMINI_AGENT_TOOL_DECLARATIONS)
            res["tool_names"] = [t["name"] for t in GEMINI_AGENT_TOOL_DECLARATIONS]
            self._last_status_cache = (now_mono, dict(res))
            return res
        return {
            "configured": True,
            "connected": True,
            "configured_model": provider.configured_model,
            "active_model": provider.model,
            "endpoint": "google_ai_studio" if not provider._is_vertex_express() else "vertex_express",
            "tools_registered": len(GEMINI_AGENT_TOOL_DECLARATIONS),
            "tool_names": [t["name"] for t in GEMINI_AGENT_TOOL_DECLARATIONS],
            "error": "",
        }

    # --------------------------------------------------------- Conversation Memory
    def list_conversation_turns(
        self, owner_id: str, conversation_id: str, *, limit: int = 12
    ) -> list[dict[str, Any]]:
        try:
            with self._db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, owner_id, conversation_id, channel, user_message,
                           assistant_reply, model, tool_calls_json, tool_results_json,
                           context_summary, input_tokens, output_tokens, latency_ms, created_at
                    FROM agent_conversation_turns
                    WHERE owner_id = ? AND conversation_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (owner_id, conversation_id, max(1, min(int(limit), 50))),
                ).fetchall()
        except Exception:  # noqa: BLE001
            return []
        turns: list[dict[str, Any]] = []
        for r in reversed(rows):
            d = dict(r)
            for src_key, dst_key in (("tool_calls_json", "tool_calls"), ("tool_results_json", "tool_results")):
                try:
                    d[dst_key] = json.loads(d.pop(src_key) or "[]")
                except ValueError:
                    d[dst_key] = []
            turns.append(d)
        return turns

    def list_conversations(self, owner_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        try:
            with self._db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT conversation_id,
                           COUNT(*) AS turn_count,
                           MAX(created_at) AS last_at,
                           MAX(id) AS last_id
                    FROM agent_conversation_turns
                    WHERE owner_id = ?
                    GROUP BY conversation_id
                    ORDER BY last_id DESC
                    LIMIT ?
                    """,
                    (owner_id, max(1, min(int(limit), 50))),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:  # noqa: BLE001
            return []

    def clear_conversation(self, owner_id: str, conversation_id: str) -> int:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM agent_conversation_turns WHERE owner_id = ? AND conversation_id = ?",
                (owner_id, conversation_id),
            )
            conn.commit()
        return cur.rowcount

    def _save_turn(
        self,
        owner_id: str,
        *,
        conversation_id: str,
        channel: str,
        user_message: str,
        assistant_reply: str,
        model: str,
        tool_calls: list[dict[str, Any]],
        tool_results: list[dict[str, Any]],
        context_summary: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
    ) -> None:
        try:
            if self._storage is not None:
                self._storage.ensure_conversation(
                    owner_id,
                    conversation_id,
                    title=user_message[:70] or f"Conversation ({conversation_id})",
                    channel=channel,
                )
            with self._db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO agent_conversation_turns (
                        owner_id, conversation_id, channel, user_message, assistant_reply,
                        model, tool_calls_json, tool_results_json, context_summary,
                        input_tokens, output_tokens, latency_ms, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        owner_id,
                        conversation_id[:120],
                        channel[:40],
                        user_message[:2500],
                        assistant_reply[:4000],
                        model[:120],
                        json.dumps(tool_calls, default=str)[:8000],
                        json.dumps(tool_results, default=str)[:8000],
                        context_summary[:1500],
                        int(input_tokens),
                        int(output_tokens),
                        int(latency_ms),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to persist Gemini agent turn: %s", exc)

    # --------------------------------------------------------- Tool Dispatch
    def _parse_dt(self, owner_id: str, raw: str, *, default_hours: int = 1) -> datetime:
        text = (raw or "").strip()
        if not text:
            return (datetime.now(timezone.utc) + timedelta(hours=default_hours)).replace(second=0, microsecond=0)
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                tz = self._settings.get(owner_id, "timezone")
                dt = dt.replace(tzinfo=get_zone(tz))
            return dt
        except ValueError:
            pass
        tz = self._settings.get(owner_id, "timezone")
        parsed = parse_when(text, datetime.now(timezone.utc), tz)
        if parsed is not None:
            return parsed
        raise ValueError(f"Could not understand date/time '{raw}'.")

    @staticmethod
    def _compact_tool_result(data: dict[str, Any]) -> dict[str, Any]:
        """Keep tool result concise for Gemini context while preserving essential details."""
        out: dict[str, Any] = {}
        for k, v in data.items():
            if k in {"content", "text"} and isinstance(v, str) and len(v) > 3500:
                out[k] = v[:3500] + "\n...[truncated]"
            elif k == "results" and isinstance(v, list):
                out[k] = v[:8]
            elif k == "tabs" and isinstance(v, list):
                out[k] = v[:12]
            elif k == "windows" and isinstance(v, list):
                out[k] = v[:20]
            elif k == "audio_base64":
                continue
            else:
                out[k] = v
        return out

    @staticmethod
    def _envelope(
        *,
        action: str,
        intent: str,
        tool: str,
        success: bool,
        status: str,
        verified: bool,
        verification_method: str,
        message: str,
        evidence: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        error: str = "",
        approval_required: bool = False,
        permission_decision: str = "allowed",
    ) -> dict[str, Any]:
        return {
            "execution_id": str(uuid.uuid4()),
            "ok": bool(success and verified) or bool(approval_required),
            "success": bool(success),
            "status": status,
            "action": action,
            "message": message,
            "verified": bool(verified),
            "verification_method": verification_method,
            "evidence": dict(evidence or {}),
            "error": error,
            "approval_required": bool(approval_required),
            "permission_decision": permission_decision,
            "intent": intent,
            "tool": tool,
            "data": dict(data or {}),
        }

    def _execute_tool(
        self,
        owner_id: str,
        name: str,
        raw_args: dict[str, Any],
        *,
        conversation_id: str = "voice-default",
        camera_frame_base64: str = "",
        camera_mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        args = dict(raw_args or {})
        try:
            if name == "launch_application":
                app = str(args.get("app_name") or "").strip()
                try:
                    res = self._win.open_application(app)
                except ValueError as exc:
                    msg = str(exc)
                    is_blocked = "blocked" in msg.lower()
                    return self._envelope(
                        action=name,
                        intent="desktop.open_app",
                        tool="windows_desktop.open_application",
                        success=False,
                        status="FAILED" if is_blocked else "UNAVAILABLE",
                        verified=False,
                        verification_method="installed_application_resolver",
                        message=msg,
                        evidence={"app": app},
                        error=msg,
                        permission_decision="denied_blocked_binary" if is_blocked else "allowed",
                    )
                except FileNotFoundError as exc:
                    msg = str(exc)
                    return self._envelope(
                        action=name,
                        intent="desktop.open_app",
                        tool="windows_desktop.open_application",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="installed_application_resolver",
                        message=msg,
                        evidence={"app": app},
                        error=msg,
                    )
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.open_app",
                    tool="windows_desktop.open_application",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "win32_window_and_pid_poll"),
                    message=(
                        (
                            f"Opened {res.get('app', app)} as an external web service in Chrome ({res.get('url')})."
                            if res.get("launch_mode") == "external_browser_web_service"
                            else f"{res.get('title') or res.get('app', app)} confirmed ({res.get('launch_state', 'verified')}, hwnd={res.get('hwnd')})."
                        )
                        if verified
                        else str(res.get("error") or f"Windows did not confirm '{app}' opened.")
                    ),
                    evidence={
                        "app": res.get("app"),
                        "pid": res.get("pid"),
                        "hwnd": res.get("hwnd"),
                        "executable": res.get("executable"),
                        "window_class": res.get("window_class"),
                        "title": res.get("title"),
                        "launch_state": res.get("launch_state"),
                        "launch_mode": res.get("launch_mode"),
                        "native_installed": res.get("native_installed"),
                        "url": res.get("url"),
                        "cdp_connected": res.get("cdp_connected"),
                        "profile_mode": res.get("profile_mode"),
                        "is_external": res.get("is_external"),
                    },
                    data=res,
                    error="" if verified else str(res.get("error") or "Application window could not be verified."),
                )

            if name == "focus_window":
                target = str(args.get("window_title") or "").strip()
                res = self._win.focus_window(target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.focus_window",
                    tool="windows_desktop.focus_window",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method="win32_foreground_window_check",
                    message=f"Focused window '{res.get('title', target)}'." if verified else str(res.get("error") or f"Could not focus '{target}'."),
                    evidence={"hwnd": res.get("hwnd"), "title": res.get("title")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Window not verified in foreground."),
                )

            if name == "minimize_window":
                target = str(args.get("window_title") or "").strip()
                res = self._win.minimize_window(target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.minimize_window",
                    tool="windows_desktop.minimize_window",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method="win32_is_iconic_check",
                    message=f"Minimized '{res.get('title', target)}'." if verified else str(res.get("error") or "Could not minimize window."),
                    evidence={"hwnd": res.get("hwnd"), "minimized": res.get("minimized")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Window minimization could not be verified."),
                )

            if name == "restore_window":
                target = str(args.get("window_title") or "").strip()
                res = self._win.restore_window(target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.restore_window",
                    tool="windows_desktop.restore_window",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method="win32_window_restore_check",
                    message=f"Restored '{res.get('title', target)}'." if verified else str(res.get("error") or "Could not restore window."),
                    evidence={"hwnd": res.get("hwnd"), "title": res.get("title")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Window restore could not be verified."),
                )

            if name == "list_open_windows":
                res = self._win.list_running_applications()
                return self._envelope(
                    action=name,
                    intent="desktop.list_windows",
                    tool="windows_desktop.list_running_applications",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="win32_enum_windows",
                    message=f"Enumerated {len(res)} visible open window(s).",
                    evidence={"count": len(res)},
                    data={"windows": res},
                )

            if name == "request_close_application":
                app = str(args.get("app_name") or "").strip()
                req = self._win.request_close_application(owner_id, app)
                is_pending = req.get("status") == "pending"
                return self._envelope(
                    action=name,
                    intent="desktop.close_app_request",
                    tool="windows_desktop.request_close_application",
                    success=False,
                    status="AWAITING_APPROVAL" if is_pending else "SUCCESS_VERIFIED",
                    verified=not is_pending,
                    verification_method="permission_broker_request",
                    message=f"Close request for '{app}' queued for PermissionBroker approval.",
                    evidence={"request_id": req.get("id"), "status": req.get("status"), "action_type": req.get("action_type")},
                    data={"proposal": req},
                    approval_required=is_pending,
                    permission_decision="pending_approval" if is_pending else str(req.get("status") or "allowed"),
                )

            if name == "close_application":
                app_target = str(args.get("app_name") or "").strip()
                res = self._win.close_application(app_target)
                verified = bool(res.get("verified"))
                closed_n = int(res.get("closed_windows") or 0)
                return self._envelope(
                    action=name,
                    intent="desktop.close_all" if app_target.lower() in {"all", "all apps", "all applications", "all windows", "everything"} else "desktop.close_app",
                    tool="windows_desktop.close_application",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "win32_post_close_window_verify"),
                    message=(
                        f"Closed {closed_n} window(s) for '{res.get('target', app_target)}'."
                        if verified
                        else str(res.get("error") or f"Could not close '{app_target}'.")
                    ),
                    evidence={"target": app_target, "closed_windows": closed_n, "remaining_windows": res.get("remaining_windows")},
                    data=res,
                    error="" if verified else str(res.get("error") or f"Failed to verify '{app_target}' closed."),
                )

            if name == "search_and_message_app":
                plat = str(args.get("platform") or "").strip().lower()
                contact = str(args.get("contact") or "").strip()
                msg_text = str(args.get("message") or "").strip()
                subject = str(args.get("subject") or "").strip()
                send_flag = bool(args.get("send", False))
                res = self._win.message_app_action(
                    plat,
                    contact,
                    message=msg_text,
                    subject=subject,
                    send=send_flag,
                )
                verified = bool(res.get("verified"))
                if verified:
                    if send_flag and msg_text:
                        msg_out = f"Opened {plat.title()}, searched '{contact}', typed, and sent your message."
                    elif msg_text:
                        msg_out = f"Opened {plat.title()}, searched '{contact}', and typed your draft message."
                    else:
                        msg_out = f"Opened {plat.title()} and searched for '{contact}'."
                else:
                    msg_out = str(res.get("error") or f"Could not complete {plat} search/message for '{contact}'.")
                return self._envelope(
                    action=name,
                    intent=f"messaging.{plat}",
                    tool="windows_desktop.message_app_action",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "win32_app_focus_and_sendinput"),
                    message=msg_out,
                    evidence={"platform": plat, "contact": contact, "sent": res.get("sent"), "stages": res.get("stages")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Messaging automation failed."),
                )

            if name == "write_in_notepad":
                text = str(args.get("text") or "")
                res = self._win.open_notepad_and_type(text)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.notepad_type",
                    tool="windows_desktop.open_notepad_and_type",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "win32_wm_gettext_readback"),
                    message=(
                        f"Opened Notepad and confirmed {res.get('typed_chars')} character(s) via WM_GETTEXT readback."
                        if verified
                        else str(res.get("error") or "Notepad opened, but typed text failed WM_GETTEXT readback.")
                    ),
                    evidence={"hwnd": res.get("hwnd"), "pid": res.get("pid"), "typed_chars": res.get("typed_chars"), "readback_text": res.get("readback_text")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Notepad text readback mismatch."),
                )

            if name == "type_text":
                text = str(args.get("text") or "")
                win_target = str(args.get("window_title") or "").strip() or None
                res = self._win.type_text(text, target_window=win_target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="desktop.type_text",
                    tool="windows_desktop.type_text",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "win32_sendinput_foreground_check"),
                    message=(
                        f"Typed {res.get('typed_chars', 0)} character(s) into '{res.get('title') or win_target or 'focused window'}'."
                        if verified
                        else str(res.get("error") or "Typing into external window could not be verified.")
                    ),
                    evidence={"hwnd": res.get("hwnd"), "pid": res.get("pid"), "title": res.get("title"), "typed_chars": res.get("typed_chars")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Type text verification failed."),
                )

            if name == "capture_screen":
                win_target = str(args.get("window_target") or "").strip() or None
                res = self._win.capture_screenshot(window_target=win_target)
                verified = bool(res.get("verified"))
                if verified and self._storage is not None and res.get("path"):
                    reg = self._storage.register_media(
                        owner_id,
                        media_type="screenshot",
                        category="temporary_capture",
                        source="desktop_screenshot",
                        file_path=res["path"],
                        title=f"Screenshot ({res.get('target_title') or 'Desktop'})",
                        mime_type="image/png",
                        width=int(res.get("width") or 0),
                        height=int(res.get("height") or 0),
                        conversation_id=conversation_id,
                        metadata={"method": res.get("method"), "target_title": res.get("target_title")},
                    )
                    res["media_id"] = reg["media_id"]
                    res["category"] = "temporary_capture"
                    res["url"] = reg["url"]
                return self._envelope(
                    action=name,
                    intent="desktop.screenshot",
                    tool="windows_desktop.capture_screenshot",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "pil_file_decode_and_stat"),
                    message=(
                        f"Screenshot captured, PIL-verified ({res.get('width')}x{res.get('height')}, {res.get('size_bytes')} bytes), and stored as temporary preview."
                        if verified
                        else str(res.get("error") or "Screenshot capture failed PNG verification.")
                    ),
                    evidence={"filename": res.get("filename"), "media_id": res.get("media_id", ""), "width": res.get("width"), "height": res.get("height"), "size_bytes": res.get("size_bytes"), "url": res.get("url")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Screenshot verification failed."),
                )

            if name == "search_files":
                query = str(args.get("query") or "").strip()
                limit = max(1, min(int(args.get("limit") or 10), 25))
                res = self._win.search_files(query, limit=limit)
                return self._envelope(
                    action=name,
                    intent="desktop.search_files",
                    tool="windows_desktop.search_files",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="filesystem_stat_scan",
                    message=f"Found {len(res)} matching file(s)/folder(s).",
                    evidence={"query": query, "match_count": len(res)},
                    data={"matches": res},
                )

            if name == "open_file_or_folder":
                path = str(args.get("path") or "").strip()
                direct_folder = self._win.resolve_permitted_folder(path) if hasattr(self._win, "resolve_permitted_folder") else None
                if direct_folder is not None:
                    res = self._win.open_folder_or_file(str(direct_folder))
                    verified = bool(res.get("verified"))
                    return self._envelope(
                        action=name,
                        intent="desktop.open_folder",
                        tool="windows_desktop.open_folder_or_file",
                        success=verified,
                        status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                        verified=verified,
                        verification_method=str(res.get("verification_method") or "win32_explorer_folder_window_poll"),
                        message=(
                            f"Opened folder '{res.get('path')}' in Windows File Explorer (hwnd={res.get('hwnd')})."
                            if verified
                            else str(res.get("error") or f"File Explorer window for '{direct_folder}' could not be verified.")
                        ),
                        evidence={"path": res.get("path"), "hwnd": res.get("hwnd"), "pid": res.get("pid"), "window_class": res.get("window_class"), "title": res.get("title")},
                        data=res,
                        error="" if verified else str(res.get("error") or "File Explorer folder window not verified."),
                    )
                req = self._broker.request(
                    owner_id,
                    action_type="desktop.path.open",
                    summary=f"Open local path '{path}'",
                    payload={"path": path},
                    risk="medium",
                    requested_by="gemini_agent",
                )
                is_pending = req.get("status") == "pending"
                return self._envelope(
                    action=name,
                    intent="desktop.open_path_request",
                    tool="permission_broker.desktop.path.open",
                    success=False,
                    status="AWAITING_APPROVAL" if is_pending else "SUCCESS_VERIFIED",
                    verified=not is_pending,
                    verification_method="permission_broker_request",
                    message=f"Request to open '{path}' queued for PermissionBroker approval.",
                    evidence={"request_id": req.get("id"), "path": path, "status": req.get("status")},
                    data={"proposal": req},
                    approval_required=is_pending,
                    permission_decision="pending_approval" if is_pending else str(req.get("status") or "allowed"),
                )

            if name == "chrome_list_tabs":
                res = self._win.chrome_list_tabs()
                conn_ok = bool(res.get("connected", True))
                tabs = res.get("tabs") or []
                return self._envelope(
                    action=name,
                    intent="browser.list_tabs",
                    tool="windows_desktop.chrome_list_tabs",
                    success=conn_ok,
                    status="SUCCESS_VERIFIED" if conn_ok else "UNAVAILABLE",
                    verified=conn_ok,
                    verification_method="cdp_json_tabs_query",
                    message=f"Chrome CDP connected ({len(tabs)} tab(s))." if conn_ok else "Chrome remote debugging (port 9222) is unavailable.",
                    evidence={"connected": conn_ok, "tab_count": len(tabs)},
                    data=res,
                    error="" if conn_ok else "Chrome CDP endpoint unavailable.",
                )

            if name == "chrome_open_url":
                url = str(args.get("url") or "").strip()
                res = self._win.chrome_open_url(url)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.open_url",
                    tool="windows_desktop.chrome_open_url",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_tab_create_and_eval"),
                    message=f"Opened URL {res.get('url', url)} in Chrome." if verified else str(res.get("error") or f"Failed to verify Chrome navigation to '{url}'."),
                    evidence={"url": res.get("url"), "title": res.get("title"), "mode": res.get("mode")},
                    data=res,
                    error="" if verified else str(res.get("error") or "URL navigation unverified."),
                )

            if name == "chrome_google_search":
                query = str(args.get("query") or "").strip()
                res = self._win.chrome_google_search(query)
                verified = bool(res.get("verified"))
                status = "UNAVAILABLE" if res.get("captcha_detected") else ("SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED")
                return self._envelope(
                    action=name,
                    intent="browser.google_search",
                    tool="windows_desktop.chrome_google_search",
                    success=verified,
                    status=status,
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_dom_serp_inspection"),
                    message=(
                        f"Google search for '{query}' loaded {res.get('result_count', 0)} verified result(s)."
                        if verified
                        else str(res.get("error") or f"Google search '{query}' could not verify search results in Chrome.")
                    ),
                    evidence={"query": query, "result_count": res.get("result_count", 0), "captcha_detected": bool(res.get("captcha_detected")), "url": res.get("url")},
                    data=res,
                    error="" if verified else str(res.get("error") or "SERP results not verified."),
                )

            if name == "chrome_open_search_result":
                idx = str(args.get("index_or_title") or "1").strip()
                res = self._win.chrome_open_search_result(idx)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.open_result",
                    tool="windows_desktop.chrome_open_search_result",
                    success=verified,
                    status="UNAVAILABLE" if res.get("captcha_detected") else ("SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED"),
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_navigation_and_url_check"),
                    message=(
                        f"Opened search result '{res.get('title')}' ({res.get('url')})."
                        if verified
                        else str(res.get("error") or "Could not open or verify the requested search result.")
                    ),
                    evidence={"title": res.get("title"), "url": res.get("url")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Result navigation not verified."),
                )

            if name == "chrome_switch_tab":
                target = str(args.get("tab_id_or_title") or "").strip()
                res = self._win.chrome_switch_tab(target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.switch_tab",
                    tool="windows_desktop.chrome_switch_tab",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method="cdp_activate_tab",
                    message=f"Switched to Chrome tab '{target}'." if verified else str(res.get("error") or "Could not activate Chrome tab."),
                    evidence={"tab_id_or_title": target},
                    data=res,
                    error="" if verified else str(res.get("error") or "Tab switch failed."),
                )

            if name == "chrome_close_tab":
                target = str(args.get("tab_id_or_title") or "").strip()
                res = self._win.chrome_close_tab(target)
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.close_tab",
                    tool="windows_desktop.chrome_close_tab",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method="cdp_close_tab",
                    message=f"Closed Chrome tab '{target}'." if verified else str(res.get("error") or "Could not close Chrome tab."),
                    evidence={"tab_id_or_title": target},
                    data=res,
                    error="" if verified else str(res.get("error") or "Tab close failed."),
                )

            if name == "chrome_navigate_back":
                res = self._win.chrome_navigate_back()
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.navigate_back",
                    tool="windows_desktop.chrome_navigate_back",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_navigation_history_verify"),
                    message=f"Navigated Chrome back to '{res.get('title') or res.get('url')}'." if verified else str(res.get("error") or "Could not navigate back in Chrome."),
                    evidence={"url": res.get("url"), "previous_url": res.get("previous_url"), "title": res.get("title")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Chrome back navigation unverified."),
                )

            if name == "chrome_navigate_forward":
                res = self._win.chrome_navigate_forward()
                verified = bool(res.get("verified"))
                return self._envelope(
                    action=name,
                    intent="browser.navigate_forward",
                    tool="windows_desktop.chrome_navigate_forward",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_navigation_history_verify"),
                    message=f"Navigated Chrome forward to '{res.get('title') or res.get('url')}'." if verified else str(res.get("error") or "Could not navigate forward in Chrome."),
                    evidence={"url": res.get("url"), "previous_url": res.get("previous_url"), "title": res.get("title")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Chrome forward navigation unverified."),
                )

            if name == "chrome_read_current_page":
                res = self._win.chrome_read_current_page(self._desktop)
                verified = bool(res.get("verified") or res.get("content"))
                return self._envelope(
                    action=name,
                    intent="browser.read_page",
                    tool="windows_desktop.chrome_read_current_page",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "VERIFICATION_FAILED",
                    verified=verified,
                    verification_method=str(res.get("verification_method") or "cdp_dom_text_extraction"),
                    message=f"Extracted text from '{res.get('title')}' ({res.get('url')})." if verified else str(res.get("error") or "Could not extract active Chrome tab content."),
                    evidence={"url": res.get("url"), "title": res.get("title"), "chars": len(str(res.get("content") or ""))},
                    data=res,
                    error="" if verified else str(res.get("error") or "No active Chrome page text available."),
                )

            if name == "get_device_status":
                res = self._voice.device_status()
                return self._envelope(
                    action=name,
                    intent="voice.device_status",
                    tool="voice_media.device_status",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="winmm_sapi5_camera_enumeration",
                    message="Hardware audio and camera devices inspected.",
                    evidence={"mic_count": len(res.get("microphones") or []), "speaker_count": len(res.get("speakers") or []), "camera_count": len(res.get("cameras") or [])},
                    data=res,
                )

            if name == "test_speaker":
                text = str(args.get("text") or "MARDA audio verification check.").strip()
                res = self._voice.test_speaker(text=text)
                verified = bool(res.get("verified") or res.get("spoken"))
                return self._envelope(
                    action=name,
                    intent="voice.speaker_test",
                    tool="voice_media.test_speaker",
                    success=verified,
                    status="SUCCESS_VERIFIED" if verified else "FAILED",
                    verified=verified,
                    verification_method="sapi5_wav_rms_synthesis",
                    message="Speaker audio verified." if verified else str(res.get("error") or "Speaker verification failed."),
                    evidence={"audio": res.get("audio")},
                    data=res,
                    error="" if verified else str(res.get("error") or "Speaker test failed."),
                )

            if name == "control_camera":
                action = str(args.get("action") or "status").strip().lower()
                if action in {"open", "close", "snapshot"}:
                    save_perm = bool(args.get("save_permanently", False))
                    rpc = self._voice.request_browser_camera_action(
                        action,
                        params={
                            "conversation_id": conversation_id,
                            "save_permanently": save_perm,
                        },
                        timeout=12.0,
                    )
                    rpc_status = str(rpc.get("status") or "")
                    if action == "open":
                        vw = int(rpc.get("video_width") or 0)
                        vh = int(rpc.get("video_height") or 0)
                        tracks = int(rpc.get("active_tracks") or 0)
                        verified = bool(rpc.get("ok") and rpc.get("verified") and vw > 0 and vh > 0 and tracks > 0)
                        label = str(rpc.get("device_label") or "Browser Camera").strip()
                        return self._envelope(
                            action="camera.open",
                            intent="camera.open",
                            tool="voice_media.browser_camera_rpc",
                            success=verified,
                            status="SUCCESS_VERIFIED" if verified else ("UNAVAILABLE" if rpc_status == "UNAVAILABLE" else "VERIFICATION_FAILED"),
                            verified=verified,
                            verification_method="browser_webrtc_frame_and_track_check",
                            message=(
                                str(rpc.get("message") or f"Camera '{label}' is open and streaming ({vw}x{vh}).")
                                if verified
                                else str(rpc.get("error") or rpc.get("message") or "Browser camera did not verify live video frames.")
                            ),
                            evidence={
                                "request_id": rpc.get("request_id", ""),
                                "camera_active": verified,
                                "device_label": label,
                                "video_width": vw,
                                "video_height": vh,
                                "active_tracks": tracks,
                            },
                            data={k: v for k, v in rpc.items() if k != "image_base64"},
                            error="" if verified else str(rpc.get("error") or "Camera activation not verified."),
                        )
                    if action == "close":
                        tracks = int(rpc.get("active_tracks") or 0)
                        verified = bool(rpc.get("ok") and rpc.get("verified") and not bool(rpc.get("camera_active")) and tracks == 0)
                        return self._envelope(
                            action="camera.close",
                            intent="camera.close",
                            tool="voice_media.browser_camera_rpc",
                            success=verified,
                            status="SUCCESS_VERIFIED" if verified else ("UNAVAILABLE" if rpc_status == "UNAVAILABLE" else "VERIFICATION_FAILED"),
                            verified=verified,
                            verification_method="browser_webrtc_track_release_check",
                            message=(
                                str(rpc.get("message") or "Camera is closed and all media tracks are released.")
                                if verified
                                else str(rpc.get("error") or rpc.get("message") or "Could not verify camera track release in browser.")
                            ),
                            evidence={
                                "request_id": rpc.get("request_id", ""),
                                "camera_active": bool(rpc.get("camera_active")),
                                "active_tracks": tracks,
                            },
                            data={k: v for k, v in rpc.items() if k != "image_base64"},
                            error="" if verified else str(rpc.get("error") or "Camera release not verified."),
                        )
                    # action == "snapshot"
                    verified = bool(
                        rpc.get("ok")
                        and rpc.get("verified")
                        and rpc.get("url")
                        and int(rpc.get("width") or 0) > 0
                    )
                    return self._envelope(
                        action="camera.snapshot",
                        intent="camera.snapshot",
                        tool="voice_media.browser_camera_rpc",
                        success=verified,
                        status="SUCCESS_VERIFIED" if verified else ("UNAVAILABLE" if rpc_status == "UNAVAILABLE" else "VERIFICATION_FAILED"),
                        verified=verified,
                        verification_method="browser_canvas_and_pil_verify",
                        message=(
                            str(rpc.get("message") or f"Picture captured ({rpc.get('width')}x{rpc.get('height')}) and stored as a {'saved photo' if save_perm else 'temporary preview'}.")
                            if verified
                            else str(rpc.get("error") or rpc.get("message") or "Camera snapshot could not be verified.")
                        ),
                        evidence={
                            "request_id": rpc.get("request_id", ""),
                            "media_id": rpc.get("media_id", ""),
                            "filename": rpc.get("filename", ""),
                            "url": rpc.get("url", ""),
                            "width": rpc.get("width", 0),
                            "height": rpc.get("height", 0),
                            "category": rpc.get("category", "temporary_capture"),
                        },
                        data={k: v for k, v in rpc.items() if k != "image_base64"},
                        error="" if verified else str(rpc.get("error") or "Camera snapshot not verified."),
                    )

                res = self._voice.device_status()
                cams = res.get("cameras") or []
                return self._envelope(
                    action="camera.status",
                    intent="camera.status",
                    tool="voice_media.device_status",
                    success=bool(cams),
                    status="SUCCESS_VERIFIED" if cams else "UNAVAILABLE",
                    verified=True,
                    verification_method="camera_hardware_enumeration",
                    message=f"Detected camera(s): {', '.join(cams)}" if cams else "No camera hardware detected.",
                    evidence={"cameras": cams, "camera_active": res.get("camera_active", False)},
                    data=res,
                    error="" if cams else "No physical webcam detected.",
                )

            if name == "inspect_camera_view":
                question = str(args.get("question") or "What do you see right now?").strip()
                frame_b64 = (camera_frame_base64 or "").strip()
                frame_mime = (camera_mime_type or "image/jpeg").strip()
                vw = 0
                vh = 0
                rpc_req_id = ""
                if not frame_b64:
                    rpc = self._voice.request_browser_camera_action(
                        "frame",
                        params={"question": question, "conversation_id": conversation_id},
                        timeout=12.0,
                    )
                    rpc_req_id = str(rpc.get("request_id") or "")
                    vw = int(rpc.get("video_width") or 0)
                    vh = int(rpc.get("video_height") or 0)
                    tracks = int(rpc.get("active_tracks") or 0)
                    frame_b64 = str(rpc.get("image_base64") or "").strip()
                    frame_mime = str(rpc.get("mime_type") or "image/jpeg").strip()
                    if not (rpc.get("ok") and frame_b64 and vw > 0 and vh > 0 and tracks > 0):
                        rpc_status = str(rpc.get("status") or "")
                        err_msg = str(rpc.get("error") or rpc.get("message") or "Live webcam frame could not be captured from the active browser session.")
                        return self._envelope(
                            action="camera.analyze",
                            intent="camera.vision",
                            tool="gemini.camera_vision",
                            success=False,
                            status="UNAVAILABLE" if rpc_status == "UNAVAILABLE" else "VERIFICATION_FAILED",
                            verified=False,
                            verification_method="live_browser_frame_rpc",
                            message=err_msg,
                            evidence={"request_id": rpc_req_id, "video_width": vw, "video_height": vh, "active_tracks": tracks},
                            error=err_msg,
                        )
                vision = self.analyze_camera_frame(
                    owner_id,
                    image_base64=frame_b64,
                    prompt=question,
                    mime_type=frame_mime,
                    conversation_id=conversation_id,
                    channel="voice",
                    record_turn=False,
                )
                vision_data = vision.get("data") or {}
                return self._envelope(
                    action="camera.analyze",
                    intent="camera.vision",
                    tool="gemini.camera_vision",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="live_camera_frame_multimodal_gemini",
                    message=str(vision.get("reply") or ""),
                    evidence={
                        "request_id": rpc_req_id,
                        "video_width": vw,
                        "video_height": vh,
                        "image_bytes": vision_data.get("image_bytes", 0),
                        "saved_to_disk": False,
                    },
                    data={
                        "vision_answer": str(vision.get("reply") or ""),
                        "vision_verified": True,
                        "saved_to_disk": False,
                        "image_bytes": vision_data.get("image_bytes", 0),
                    },
                )

            if name == "control_bluetooth":
                raw_act = str(args.get("action") or "status").strip().lower().replace("-", "_").replace(" ", "_")
                device = str(args.get("device") or "").strip()
                pin = str(args.get("pin") or "").strip() or None
                alias_map = {
                    "open": "open_settings",
                    "settings": "open_settings",
                    "open_settings": "open_settings",
                    "open_bluetooth": "open_settings",
                    "on": "turn_on",
                    "enable": "turn_on",
                    "turn_on": "turn_on",
                    "off": "turn_off",
                    "disable": "turn_off",
                    "turn_off": "turn_off",
                    "close": "turn_off",
                    "stop": "turn_off",
                    "status": "status",
                    "list": "status",
                    "devices": "status",
                    "scan": "scan",
                    "discover": "scan",
                    "search": "scan",
                    "pair": "pair",
                    "connect": "connect",
                    "disconnect": "disconnect",
                    "unpair": "unpair",
                    "remove": "unpair",
                    "forget": "unpair",
                    "discontinue": "unpair" if device else "turn_off",
                }
                norm_act = alias_map.get(raw_act, raw_act)
                if norm_act == "open_settings":
                    res = self._win.open_bluetooth_settings()
                    ok = bool(res.get("ok") and res.get("verified"))
                    return self._envelope(
                        action="bluetooth.open_settings",
                        intent="bluetooth.open_settings",
                        tool="windows_desktop.open_bluetooth_settings",
                        success=ok,
                        status="SUCCESS_VERIFIED" if ok else "VERIFICATION_FAILED",
                        verified=ok,
                        verification_method=str(res.get("verification_method") or "win32_settings_window_verify"),
                        message="Opened Windows Bluetooth Settings." if ok else str(res.get("error") or "Failed to verify Windows Bluetooth Settings window."),
                        evidence={"hwnd": res.get("hwnd"), "title": res.get("title"), "uri": res.get("uri")},
                        data=res,
                        error="" if ok else str(res.get("error") or "Bluetooth settings launch failed."),
                    )
                if norm_act in {"turn_on", "turn_off"}:
                    target_on = norm_act == "turn_on"
                    res = self._win.bluetooth_set_power(target_on)
                    ok = bool(res.get("ok") and res.get("verified"))
                    return self._envelope(
                        action=f"bluetooth.{norm_act}",
                        intent=f"bluetooth.{norm_act}",
                        tool="windows_desktop.bluetooth_set_power",
                        success=ok,
                        status="SUCCESS_VERIFIED" if ok else "VERIFICATION_FAILED",
                        verified=ok,
                        verification_method=str(res.get("verification_method") or "winrt_radio_state_readback"),
                        message=(
                            f"Bluetooth is now {res.get('state', 'on' if target_on else 'off')}."
                            if ok
                            else str(res.get("error") or f"Failed to turn Bluetooth {'on' if target_on else 'off'}.")
                        ),
                        evidence={"state": res.get("state"), "enabled": res.get("enabled"), "access_status": res.get("access_status")},
                        data=res,
                        error="" if ok else str(res.get("error") or "Bluetooth radio state verification failed."),
                    )
                if norm_act in {"status", "scan"}:
                    scan_flag = norm_act == "scan"
                    res = self._win.bluetooth_status(include_devices=True, scan=scan_flag)
                    radio = res.get("radio") or {}
                    devs = res.get("devices") or []
                    return self._envelope(
                        action=f"bluetooth.{norm_act}",
                        intent=f"bluetooth.{norm_act}",
                        tool="windows_desktop.bluetooth_status",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="winrt_win32_bluetooth_query",
                        message=(
                            f"Bluetooth radio is {radio.get('state', 'unknown')} with "
                            f"{len(devs)} visible device(s) ({res.get('paired_count', 0)} paired, {res.get('connected_count', 0)} connected)."
                        ),
                        evidence={"radio_state": radio.get("state"), "device_count": len(devs), "scanned": scan_flag},
                        data=res,
                    )
                if norm_act in {"pair", "connect", "disconnect", "unpair"}:
                    if not device:
                        raise ValueError(f"A Bluetooth device name or MAC address is required for '{norm_act}'.")
                    if norm_act == "pair":
                        res = self._win.bluetooth_pair(device, pin=pin)
                        ok_msg = f"Paired with Bluetooth device '{(res.get('device') or {}).get('name') or device}'."
                    elif norm_act == "connect":
                        res = self._win.bluetooth_connect(device)
                        ok_msg = f"Connected to Bluetooth device '{(res.get('device') or {}).get('name') or device}'."
                    elif norm_act == "disconnect":
                        res = self._win.bluetooth_disconnect(device)
                        ok_msg = f"Disconnected Bluetooth device '{(res.get('device') or {}).get('name') or device}'."
                    else:
                        res = self._win.bluetooth_unpair(device)
                        ok_msg = f"Unpaired (removed) Bluetooth device '{(res.get('device') or {}).get('name') or device}'."
                    ok = bool(res.get("ok") and res.get("verified"))
                    return self._envelope(
                        action=f"bluetooth.{norm_act}",
                        intent=f"bluetooth.{norm_act}",
                        tool=f"windows_desktop.bluetooth_{norm_act}",
                        success=ok,
                        status="SUCCESS_VERIFIED" if ok else "VERIFICATION_FAILED",
                        verified=ok,
                        verification_method=str(res.get("verification_method") or "winrt_bluetooth_verify"),
                        message=ok_msg if ok else str(res.get("error") or f"Bluetooth {norm_act} failed for '{device}'."),
                        evidence={"device": device, "result": res},
                        data=res,
                        error="" if ok else str(res.get("error") or f"Bluetooth {norm_act} failed."),
                    )
                raise ValueError(
                    f"Unsupported Bluetooth action '{raw_act}'. Use open_settings, status, turn_on, turn_off, scan, pair, connect, disconnect, unpair, or discontinue."
                )

            if name == "create_task":
                title = str(args.get("title") or "").strip()
                if not title:
                    raise ValueError("Task title cannot be empty.")
                description = str(args.get("description") or "").strip()
                priority = str(args.get("priority") or "normal").strip().lower()
                if priority not in {"low", "normal", "high"}:
                    priority = "normal"
                due_dt = self._parse_dt(owner_id, str(args.get("due_at") or "")) if args.get("due_at") else None
                payload = {
                    "title": title,
                    "description": description,
                    "priority": priority,
                    "due_at": due_dt.isoformat() if due_dt else None,
                }
                allowed, reason = self._broker.can_auto_execute(
                    owner_id, "task.create", payload, f"Create task: {title}"
                )
                if allowed:
                    task = self._tasks.create_task(
                        owner_id,
                        title=title,
                        description=description,
                        priority=priority,
                        due_at=due_dt,
                    )
                    persisted = self._tasks.get_task(owner_id, str(task["id"])) if hasattr(self._tasks, "get_task") else task
                    ok_task = bool(persisted and persisted.get("id"))
                    return self._envelope(
                        action=name,
                        intent="productivity.create_task",
                        tool="workspace_tasks.create_task",
                        success=ok_task,
                        status="SUCCESS_VERIFIED" if ok_task else "VERIFICATION_FAILED",
                        verified=ok_task,
                        verification_method="sqlite_record_readback",
                        message=f"Task '{title}' persisted (id={task.get('id')})." if ok_task else "Task could not be read back from SQLite.",
                        evidence={"task_id": task.get("id"), "due_at": task.get("due_at"), "priority": priority},
                        data={"task": persisted or task, "policy": reason},
                    )
                prop = self._planner.propose_task(
                    owner_id,
                    title=title,
                    description=description,
                    priority=priority,
                    due_at=due_dt,
                    requested_by="gemini_agent",
                )
                return self._envelope(
                    action=name,
                    intent="productivity.propose_task",
                    tool="planner.propose_task",
                    success=False,
                    status="AWAITING_APPROVAL",
                    verified=False,
                    verification_method="permission_broker_request",
                    message=f"Task '{title}' queued for PermissionBroker approval.",
                    evidence={"request_id": prop.get("id"), "policy": reason},
                    data={"proposal": prop, "policy": reason},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "list_tasks":
                query = str(args.get("query") or "").strip()
                status_filter = str(args.get("status") or "").strip() or None
                limit = max(1, min(int(args.get("limit") or 15), 50))
                items = self._tasks.list_tasks(owner_id, query=query, status=status_filter, limit=limit)
                return self._envelope(
                    action=name,
                    intent="productivity.list_tasks",
                    tool="workspace_tasks.list_tasks",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Listed {len(items)} task(s).",
                    evidence={"count": len(items)},
                    data={"count": len(items), "tasks": items},
                )

            if name == "create_reminder":
                title = str(args.get("title") or "").strip()
                when_str = str(args.get("when") or "").strip()
                description = str(args.get("description") or "").strip()
                if not title:
                    raise ValueError("Reminder title is required.")
                when_dt = self._parse_dt(owner_id, when_str, default_hours=2)
                tz = self._settings.get(owner_id, "timezone")
                payload = {"title": title, "description": description, "scheduled_at": when_dt.isoformat(), "timezone": tz}
                allowed, reason = self._broker.can_auto_execute(
                    owner_id, "reminder.create", payload, f"Remind: {title}"
                )
                if allowed:
                    rem = self._reminders.create_reminder(
                        owner_id,
                        title=title,
                        description=description,
                        scheduled_at=when_dt,
                        timezone_name=tz,
                    )
                    persisted = self._reminders.get_reminder(owner_id, str(rem["id"])) if hasattr(self._reminders, "get_reminder") else rem
                    ok_rem = bool(persisted and persisted.get("id"))
                    return self._envelope(
                        action=name,
                        intent="productivity.create_reminder",
                        tool="reminders.create_reminder",
                        success=ok_rem,
                        status="SUCCESS_VERIFIED" if ok_rem else "VERIFICATION_FAILED",
                        verified=ok_rem,
                        verification_method="sqlite_record_readback",
                        message=f"Reminder '{title}' scheduled for {rem.get('scheduled_at')}.",
                        evidence={"reminder_id": rem.get("id"), "scheduled_at": rem.get("scheduled_at")},
                        data={"reminder": persisted or rem, "policy": reason},
                    )
                prop = self._planner.propose_reminder(
                    owner_id, title=title, when=when_dt, description=description, requested_by="gemini_agent"
                )
                return self._envelope(
                    action=name,
                    intent="productivity.propose_reminder",
                    tool="planner.propose_reminder",
                    success=False,
                    status="AWAITING_APPROVAL",
                    verified=False,
                    verification_method="permission_broker_request",
                    message=f"Reminder '{title}' queued for PermissionBroker approval.",
                    evidence={"request_id": prop.get("id"), "scheduled_at": when_dt.isoformat()},
                    data={"proposal": prop, "policy": reason},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "list_calendar_events":
                day_offset = int(args.get("day_offset") or 0)
                days = max(1, min(int(args.get("days") or 1), 14))
                tz = self._settings.get(owner_id, "timezone")
                zone = get_zone(tz)
                base_date = datetime.now(zone).date() + timedelta(days=day_offset)
                start_dt = datetime.combine(base_date, datetime.min.time(), tzinfo=zone)
                end_dt = start_dt + timedelta(days=days)
                items = self._events.list_events(owner_id, start=start_dt, end=end_dt, limit=50)
                return self._envelope(
                    action=name,
                    intent="calendar.list_events",
                    tool="calendar_events.list_events",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Found {len(items)} calendar event(s).",
                    evidence={"count": len(items), "start": start_dt.isoformat()},
                    data={"start": start_dt.isoformat(), "end": end_dt.isoformat(), "count": len(items), "events": items},
                )

            if name == "create_calendar_event":
                title = str(args.get("title") or "").strip()
                if not title:
                    raise ValueError("Calendar event title is required.")
                start_dt = self._parse_dt(owner_id, str(args.get("starts_at") or ""))
                end_dt = (
                    self._parse_dt(owner_id, str(args.get("ends_at") or ""))
                    if args.get("ends_at")
                    else start_dt + timedelta(hours=1)
                )
                description = str(args.get("description") or "").strip()
                tz = self._settings.get(owner_id, "timezone")
                payload = {
                    "title": title,
                    "description": description,
                    "starts_at": start_dt.isoformat(),
                    "ends_at": end_dt.isoformat(),
                    "timezone": tz,
                }
                req = self._broker.request(
                    owner_id,
                    action_type="calendar.event.create",
                    summary=f"Schedule event '{title}' ({start_dt.isoformat()})",
                    payload=payload,
                    risk="medium",
                    requested_by="gemini_agent",
                )
                is_pending = req.get("status") == "pending"
                return self._envelope(
                    action=name,
                    intent="calendar.propose_event",
                    tool="permission_broker.calendar.event.create",
                    success=not is_pending,
                    status="AWAITING_APPROVAL" if is_pending else "SUCCESS_VERIFIED",
                    verified=not is_pending,
                    verification_method="permission_broker_request",
                    message=f"Calendar event '{title}' queued for PermissionBroker approval.",
                    evidence={"request_id": req.get("id"), "starts_at": start_dt.isoformat()},
                    data={"proposal": req},
                    approval_required=is_pending,
                    permission_decision="pending_approval" if is_pending else str(req.get("status") or "allowed"),
                )

            if name == "search_knowledge":
                query = str(args.get("query") or "").strip()
                limit = max(1, min(int(args.get("limit") or 8), 25))
                items = self._knowledge.list_items(owner_id, query=query, limit=limit)
                return self._envelope(
                    action=name,
                    intent="knowledge.search",
                    tool="knowledge.list_items",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_fts5_query",
                    message=f"Found {len(items)} knowledge item(s) matching '{query}'.",
                    evidence={"count": len(items), "query": query},
                    data={"count": len(items), "items": items},
                )

            if name == "save_to_knowledge":
                title = str(args.get("title") or "").strip()
                content = str(args.get("content") or "").strip()
                url = str(args.get("url") or "").strip()
                kind = str(args.get("kind") or "note").strip().lower()
                if kind not in {"paper", "article", "note", "link", "idea", "document", "explanation", "other"}:
                    kind = "note"
                item = self._knowledge.create_item(
                    owner_id,
                    title=title or "Saved Note",
                    kind=kind,
                    content=content,
                    summary=content[:300],
                    url=url,
                    origin="gemini_agent",
                    on_duplicate="merge",
                )
                return self._envelope(
                    action=name,
                    intent="knowledge.save",
                    tool="knowledge.create_item",
                    success=bool(item.get("id")),
                    status="SUCCESS_VERIFIED",
                    verified=bool(item.get("id")),
                    verification_method="sqlite_record_commit",
                    message=f"Saved '{item.get('title')}' into Knowledge Library.",
                    evidence={"id": item.get("id"), "kind": kind},
                    data={"item": item},
                )

            if name == "list_notifications":
                unread_only = bool(args.get("unread_only", False))
                priority = str(args.get("priority") or "").strip() or None
                limit = max(1, min(int(args.get("limit") or 15), 40))
                items = self._notifications.list(
                    owner_id, unread_only=unread_only, priority=priority, limit=limit
                )
                return self._envelope(
                    action=name,
                    intent="notifications.list",
                    tool="notifications.list",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Retrieved {len(items)} notification(s).",
                    evidence={"count": len(items)},
                    data={"count": len(items), "notifications": items},
                )

            if name == "summarize_notifications":
                unread_only = bool(args.get("unread_only", False))
                today_only = bool(args.get("today_only", False))
                summary = self._notifications.summarize(
                    owner_id, unread_only=unread_only, today_only=today_only
                )
                return self._envelope(
                    action=name,
                    intent="notifications.summarize",
                    tool="notifications.summarize",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_aggregation",
                    message=str(summary.get("summary_text") or "Notifications summarized."),
                    evidence={"total": summary.get("total"), "unread": summary.get("unread")},
                    data=summary,
                )

            if name == "notification_to_task":
                nid = str(args.get("notification_id") or "").strip()
                res = self._notifications.create_task_from_notification(owner_id, nid, self._tasks)
                task_id = (res.get("task") or {}).get("id")
                return self._envelope(
                    action=name,
                    intent="notifications.to_task",
                    tool="notifications.create_task_from_notification",
                    success=bool(task_id),
                    status="SUCCESS_VERIFIED" if task_id else "FAILED",
                    verified=bool(task_id),
                    verification_method="sqlite_record_commit",
                    message=f"Converted notification '{nid}' into task '{task_id}'.",
                    evidence={"notification_id": nid, "task_id": task_id},
                    data=res,
                )

            if name == "save_latest_capture":
                if self._storage is None:
                    return self._envelope(
                        action=name,
                        intent="media.save",
                        tool="storage_manager.save_media",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="storage_registry_check",
                        message="Media storage manager is not available.",
                        error="StorageManager not initialized.",
                    )
                mtype = str(args.get("media_type") or "").strip() or None
                temps = self._storage.list_media(owner_id, category="temporary_capture", media_type=mtype, limit=5)
                if not temps:
                    return self._envelope(
                        action=name,
                        intent="media.save",
                        tool="storage_manager.save_media",
                        success=False,
                        status="FAILED",
                        verified=False,
                        verification_method="media_registry_lookup",
                        message="There is no recent temporary screenshot or camera capture to save permanently.",
                        error="No temporary capture found.",
                    )
                saved = self._storage.save_media(owner_id, str(temps[0]["media_id"]), title=str(args.get("title") or "").strip() or None)
                return self._envelope(
                    action=name,
                    intent="media.save",
                    tool="storage_manager.save_media",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="saved_media_copy_and_pil_verify",
                    message=f"Saved '{saved['title']}' permanently to Saved Media.",
                    evidence={"media_id": saved["media_id"], "category": saved["category"], "url": saved["url"]},
                    data={"media_item": saved, "url": saved["url"]},
                )

            if name == "remember_fact":
                if self._storage is None:
                    return self._envelope(
                        action=name,
                        intent="memory.create",
                        tool="storage_manager.create_memory",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="memory_store_check",
                        message="Long-term memory store is unavailable.",
                        error="StorageManager not initialized.",
                    )
                mem = self._storage.create_memory(
                    owner_id,
                    content=str(args.get("content") or ""),
                    topic=str(args.get("topic") or "general"),
                    origin_type=str(args.get("origin_type") or "confirmed_user_fact"),
                    source_conversation_id=conversation_id,
                )
                return self._envelope(
                    action=name,
                    intent="memory.create",
                    tool="storage_manager.create_memory",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_record_commit",
                    message=f"Saved long-term memory under topic '{mem['topic']}'.",
                    evidence={"memory_id": mem["id"], "topic": mem["topic"], "origin_type": mem["origin_type"]},
                    data={"memory": mem},
                )

            if name == "recall_memories":
                if self._storage is None:
                    return self._envelope(
                        action=name,
                        intent="memory.list",
                        tool="storage_manager.list_memories",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="memory_store_check",
                        message="Long-term memory store is unavailable.",
                        error="StorageManager not initialized.",
                    )
                items = self._storage.list_memories(
                    owner_id,
                    query=str(args.get("query") or ""),
                    topic=str(args.get("topic") or ""),
                    limit=15,
                )
                return self._envelope(
                    action=name,
                    intent="memory.list",
                    tool="storage_manager.list_memories",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Recalled {len(items)} long-term memory item(s).",
                    evidence={"count": len(items)},
                    data={"count": len(items), "memories": items},
                )

            if name == "forget_memory_topic":
                if self._storage is None:
                    return self._envelope(
                        action=name,
                        intent="memory.forget",
                        tool="storage_manager.forget_topic",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="memory_store_check",
                        message="Long-term memory store is unavailable.",
                        error="StorageManager not initialized.",
                    )
                res = self._storage.forget_topic(owner_id, str(args.get("topic") or ""))
                return self._envelope(
                    action=name,
                    intent="memory.forget",
                    tool="storage_manager.forget_topic",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_delete_count",
                    message=f"Removed {res['deleted_count']} memory item(s) related to '{res['topic']}'.",
                    evidence=res,
                    data=res,
                )

            if name == "get_daily_plan":
                raw_day = str(args.get("day") or "").strip()
                target_day = date.fromisoformat(raw_day) if raw_day else None
                plan = self._planner.daily_planner(owner_id, target_day)
                tasks_count = len(plan.get("tasks") or [])
                events_count = len(plan.get("events") or [])
                free_count = len(plan.get("free_slots") or [])
                return self._envelope(
                    action=name,
                    intent="planner.daily",
                    tool="planner.daily_planner",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_planner_query",
                    message=f"Daily plan for {plan.get('date')}: {events_count} event(s), {tasks_count} task(s), {free_count} free slot(s).",
                    evidence={"date": plan.get('date'), "events": events_count, "tasks": tasks_count, "free_slots": free_count},
                    data=plan,
                )

            if name == "get_weekly_plan":
                plan = self._planner.weekly_planner(owner_id)
                days_list = plan.get("days") or []
                return self._envelope(
                    action=name,
                    intent="planner.weekly",
                    tool="planner.weekly_planner",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_planner_query",
                    message=f"Weekly planner covers {plan.get('week_start')} through {plan.get('week_end')} ({len(days_list)} days).",
                    evidence={"week_start": plan.get("week_start"), "week_end": plan.get("week_end")},
                    data=plan,
                )

            if name == "get_overdue_tasks":
                this_week = bool(args.get("this_week_only", False))
                items = self._planner.overdue(owner_id, this_week_only=this_week)
                return self._envelope(
                    action=name,
                    intent="planner.overdue",
                    tool="planner.overdue",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_planner_query",
                    message=f"Found {len(items)} overdue task(s).",
                    evidence={"count": len(items), "this_week_only": this_week},
                    data={"count": len(items), "overdue": items},
                )

            if name == "propose_day_schedule":
                raw_day = str(args.get("day") or "").strip()
                target_day = date.fromisoformat(raw_day) if raw_day else None
                block_min = args.get("block_minutes")
                res = self._planner.plan_day(owner_id, target_day, block_minutes=int(block_min) if block_min else None)
                props = [res["proposal"]] if isinstance(res.get("proposal"), dict) else list(res.get("proposals") or [])
                blocks = list(res.get("blocks") or res.get("recommended_blocks") or [])
                return self._envelope(
                    action=name,
                    intent="planner.plan_day",
                    tool="planner.plan_day",
                    success=bool(props) or len(blocks) == 0,
                    status="AWAITING_APPROVAL" if props else "SUCCESS_VERIFIED",
                    verified=not bool(props),
                    verification_method="permission_broker_request" if props else "sqlite_planner_query",
                    message=(
                        f"Proposed {len(blocks) or len(props)} calendar focus block(s) for {res.get('date')} awaiting your approval."
                        if props
                        else f"No new focus blocks needed/available for {res.get('date')}."
                    ),
                    evidence={"date": res.get("date"), "proposal_count": len(props), "block_count": len(blocks)},
                    data=res,
                    approval_required=bool(props),
                    permission_decision="pending_user_approval" if props else "allowed",
                )

            if name == "allocate_project_time":
                if self._projects is None:
                    raise RuntimeError("Project service is unavailable.")
                proj_query = str(args.get("project_id_or_name") or "").strip()
                proj = self._resolve_project(owner_id, proj_query)
                if proj is None:
                    raise LookupError(f"Project matching '{proj_query}' was not found.")
                hours = float(args.get("hours") or 3.0)
                days_win = int(args.get("days") or 5)
                res = self._planner.allocate_time(owner_id, str(proj["id"]), hours=hours, days=days_win)
                props = [res["proposal"]] if isinstance(res.get("proposal"), dict) else list(res.get("proposals") or [])
                blocks = list(res.get("blocks") or [])
                placed = res.get("hours_placed", res.get("hours_scheduled", 0))
                return self._envelope(
                    action=name,
                    intent="planner.allocate_time",
                    tool="planner.allocate_time",
                    success=bool(props),
                    status="AWAITING_APPROVAL" if props else "FAILED",
                    verified=False,
                    verification_method="permission_broker_request",
                    message=(
                        f"Proposed {len(blocks)} focus block(s) ({placed}h) for project '{proj['name']}' awaiting approval."
                        if props
                        else f"No free calendar slots were available to allocate time for '{proj['name']}'."
                    ),
                    evidence={"project_id": proj["id"], "proposal_count": len(props), "hours_placed": placed},
                    data=res,
                    approval_required=bool(props),
                    permission_decision="pending_user_approval" if props else "allowed",
                )

            if name == "reschedule_task":
                task_q = str(args.get("task_query") or "").strip()
                new_due_raw = str(args.get("new_due") or "").strip()
                if not task_q or not new_due_raw:
                    raise ValueError("Both task_query and new_due are required.")
                found = self._planner.find_task(owner_id, task_q)
                if found is None:
                    raise LookupError(f"Task matching '{task_q}' was not found.")
                new_due_dt = self._parse_dt(owner_id, new_due_raw, default_hours=2)
                prop = self._planner.propose_reschedule(owner_id, str(found["id"]), new_due_dt)
                return self._envelope(
                    action=name,
                    intent="planner.reschedule_task",
                    tool="planner.propose_reschedule",
                    success=False,
                    status="AWAITING_APPROVAL",
                    verified=False,
                    verification_method="permission_broker_request",
                    message=f"Proposed rescheduling '{found['title']}' to {new_due_dt.isoformat()} (awaiting approval).",
                    evidence={"task_id": found["id"], "request_id": prop.get("id")},
                    data={"proposal": prop, "task": found},
                    approval_required=True,
                    permission_decision="pending_user_approval",
                )

            if name == "list_projects":
                if self._projects is None:
                    raise RuntimeError("Project service is unavailable.")
                projs = self._projects.list_projects(owner_id)
                return self._envelope(
                    action=name,
                    intent="projects.list",
                    tool="projects.list_projects",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Found {len(projs)} project(s).",
                    evidence={"count": len(projs)},
                    data={"count": len(projs), "projects": projs},
                )

            if name == "create_project":
                if self._projects is None:
                    raise RuntimeError("Project service is unavailable.")
                pname = str(args.get("name") or "").strip()
                if not pname:
                    raise ValueError("Project name cannot be empty.")
                raw_goals = str(args.get("goals") or "").strip()
                goals_list = [g.strip() for g in re.split(r"[;\n]+", raw_goals) if g.strip()]
                priority = str(args.get("priority") or "normal").strip().lower()
                if priority not in {"low", "normal", "high"}:
                    priority = "normal"
                stage = str(args.get("stage") or "planning").strip().lower()
                if stage not in {"idea", "planning", "in_progress", "on_hold", "completed"}:
                    stage = "planning"
                deadline = str(args.get("deadline") or "").strip() or None
                proj = self._projects.create_project(
                    owner_id,
                    name=pname,
                    description=str(args.get("description") or "").strip(),
                    goals=goals_list,
                    priority=priority,
                    stage=stage,
                    deadline_at=deadline,
                )
                return self._envelope(
                    action=name,
                    intent="projects.create",
                    tool="projects.create_project",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_record_readback",
                    message=f"Created project '{proj['name']}' ({stage}, {priority} priority).",
                    evidence={"project_id": proj["id"]},
                    data={"project": proj},
                )

            if name == "add_project_milestone":
                if self._projects is None:
                    raise RuntimeError("Project service is unavailable.")
                proj_query = str(args.get("project_id_or_name") or "").strip()
                m_title = str(args.get("title") or "").strip()
                if not proj_query or not m_title:
                    raise ValueError("Both project_id_or_name and title are required.")
                proj = self._resolve_project(owner_id, proj_query)
                if proj is None:
                    raise LookupError(f"Project matching '{proj_query}' was not found.")
                ms = self._projects.add_milestone(
                    owner_id,
                    str(proj["id"]),
                    title=m_title,
                    description=str(args.get("description") or "").strip(),
                    due_at=str(args.get("due_at") or "").strip() or None,
                )
                return self._envelope(
                    action=name,
                    intent="projects.add_milestone",
                    tool="projects.add_milestone",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_record_readback",
                    message=f"Added milestone '{ms['title']}' to project '{proj['name']}'.",
                    evidence={"project_id": proj["id"], "milestone_id": ms["id"]},
                    data={"project": proj, "milestone": ms},
                )

            if name == "manage_routines":
                if self._routines is None:
                    raise RuntimeError("Routine service is unavailable.")
                act = str(args.get("action") or "list").strip().lower()
                q = str(args.get("routine_name_or_kind") or "").strip()
                routines = self._routines.list_routines(owner_id)
                if act == "list":
                    return self._envelope(
                        action=name,
                        intent="routines.list",
                        tool="routines.list_routines",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_query",
                        message=f"Loaded {len(routines)} automation routine(s).",
                        evidence={"count": len(routines)},
                        data={"routines": routines},
                    )
                if not q:
                    raise ValueError("routine_name_or_kind is required for run/enable/disable.")
                q_low = q.lower()
                match = next(
                    (
                        r for r in routines
                        if str(r.get("id") or "").lower() == q_low
                        or str(r.get("kind") or "").lower() == q_low
                        or q_low in str(r.get("name") or "").lower()
                    ),
                    None,
                )
                if match is None:
                    raise LookupError(f"Automation routine matching '{q}' was not found.")
                if act == "run":
                    run_out = self._routines.run_now(owner_id, str(match["id"]))
                    return self._envelope(
                        action=name,
                        intent="routines.run",
                        tool="routines.run_now",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="routine_execution_record",
                        message=f"Executed routine '{match['name']}' (status={run_out.get('status')}).",
                        evidence={"routine_id": match["id"], "run_id": run_out.get("id")},
                        data=run_out,
                    )
                if act in {"enable", "disable"}:
                    upd = self._routines.update_routine(owner_id, str(match["id"]), enabled=(act == "enable"))
                    return self._envelope(
                        action=name,
                        intent=f"routines.{act}",
                        tool="routines.update_routine",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_record_readback",
                        message=f"Routine '{match['name']}' is now {'enabled' if act == 'enable' else 'disabled'}.",
                        evidence={"routine_id": match["id"], "enabled": act == "enable"},
                        data={"routine": upd},
                    )
                raise ValueError("action must be one of: list, run, enable, disable.")

            if name == "list_pending_approvals":
                pending = self._broker.list(owner_id, status="pending")
                compact = [
                    {
                        "id": p.get("id"),
                        "action_type": p.get("action_type"),
                        "summary": p.get("summary"),
                        "risk": p.get("risk"),
                        "created_at": p.get("created_at"),
                    }
                    for p in pending[:15]
                ]
                return self._envelope(
                    action=name,
                    intent="approvals.list",
                    tool="permission_broker.list",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Found {len(pending)} pending approval(s).",
                    evidence={"count": len(pending)},
                    data={"count": len(pending), "proposals": pending, "compact_approvals": compact},
                )

            if name == "resolve_pending_approval":
                dec = str(args.get("decision") or "").strip().lower()
                if dec not in {"approve", "deny"}:
                    raise ValueError("decision must be 'approve' or 'deny'.")
                target_q = str(args.get("request_id_or_latest") or "latest").strip()
                pending = self._broker.list(owner_id, status="pending")
                if not pending:
                    return self._envelope(
                        action=name,
                        intent="approvals.resolve",
                        tool=f"permission_broker.{dec}",
                        success=False,
                        status="FAILED",
                        verified=False,
                        verification_method="permission_broker_lookup",
                        message="There are no pending approvals right now.",
                        error="No pending approval proposals found.",
                    )
                chosen: dict[str, Any] | None = None
                q_low = target_q.lower()
                if not target_q or q_low in {"latest", "last", "recent", "them", "these", "all"}:
                    chosen = pending[0]
                else:
                    chosen = next(
                        (
                            p for p in pending
                            if str(p.get("id") or "").lower() == q_low
                            or q_low in str(p.get("summary") or "").lower()
                            or q_low in str(p.get("action_type") or "").lower()
                        ),
                        pending[0] if len(pending) == 1 else None,
                    )
                if chosen is None:
                    raise LookupError(f"No pending approval matching '{target_q}' was found.")
                if dec == "approve":
                    updated = self._broker.approve(
                        owner_id,
                        str(chosen["id"]),
                        expected_content_hash=str(chosen.get("content_hash") or "") or None,
                    )
                else:
                    updated = self._broker.deny(owner_id, str(chosen["id"]))
                if updated is None:
                    raise LookupError("Approval request could not be updated.")
                ok_res = str(updated.get("status") or "") in {"executed", "approved", "denied"}
                exec_res = updated.get("execution_result") or {}
                ev_dates = [
                    str(ev.get("starts_at") or "")[:10]
                    for ev in ((chosen.get("payload") or {}).get("events") or [])
                    if isinstance(ev, dict) and ev.get("starts_at")
                ]
                act_type = str(updated.get("action_type") or "")
                sugg_tab = (
                    "calendar"
                    if act_type in {"plan.apply", "calendar.event.create"}
                    else ("tasks" if act_type.startswith("task.") else ("reminders" if act_type.startswith("reminder.") else ""))
                )
                return self._envelope(
                    action=name,
                    intent=f"approvals.{dec}",
                    tool=f"permission_broker.{dec}",
                    success=ok_res,
                    status="SUCCESS_VERIFIED" if ok_res else "FAILED",
                    verified=ok_res,
                    verification_method="permission_broker_commit_readback",
                    message=(
                        f"Approved and committed '{chosen.get('summary')}' (status={updated.get('status')})."
                        if dec == "approve"
                        else f"Denied proposal '{chosen.get('summary')}'."
                    ),
                    evidence={
                        "request_id": updated.get("id"),
                        "action_type": act_type,
                        "status": updated.get("status"),
                        "focus_date": ev_dates[0] if ev_dates else "",
                        "execution_result": exec_res,
                    },
                    data={
                        "approval": updated,
                        "execution_result": exec_res,
                        "action_type": act_type,
                        "focus_date": ev_dates[0] if ev_dates else "",
                        "suggested_tab": sugg_tab,
                    },
                    error=str(updated.get("execution_error") or ""),
                )

            if name == "list_social_drafts":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                drafts = self._social.list_drafts(owner_id)
                pubs = self._social.list_publications(owner_id)
                accounts = self._social.list_accounts(owner_id)
                return self._envelope(
                    action=name,
                    intent="social.list_drafts",
                    tool="social_hub.list_drafts",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_query",
                    message=f"Found {len(drafts)} draft(s), {len(pubs)} publication(s), and {len(accounts)} connected account(s).",
                    evidence={"draft_count": len(drafts), "publication_count": len(pubs), "account_count": len(accounts)},
                    data={"drafts": drafts[:15], "publications": pubs[:15], "accounts": accounts},
                )

            if name == "create_social_draft":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                raw_plat = str(args.get("platform") or "linkedin").strip().lower()
                plat_aliases = {"twitter": "x", "x.com": "x", "ln": "linkedin", "ig": "instagram", "fb": "facebook", "yt": "youtube", "tg": "telegram", "wa": "whatsapp", "mail": "gmail"}
                platform = plat_aliases.get(raw_plat, raw_plat) or "linkedin"
                if platform not in {"linkedin", "facebook", "instagram", "youtube", "tiktok", "x", "telegram", "gmail", "whatsapp", "threads", "reddit"}:
                    platform = "linkedin"
                title = str(args.get("title") or "").strip()
                content = str(args.get("content") or "").strip()
                if not title or not content:
                    raise ValueError("Both draft title and content are required.")
                raw_tags = str(args.get("hashtags") or "").strip()
                hashtags = [t.strip().lstrip("#") for t in re.split(r"[,;\s]+", raw_tags) if t.strip()] if raw_tags else []
                draft = self._social.create_draft(
                    owner_id,
                    platform=platform,
                    title=title,
                    content=content,
                    hashtags=hashtags,
                )
                persisted = self._social.get_draft(owner_id, str(draft["id"])) or draft
                return self._envelope(
                    action=name,
                    intent="social.create_draft",
                    tool="social_hub.create_draft",
                    success=bool(persisted.get("id")),
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_record_readback",
                    message=f"Saved {platform} draft '{persisted['title']}' in Social Hub (id={persisted['id']}).",
                    evidence={"draft_id": persisted["id"], "platform": platform, "title": persisted["title"]},
                    data={"draft": persisted, "suggested_tab": "social"},
                )

            if name == "stage_social_publication":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                q = str(args.get("draft_id_or_title") or "latest").strip()
                drafts = self._social.list_drafts(owner_id)
                if not drafts:
                    return self._envelope(
                        action=name,
                        intent="social.stage_publication",
                        tool="social_hub.stage_publication",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="social_draft_lookup",
                        message="No drafts exist in Social Hub yet. Create a draft first.",
                        error="No Social Hub drafts found.",
                    )
                q_low = q.lower()
                draft = drafts[0] if q_low in {"", "latest", "last"} else next(
                    (d for d in drafts if str(d.get("id") or "").lower() == q_low or q_low in str(d.get("title") or "").lower()),
                    None,
                )
                if draft is None:
                    raise LookupError(f"Social draft matching '{q}' was not found.")
                target_plat = str(draft.get("platform") or "linkedin").lower()
                accounts = self._social.list_accounts(owner_id)
                matching_accts = [
                    a for a in accounts
                    if str(a.get("platform") or "").lower() == target_plat
                    and str(a.get("connection_status") or a.get("status") or "").lower() == "connected"
                ]
                if not matching_accts:
                    return self._envelope(
                        action=name,
                        intent="social.stage_publication",
                        tool="social_hub.stage_publication",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="social_connected_account_check",
                        message=f"Draft '{draft['title']}' is saved in Social Hub, but no connected '{target_plat}' account was found. Connect an account in Connected Accounts to stage or publish.",
                        evidence={"draft_id": draft["id"], "platform": target_plat},
                        data={"draft": draft, "suggested_tab": "accounts"},
                        error=f"No connected {target_plat} account.",
                    )
                sched_raw = str(args.get("schedule_at") or "").strip()
                sched_iso = self._parse_dt(owner_id, sched_raw).isoformat() if sched_raw else None
                tz = self._settings.get(owner_id, "timezone")
                pubs = self._social.stage_publication(
                    owner_id,
                    account_ids=[str(matching_accts[0]["id"])],
                    draft_id=str(draft["id"]),
                    title=str(draft["title"]),
                    content=str(draft["content"]),
                    scheduled_at=sched_iso,
                    timezone_name=tz,
                )
                pub = pubs[0] if pubs else {}
                return self._envelope(
                    action=name,
                    intent="social.stage_publication",
                    tool="social_hub.stage_publication",
                    success=bool(pub.get("id")),
                    status="AWAITING_APPROVAL" if pub.get("status") == "awaiting_approval" else "SUCCESS_VERIFIED",
                    verified=bool(pub.get("id") and pub.get("status") != "awaiting_approval"),
                    verification_method="social_publication_stage_commit",
                    message=f"Staged publication for '{draft['title']}' on {target_plat} (status={pub.get('status')}).",
                    evidence={"publication_id": pub.get("id"), "status": pub.get("status"), "platform": target_plat},
                    data={"publication": pub, "publications": pubs, "suggested_tab": "social"},
                    approval_required=(pub.get("status") == "awaiting_approval"),
                    permission_decision="pending_approval" if pub.get("status") == "awaiting_approval" else "allowed",
                )

            if name == "forward_knowledge_to_task":
                q = str(args.get("knowledge_query") or "").strip()
                if not q:
                    raise ValueError("knowledge_query is required.")
                items = self._knowledge.list_items(owner_id, query=q, limit=3)
                if not items:
                    raise LookupError(f"No Knowledge Library item matching '{q}' was found.")
                src = items[0]
                title = f"Follow up: {src['title']}"[:150]
                desc = str(src.get("summary") or src.get("content") or "")[:1000]
                prio = str(args.get("priority") or "normal").strip().lower()
                if prio not in {"low", "normal", "high"}:
                    prio = "normal"
                due_dt = self._parse_dt(owner_id, str(args.get("due_at") or "")) if args.get("due_at") else None
                payload = {
                    "title": title,
                    "description": desc,
                    "priority": prio,
                    "due_at": due_dt.isoformat() if due_dt else None,
                }
                allowed, reason = self._broker.can_auto_execute(owner_id, "task.create", payload, f"Create task: {title}")
                if allowed:
                    task = self._tasks.create_task(owner_id, title=title, description=desc, priority=prio, due_at=due_dt)
                    return self._envelope(
                        action=name,
                        intent="knowledge.to_task",
                        tool="workspace_tasks.create_task",
                        success=bool(task.get("id")),
                        status="SUCCESS_VERIFIED",
                        verified=bool(task.get("id")),
                        verification_method="sqlite_record_readback",
                        message=f"Forwarded knowledge '{src['title']}' into task '{task['title']}'.",
                        evidence={"knowledge_id": src["id"], "task_id": task["id"]},
                        data={"task": task, "source_knowledge": src, "suggested_tab": "tasks"},
                    )
                prop = self._planner.propose_task(owner_id, title=title, description=desc, priority=prio, due_at=due_dt, requested_by="gemini_agent")
                return self._envelope(
                    action=name,
                    intent="knowledge.to_task_proposal",
                    tool="planner.propose_task",
                    success=False,
                    status="AWAITING_APPROVAL",
                    verified=False,
                    verification_method="permission_broker_request",
                    message=f"Proposed task '{title}' from Knowledge item '{src['title']}'.",
                    evidence={"request_id": prop.get("id"), "knowledge_id": src["id"]},
                    data={"proposal": prop, "source_knowledge": src},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "list_communication_accounts":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                verify_live = bool(args.get("verify_live"))
                verifications: dict[str, dict[str, Any]] = {}
                if verify_live:
                    for v in self._social.verify_all_connections(owner_id):
                        verifications[str(v.get("account_id") or "")] = v
                accounts = self._social.list_accounts(owner_id)
                gmail_status = self._gmail.status() if self._gmail is not None else {"connected": False, "configured": False}
                summarized = []
                for acc in accounts:
                    caps = acc.get("capabilities") or []
                    operational = [c["name"] for c in caps if c.get("status") == "supported_operational"]
                    restricted = [
                        f"{c['name']} ({c['status']})"
                        for c in caps
                        if c.get("status") in {"requires_developer_approval", "requires_additional_permissions", "unavailable_via_api"}
                    ]
                    aid = str(acc.get("id") or "")
                    entry = {
                        "id": aid,
                        "platform": acc.get("platform"),
                        "display_name": acc.get("display_name"),
                        "account_identifier": acc.get("account_identifier"),
                        "connection_status": acc.get("connection_status"),
                        "connection_kind": acc.get("connection_kind") or "",
                        "auth_status": acc.get("auth_status"),
                        "auth_method": acc.get("auth_method"),
                        "granted_scopes": acc.get("granted_scopes") or [],
                        "last_synced_at": acc.get("last_synced_at"),
                        "last_error": acc.get("last_error") or "",
                        "operational_capabilities": operational,
                        "restricted_capabilities": restricted,
                        "api_limitations": acc.get("api_limitations") or [],
                    }
                    if aid in verifications:
                        entry["live_verification"] = verifications[aid]
                    summarized.append(entry)
                connected_count = sum(1 for a in summarized if a["connection_status"] == "connected")
                return self._envelope(
                    action=name,
                    intent="communications.list_accounts",
                    tool="social_hub.list_accounts",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="live_api_probe" if verify_live else "sqlite_query",
                    message=f"Found {len(summarized)} communication account(s) ({connected_count} connected).",
                    evidence={"total_accounts": len(summarized), "connected_accounts": connected_count, "verified_live": verify_live},
                    data={"accounts": summarized, "gmail_status": gmail_status, "suggested_tab": "accounts"},
                )

            if name == "sync_communication_inbox":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                plat_filter = self._normalize_social_platform(args.get("platform"))
                acct_filter = str(args.get("account_id") or "").strip()
                accounts = self._social.list_accounts(owner_id)
                targets = [
                    a for a in accounts
                    if (not acct_filter or str(a.get("id")) == acct_filter)
                    and (not plat_filter or str(a.get("platform")).lower() == plat_filter)
                ]
                if not targets:
                    return self._envelope(
                        action=name,
                        intent="communications.sync_inbox",
                        tool="social_hub.sync_account",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="social_account_lookup",
                        message=f"No matching account found{' for ' + plat_filter if plat_filter else ''}.",
                        error="Account not configured.",
                    )
                results: list[dict[str, Any]] = []
                total_fetched = 0
                total_new = 0
                warnings: list[str] = []
                for a in targets:
                    if a.get("connection_status") != "connected":
                        results.append({"account_id": a["id"], "platform": a["platform"], "status": "skipped", "reason": f"Status is {a.get('connection_status')}"})
                        continue
                    try:
                        sync_res = self._social.sync_account(owner_id, str(a["id"]))
                        results.append(sync_res)
                        total_fetched += int(sync_res.get("items_fetched") or 0)
                        total_new += int(sync_res.get("items_new") or 0)
                        for w in sync_res.get("warnings") or []:
                            warnings.append(f"{a['platform']}: {w}")
                    except Exception as exc:  # noqa: BLE001
                        results.append({"account_id": a["id"], "platform": a["platform"], "status": "failed", "error": str(exc)})
                        warnings.append(f"{a['platform']}: {exc}")
                return self._envelope(
                    action=name,
                    intent="communications.sync_inbox",
                    tool="social_hub.sync_account",
                    success=any(r.get("status") == "succeeded" for r in results),
                    status="SUCCESS_VERIFIED" if any(r.get("status") == "succeeded" for r in results) else "UNAVAILABLE",
                    verified=any(r.get("status") == "succeeded" for r in results),
                    verification_method="platform_api_sync",
                    message=f"Synced {sum(1 for r in results if r.get('status') == 'succeeded')} connected account(s): fetched {total_fetched} item(s), {total_new} new."
                    + (f" Notices: {'; '.join(warnings[:3])}" if warnings else ""),
                    evidence={"fetched": total_fetched, "new": total_new, "warnings": warnings},
                    data={"sync_results": results, "warnings": warnings, "suggested_tab": "inbox"},
                )

            if name == "list_unified_messages":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                plat_filter = self._normalize_social_platform(args.get("platform"))
                sync_first = bool(args.get("sync_first"))
                sync_warnings: list[str] = []
                if sync_first:
                    for acc in self._social.list_accounts(owner_id):
                        if acc.get("connection_status") == "connected" and (not plat_filter or acc.get("platform") == plat_filter):
                            try:
                                sr = self._social.sync_account(owner_id, str(acc["id"]))
                                for w in sr.get("warnings") or []:
                                    sync_warnings.append(f"{acc['platform']}: {w}")
                            except Exception as exc:  # noqa: BLE001
                                sync_warnings.append(f"{acc['platform']}: {exc}")

                limit = max(1, min(int(args.get("limit") or 20), 50))
                account_filter = str(args.get("account_id") or "").strip() or None
                conn_kind_filter = str(args.get("connection_kind") or "").strip().lower()
                if conn_kind_filter and not account_filter:
                    matched_kind_acct = next(
                        (a for a in self._social.list_accounts(owner_id) if str(a.get("connection_kind") or "").lower() == conn_kind_filter),
                        None,
                    )
                    if matched_kind_acct is not None:
                        account_filter = str(matched_kind_acct["id"])
                    else:
                        return self._envelope(
                            action=name,
                            intent="communications.list_inbox",
                            tool="social_hub.list_inbox",
                            success=False,
                            status="UNAVAILABLE",
                            verified=False,
                            verification_method="account_connection_kind_check",
                            message=f"No '{conn_kind_filter}' account is connected yet (bot-only accounts are kept strictly separate).",
                            error=f"Missing {conn_kind_filter} account.",
                            data={"messages": [], "suggested_tab": "accounts"},
                        )
                items = self._social.list_inbox(
                    owner_id,
                    platform=plat_filter or None,
                    account_id=account_filter,
                    item_type=str(args.get("item_type") or "").strip() or None,
                    unread=True if args.get("unread_only") else None,
                    unanswered=True if args.get("unanswered_only") else None,
                    priority=str(args.get("priority") or "").strip() or None,
                    requires_response=True if args.get("requires_response") else None,
                    search=str(args.get("search") or "").strip() or None,
                    date_from=str(args.get("date_from") or "").strip() or None,
                    limit=limit,
                )
                plat_note = ""
                if plat_filter and not items:
                    accts = [a for a in self._social.list_accounts(owner_id) if str(a.get("platform")).lower() == plat_filter]
                    if not accts:
                        plat_note = f"No {plat_filter} account is added or connected in MARDA yet."
                    else:
                        statuses = ", ".join(f"{a.get('display_name')}: {a.get('connection_status')}" for a in accts)
                        lims = "; ".join(str(x) for x in (accts[0].get("api_limitations") or [])[:2])
                        plat_note = f"{plat_filter} account(s): {statuses}." + (f" Limitations: {lims}" if lims else "")
                grouped: dict[str, int] = {}
                for it in items:
                    p = str(it.get("platform") or "other")
                    grouped[p] = grouped.get(p, 0) + 1
                all_accts = self._social.list_accounts(owner_id)
                acct_kind_by_id = {str(a.get("id")): str(a.get("connection_kind") or "") for a in all_accts}
                access_notices = self._social.get_platform_access_notices(owner_id, platform=plat_filter or None)
                return self._envelope(
                    action=name,
                    intent="communications.list_inbox",
                    tool="social_hub.list_inbox",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_fts_query",
                    message=(
                        f"Retrieved {len(items)} message(s)"
                        + (f" for '{plat_filter}'" if plat_filter else "")
                        + (f". {plat_note}" if plat_note else ".")
                    ),
                    evidence={"count": len(items), "by_platform": grouped, "warnings": sync_warnings, "platform_access_notices": access_notices},
                    data={
                        "messages": [
                            {
                                "id": it["id"],
                                "platform": it["platform"],
                                "account_id": it.get("account_id") or "",
                                "connection_kind": acct_kind_by_id.get(str(it.get("account_id") or ""), ""),
                                "item_type": it["item_type"],
                                "sender_name": it["sender_name"],
                                "sender_handle": it["sender_handle"],
                                "subject_or_post": it.get("related_post_excerpt") or "",
                                "body_preview": str(it.get("body") or "")[:360],
                                "received_at": it["received_at"],
                                "is_read": it["is_read"],
                                "is_answered": it["is_answered"],
                                "priority": it["priority"],
                                "requires_response": it["requires_response"],
                                "original_url": it.get("original_url") or "",
                            }
                            for it in items
                        ],
                        "by_platform": grouped,
                        "platform_note": plat_note,
                        "platform_access_notices": access_notices,
                        "warnings": sync_warnings,
                        "suggested_tab": "inbox",
                    },
                )

            if name == "read_message_detail":
                inbox_id = str(args.get("inbox_item_id") or "").strip()
                gmail_id = str(args.get("gmail_message_id") or "").strip()
                if inbox_id and self._social is not None:
                    detail = self._social.get_inbox_item(owner_id, inbox_id)
                    if detail is None:
                        raise LookupError(f"Inbox item '{inbox_id}' was not found.")
                    return self._envelope(
                        action=name,
                        intent="communications.read_message",
                        tool="social_hub.get_inbox_item",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_record_readback",
                        message=f"Loaded {detail['platform']} message from {detail.get('sender_name') or 'sender'}.",
                        evidence={"inbox_item_id": detail["id"], "platform": detail["platform"]},
                        data={"message": detail, "suggested_tab": "inbox"},
                    )
                if gmail_id and self._gmail is not None:
                    g_detail = self._gmail.get_message(gmail_id)
                    return self._envelope(
                        action=name,
                        intent="communications.read_email",
                        tool="gmail.get_message",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="gmail_api_get_message",
                        message=f"Loaded Gmail message '{g_detail.get('subject')}' from {g_detail.get('from')}.",
                        evidence={"gmail_message_id": gmail_id, "thread_id": g_detail.get("thread_id")},
                        data={"email": g_detail, "suggested_tab": "inbox"},
                    )
                raise ValueError("Provide inbox_item_id or gmail_message_id.")

            if name == "search_gmail_live":
                if self._gmail is None:
                    raise RuntimeError("Gmail service is unavailable.")
                st = self._gmail.status()
                if not st.get("connected"):
                    return self._envelope(
                        action=name,
                        intent="communications.gmail_search",
                        tool="gmail.list_messages",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="gmail_status_check",
                        message="Gmail is not connected. Authorize Gmail in Social Hub -> Connected Accounts first.",
                        data={"suggested_tab": "accounts"},
                        error="Gmail disconnected.",
                    )
                q = str(args.get("query") or "").strip()
                unread_only = bool(args.get("unread_only"))
                limit = max(1, min(int(args.get("limit") or 15), 30))
                sync_to_inbox = args.get("sync_to_inbox", True) is not False
                emails = self._gmail.list_messages(limit=limit, query=q, unread_only=unread_only)
                inbox_map: dict[str, str] = {}
                if sync_to_inbox and self._social is not None and emails:
                    gm_acc = next((a for a in self._social.list_accounts(owner_id) if a.get("platform") == "gmail"), None)
                    if gm_acc is not None:
                        with self._db.connect() as conn:
                            conn.execute("BEGIN IMMEDIATE")
                            for em in emails:
                                detail = self._gmail.get_message(em["id"])
                                created = self._social._upsert_inbox_item(
                                    conn,
                                    owner_id,
                                    str(gm_acc["id"]),
                                    "gmail",
                                    {
                                        "item_type": "email",
                                        "conversation_type": "email_thread",
                                        "external_id": em["id"],
                                        "external_thread_id": f"gmail:{detail.get('thread_id') or em['id']}",
                                        "related_post_excerpt": detail.get("subject") or em.get("subject") or "",
                                        "sender_external_id": em.get("from", ""),
                                        "sender_name": em.get("from", "Gmail Sender"),
                                        "sender_handle": self._social._extract_email(em.get("from", "")),
                                        "body": f"{detail.get('subject', '')}\n\n{detail.get('body', em.get('snippet', ''))}".strip(),
                                        "received_at": detail.get("internal_date_iso") or em.get("internal_date_iso") or "",
                                        "original_url": detail.get("original_url") or em.get("original_url") or "",
                                        "is_read": detail.get("is_read", em.get("is_read", False)),
                                        "extra_metadata": {
                                            "thread_id": detail.get("thread_id") or em.get("thread_id") or "",
                                            "rfc_message_id": detail.get("rfc_message_id") or "",
                                            "subject": detail.get("subject") or em.get("subject") or "",
                                            "to": detail.get("to") or em.get("to") or "",
                                            "html_body": detail.get("html_body") or "",
                                            "links": detail.get("links") or [],
                                        },
                                    },
                                )
                                row = conn.execute(
                                    "SELECT id FROM social_inbox_items WHERE account_id = ? AND external_id = ?",
                                    (gm_acc["id"], em["id"]),
                                ).fetchone()
                                if row is not None:
                                    inbox_map[em["id"]] = str(row["id"])
                            conn.commit()
                for em in emails:
                    if em["id"] in inbox_map:
                        em["inbox_item_id"] = inbox_map[em["id"]]
                return self._envelope(
                    action=name,
                    intent="communications.gmail_search",
                    tool="gmail.list_messages",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="gmail_api_live_query",
                    message=f"Found {len(emails)} live Gmail message(s)" + (f" matching '{q}'." if q else "."),
                    evidence={"count": len(emails), "account": st.get("email"), "query": q, "unread_only": unread_only},
                    data={"emails": emails, "account": st.get("email"), "suggested_tab": "inbox"},
                )

            if name == "draft_message_reply":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                item_id = str(args.get("inbox_item_id") or "").strip()
                if not item_id:
                    raise ValueError("inbox_item_id is required.")
                style = str(args.get("style") or "professional").strip().lower()
                reply_mode = str(args.get("reply_mode") or "public").strip().lower()
                custom_text = args.get("custom_text")
                draft = self._social.create_response_draft(
                    owner_id,
                    item_id,
                    style=style,
                    reply_mode=reply_mode,
                    custom_text=str(custom_text) if custom_text is not None and str(custom_text).strip() else None,
                )
                return self._envelope(
                    action=name,
                    intent="communications.draft_reply",
                    tool="social_hub.create_response_draft",
                    success=bool(draft.get("id")),
                    status="AWAITING_APPROVAL",
                    verified=True,
                    verification_method="sqlite_record_readback",
                    message=f"Prepared {draft['platform']} reply draft (id={draft['id']}). Review and approve before sending.",
                    evidence={"response_id": draft["id"], "inbox_item_id": item_id, "platform": draft["platform"]},
                    data={"response_draft": draft, "sent": False, "suggested_tab": "inbox"},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "update_or_regenerate_reply_draft":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                resp_id = str(args.get("response_id") or "").strip()
                if not resp_id:
                    raise ValueError("response_id is required.")
                edited = str(args.get("edited_content") or "").strip()
                action_kind = str(args.get("action") or "").strip().lower()
                style = str(args.get("style") or "").strip().lower() or None
                updated = None
                if edited:
                    updated = self._social.update_response_draft(owner_id, resp_id, edited_content=edited, style=style)
                elif action_kind:
                    updated = self._social.transform_response_draft(owner_id, resp_id, action=action_kind, style=style)
                elif style:
                    updated = self._social.transform_response_draft(owner_id, resp_id, action="regenerate", style=style)
                else:
                    raise ValueError("Provide edited_content, action, or style.")
                if updated is None:
                    raise LookupError(f"Response draft '{resp_id}' was not found.")
                return self._envelope(
                    action=name,
                    intent="communications.update_reply_draft",
                    tool="social_hub.update_response_draft",
                    success=True,
                    status="AWAITING_APPROVAL",
                    verified=True,
                    verification_method="sqlite_record_readback",
                    message=f"Updated reply draft '{resp_id}' ({updated.get('style')}). Ready for your approval before sending.",
                    evidence={"response_id": resp_id, "status": updated.get("status"), "style": updated.get("style")},
                    data={"response_draft": updated, "sent": False, "suggested_tab": "inbox"},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "request_reply_approval":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                resp_id = str(args.get("response_id") or "").strip()
                if not resp_id:
                    raise ValueError("response_id is required.")
                res = self._social.request_response_approval(owner_id, resp_id)
                if res is None:
                    raise LookupError(f"Response draft '{resp_id}' was not found.")
                return self._envelope(
                    action=name,
                    intent="communications.request_reply_approval",
                    tool="social_hub.request_response_approval",
                    success=True,
                    status="AWAITING_APPROVAL",
                    verified=True,
                    verification_method="permission_broker_request",
                    message=f"Submitted reply draft '{resp_id}' for owner approval.",
                    evidence={"response_id": resp_id, "approval_id": res.get("approval_id")},
                    data={"response_draft": res, "suggested_tab": "inbox"},
                    approval_required=True,
                    permission_decision="pending_approval",
                )

            if name == "send_approved_reply":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                resp_id = str(args.get("response_id") or "").strip()
                if not resp_id:
                    raise ValueError("response_id is required.")
                confirmed = bool(args.get("user_confirmed"))
                if not confirmed:
                    draft = self._social.get_response_draft(owner_id, resp_id)
                    return self._envelope(
                        action=name,
                        intent="communications.send_reply",
                        tool="social_hub.send_approved_response",
                        success=False,
                        status="AWAITING_APPROVAL",
                        verified=False,
                        verification_method="owner_confirmation_gate",
                        message="Reply was NOT sent because explicit owner confirmation is required first.",
                        evidence={"response_id": resp_id},
                        data={"response_draft": draft, "sent": False},
                        approval_required=True,
                        permission_decision="pending_approval",
                    )
                sent = self._social.send_approved_response(owner_id, resp_id, approve_now=True)
                if sent is None:
                    raise LookupError(f"Response draft '{resp_id}' was not found.")
                return self._envelope(
                    action=name,
                    intent="communications.send_reply",
                    tool="social_hub.send_approved_response",
                    success=sent.get("status") == "sent",
                    status="SUCCESS_VERIFIED" if sent.get("status") == "sent" else "FAILED",
                    verified=sent.get("status") == "sent" and bool(sent.get("external_reply_id")),
                    verification_method="platform_api_delivery_id",
                    message=f"Reply sent via {sent.get('platform')} and verified (delivery id={sent.get('external_reply_id')}).",
                    evidence={"response_id": resp_id, "platform": sent.get("platform"), "external_reply_id": sent.get("external_reply_id")},
                    data={"response_draft": sent, "suggested_tab": "inbox"},
                )

            if name == "propose_or_send_email":
                if self._gmail is None:
                    raise RuntimeError("Gmail service is unavailable.")
                act = str(args.get("action") or "propose").strip().lower()
                if act == "propose":
                    req = self._gmail.create_send_request(
                        owner_id,
                        str(args.get("recipient") or "").strip(),
                        str(args.get("subject") or "").strip(),
                        str(args.get("body") or "").strip(),
                    )
                    return self._envelope(
                        action=name,
                        intent="communications.propose_email",
                        tool="gmail.create_send_request",
                        success=True,
                        status="AWAITING_APPROVAL",
                        verified=True,
                        verification_method="gmail_approval_staging",
                        message=f"Prepared email draft to {req['recipient']} (approval_id={req['id']}). Say approve/send to deliver it.",
                        evidence={"approval_id": req["id"], "recipient": req["recipient"], "subject": req["subject"]},
                        data={"send_request": req, "sent": False, "suggested_tab": "automation"},
                        approval_required=True,
                        permission_decision="pending_approval",
                    )
                if act == "send":
                    app_id = str(args.get("approval_id") or "").strip()
                    if not app_id:
                        raise ValueError("approval_id is required when action='send'.")
                    if not bool(args.get("user_confirmed")):
                        return self._envelope(
                            action=name,
                            intent="communications.send_email",
                            tool="gmail.send_approved_request",
                            success=False,
                            status="AWAITING_APPROVAL",
                            verified=False,
                            verification_method="owner_confirmation_gate",
                            message="Email was NOT sent without explicit owner confirmation.",
                            evidence={"approval_id": app_id},
                            approval_required=True,
                            permission_decision="pending_approval",
                        )
                    self._gmail.decide_send_request(owner_id, app_id, "approve")
                    sent = self._gmail.send_approved_request(owner_id, app_id)
                    if sent is None:
                        raise LookupError(f"Gmail send request '{app_id}' was not found.")
                    return self._envelope(
                        action=name,
                        intent="communications.send_email",
                        tool="gmail.send_approved_request",
                        success=sent.get("state") == "sent",
                        status="SUCCESS_VERIFIED" if sent.get("state") == "sent" else "FAILED",
                        verified=bool(sent.get("verified_sent")),
                        verification_method="gmail_api_message_id",
                        message=f"Email sent to {sent.get('recipient')} (Gmail message_id={sent.get('message_id')}).",
                        evidence={"approval_id": app_id, "message_id": sent.get("message_id"), "thread_id": sent.get("thread_id")},
                        data={"send_request": sent, "suggested_tab": "inbox"},
                    )
                raise ValueError("propose_or_send_email action must be 'propose' or 'send'.")

            if name == "get_channel_activity":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                plat_filter = self._normalize_social_platform(args.get("platform"))
                acct_filter = str(args.get("account_id") or "").strip() or None
                sync_first = bool(args.get("sync_first"))
                activity = self._social.get_channel_activity(
                    owner_id,
                    platform=plat_filter or None,
                    account_id=acct_filter,
                    sync_first=sync_first,
                )
                return self._envelope(
                    action=name,
                    intent="communications.channel_activity",
                    tool="social_hub.get_channel_activity",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="social_channel_activity_query",
                    message=(
                        f"Loaded channel activity for {activity['channel_count']} account(s)"
                        + (f" on {plat_filter}" if plat_filter else "")
                        + "."
                    ),
                    evidence={
                        "channel_count": activity["channel_count"],
                        "warnings": activity["sync_warnings"],
                    },
                    data={**activity, "suggested_tab": "social"},
                )

            if name == "telegram_personal_chats":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                st = self._social.get_telegram_personal_state(owner_id)
                if not st.get("authorized"):
                    return self._envelope(
                        action=name,
                        intent="communications.telegram_personal_chats",
                        tool="telegram_personal.list_chats",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="tdlib_auth_state_check",
                        message="Telegram Personal Account (TDLib) is not authenticated yet. Connect it in Social Hub -> Connected Accounts -> Telegram Personal Account (bot accounts do not replace personal chats).",
                        error="Telegram Personal Account is not authenticated.",
                        data={"auth_state": st.get("auth_state"), "suggested_tab": "accounts"},
                    )
                chats = self._social.list_telegram_personal_chats(
                    owner_id,
                    chat_type=str(args.get("chat_type") or "").strip() or None,
                    unread_only=bool(args.get("unread_only")),
                    search=str(args.get("search") or "").strip(),
                    limit=max(1, min(int(args.get("limit") or 30), 100)),
                )
                return self._envelope(
                    action=name,
                    intent="communications.telegram_personal_chats",
                    tool="telegram_personal.list_chats",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="tdlib_getChats",
                    message=f"Loaded {len(chats)} chat(s) from Telegram Personal Account ({st.get('user', {}).get('display_name') or 'Authorized'}).",
                    evidence={"count": len(chats), "unread_chats": sum(1 for c in chats if (c.get("unread_count") or 0) > 0)},
                    data={"chats": chats, "user": st.get("user"), "suggested_tab": "inbox"},
                )

            if name == "telegram_personal_history":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                target = str(args.get("chat_id_or_title") or "").strip()
                if not target:
                    raise ValueError("chat_id_or_title is required.")
                st = self._social.get_telegram_personal_state(owner_id)
                if not st.get("authorized"):
                    return self._envelope(
                        action=name,
                        intent="communications.telegram_personal_history",
                        tool="telegram_personal.get_chat_history",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="tdlib_auth_state_check",
                        message="Telegram Personal Account (TDLib) is not authenticated yet. Authorize it in Social Hub -> Connected Accounts.",
                        error="Telegram Personal Account is not authenticated.",
                        data={"suggested_tab": "accounts"},
                    )
                hist = self._social.get_telegram_personal_history(
                    owner_id,
                    target,
                    limit=max(1, min(int(args.get("limit") or 25), 100)),
                )
                return self._envelope(
                    action=name,
                    intent="communications.telegram_personal_history",
                    tool="telegram_personal.get_chat_history",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="tdlib_getChatHistory",
                    message=f"Retrieved {len(hist.get('messages') or [])} message(s) from '{hist.get('title')}' ({hist.get('chat_type')}).",
                    evidence={"chat_id": hist.get("chat_id"), "count": len(hist.get("messages") or [])},
                    data={**hist, "suggested_tab": "inbox"},
                )

            if name == "telegram_personal_search":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                st = self._social.get_telegram_personal_state(owner_id)
                if not st.get("authorized"):
                    return self._envelope(
                        action=name,
                        intent="communications.telegram_personal_search",
                        tool="telegram_personal.search_messages",
                        success=False,
                        status="UNAVAILABLE",
                        verified=False,
                        verification_method="tdlib_auth_state_check",
                        message="Telegram Personal Account (TDLib) is not authenticated yet.",
                        error="Telegram Personal Account is not authenticated.",
                        data={"suggested_tab": "accounts"},
                    )
                q = str(args.get("query") or "").strip()
                contact = str(args.get("contact_or_chat") or "").strip()
                found = self._social.search_telegram_personal_messages(
                    owner_id,
                    query=q,
                    contact_or_chat=contact,
                    limit=max(1, min(int(args.get("limit") or 25), 50)),
                )
                return self._envelope(
                    action=name,
                    intent="communications.telegram_personal_search",
                    tool="telegram_personal.search_messages",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="tdlib_searchMessages",
                    message=f"Found {len(found)} matching Telegram Personal message(s).",
                    evidence={"count": len(found), "query": q, "contact_or_chat": contact},
                    data={"messages": found, "suggested_tab": "inbox"},
                )

            if name == "telegram_personal_manage_message":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                act = str(args.get("action") or "").strip().lower()
                cid = str(args.get("chat_id") or "").strip()
                mid = str(args.get("message_id") or "").strip()
                confirmed = bool(args.get("user_confirmed"))
                if not confirmed:
                    return self._envelope(
                        action=name,
                        intent=f"communications.telegram_personal_{act}",
                        tool="telegram_personal.manage_message",
                        success=False,
                        status="AWAITING_APPROVAL",
                        verified=False,
                        verification_method="owner_confirmation_gate",
                        message=f"Telegram message {act} requires explicit owner confirmation (`user_confirmed=true`).",
                        evidence={"action": act, "chat_id": cid, "message_id": mid},
                        approval_required=True,
                        permission_decision="pending_approval",
                    )
                if act == "edit":
                    res = self._social.edit_telegram_personal_message(
                        owner_id,
                        chat_id=cid,
                        message_id=mid,
                        text=str(args.get("new_text") or "").strip(),
                        user_confirmed=True,
                    )
                    return self._envelope(
                        action=name,
                        intent="communications.telegram_personal_edit",
                        tool="telegram_personal.edit_message",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="tdlib_editMessageText",
                        message=f"Edited Telegram message {mid} in chat {cid}.",
                        evidence={"chat_id": cid, "message_id": mid},
                        data=res,
                    )
                if act == "delete":
                    res = self._social.delete_telegram_personal_messages(
                        owner_id,
                        chat_id=cid,
                        message_ids=[mid],
                        revoke=True,
                        user_confirmed=True,
                    )
                    return self._envelope(
                        action=name,
                        intent="communications.telegram_personal_delete",
                        tool="telegram_personal.delete_messages",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="tdlib_deleteMessages",
                        message=f"Deleted Telegram message {mid} in chat {cid}.",
                        evidence={"chat_id": cid, "message_id": mid},
                        data=res,
                    )
                raise ValueError("telegram_personal_manage_message action must be 'edit' or 'delete'.")

            if name == "manage_social_content":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                act = str(args.get("action") or "").strip().lower()
                draft_id = str(args.get("draft_id") or "").strip()
                pub_id = str(args.get("publication_id") or "").strip()
                if act == "edit_draft":
                    if not draft_id:
                        raise ValueError("draft_id is required for edit_draft.")
                    updates: dict[str, Any] = {}
                    if args.get("title"):
                        updates["title"] = str(args["title"]).strip()
                    if args.get("content"):
                        updates["content"] = str(args["content"]).strip()
                    updated = self._social.update_draft(owner_id, draft_id, updates)
                    if updated is None:
                        raise LookupError(f"Draft '{draft_id}' not found.")
                    return self._envelope(
                        action=name,
                        intent="social.edit_draft",
                        tool="social_hub.update_draft",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_record_readback",
                        message=f"Updated draft '{updated['title']}' ({updated['platform']}).",
                        evidence={"draft_id": draft_id},
                        data={"draft": updated, "suggested_tab": "social"},
                    )
                if act == "preview_draft":
                    if not draft_id:
                        raise ValueError("draft_id is required for preview_draft.")
                    raw_targets = str(args.get("target_platforms") or "").strip()
                    targets = [self._normalize_social_platform(t) for t in raw_targets.split(",") if t.strip()] if raw_targets else None
                    preview = self._social.preview_draft(owner_id, draft_id, platforms=targets)
                    if preview is None:
                        raise LookupError(f"Draft '{draft_id}' not found.")
                    return self._envelope(
                        action=name,
                        intent="social.preview_draft",
                        tool="social_hub.preview_draft",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="platform_rules_validation",
                        message=f"Preview generated for draft '{draft_id}'.",
                        evidence={"draft_id": draft_id},
                        data={"preview": preview, "suggested_tab": "social"},
                    )
                if act == "adapt_draft":
                    if not draft_id:
                        raise ValueError("draft_id is required for adapt_draft.")
                    raw_targets = str(args.get("target_platforms") or "").strip()
                    targets = [self._normalize_social_platform(t) for t in raw_targets.split(",") if t.strip()]
                    if not targets:
                        raise ValueError("target_platforms is required for adapt_draft.")
                    adapted = self._social.adapt_draft_for_platforms(owner_id, draft_id, targets)
                    return self._envelope(
                        action=name,
                        intent="social.adapt_draft",
                        tool="social_hub.adapt_draft_for_platforms",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="platform_adaptation",
                        message=f"Adapted draft '{draft_id}' for {', '.join(targets)}.",
                        evidence={"draft_id": draft_id, "platforms": targets},
                        data={"adapted": adapted, "suggested_tab": "social"},
                    )
                if act == "list_publications":
                    pubs = self._social.list_publications(owner_id)
                    return self._envelope(
                        action=name,
                        intent="social.list_publications",
                        tool="social_hub.list_publications",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_query",
                        message=f"Found {len(pubs)} publication record(s).",
                        evidence={"count": len(pubs)},
                        data={"publications": pubs[:20], "suggested_tab": "social"},
                    )
                if act == "approve_and_publish":
                    if not pub_id:
                        raise ValueError("publication_id is required for approve_and_publish.")
                    if not bool(args.get("user_confirmed")):
                        pub = self._social.get_publication(owner_id, pub_id)
                        return self._envelope(
                            action=name,
                            intent="social.publish",
                            tool="social_hub.execute_publication",
                            success=False,
                            status="AWAITING_APPROVAL",
                            verified=False,
                            verification_method="owner_confirmation_gate",
                            message="Publication was NOT published because explicit owner confirmation is required.",
                            evidence={"publication_id": pub_id},
                            data={"publication": pub, "published": False},
                            approval_required=True,
                            permission_decision="pending_approval",
                        )
                    self._social.decide_publication(owner_id, pub_id, decision="approve")
                    pub_res = self._social.execute_publication(owner_id, pub_id)
                    if pub_res is None:
                        raise LookupError(f"Publication '{pub_id}' not found.")
                    ok_pub = pub_res.get("status") == "published"
                    return self._envelope(
                        action=name,
                        intent="social.publish",
                        tool="social_hub.execute_publication",
                        success=ok_pub,
                        status="SUCCESS_VERIFIED" if ok_pub else "FAILED",
                        verified=ok_pub and bool(pub_res.get("external_post_id")),
                        verification_method="platform_api_post_id",
                        message=(
                            f"Published to {pub_res.get('platform')} (post_id={pub_res.get('external_post_id')})."
                            if ok_pub
                            else f"Publication did not publish: {pub_res.get('last_error') or pub_res.get('status')}"
                        ),
                        evidence={"publication_id": pub_id, "external_post_id": pub_res.get("external_post_id"), "external_url": pub_res.get("external_url")},
                        data={"publication": pub_res, "suggested_tab": "social"},
                        error="" if ok_pub else str(pub_res.get("last_error") or "Publish failed."),
                    )
                raise ValueError(f"Unsupported manage_social_content action '{act}'.")

            if name == "get_system_metrics":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                metrics = self._notch.get_system_metrics()
                bat = f"{metrics['battery_pct']}%" if metrics.get("battery_pct") is not None else "AC"
                return self._envelope(
                    action=name,
                    intent="system.metrics",
                    tool="command_notch.get_system_metrics",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="windows_ctypes_telemetry",
                    message=(
                        f"CPU {metrics['cpu_pct']}% ({metrics['logical_processors']} cores), "
                        f"Memory {metrics['memory_load_pct']}% ({metrics['memory_used_gb']}/{metrics['memory_total_gb']} GB), "
                        f"Disk {metrics['disk_used_pct']}% used ({metrics['disk_free_gb']} GB free), "
                        f"Net {metrics['network_rx_kbps']} KB/s down / {metrics['network_tx_kbps']} KB/s up, "
                        f"Battery {bat}."
                    ),
                    evidence={"cpu_pct": metrics["cpu_pct"], "memory_load_pct": metrics["memory_load_pct"], "disk_used_pct": metrics["disk_used_pct"]},
                    data=metrics,
                )

            if name == "get_weather":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                city = str(args.get("city") or "").strip() or None
                unit = str(args.get("unit") or "").strip().upper() or None
                weather = self._notch.get_weather(owner_id, city=city, unit=unit)
                if not weather.get("ok"):
                    return self._envelope(
                        action=name,
                        intent="weather.lookup",
                        tool="command_notch.get_weather",
                        success=False,
                        status="FAILED",
                        verified=False,
                        verification_method="open_meteo_api",
                        message=weather.get("error") or "Weather lookup failed.",
                        evidence={"city": weather.get("city")},
                        data=weather,
                        error=weather.get("error") or "Weather unavailable.",
                    )
                cur = weather["current"]
                return self._envelope(
                    action=name,
                    intent="weather.lookup",
                    tool="command_notch.get_weather",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="open_meteo_api",
                    message=(
                        f"{weather['city']}: {cur['temp']}°{weather['unit']} ({cur['condition']}), "
                        f"Feels like {cur['feels_like']}°, Humidity {cur['humidity']}%, "
                        f"Wind {cur['wind_kmh']} km/h, High {cur['high']}° / Low {cur['low']}°."
                    ),
                    evidence={"city": weather["city"], "temp": cur["temp"], "unit": weather["unit"]},
                    data=weather,
                )

            if name == "control_media_playback":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                act = str(args.get("action") or "").strip().lower()
                res = self._notch.control_media(act)
                ok = bool(res.get("ok"))
                return self._envelope(
                    action=name,
                    intent="desktop.media_control",
                    tool="command_notch.control_media",
                    success=ok,
                    status="SUCCESS_VERIFIED" if ok else "FAILED",
                    verified=ok,
                    verification_method="windows_media_vk_dispatch",
                    message=f"Media command '{act}' sent." if ok else f"Media command '{act}' failed.",
                    evidence={"action": act, "sent": bool(res.get("sent"))},
                    data=res,
                    error="" if ok else str(res.get("error") or "Media dispatch failed."),
                )

            if name == "set_keep_awake":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                enabled = bool(args.get("enabled"))
                res = self._notch.set_keep_awake(enabled)
                return self._envelope(
                    action=name,
                    intent="desktop.keep_awake",
                    tool="command_notch.set_keep_awake",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="windows_execution_state",
                    message="Keep-Awake enabled — your screen and PC will stay awake." if enabled else "Keep-Awake disabled — normal sleep settings restored.",
                    evidence={"keep_awake_active": res["keep_awake_active"], "os_applied": res["os_applied"]},
                    data=res,
                )

            if name == "manage_clipboard_and_focus":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                from backend.services.personal.command_notch import clean_url

                act = str(args.get("action") or "").strip().lower()
                if act == "list_clipboard":
                    items = self._notch.list_clipboard(owner_id, search=str(args.get("query") or ""), poll=True, limit=20)
                    return self._envelope(
                        action=name,
                        intent="utility.clipboard",
                        tool="command_notch.list_clipboard",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_clipboard_query",
                        message=f"Found {len(items)} clipboard history item(s).",
                        evidence={"count": len(items)},
                        data={"items": items},
                    )
                if act == "clean_link":
                    res = clean_url(str(args.get("url") or ""))
                    return self._envelope(
                        action=name,
                        intent="utility.clean_link",
                        tool="command_notch.clean_url",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="url_param_filter",
                        message=f"Cleaned URL (removed {len(res['removed_params'])} tracking param(s)): {res['cleaned_url']}",
                        evidence={"removed_count": len(res["removed_params"])},
                        data=res,
                    )
                if act == "ai_pulse":
                    pulse = self._notch.get_ai_consistency_pulse(owner_id, project_window=str(args.get("period") or "today"))
                    t = pulse["today"]
                    return self._envelope(
                        action=name,
                        intent="utility.ai_pulse",
                        tool="command_notch.get_ai_consistency_pulse",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_pulse_aggregation",
                        message=f"Today: {t['tokens']} tokens, {t['messages']} messages, {t['tool_calls']} tool calls, {t['sessions']} sessions, {t['streak_days']}d streak ({pulse['active_days']}/{pulse['total_days']} active days).",
                        evidence={"tokens": t["tokens"], "streak_days": t["streak_days"], "active_days": pulse["active_days"]},
                        data=pulse,
                    )
                if act == "analytics":
                    an = self._notch.get_workspace_analytics(owner_id, period=str(args.get("period") or "today"))
                    summary_parts = [f"{k['label']}: {k['value']}{k['unit']}" for k in an["kpis"]]
                    return self._envelope(
                        action=name,
                        intent="utility.analytics",
                        tool="command_notch.get_workspace_analytics",
                        success=True,
                        status="SUCCESS_VERIFIED",
                        verified=True,
                        verification_method="sqlite_analytics_aggregation",
                        message=f"Workspace analytics ({an['period']}): " + ", ".join(summary_parts) + ".",
                        evidence={"period": an["period"], "date_from": an["date_from"], "date_to": an["date_to"]},
                        data=an,
                    )
                raise ValueError("manage_clipboard_and_focus action must be list_clipboard|clean_link|ai_pulse|analytics.")

            if name == "get_now_playing_and_lyrics":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                inc_lyrics = bool(args.get("include_lyrics", True))
                np = self._notch.get_now_playing(include_lyrics=inc_lyrics)
                if not np.get("active"):
                    msg = "No active Windows media playback session right now."
                else:
                    lyr = np.get("lyrics") or {}
                    lyr_note = " (synced lyrics loaded)" if lyr.get("synced") else (" (plain lyrics loaded)" if lyr.get("found") else "")
                    msg = f"Now {np.get('status')}: {np.get('title')} — {np.get('artist')}{lyr_note}."
                return self._envelope(
                    action=name,
                    intent="media.now_playing",
                    tool="command_notch.get_now_playing",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="windows_smtc_probe",
                    message=msg,
                    evidence={"active": bool(np.get("active")), "status": np.get("status")},
                    data=np,
                )

            if name == "get_screen_time_and_recent_files":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                mode = str(args.get("mode") or "both").strip().lower()
                period = str(args.get("period") or "today").strip().lower()
                out: dict[str, Any] = {}
                parts: list[str] = []
                if mode in {"both", "screen_time"}:
                    st = self._notch.get_screen_time(owner_id, period=period)
                    out["screen_time"] = st
                    parts.append(f"Screen time ({st['period']}): {st['total_formatted']} across {len(st['apps'])} app(s)")
                if mode in {"both", "files"}:
                    fl = self._notch.get_opened_and_recent_files(owner_id, limit=15)
                    out["files"] = fl
                    parts.append(f"{len(fl['open_windows'])} open window(s), {len(fl['recent_files'])} recent file(s)")
                return self._envelope(
                    action=name,
                    intent="desktop.screen_time_files",
                    tool="command_notch.screen_time_and_files",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_and_win32_scan",
                    message="; ".join(parts) + "." if parts else "Checked screen time and files.",
                    evidence={"mode": mode, "period": period},
                    data=out,
                )

            if name == "get_founder_dashboard":
                if self._notch is None:
                    raise RuntimeError("Command Notch service is unavailable.")
                period = str(args.get("period") or "30d").strip().lower()
                ai_src = str(args.get("ai_source") or "combined").strip().lower()
                rev = self._notch.get_founder_revenue(owner_id, period=period)
                web = self._notch.get_founder_web_analytics(owner_id, period=period)
                pulse = self._notch.get_ai_consistency_pulse(owner_id, project_window="7d" if period != "today" else "today", source=ai_src)
                rev_txt = f"Revenue ({period}): {rev['currency']} {rev['period_amount']:.2f} ({rev['sales_count']} sales)" if rev.get("configured") else "Revenue: not connected"
                web_txt = f"Visitors: {web['visitors']}, Pageviews: {web['pageviews']}" if web.get("configured") else "Web analytics: not connected"
                t = pulse["today"]
                ai_txt = f"AI ({pulse['source']}): {t['tokens']} tokens today, {t['streak_days']}d streak"
                return self._envelope(
                    action=name,
                    intent="founder.dashboard",
                    tool="command_notch.founder_dashboard",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="founder_live_aggregation",
                    message=f"{rev_txt} | {web_txt} | {ai_txt}.",
                    evidence={"revenue_configured": rev.get("configured"), "web_configured": web.get("configured"), "claude_code_available": pulse.get("claude_code_available")},
                    data={"revenue": rev, "web_analytics": web, "ai_pulse": pulse},
                )

            if name == "list_companies_and_desk_summary":
                if self._company_desk is None:
                    raise RuntimeError("Company Desk service is unavailable.")
                comps = self._company_desk.list_companies(owner_id)
                lines = [
                    f"{c['name']} ({c['open_count']} open, {c['urgent_count']} urgent, {c['review_count']} reviews"
                    + (f" avg {c['avg_rating']}★" if c.get("avg_rating") is not None else "")
                    + f", {c['linked_accounts_count']} linked channels)"
                    for c in comps
                ]
                return self._envelope(
                    action=name,
                    intent="company_desk.companies",
                    tool="company_desk.list_companies",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_company_desk_query",
                    message=f"{len(comps)} company(ies): " + ("; ".join(lines) if lines else "None configured yet."),
                    evidence={"count": len(comps)},
                    data={"companies": comps},
                )

            if name == "list_company_inquiries_and_reviews":
                if self._company_desk is None:
                    raise RuntimeError("Company Desk service is unavailable.")
                needle = str(args.get("company_name_or_id") or "").strip().lower()
                company_id = None
                if needle:
                    comps = self._company_desk.list_companies(owner_id)
                    match = next((c for c in comps if c["id"] == args.get("company_name_or_id") or needle in c["name"].lower()), None)
                    if match:
                        company_id = match["id"]
                items = self._company_desk.list_conversations(
                    owner_id,
                    company_id=company_id,
                    status=str(args.get("status") or "").strip() or None,
                    channel=str(args.get("channel") or "").strip() or None,
                    priority=str(args.get("priority") or "").strip() or None,
                    limit=int(args.get("limit") or 20),
                )
                return self._envelope(
                    action=name,
                    intent="company_desk.conversations",
                    tool="company_desk.list_conversations",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="sqlite_company_desk_query",
                    message=f"Found {len(items)} customer conversation(s)/review(s).",
                    evidence={"count": len(items), "company_id": company_id},
                    data={"conversations": items},
                )

            if name == "generate_explainer_video":
                if self._video_studio is None:
                    raise RuntimeError("Video Studio service is unavailable.")
                topic_val = str(args.get("topic") or "").strip()
                if not topic_val:
                    raise ValueError("topic is required.")
                comp_id = ""
                comp_needle = str(args.get("company_name_or_id") or "").strip().lower()
                if comp_needle and self._company_desk is not None:
                    for c in self._company_desk.list_companies(owner_id):
                        if str(c.get("id") or "").lower() == comp_needle or comp_needle in str(c.get("name") or "").lower():
                            comp_id = str(c["id"])
                            break
                proj = self._video_studio.generate_project(
                    owner_id,
                    topic=topic_val,
                    domain=str(args.get("domain") or "medical_tech"),
                    aspect_ratio=str(args.get("aspect_ratio") or "16:9"),
                    visual_style=str(args.get("visual_style") or "realistic_3d_medical"),
                    scene_count=int(args.get("scene_count") or 5),
                    company_id=comp_id,
                    brand_website=str(args.get("brand_website") or ""),
                    cta_text=str(args.get("cta_text") or ""),
                )
                return self._envelope(
                    action=name,
                    intent="video_studio.generate",
                    tool="video_studio.generate_project",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="video_studio_sqlite_persist",
                    message=f"Created explainer video '{proj['title']}' ({proj['scene_count']} scenes, {proj['total_duration_sec']}s, {proj['ai_images_count']} AI image(s), brand: {proj['brand_name'] or 'Personal'}). Open Content & Growth -> AI Video Studio to preview, render & download MP4/WebM, or post to social media.",
                    evidence={"project_id": proj["id"], "scene_count": proj["scene_count"], "ai_images": proj["ai_images_count"]},
                    data={"project": proj, "suggested_tab": "video_studio"},
                )

            if name == "get_security_and_activity_status":
                if self._security_guard is None:
                    raise RuntimeError("Security Guard service is unavailable.")
                cat = str(args.get("category") or "all").strip().lower()
                hrs = int(args.get("hours") or 24)
                inc_alerts = args.get("include_alerts", True) is not False
                overview = self._security_guard.get_overview(owner_id)
                activity = self._security_guard.list_activity(owner_id, category=cat, hours=hrs, limit=30)
                alerts = self._security_guard.list_alerts(owner_id, status="open", limit=15) if inc_alerts else []
                return self._envelope(
                    action=name,
                    intent="security.status",
                    tool="security_guard.status",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="security_guard_sqlite_query",
                    message=f"Security posture: {overview['posture_label']} ({overview['posture_score']}/100). {overview['open_alerts']} open alert(s), {overview['logins_24h']} login/unlock events, {overview['apps_24h']} app events, {overview['social_24h']} social events in the last 24h.",
                    evidence={"posture_score": overview["posture_score"], "open_alerts": overview["open_alerts"]},
                    data={"overview": overview, "activity": activity, "alerts": alerts, "suggested_tab": "security"},
                )

            if name == "control_security_guard":
                if self._security_guard is None:
                    raise RuntimeError("Security Guard service is unavailable.")
                act = str(args.get("action") or "").strip().lower()
                if act == "arm_away":
                    res = self._security_guard.set_away_mode(owner_id, True)
                    msg = "Away / Watch Mode is now ARMED. Suspicious unlocks or app activity will capture an evidence screenshot and alert you."
                elif act == "disarm_away":
                    res = self._security_guard.set_away_mode(owner_id, False)
                    msg = "Away / Watch Mode is now DISARMED."
                elif act == "scan_now":
                    res = self._security_guard.run_security_scan(owner_id, include_defender=True)
                    msg = f"Security scan finished: {len(res.get('findings') or [])} finding(s), {res.get('alerts_raised', 0)} new alert(s)."
                elif act == "defender_quick_scan":
                    res = self._security_guard.run_defender_quick_scan(owner_id)
                    msg = str(res.get("message") or "Windows Defender Quick Scan triggered.")
                elif act == "trust_app":
                    res = self._security_guard.trust_app(owner_id, str(args.get("app_name") or ""))
                    msg = f"Added '{args.get('app_name')}' to trusted apps."
                elif act == "clear_history":
                    res = self._security_guard.clear_activity_history(owner_id)
                    msg = f"Cleared {res.get('deleted', 0)} laptop activity log entries."
                else:
                    raise ValueError(f"Unsupported security action '{act}'.")
                return self._envelope(
                    action=name,
                    intent="security.control",
                    tool="security_guard.control",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="security_guard_action",
                    message=msg,
                    evidence={"action": act},
                    data={"result": res, "suggested_tab": "security"},
                )

            if name == "analyze_company_customer_and_social_intelligence":
                if self._company_desk is None:
                    raise RuntimeError("Company Desk service is unavailable.")
                needle = str(args.get("company_name_or_id") or "").strip().lower()
                comps = self._company_desk.list_companies(owner_id)
                match = next((c for c in comps if c["id"] == args.get("company_name_or_id") or (needle and needle in c["name"].lower())), None)
                if match is None:
                    raise ValueError("Company not found. Add the company in Social Hub -> Companies & Desk first.")
                report = self._company_desk.analyze_company(owner_id, str(match["id"]), gemini_agent=self)
                assert report is not None
                return self._envelope(
                    action=name,
                    intent="company_desk.analyze",
                    tool="company_desk.analyze_company",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="company_desk_live_analysis",
                    message=str(report.get("executive_summary") or ""),
                    evidence={"company_id": match["id"], "ai_powered": report.get("ai_powered")},
                    data=report,
                )

            if name == "get_communication_digest":
                if self._social is None:
                    raise RuntimeError("Social Hub service is unavailable.")
                period = str(args.get("period") or "morning").strip().lower()
                if period not in {"morning", "day_long", "all_unread"}:
                    period = "morning"
                plat_filter = self._normalize_social_platform(args.get("platform"))
                acct_filter = str(args.get("account_id") or "").strip() or None
                sync_first = bool(args.get("sync_first"))
                tz_name = self._settings.get(owner_id, "timezone") or "UTC"
                digest = self._social.get_communication_digest(
                    owner_id,
                    period=period,
                    platform=plat_filter or None,
                    account_id=acct_filter,
                    sync_first=sync_first,
                    tz_name=tz_name,
                )
                return self._envelope(
                    action=name,
                    intent="communications.digest",
                    tool="social_hub.get_communication_digest",
                    success=True,
                    status="SUCCESS_VERIFIED",
                    verified=True,
                    verification_method="per_account_inbox_aggregation",
                    message=(
                        f"{period.replace('_', ' ').title()} digest ({digest['date']}): "
                        f"{digest['accounts_connected']}/{digest['accounts_total']} account(s), "
                        f"{digest['total_messages']} message(s), {digest['total_unread']} unread, "
                        f"{digest['total_urgent']} urgent."
                    ),
                    evidence={
                        "period": digest["period"],
                        "accounts_total": digest["accounts_total"],
                        "total_messages": digest["total_messages"],
                        "total_urgent": digest["total_urgent"],
                    },
                    data={**digest, "suggested_tab": "social"},
                )

            return self._envelope(
                action=name,
                intent="tool.rejected",
                tool=name,
                success=False,
                status="UNAVAILABLE",
                verified=False,
                verification_method="tool_allowlist_check",
                message=f"Tool '{name}' is not permitted in MARDA.",
                error=f"Unknown or unsupported tool '{name}'. Only allow-listed MARDA tools are permitted.",
                permission_decision="denied_unlisted_tool",
            )
        except DesktopSessionUnavailableError as exc:
            msg = str(exc) or DESKTOP_CONTROLLER_DISCONNECTED_MSG
            return self._envelope(
                action=name,
                intent=f"desktop_session_isolated.{name}",
                tool=name,
                success=False,
                status="VERIFICATION_FAILED",
                verified=False,
                verification_method="interactive_desktop_session_check",
                message=msg,
                error=msg,
                evidence={"session_isolated": True},
            )
        except Exception as exc:  # noqa: BLE001
            return self._envelope(
                action=name,
                intent=f"tool_error.{name}",
                tool=name,
                success=False,
                status="FAILED",
                verified=False,
                verification_method="exception_handler",
                message=f"Tool '{name}' failed: {exc}",
                error=str(exc),
            )

    def _resolve_project(self, owner_id: str, query: str) -> dict[str, Any] | None:
        if self._projects is None or not (query or "").strip():
            return None
        q = query.strip().lower()
        items = self._projects.list_projects(owner_id, include_archived=True)
        for p in items:
            if str(p.get("id") or "").lower() == q or str(p.get("name") or "").strip().lower() == q:
                return p
        for p in items:
            if q in str(p.get("name") or "").strip().lower():
                return p
        return None

    # --------------------------------------------------------- Orchestration Loop
    def _build_initial_contents(
        self,
        owner_id: str,
        conversation_id: str,
        user_text: str,
        *,
        interrupted_reply: str = "",
        active_section: str = "",
        page_context: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        turns = self.list_conversation_turns(owner_id, conversation_id, limit=8)
        contents: list[dict[str, Any]] = []
        last_page = None
        if hasattr(self._win, "last_page_content"):
            try:
                last_page = self._win.last_page_content()
            except Exception:  # noqa: BLE001
                last_page = None
        tz = "UTC"
        try:
            tz = self._settings.get(owner_id, "timezone")
        except Exception:  # noqa: BLE001
            pass

        history_notes: list[str] = []
        for t in turns:
            if t.get("tool_calls"):
                calls_summary = ", ".join(f"{c.get('name')}({json.dumps(c.get('args') or {})})" for c in t["tool_calls"][:3])
                statuses = [str(r.get("status") or ("OK" if r.get("verified") else "ERR")) for r in (t.get("tool_results") or [])[:3]]
                history_notes.append(f"{calls_summary} => {'/'.join(statuses)}")
            contents.append({"role": "user", "parts": [{"text": str(t["user_message"])}]})
            # Keep model history turns clean (never inject '[Executed tools: ...]' onto model role or Gemini mimics it)
            clean_hist_reply = re.sub(r"\n?\[Executed tools:[\s\S]*$", "", str(t["assistant_reply"] or "Done.")).strip()
            contents.append({"role": "model", "parts": [{"text": clean_hist_reply or "Done."}]})

        ctx_parts = [f"Current UTC time: {datetime.now(timezone.utc).isoformat()} | User timezone: {tz}"]
        if active_section.strip():
            ctx_parts.append(f"Active MARDA Tab: {active_section.strip()}")
        if history_notes:
            ctx_parts.append(f"Recent prior tool actions: {'; '.join(history_notes[-4:])[:600]}")
        if page_context:
            try:
                compact_ctx = json.dumps(page_context, default=str)[:600]
                ctx_parts.append(f"Visible Tab Form/State Context: {compact_ctx}")
            except Exception:  # noqa: BLE001
                pass
        if last_page and last_page.get("url"):
            ctx_parts.append(f"Last read Chrome page: {last_page.get('title', '')} ({last_page.get('url')})")
        if self._storage is not None:
            try:
                mems = self._storage.relevant_memories(owner_id, user_text, limit=5)
                if mems:
                    mem_lines = "; ".join(f"[{m['topic']}/{m['origin_type']}] {m['content']}" for m in mems)
                    ctx_parts.append(f"Relevant Long-Term Memory: {mem_lines[:1100]}")
            except Exception:  # noqa: BLE001
                pass
        if interrupted_reply.strip():
            ctx_parts.append(
                f"Interruption context: User interrupted MARDA mid-speech while saying: {interrupted_reply.strip()[:350]!r}"
            )
        context_banner = "\n".join(ctx_parts)
        contents.append({"role": "user", "parts": [{"text": f"[{context_banner}]\nUser request: {user_text}"}]})
        return contents, context_banner

    def run(
        self,
        owner_id: str,
        user_text: str,
        *,
        conversation_id: str = "voice-default",
        channel: str = "voice",
        interrupted_reply: str = "",
        active_section: str = "",
        page_context: dict[str, Any] | None = None,
        camera_frame_base64: str = "",
        camera_mime_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        """Run Gemini function-calling orchestration over MARDA tools and return grounded result."""
        clean_text = (user_text or "").strip()
        if not clean_text:
            raise ValueError("User prompt/transcript cannot be empty.")

        low_text = clean_text.lower()
        explicit_save_photo = any(
            k in low_text
            for k in ("take a picture", "take a photo", "capture snapshot", "save snapshot", "save photo", "close camera", "turn off camera")
        )
        if camera_frame_base64.strip() and not explicit_save_photo:
            return self.analyze_camera_frame(
                owner_id,
                image_base64=camera_frame_base64,
                prompt=clean_text,
                mime_type=camera_mime_type,
                conversation_id=conversation_id,
                channel=channel,
            )

        provider = self._get_provider()
        contents, context_banner = self._build_initial_contents(
            owner_id,
            conversation_id,
            clean_text,
            interrupted_reply=interrupted_reply,
            active_section=active_section,
            page_context=page_context,
        )

        total_input = 0
        total_output = 0
        total_cached = 0
        total_latency = 0
        active_model = provider.model
        executed_calls: list[dict[str, Any]] = []
        executed_results: list[dict[str, Any]] = []
        final_reply = ""
        started_all = time.perf_counter()

        for _round in range(MAX_TOOL_ROUNDS):
            self._emit_voice_state(owner_id, "THINKING", round=_round + 1, conversation_id=conversation_id)
            res = provider.generate_with_tools(
                contents,
                tools=GEMINI_AGENT_TOOL_DECLARATIONS,
                system_instruction=_SYSTEM_INSTRUCTION,
                temperature=0.2,
                max_output_tokens=900,
            )
            usage: ProviderUsage = res["usage"]
            total_input += usage.input_tokens
            total_output += usage.output_tokens
            total_cached += usage.cached_input_tokens
            total_latency += int(res.get("latency_ms") or 0)
            active_model = str(res.get("model") or active_model)

            function_calls = res.get("function_calls") or []
            if not function_calls:
                final_reply = re.sub(r"\n?\[Executed tools:[\s\S]*$", "", str(res.get("text") or "")).strip()
                break

            # Append raw candidate content unmodified so Gemini 3.x thoughtSignature & id round-trip intact
            contents.append(res["candidate_content"])
            fn_response_parts: list[dict[str, Any]] = []
            for fc in function_calls:
                tool_name = str(fc.get("name") or "")
                tool_args = dict(fc.get("args") or {})
                self._emit_voice_state(owner_id, "EXECUTING_TOOL", tool=tool_name, args=tool_args, conversation_id=conversation_id)
                tool_out = self._execute_tool(
                    owner_id,
                    tool_name,
                    tool_args,
                    conversation_id=conversation_id,
                    camera_frame_base64=camera_frame_base64,
                    camera_mime_type=camera_mime_type,
                )
                executed_calls.append({"name": tool_name, "args": tool_args})
                compact_out = self._compact_tool_result(tool_out)
                executed_results.append(compact_out)
                if self._storage is not None:
                    try:
                        self._storage.record_tool_execution(
                            owner_id,
                            execution_id=str(tool_out.get("execution_id") or uuid.uuid4()),
                            conversation_id=conversation_id,
                            user_request=clean_text,
                            tool_name=tool_name,
                            arguments=tool_args,
                            permission_decision=str(tool_out.get("permission_decision") or "allowed"),
                            status=str(tool_out.get("status") or "FAILED"),
                            success=bool(tool_out.get("success")),
                            verified=bool(tool_out.get("verified")),
                            verification_method=str(tool_out.get("verification_method") or ""),
                            evidence=dict(tool_out.get("evidence") or {}),
                            error=str(tool_out.get("error") or ""),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Failed to persist tool execution audit: %s", exc)

                fr_payload: dict[str, Any] = {
                    "name": tool_name,
                    "response": {"result": compact_out},
                }
                if fc.get("id"):
                    fr_payload["id"] = fc["id"]
                fn_response_parts.append({"functionResponse": fr_payload})
            contents.append({"role": "user", "parts": fn_response_parts})

        if not final_reply:
            if executed_results:
                ok_count = sum(1 for r in executed_results if r.get("ok"))
                final_reply = (
                    f"Completed {ok_count} of {len(executed_results)} requested action(s)."
                    if ok_count
                    else f"Action failed: {executed_results[-1].get('error') or 'unable to complete.'}"
                )
            else:
                final_reply = "I heard you, but I did not generate a response. Please try phrasing that differently."

        wall_ms = max(1, int((time.perf_counter() - started_all) * 1000))
        try:
            self._usage.record(
                owner_id=owner_id,
                conversation_id=conversation_id,
                provider="gemini",
                model=active_model,
                tier="agent",
                feature=f"{channel}_gemini_agent",
                status="completed",
                input_tokens=total_input,
                output_tokens=total_output,
                cached_input_tokens=total_cached,
                token_source="measured",
                latency_ms=float(wall_ms),
                is_local=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to record Gemini agent usage: %s", exc)

        self._save_turn(
            owner_id,
            conversation_id=conversation_id,
            channel=channel,
            user_message=clean_text,
            assistant_reply=final_reply,
            model=active_model,
            tool_calls=executed_calls,
            tool_results=executed_results,
            context_summary=context_banner,
            input_tokens=total_input,
            output_tokens=total_output,
            latency_ms=wall_ms,
        )

        # Merge data & determine top-level verified/intent/tool summary
        merged_data: dict[str, Any] = {}
        approval_required = False
        all_ok = True
        proposals: list[dict[str, Any]] = []
        ui_action = ""
        media_url = ""
        execution_statuses: list[str] = []
        for idx, r in enumerate(executed_results):
            if r.get("status"):
                execution_statuses.append(str(r["status"]))
            if r.get("approval_required"):
                approval_required = True
            if not (bool(r.get("verified")) or bool(r.get("approval_required"))):
                all_ok = False
            data_block = r.get("data")
            if isinstance(data_block, dict):
                merged_data.update(data_block)
                if isinstance(data_block.get("proposal"), dict):
                    proposals.append(data_block["proposal"])
                elif r.get("approval_required") and data_block.get("id") and data_block.get("action_type"):
                    proposals.append(data_block)
                if isinstance(data_block.get("proposals"), list):
                    proposals.extend(p for p in data_block["proposals"] if isinstance(p, dict))
                cand_url = str(data_block.get("url") or data_block.get("download_url") or "")
                if cand_url.startswith("/api/v1/personal/") and not media_url:
                    media_url = cand_url
                if data_block.get("ui_action") and not ui_action:
                    ui_action = str(data_block["ui_action"])
            elif r.get("error"):
                merged_data["last_error"] = r["error"]

        primary_intent = (
            str(executed_results[-1].get("intent") or "gemini.conversation")
            if executed_results
            else "gemini.conversation"
        )
        primary_tool = (
            ", ".join(c["name"] for c in executed_calls)
            if executed_calls
            else "gemini.agent"
        )
        sync_hints = self._compute_sync_hints(executed_calls, executed_results)
        merged_data.update(
            {
                "orchestrator": "gemini",
                "model": active_model,
                "conversation_id": conversation_id,
                "tool_calls": executed_calls,
                "tool_results": executed_results,
                "execution_statuses": execution_statuses,
                "approval_required": approval_required,
                "sync_hints": sync_hints,
                "usage": {
                    "input_tokens": total_input,
                    "output_tokens": total_output,
                    "cached_input_tokens": total_cached,
                    "latency_ms": wall_ms,
                },
                "verified": all_ok,
            }
        )

        return {
            "handled": True,
            "intent": primary_intent,
            "tool": primary_tool,
            "parameters": executed_calls[0]["args"] if len(executed_calls) == 1 else {"calls": executed_calls},
            "verified": all_ok,
            "reply": final_reply,
            "data": merged_data,
            "proposals": proposals,
            "sync_hints": sync_hints,
            "media_url": media_url,
            "ui_action": ui_action,
        }

    @staticmethod
    def _compute_sync_hints(
        executed_calls: list[dict[str, Any]],
        executed_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Determine affected UI tabs and target date so the frontend stays synchronized after AI turns."""
        tool_to_sections: dict[str, list[str]] = {
            "get_daily_plan": ["planner"],
            "get_weekly_plan": ["planner"],
            "get_overdue_tasks": ["planner", "tasks"],
            "propose_day_schedule": ["planner", "calendar", "automation"],
            "allocate_project_time": ["planner", "projects", "calendar", "automation"],
            "reschedule_task": ["tasks", "planner"],
            "create_task": ["tasks", "planner", "overview"],
            "list_tasks": ["tasks"],
            "create_reminder": ["reminders", "overview"],
            "create_calendar_event": ["calendar", "planner"],
            "list_calendar_events": ["calendar"],
            "list_projects": ["projects"],
            "create_project": ["projects", "planner"],
            "add_project_milestone": ["projects"],
            "save_to_knowledge": ["knowledge", "overview"],
            "forward_knowledge_to_task": ["tasks", "knowledge", "planner"],
            "notification_to_task": ["tasks", "notifications", "planner"],
            "summarize_notifications": ["notifications"],
            "list_notifications": ["notifications"],
            "create_social_draft": ["social"],
            "stage_social_publication": ["social", "automation"],
            "list_social_drafts": ["social"],
            "list_communication_accounts": ["accounts", "social"],
            "sync_communication_inbox": ["inbox", "social", "notifications"],
            "get_communication_digest": ["social", "inbox", "notifications"],
            "get_channel_activity": ["social", "analytics", "inbox"],
            "telegram_personal_chats": ["inbox", "social"],
            "telegram_personal_history": ["inbox", "social"],
            "telegram_personal_search": ["inbox", "social"],
            "telegram_personal_manage_message": ["inbox", "social"],
            "list_unified_messages": ["inbox", "social"],
            "read_message_detail": ["inbox", "social"],
            "search_gmail_live": ["inbox", "social"],
            "draft_message_reply": ["inbox", "social", "automation"],
            "update_or_regenerate_reply_draft": ["inbox", "social"],
            "request_reply_approval": ["inbox", "social", "automation"],
            "send_approved_reply": ["inbox", "social", "automation"],
            "propose_or_send_email": ["inbox", "automation"],
            "manage_social_content": ["social", "automation"],
            "manage_routines": ["automation"],
            "control_bluetooth": ["desktop", "settings"],
            "launch_application": ["desktop"],
            "close_application": ["desktop"],
            "capture_screen": ["desktop"],
            "get_system_metrics": ["overview", "desktop"],
            "get_weather": ["overview"],
            "control_media_playback": ["desktop"],
            "set_keep_awake": ["desktop"],
            "manage_clipboard_and_focus": ["overview", "desktop"],
            "get_now_playing_and_lyrics": ["overview", "desktop"],
            "get_screen_time_and_recent_files": ["overview", "desktop"],
            "get_founder_dashboard": ["overview"],
            "list_companies_and_desk_summary": ["social"],
            "list_company_inquiries_and_reviews": ["social"],
            "analyze_company_customer_and_social_intelligence": ["social"],
            "get_security_and_activity_status": ["security", "desktop", "overview"],
            "control_security_guard": ["security", "desktop"],
            "generate_explainer_video": ["social", "social_studio", "voice"],
            "resolve_pending_approval": ["planner", "calendar", "tasks", "reminders", "projects", "automation", "overview"],
        }
        sections: list[str] = []
        focus_date = ""
        suggested_tab = ""
        for idx, call in enumerate(executed_calls):
            name = str(call.get("name") or "")
            args = call.get("args") or {}
            res = executed_results[idx] if idx < len(executed_results) else {}
            ev = res.get("evidence") or {}
            data = res.get("data") or {}
            for sec in tool_to_sections.get(name, []):
                if sec not in sections:
                    sections.append(sec)
            if not focus_date:
                cand_date = str(
                    ev.get("date")
                    or ev.get("focus_date")
                    or data.get("date")
                    or data.get("focus_date")
                    or args.get("day")
                    or ev.get("starts_at")
                    or ""
                )[:10]
                if re.match(r"^\d{4}-\d{2}-\d{2}$", cand_date):
                    focus_date = cand_date
            if data.get("suggested_tab"):
                suggested_tab = str(data["suggested_tab"])
            elif name == "resolve_pending_approval" and res.get("verified"):
                act_type = str(data.get("action_type") or ev.get("action_type") or "")
                if act_type in {"plan.apply", "calendar.event.create"}:
                    suggested_tab = "calendar"
                elif act_type.startswith("task."):
                    suggested_tab = "tasks"
                elif act_type.startswith("reminder."):
                    suggested_tab = "reminders"
        return {
            "refresh_sections": sections,
            "focus_date": focus_date,
            "suggested_tab": suggested_tab,
        }

    @staticmethod
    def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
        text = (raw_text or "").strip()
        if not text:
            return None
        fenced = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
        candidates = [fenced.group(1).strip()] if fenced else []
        candidates.append(text)
        # Scan balanced top-level JSON object boundaries as fallback
        start_idx = text.find("{")
        if start_idx >= 0:
            depth = 0
            in_str = False
            escape = False
            for idx in range(start_idx, len(text)):
                ch = text[idx]
                if escape:
                    escape = False
                    continue
                if ch == "\\" and in_str:
                    escape = True
                    continue
                if ch == '"':
                    in_str = not in_str
                    continue
                if not in_str:
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            candidates.append(text[start_idx : idx + 1])
                            break
        for cand in candidates:
            if not cand:
                continue
            try:
                parsed = json.loads(cand)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
        return None

    def assist_write(
        self,
        owner_id: str,
        *,
        section: str,
        target_form: str,
        instruction: str = "",
        current_fields: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Draft or refine structured form fields via Gemini for inline UI assistance (does NOT mutate SQLite)."""
        schema = AI_WRITE_FORM_SCHEMAS.get(target_form)
        if schema is None:
            raise ValueError(f"Unsupported form target '{target_form}'.")

        provider = self._get_provider()
        tz = "UTC"
        try:
            tz = self._settings.get(owner_id, "timezone")
        except Exception:  # noqa: BLE001
            pass
        local_now = datetime.now(get_zone(tz)).strftime("%Y-%m-%dT%H:%M")

        allowed_fields: dict[str, str] = schema["fields"]
        cur_clean = {
            k: str(v)[:1500]
            for k, v in (current_fields or {}).items()
            if k in allowed_fields and v is not None and str(v).strip()
        }
        sys_inst = (
            "You are MARDA's inline form writing assistant. Return ONLY valid JSON (no markdown, no explanation outside JSON) "
            'matching exactly {"fields": {...}, "summary": "..."}. '
            "Only include keys present in the target field schema. Scalar string values only. Be concise, practical, and truthful."
        )
        prompt = (
            f"MARDA Tab: {section}\n"
            f"Form: {schema['label']} ({target_form})\n"
            f"Current local time ({tz}): {local_now}\n"
            f"Allowed output fields schema: {json.dumps(allowed_fields)}\n"
            f"Current field values: {json.dumps(cur_clean)}\n"
            f"User request: {instruction.strip() or 'Improve and complete the empty/draft fields clearly.'}\n"
            "Return valid JSON only."
        )

        supports_mime = False
        try:
            sig = inspect.signature(provider.generate_with_tools)
            supports_mime = "response_mime_type" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            supports_mime = False

        call_kwargs: dict[str, Any] = {
            "tools": [],
            "system_instruction": sys_inst,
            "temperature": 0.35,
            "max_output_tokens": 1024,
        }
        if supports_mime:
            call_kwargs["response_mime_type"] = "application/json"

        started = time.perf_counter()
        res = provider.generate_with_tools(
            [{"role": "user", "parts": [{"text": prompt}]}],
            **call_kwargs,
        )
        raw_text = str(res.get("text") or "").strip()
        parsed = self._extract_json_object(raw_text)

        if parsed is None:
            retry_prompt = (
                f"{prompt}\n\nPrevious response was invalid or truncated JSON. "
                'Respond ONLY with a single complete JSON object: {"fields": {...}, "summary": "..."}'
            )
            res_retry = provider.generate_with_tools(
                [{"role": "user", "parts": [{"text": retry_prompt}]}],
                **{**call_kwargs, "temperature": 0.1},
            )
            res = res_retry
            raw_text = str(res_retry.get("text") or "").strip()
            parsed = self._extract_json_object(raw_text)

        if parsed is None:
            logger.warning("assist_write failed to parse model JSON for %s: %r", target_form, raw_text[:240])
            raise RuntimeError("AI writer returned invalid JSON output; please try again.")

        raw_fields = parsed.get("fields") if isinstance(parsed.get("fields"), dict) else parsed
        cleaned_fields: dict[str, str] = {}
        for k, v in raw_fields.items():
            if k not in allowed_fields or v is None:
                continue
            if isinstance(v, list):
                sep = "; " if k == "goals" else ", "
                cleaned_fields[k] = sep.join(str(item).strip() for item in v if item is not None and str(item).strip())
            elif isinstance(v, dict):
                cleaned_fields[k] = json.dumps(v)
            else:
                cleaned_fields[k] = str(v).strip()

        summary = str(parsed.get("summary") or f"Drafted {len(cleaned_fields)} field(s) for {schema['label']}.").strip()
        active_model = str(res.get("model") or provider.model)
        usage: ProviderUsage = res["usage"]
        wall_ms = max(1, int((time.perf_counter() - started) * 1000))
        try:
            self._usage.record(
                owner_id=owner_id,
                conversation_id=f"assist-write-{target_form}",
                provider="gemini",
                model=active_model,
                tier="assist_write",
                feature=f"{section}_ai_assist_write",
                status="completed",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                token_source="measured",
                latency_ms=float(wall_ms),
                is_local=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to record assist_write usage: %s", exc)

        return {
            "ok": True,
            "verified": True,
            "target_form": target_form,
            "fields": cleaned_fields,
            "summary": summary,
            "model": active_model,
        }

    def assist_writing_flow(
        self,
        owner_id: str,
        *,
        action: str = "humanize",
        text: str,
        title: str = "",
        context: str = "",
        tone: str = "natural",
        custom_prompt: str = "",
    ) -> dict[str, Any]:
        """Humanized writing-flow helper for notes and every writing space across MARDA."""
        clean_text = str(text or "").strip()
        if not clean_text:
            raise ValueError("Provide text or a rough idea before calling the writing assistant.")
        if not self.is_configured():
            raise ProviderUnavailableError("Gemini API key is not configured.")

        tone_desc = {
            "natural": "natural, relaxed, authentic human voice",
            "warm": "warm, empathetic, approachable human voice",
            "academic": "clear, thoughtful, credible academic prose without stiff jargon",
            "conversational": "easygoing conversational tone, like talking to a smart colleague",
            "professional": "polished, confident, human professional tone",
            "concise": "crisp, direct, plain-language sentences with zero filler",
        }.get(tone, "natural, authentic human voice")

        action_prompts = {
            "humanize": (
                f"Fix any typos or rough phrasing and rewrite the text below in a {tone_desc}. "
                "Keep the writer's real intent and ideas. Vary sentence length naturally so it reads like a real person wrote it."
            ),
            "continue": (
                f"Write the next 1 to 2 natural paragraphs continuing seamlessly from where the text below stops, "
                f"matching the writer's intent in a {tone_desc}. Do NOT repeat what is already written."
            ),
            "ideas": (
                f"Brainstorm 4 to 6 original, practical, concrete ideas or angles to develop this note/draft further "
                f"in a {tone_desc}. Format as a clean bullet list with bold short titles."
            ),
            "expand": (
                f"Turn this rough note or short draft into a fuller, well-flowing write-up in a {tone_desc}. "
                "Understand shorthand or spelling mistakes naturally and add helpful structure without fluff."
            ),
            "clarify": (
                f"Fix spelling, grammar, and awkward flow while keeping the original voice warm and intact ({tone_desc})."
            ),
        }
        instruction = action_prompts.get(action, action_prompts["humanize"])
        sys_prompt = (
            "You are a thoughtful human writing partner inside MARDA. "
            "Write with genuine warmth, varied rhythm, and plain clarity. "
            "Gracefully understand typos, missing words, and rough shorthand. "
            "NEVER use robotic AI clichés such as 'delve', 'tapestry', 'unlock', 'elevate', 'ever-evolving', "
            "'in today's fast-paced world', 'navigate the landscape', or 'it is worth noting'. "
            "Output ONLY the finished text (no preamble like 'Here is your rewrite:')."
        )
        parts = [f"Task: {instruction}"]
        if title.strip():
            parts.append(f"Title/Topic: {title.strip()}")
        if context.strip():
            parts.append(f"Writing space: {context.strip()}")
        if custom_prompt.strip():
            parts.append(f"Extra guidance: {custom_prompt.strip()}")
        parts.append(f"Draft:\n{clean_text}")

        started = time.perf_counter()
        result_text = self.generate_text(
            prompt="\n\n".join(parts),
            system_instruction=sys_prompt,
            temperature=0.65 if action in {"ideas", "continue"} else 0.45,
            max_output_tokens=1400,
        )
        if not result_text:
            raise RuntimeError("Gemini returned an empty writing response; please try again.")

        provider = self._get_provider()
        active_model = str(getattr(provider, "model", "") or DEFAULT_GEMINI_MODEL)
        usage = getattr(provider, "last_usage", None)
        wall_ms = max(1, int((time.perf_counter() - started) * 1000))
        if usage is not None:
            try:
                self._usage.record(
                    owner_id=owner_id,
                    conversation_id=f"writing-flow-{action}",
                    provider="gemini",
                    model=active_model,
                    tier="writing_flow",
                    feature=f"writing_flow_{action}",
                    status="completed",
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    token_source=usage.token_source,
                    latency_ms=float(wall_ms),
                    is_local=False,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to record writing_flow usage: %s", exc)

        return {
            "ok": True,
            "action": action,
            "tone": tone,
            "result": result_text,
            "ai_powered": True,
            "model": active_model,
        }

    def analyze_camera_frame(
        self,
        owner_id: str,
        *,
        image_base64: str,
        prompt: str,
        mime_type: str = "image/jpeg",
        conversation_id: str = "voice-default",
        channel: str = "voice",
        record_turn: bool = True,
    ) -> dict[str, Any]:
        """Fast single-shot multimodal Gemini vision inspection of a live camera frame without saving to disk."""
        raw_b64 = (image_base64 or "").strip()
        clean_mime = (mime_type or "image/jpeg").strip().lower()
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            header, raw_b64 = raw_b64.split(",", 1)
            if "image/png" in header.lower():
                clean_mime = "image/png"
            elif "image/jpeg" in header.lower() or "image/jpg" in header.lower():
                clean_mime = "image/jpeg"
        try:
            decoded = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("Invalid base64 camera frame.") from exc
        if len(decoded) < 16 or not (decoded.startswith(b"\xff\xd8\xff") or decoded.startswith(b"\x89PNG\r\n\x1a\n")):
            raise ValueError("Camera frame must be valid non-empty JPEG or PNG image bytes.")
        if decoded.startswith(b"\x89PNG\r\n\x1a\n"):
            clean_mime = "image/png"
        else:
            clean_mime = "image/jpeg"

        clean_prompt = (prompt or "What do you see right now?").strip()
        provider = self._get_provider()

        recent_turns = self.list_conversation_turns(owner_id, conversation_id, limit=2)
        contents: list[dict[str, Any]] = []
        for t in recent_turns:
            contents.append({"role": "user", "parts": [{"text": str(t["user_message"])}]})
            contents.append({"role": "model", "parts": [{"text": str(t["assistant_reply"] or "Done.")}]})

        contents.append(
            {
                "role": "user",
                "parts": [
                    {"text": clean_prompt},
                    {"inlineData": {"mimeType": clean_mime, "data": raw_b64}},
                ],
            }
        )

        started = time.perf_counter()
        res = provider.generate_with_tools(
            contents,
            tools=[],
            system_instruction=_VISION_SYSTEM_INSTRUCTION,
            temperature=0.1,
            max_output_tokens=220,
        )
        reply_text = str(res.get("text") or "").strip()
        if not reply_text:
            reply_text = "I could not make out a clear answer from the current camera frame. Please check the lighting and angle."

        active_model = str(res.get("model") or provider.model)
        usage: ProviderUsage = res["usage"]
        wall_ms = max(1, int((time.perf_counter() - started) * 1000))
        try:
            self._usage.record(
                owner_id=owner_id,
                conversation_id=conversation_id,
                provider="gemini",
                model=active_model,
                tier="vision",
                feature=f"{channel}_camera_vision",
                status="completed",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                token_source="measured",
                latency_ms=float(wall_ms),
                is_local=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to record camera vision usage: %s", exc)

        if record_turn:
            self._save_turn(
                owner_id,
                conversation_id=conversation_id,
                channel=channel,
                user_message=clean_prompt,
                assistant_reply=reply_text,
                model=active_model,
                tool_calls=[{"name": "analyze_camera_frame", "args": {"prompt": clean_prompt}}],
                tool_results=[{"tool": "gemini.camera_vision", "verified": True, "saved_to_disk": False}],
                context_summary="live_camera_vision",
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                latency_ms=wall_ms,
            )

        return {
            "handled": True,
            "intent": "camera.vision",
            "tool": "gemini.camera_vision",
            "parameters": {"prompt": clean_prompt, "mime_type": clean_mime},
            "verified": True,
            "reply": reply_text,
            "data": {
                "orchestrator": "gemini",
                "model": active_model,
                "conversation_id": conversation_id,
                "vision_verified": True,
                "saved_to_disk": False,
                "image_bytes": len(decoded),
                "latency_ms": wall_ms,
                "usage": {
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "cached_input_tokens": usage.cached_input_tokens,
                    "latency_ms": wall_ms,
                },
                "verified": True,
            },
            "proposals": [],
            "media_url": "",
            "ui_action": "",
        }
