from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx

from backend.application.events import EventBroker
from backend.core.config import Settings
from backend.database.connection import DatabaseService
from backend.services.personal.notifications import NotificationService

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
    """Invoke Gemini text/JSON generation via orchestrator, GeminiProvider, or test stub."""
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
        logger.warning("CompanyDesk Gemini call failed: %s", exc)
    return ""


_DEFAULT_CANNED: tuple[tuple[str, str, str], ...] = (
    (
        "welcome",
        "Welcome Greeting",
        "Hello! Thanks for reaching out. We received your message and a team member will respond shortly.",
    ),
    (
        "demo",
        "Book a Demo / Call",
        "Thank you for your interest! Let us know two times that work best for you and we will schedule a quick walkthrough.",
    ),
    (
        "review_thanks",
        "Thank You for Review",
        "Thank you so much for sharing your feedback! Reviews help us improve our products and services every day.",
    ),
    (
        "followup",
        "Follow-Up Check",
        "Just checking in to make sure everything you needed was resolved. Please let us know if we can help with anything else!",
    ),
)

_POS_WORDS = ("great", "love", "awesome", "excellent", "helpful", "amazing", "fantastic", "good", "thank", "fast", "smooth", "best", "happy", "impressive")
_NEG_WORDS = ("bad", "broken", "bug", "error", "crash", "slow", "terrible", "awful", "worst", "refund", "cancel", "fail", "issue", "problem", "urgent", "down", "scam", "angry", "disappointed")
_URGENT_WORDS = ("urgent", "asap", "immediately", "outage", "down", "broken", "critical", "refund", "billing", "security", "emergency")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:64] or "company"


def _normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Website URL must be a valid http:// or https:// address.")
    return raw


def _normalize_hex_color(color: str) -> str:
    c = (color or "").strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", c):
        return c.lower()
    return "#4f46e5"


def _score_sentiment_and_priority(body: str, channel: str, rating: int | None) -> tuple[str, str]:
    low = (body or "").lower()
    if rating is not None:
        if rating <= 2:
            return "negative", "urgent"
        if rating == 3:
            return "neutral", "high"
        return "positive", "normal"

    pos = sum(1 for w in _POS_WORDS if w in low)
    neg = sum(1 for w in _NEG_WORDS if w in low)
    sentiment = "negative" if neg > pos else ("positive" if pos > neg else "neutral")
    if any(w in low for w in _URGENT_WORDS) or (sentiment == "negative" and neg >= 2):
        priority = "urgent"
    elif channel in {"website_chat", "website_form"} or "?" in low:
        priority = "high"
    else:
        priority = "normal"
    return sentiment, priority


def _strip_html_text(raw: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style|noscript|svg).*?>.*?</\1>", " ", raw or "")
    cleaned = re.sub(r"(?s)<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", html.unescape(cleaned)).strip()


def _parse_json_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x) for x in val if str(x).strip()]
    try:
        parsed = json.loads(str(val or "[]"))
        return [str(x) for x in parsed if str(x).strip()] if isinstance(parsed, list) else []
    except ValueError:
        return []


class CompanyDeskService:
    """Chatwoot-inspired multi-company omnichannel customer desk, reviews, widget & website intelligence."""

    def __init__(
        self,
        database: DatabaseService,
        *,
        social_hub: Any | None = None,
        notifications: NotificationService | None = None,
        event_broker: EventBroker | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._db = database
        self._social = social_hub
        self._notifications = notifications
        self._events = event_broker
        self._settings = settings
        self._security_guard: Any | None = None

    def attach_security_guard(self, guard: Any | None) -> None:
        self._security_guard = guard

    # ------------------------------------------------------------------
    # Default Canned Responses Seed
    # ------------------------------------------------------------------
    def _ensure_default_canned(self, owner_id: str) -> None:
        with self._db.connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM canned_responses WHERE owner_id = ?", (owner_id,)).fetchone()[0]
            if cnt == 0:
                now = _now_iso()
                for code, title, content in _DEFAULT_CANNED:
                    conn.execute(
                        """
                        INSERT INTO canned_responses (id, owner_id, company_id, short_code, title, content, created_at, updated_at)
                        VALUES (?, ?, NULL, ?, ?, ?, ?, ?)
                        """,
                        (str(uuid4()), owner_id, code, title, content, now, now),
                    )
                conn.commit()

    # ------------------------------------------------------------------
    # Companies & Linked Social Accounts
    # ------------------------------------------------------------------
    def list_companies(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM companies WHERE owner_id = ? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                cid = str(d["id"])
                stats = conn.execute(
                    """
                    SELECT
                        SUM(CASE WHEN status IN ('open', 'pending') THEN 1 ELSE 0 END) AS open_count,
                        SUM(CASE WHEN status IN ('open', 'pending') AND priority = 'urgent' THEN 1 ELSE 0 END) AS urgent_count,
                        SUM(CASE WHEN channel = 'website_review' THEN 1 ELSE 0 END) AS review_count,
                        AVG(CASE WHEN rating IS NOT NULL THEN rating END) AS avg_rating,
                        COUNT(*) AS total_conversations
                    FROM customer_conversations
                    WHERE owner_id = ? AND company_id = ?
                    """,
                    (owner_id, cid),
                ).fetchone()
                links = conn.execute(
                    "SELECT social_account_id FROM company_channel_links WHERE owner_id = ? AND company_id = ?",
                    (owner_id, cid),
                ).fetchall()
                chk = conn.execute(
                    """
                    SELECT checked_url, http_status, response_ms, page_title, meta_description, ssl_ok, error, checked_at
                    FROM company_website_checks
                    WHERE owner_id = ? AND company_id = ?
                    ORDER BY checked_at DESC LIMIT 1
                    """,
                    (owner_id, cid),
                ).fetchone()
                d["open_count"] = int(stats["open_count"] or 0)
                d["urgent_count"] = int(stats["urgent_count"] or 0)
                d["review_count"] = int(stats["review_count"] or 0)
                d["total_conversations"] = int(stats["total_conversations"] or 0)
                d["avg_rating"] = round(float(stats["avg_rating"]), 2) if stats["avg_rating"] is not None else None
                d["linked_account_ids"] = [str(l["social_account_id"]) for l in links]
                d["linked_accounts_count"] = len(d["linked_account_ids"])
                d["latest_website_check"] = dict(chk) if chk is not None else None
                out.append(d)
            return out

    def get_company(self, owner_id: str, company_id: str) -> dict[str, Any] | None:
        return next((c for c in self.list_companies(owner_id) if str(c["id"]) == str(company_id)), None)

    def create_company(
        self,
        owner_id: str,
        *,
        name: str,
        website_url: str = "",
        industry: str = "",
        brand_color: str = "#4f46e5",
        description: str = "",
    ) -> dict[str, Any]:
        cid = str(uuid4())
        clean_name = name.strip()
        clean_url = _normalize_url(website_url)
        token = f"marda_{secrets.token_urlsafe(20)}"
        now = _now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO companies (id, owner_id, name, slug, website_url, industry, brand_color, description, widget_token, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    cid,
                    owner_id,
                    clean_name,
                    _slugify(clean_name),
                    clean_url,
                    industry.strip(),
                    _normalize_hex_color(brand_color),
                    description.strip(),
                    token,
                    now,
                    now,
                ),
            )
            conn.commit()
        created = self.get_company(owner_id, cid)
        assert created is not None
        return created

    def update_company(
        self,
        owner_id: str,
        company_id: str,
        *,
        name: str | None = None,
        website_url: str | None = None,
        industry: str | None = None,
        brand_color: str | None = None,
        description: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [_now_iso()]
        if name is not None:
            sets.extend(["name = ?", "slug = ?"])
            params.extend([name.strip(), _slugify(name)])
        if website_url is not None:
            sets.append("website_url = ?")
            params.append(_normalize_url(website_url))
        if industry is not None:
            sets.append("industry = ?")
            params.append(industry.strip())
        if brand_color is not None:
            sets.append("brand_color = ?")
            params.append(_normalize_hex_color(brand_color))
        if description is not None:
            sets.append("description = ?")
            params.append(description.strip())
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        params.extend([company_id, owner_id])
        with self._db.connect() as conn:
            cur = conn.execute(
                f"UPDATE companies SET {', '.join(sets)} WHERE id = ? AND owner_id = ?",
                params,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_company(owner_id, company_id)

    def delete_company(self, owner_id: str, company_id: str) -> bool:
        with self._db.connect() as conn:
            cur = conn.execute("DELETE FROM companies WHERE id = ? AND owner_id = ?", (company_id, owner_id))
            conn.commit()
            return cur.rowcount > 0

    def set_website_connection(
        self,
        owner_id: str,
        company_id: str,
        *,
        action: str,
        website_url: str | None = None,
        clear_url: bool = False,
        rotate_token: bool = False,
    ) -> dict[str, Any] | None:
        comp = self.get_company(owner_id, company_id)
        if comp is None:
            return None
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [_now_iso()]
        if action == "connect":
            if website_url is not None and website_url.strip():
                sets.append("website_url = ?")
                params.append(_normalize_url(website_url))
            sets.append("status = 'active'")
            if rotate_token:
                sets.append("widget_token = ?")
                params.append(f"marda_{secrets.token_urlsafe(20)}")
        elif action == "disconnect":
            sets.append("status = 'paused'")
            if clear_url:
                sets.append("website_url = ''")
            if rotate_token:
                sets.append("widget_token = ?")
                params.append(f"marda_{secrets.token_urlsafe(20)}")
        elif action == "rotate_token":
            sets.append("widget_token = ?")
            params.append(f"marda_{secrets.token_urlsafe(20)}")
        else:
            raise ValueError(f"Unsupported website connection action: {action}")
        params.extend([company_id, owner_id])
        with self._db.connect() as conn:
            cur = conn.execute(
                f"UPDATE companies SET {', '.join(sets)} WHERE id = ? AND owner_id = ?",
                params,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_company(owner_id, company_id)

    def delete_conversation(self, owner_id: str, conversation_id: str) -> bool:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM customer_conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def clear_conversations(
        self,
        owner_id: str,
        *,
        company_id: str | None = None,
        resolved_only: bool = True,
    ) -> int:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if company_id:
            clauses.append("company_id = ?")
            params.append(company_id)
        if resolved_only:
            clauses.append("status = 'resolved'")
        with self._db.connect() as conn:
            cur = conn.execute(
                f"DELETE FROM customer_conversations WHERE {' AND '.join(clauses)}",
                params,
            )
            conn.commit()
            return int(cur.rowcount)

    def delete_contact(self, owner_id: str, contact_id: str) -> bool:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM customer_contacts WHERE id = ? AND owner_id = ?",
                (contact_id, owner_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def clear_website_checks(self, owner_id: str, company_id: str) -> int:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM company_website_checks WHERE owner_id = ? AND company_id = ?",
                (owner_id, company_id),
            )
            conn.commit()
            return int(cur.rowcount)

    def set_company_channels(self, owner_id: str, company_id: str, social_account_ids: list[str]) -> dict[str, Any] | None:
        comp = self.get_company(owner_id, company_id)
        if comp is None:
            return None
        clean_ids = list(dict.fromkeys(str(x).strip() for x in social_account_ids if str(x).strip()))
        with self._db.connect() as conn:
            conn.execute("DELETE FROM company_channel_links WHERE owner_id = ? AND company_id = ?", (owner_id, company_id))
            now = _now_iso()
            for aid in clean_ids:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO company_channel_links (id, owner_id, company_id, social_account_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(uuid4()), owner_id, company_id, aid, now),
                )
            conn.commit()
        return self.get_company(owner_id, company_id)

    def get_company_by_widget_token(self, widget_token: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM companies WHERE widget_token = ? AND status = 'active'",
                (widget_token,),
            ).fetchone()
            return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # Public Omnichannel Intake & Embeddable Widget Script
    # ------------------------------------------------------------------
    def ingest_public_message(
        self,
        widget_token: str,
        *,
        channel: str = "website_chat",
        sender_name: str,
        sender_email: str = "",
        sender_phone: str = "",
        subject: str = "",
        body: str,
        rating: int | None = None,
        page_url: str = "",
    ) -> dict[str, Any]:
        comp = self.get_company_by_widget_token(widget_token)
        if comp is None:
            raise LookupError("Company widget token not found or inactive.")
        owner_id = str(comp["owner_id"])
        cid = str(comp["id"])
        now = _now_iso()
        clean_name = sender_name.strip()
        clean_email = sender_email.strip().lower()
        if self._security_guard is not None:
            try:
                self._security_guard.inspect_untrusted_text(
                    owner_id,
                    f"company_desk:{comp['name']}:{channel}",
                    f"{subject}\n{body}",
                )
            except Exception:  # noqa: BLE001
                pass
        clean_phone = sender_phone.strip()
        clean_body = body.strip()
        sentiment, priority = _score_sentiment_and_priority(clean_body, channel, rating)

        with self._db.connect() as conn:
            # Upsert contact by email within company (else by phone/name)
            contact_row = None
            if clean_email:
                contact_row = conn.execute(
                    "SELECT * FROM customer_contacts WHERE owner_id = ? AND company_id = ? AND LOWER(email) = ?",
                    (owner_id, cid, clean_email),
                ).fetchone()
            if contact_row is None and clean_phone:
                contact_row = conn.execute(
                    "SELECT * FROM customer_contacts WHERE owner_id = ? AND company_id = ? AND phone = ?",
                    (owner_id, cid, clean_phone),
                ).fetchone()
            if contact_row is not None:
                contact_id = str(contact_row["id"])
                conn.execute(
                    "UPDATE customer_contacts SET name = ?, last_seen_at = ? WHERE id = ?",
                    (clean_name or contact_row["name"], now, contact_id),
                )
            else:
                contact_id = str(uuid4())
                conn.execute(
                    """
                    INSERT INTO customer_contacts (id, owner_id, company_id, name, email, phone, handle, channel_source, tags_json, notes, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, ?, ?, ?, '', ?, '[]', '', ?, ?)
                    """,
                    (contact_id, owner_id, cid, clean_name, clean_email, clean_phone, channel, now, now),
                )

            # Reuse open website_chat thread for same contact if recent; always open fresh ticket for reviews/forms
            conv_id = None
            if channel == "website_chat":
                existing = conn.execute(
                    """
                    SELECT id FROM customer_conversations
                    WHERE owner_id = ? AND company_id = ? AND contact_id = ? AND channel = 'website_chat' AND status IN ('open', 'pending')
                    ORDER BY updated_at DESC LIMIT 1
                    """,
                    (owner_id, cid, contact_id),
                ).fetchone()
                if existing is not None:
                    conv_id = str(existing["id"])

            if conv_id is None:
                conv_id = str(uuid4())
                auto_subj = subject.strip() or (
                    f"{rating}★ Customer Review" if (channel == "website_review" and rating) else
                    ("Website Inquiry" if channel == "website_form" else "Website Live Chat")
                )
                conn.execute(
                    """
                    INSERT INTO customer_conversations (
                        id, owner_id, company_id, contact_id, channel, subject, status, priority,
                        labels_json, rating, sentiment, page_url, unread_count, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, '[]', ?, ?, ?, 1, ?, ?)
                    """,
                    (conv_id, owner_id, cid, contact_id, channel, auto_subj[:200], priority, rating, sentiment, page_url.strip()[:1000], now, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE customer_conversations
                    SET unread_count = unread_count + 1, updated_at = ?, sentiment = ?,
                        priority = CASE WHEN ? = 'urgent' THEN 'urgent' ELSE priority END
                    WHERE id = ?
                    """,
                    (now, sentiment, priority, conv_id),
                )

            msg_id = str(uuid4())
            conn.execute(
                """
                INSERT INTO customer_messages (id, conversation_id, owner_id, sender_type, sender_name, body, is_private, created_at)
                VALUES (?, ?, ?, 'customer', ?, ?, 0, ?)
                """,
                (msg_id, conv_id, owner_id, clean_name, clean_body, now),
            )
            conn.commit()

        if self._notifications is not None:
            try:
                self._notifications.publish(
                    owner_id,
                    source="company_desk",
                    category="customer_review" if channel == "website_review" else "customer_inquiry",
                    priority=priority,
                    title=f"[{comp['name']}] {'★' * rating + ' ' if rating else ''}New {channel.replace('_', ' ')} from {clean_name}",
                    body=clean_body[:220],
                    reference_type="customer_conversation",
                    reference_id=conv_id,
                    event_key=f"cdesk:{msg_id}",
                )
            except Exception:
                pass
        if self._events is not None:
            try:
                self._events.publish_all(
                    "company_desk.message_received",
                    {
                        "company_id": cid,
                        "company_name": comp["name"],
                        "conversation_id": conv_id,
                        "channel": channel,
                        "priority": priority,
                        "sentiment": sentiment,
                        "rating": rating,
                    },
                )
            except Exception:
                pass
        return {
            "ok": True,
            "company_id": cid,
            "company_name": comp["name"],
            "conversation_id": conv_id,
            "message_id": msg_id,
            "sentiment": sentiment,
            "priority": priority,
        }

    def render_widget_script(self, widget_token: str, base_url: str) -> str | None:
        comp = self.get_company_by_widget_token(widget_token)
        if comp is None:
            return None
        endpoint = f"{base_url.rstrip('/')}/api/v1/company-desk/public/intake/{widget_token}"
        name_js = json.dumps(str(comp["name"]))
        color_js = json.dumps(_normalize_hex_color(str(comp.get("brand_color") or "#4f46e5")))
        ep_js = json.dumps(endpoint)
        return (
            "(function(){if(window.__mardaWidgetLoaded)return;window.__mardaWidgetLoaded=true;"
            f"var NAME={name_js},COLOR={color_js},EP={ep_js};"
            "var btn=document.createElement('button');"
            "btn.textContent='Chat / Review';"
            "btn.style.cssText='position:fixed;right:20px;bottom:20px;z-index:99999;padding:12px 18px;border:0;border-radius:999px;background:'+COLOR+';color:#fff;font:600 14px system-ui,sans-serif;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.22)';"
            "var box=document.createElement('div');"
            "box.style.cssText='display:none;position:fixed;right:20px;bottom:76px;z-index:99999;width:320px;max-width:calc(100vw - 32px);background:#fff;color:#111;border:1px solid #ddd;border-radius:14px;padding:14px;box-shadow:0 16px 40px rgba(0,0,0,.2);font:13px system-ui,sans-serif';"
            "var h=document.createElement('div');h.style.cssText='font-weight:700;margin-bottom:8px;color:'+COLOR;h.textContent=NAME+' — Message & Review';"
            "var sel=document.createElement('select');sel.style.cssText='width:100%;padding:7px;margin-bottom:6px';"
            "[['website_chat','Live Chat / Question'],['website_review','Customer Review (1-5★)'],['website_form','Contact Form']].forEach(function(x){var o=document.createElement('option');o.value=x[0];o.textContent=x[1];sel.appendChild(o);});"
            "var nm=document.createElement('input');nm.placeholder='Your name';nm.style.cssText='width:100%;padding:7px;margin-bottom:6px;box-sizing:border-box';"
            "var em=document.createElement('input');em.placeholder='Your email (optional)';em.style.cssText='width:100%;padding:7px;margin-bottom:6px;box-sizing:border-box';"
            "var rt=document.createElement('select');rt.style.cssText='display:none;width:100%;padding:7px;margin-bottom:6px';"
            "[5,4,3,2,1].forEach(function(n){var o=document.createElement('option');o.value=n;o.textContent=n+' Star(s)';rt.appendChild(o);});"
            "sel.onchange=function(){rt.style.display=sel.value==='website_review'?'block':'none';};"
            "var tx=document.createElement('textarea');tx.placeholder='Write your message or review...';tx.rows=3;tx.style.cssText='width:100%;padding:7px;margin-bottom:8px;box-sizing:border-box';"
            "var st=document.createElement('div');st.style.cssText='font-size:12px;margin-top:6px;color:#047857';"
            "var sub=document.createElement('button');sub.textContent='Send';sub.style.cssText='width:100%;padding:9px;border:0;border-radius:8px;background:'+COLOR+';color:#fff;font-weight:600;cursor:pointer';"
            "sub.onclick=function(){if(!nm.value.trim()||!tx.value.trim()){st.style.color='#b91c1c';st.textContent='Please enter name and message.';return;}sub.disabled=true;"
            "var payload={channel:sel.value,sender_name:nm.value.trim(),sender_email:em.value.trim(),body:tx.value.trim(),page_url:location.href};"
            "if(sel.value==='website_review')payload.rating=Number(rt.value);"
            "fetch(EP,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})"
            ".then(function(r){if(!r.ok)throw new Error('HTTP '+r.status);return r.json();})"
            ".then(function(){st.style.color='#047857';st.textContent='Sent! Thank you.';tx.value='';sub.disabled=false;})"
            ".catch(function(e){st.style.color='#b91c1c';st.textContent='Failed: '+e.message;sub.disabled=false;});};"
            "box.append(h,sel,nm,em,rt,tx,sub,st);"
            "btn.onclick=function(){box.style.display=box.style.display==='none'?'block':'none';};"
            "document.body.append(btn,box);})();"
        )

    # ------------------------------------------------------------------
    # Omnichannel Desk Operations
    # ------------------------------------------------------------------
    def list_conversations(
        self,
        owner_id: str,
        *,
        company_id: str | None = None,
        status: str | None = None,
        channel: str | None = None,
        priority: str | None = None,
        label: str | None = None,
        query: str | None = None,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        clauses = ["cc.owner_id = ?"]
        params: list[Any] = [owner_id]
        if company_id:
            clauses.append("cc.company_id = ?")
            params.append(company_id)
        if status and status != "all":
            clauses.append("cc.status = ?")
            params.append(status)
        if channel:
            clauses.append("cc.channel = ?")
            params.append(channel)
        if priority:
            clauses.append("cc.priority = ?")
            params.append(priority)
        sql = f"""
            SELECT cc.*, ct.name AS contact_name, ct.email AS contact_email, ct.phone AS contact_phone,
                   co.name AS company_name, co.brand_color AS company_color
            FROM customer_conversations cc
            JOIN customer_contacts ct ON ct.id = cc.contact_id
            JOIN companies co ON co.id = cc.company_id
            WHERE {' AND '.join(clauses)}
            ORDER BY cc.updated_at DESC
            LIMIT ?
        """
        params.append(max(1, min(200, int(limit))))
        q = (query or "").strip().lower()
        lbl_filter = (label or "").strip().lower()
        out: list[dict[str, Any]] = []
        with self._db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            for r in rows:
                d = dict(r)
                labels = _parse_json_list(d.pop("labels_json", "[]"))
                d["labels"] = labels
                last_msg = conn.execute(
                    "SELECT body, sender_type, sender_name, is_private, created_at FROM customer_messages WHERE conversation_id = ? ORDER BY created_at DESC LIMIT 1",
                    (d["id"],),
                ).fetchone()
                d["last_message"] = dict(last_msg) if last_msg is not None else None
                if lbl_filter and lbl_filter not in [x.lower() for x in labels]:
                    continue
                if q:
                    hay = f"{d.get('subject','')} {d.get('contact_name','')} {d.get('contact_email','')} {d.get('company_name','')} {(d['last_message'] or {}).get('body','')}".lower()
                    if q not in hay:
                        continue
                out.append(d)
        return out

    def _resolve_linked_social_item(
        self,
        owner_id: str,
        company_id: str,
        conversation_id: str,
    ) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            linked_accts = [
                str(r["social_account_id"])
                for r in conn.execute(
                    "SELECT social_account_id FROM company_channel_links WHERE owner_id = ? AND company_id = ?",
                    (owner_id, company_id),
                ).fetchall()
            ]
            if linked_accts:
                placeholders = ", ".join("?" for _ in linked_accts)
                rows = conn.execute(
                    f"SELECT id, account_id, platform, item_type FROM social_inbox_items WHERE owner_id = ? AND account_id IN ({placeholders})",
                    (owner_id, *linked_accts),
                ).fetchall()
            else:
                rows = []
            for r in rows:
                cand = str(uuid5(NAMESPACE_URL, f"marda-desk:{owner_id}:{company_id}:{r['id']}"))
                if cand == conversation_id:
                    return dict(r)
            # Fallback across all owner inbox items in case account was unlinked after sync
            all_rows = conn.execute(
                "SELECT id, account_id, platform, item_type FROM social_inbox_items WHERE owner_id = ?",
                (owner_id,),
            ).fetchall()
            for r in all_rows:
                cand = str(uuid5(NAMESPACE_URL, f"marda-desk:{owner_id}:{company_id}:{r['id']}"))
                if cand == conversation_id:
                    return dict(r)
        return None

    def get_conversation_detail(self, owner_id: str, conversation_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                """
                SELECT cc.*, ct.name AS contact_name, ct.email AS contact_email, ct.phone AS contact_phone,
                       ct.notes AS contact_notes, ct.tags_json AS contact_tags_json,
                       co.name AS company_name, co.brand_color AS company_color, co.website_url AS company_website,
                       co.description AS company_description
                FROM customer_conversations cc
                JOIN customer_contacts ct ON ct.id = cc.contact_id
                JOIN companies co ON co.id = cc.company_id
                WHERE cc.id = ? AND cc.owner_id = ?
                """,
                (conversation_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["labels"] = _parse_json_list(d.pop("labels_json", "[]"))
            d["contact_tags"] = _parse_json_list(d.pop("contact_tags_json", "[]"))
            msgs = conn.execute(
                "SELECT * FROM customer_messages WHERE conversation_id = ? ORDER BY created_at ASC",
                (conversation_id,),
            ).fetchall()
            d["messages"] = [dict(m) for m in msgs]
        d["linked_social_item_id"] = None
        d["linked_social_platform"] = ""
        d["linked_social_item_type"] = ""
        if d.get("channel") in {"email", "social"}:
            linked = self._resolve_linked_social_item(owner_id, str(d["company_id"]), conversation_id)
            if linked is not None:
                d["linked_social_item_id"] = str(linked["id"])
                d["linked_social_platform"] = str(linked["platform"])
                d["linked_social_item_type"] = str(linked["item_type"])
        return d

    def send_live_reply(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        body: str,
        approved: bool = False,
        sender_name: str = "Owner",
    ) -> dict[str, Any] | None:
        if not approved:
            raise ValueError("Explicit owner approval is required before sending an external reply.")
        detail = self.get_conversation_detail(owner_id, conversation_id)
        if detail is None:
            return None
        if self._social is None:
            raise ValueError("Social Hub service is unavailable.")
        linked_id = detail.get("linked_social_item_id")
        if not linked_id:
            raise ValueError(
                "This conversation is not linked to an external Gmail/Social inbox item. Use Send Reply to save locally."
            )
        clean_body = body.strip()
        if not clean_body:
            raise ValueError("Reply body cannot be empty.")
        item_type = str(detail.get("linked_social_item_type") or "")
        reply_mode = "private" if item_type in {"email", "direct_message"} else "public"
        draft = self._social.create_response_draft(
            owner_id,
            str(linked_id),
            style="professional",
            reply_mode=reply_mode,
            custom_text=clean_body,
        )
        sent = self._social.send_approved_response(owner_id, str(draft["id"]), approve_now=True)
        if not sent or sent.get("status") != "sent":
            err_msg = (sent or {}).get("error") or (sent or {}).get("last_error") or "External delivery did not complete."
            raise RuntimeError(str(err_msg))
        updated_detail = self.add_message(
            owner_id,
            conversation_id,
            body=clean_body,
            is_private=False,
            sender_name=sender_name,
        )
        return {
            "delivered": True,
            "platform": str(detail.get("linked_social_platform") or detail.get("channel")),
            "social_response_id": str(sent["id"]),
            "external_reply_id": str(sent.get("external_reply_id") or sent.get("sent_external_id") or ""),
            "conversation": updated_detail or detail,
        }

    def add_message(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        body: str,
        is_private: bool = False,
        sender_name: str = "Owner",
    ) -> dict[str, Any] | None:
        now = _now_iso()
        with self._db.connect() as conn:
            conv = conn.execute(
                "SELECT * FROM customer_conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ).fetchone()
            if conv is None:
                return None
            msg_id = str(uuid4())
            s_type = "private_note" if is_private else "agent"
            conn.execute(
                """
                INSERT INTO customer_messages (id, conversation_id, owner_id, sender_type, sender_name, body, is_private, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, conversation_id, owner_id, s_type, sender_name.strip() or "Owner", body.strip(), 1 if is_private else 0, now),
            )
            if not is_private:
                conn.execute(
                    """
                    UPDATE customer_conversations
                    SET unread_count = 0,
                        first_response_at = COALESCE(first_response_at, ?),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, conversation_id),
                )
            else:
                conn.execute("UPDATE customer_conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
            conn.commit()
        return self.get_conversation_detail(owner_id, conversation_id)

    def update_conversation(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        status: str | None = None,
        priority: str | None = None,
        labels: list[str] | None = None,
        csat_score: int | None = None,
    ) -> dict[str, Any] | None:
        now = _now_iso()
        sets = ["updated_at = ?"]
        params: list[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            params.append(status)
            if status == "resolved":
                sets.append("resolved_at = ?")
                params.append(now)
        if priority is not None:
            sets.append("priority = ?")
            params.append(priority)
        if labels is not None:
            sets.append("labels_json = ?")
            params.append(json.dumps(list(dict.fromkeys(str(x).strip() for x in labels if str(x).strip()))))
        if csat_score is not None:
            sets.append("csat_score = ?")
            params.append(int(csat_score))
        params.extend([conversation_id, owner_id])
        with self._db.connect() as conn:
            cur = conn.execute(
                f"UPDATE customer_conversations SET {', '.join(sets)} WHERE id = ? AND owner_id = ?",
                params,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_conversation_detail(owner_id, conversation_id)

    def list_contacts(self, owner_id: str, *, company_id: str | None = None, query: str | None = None) -> list[dict[str, Any]]:
        clauses = ["ct.owner_id = ?"]
        params: list[Any] = [owner_id]
        if company_id:
            clauses.append("ct.company_id = ?")
            params.append(company_id)
        with self._db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT ct.*, co.name AS company_name,
                       (SELECT COUNT(*) FROM customer_conversations cc WHERE cc.contact_id = ct.id) AS ticket_count
                FROM customer_contacts ct
                JOIN companies co ON co.id = ct.company_id
                WHERE {' AND '.join(clauses)}
                ORDER BY ct.last_seen_at DESC
                LIMIT 200
                """,
                params,
            ).fetchall()
        q = (query or "").strip().lower()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["tags"] = _parse_json_list(d.pop("tags_json", "[]"))
            if q and q not in f"{d['name']} {d['email']} {d['phone']} {d['notes']}".lower():
                continue
            out.append(d)
        return out

    def update_contact(self, owner_id: str, contact_id: str, *, notes: str | None = None, tags: list[str] | None = None) -> dict[str, Any] | None:
        sets: list[str] = []
        params: list[Any] = []
        if notes is not None:
            sets.append("notes = ?")
            params.append(notes.strip())
        if tags is not None:
            sets.append("tags_json = ?")
            params.append(json.dumps(list(dict.fromkeys(str(x).strip() for x in tags if str(x).strip()))))
        if not sets:
            return None
        params.extend([contact_id, owner_id])
        with self._db.connect() as conn:
            cur = conn.execute(
                f"UPDATE customer_contacts SET {', '.join(sets)} WHERE id = ? AND owner_id = ?",
                params,
            )
            conn.commit()
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM customer_contacts WHERE id = ? AND owner_id = ?", (contact_id, owner_id)).fetchone()
            if row is None:
                return None
            d = dict(row)
            d["tags"] = _parse_json_list(d.pop("tags_json", "[]"))
            return d

    def list_canned_responses(self, owner_id: str, *, company_id: str | None = None) -> list[dict[str, Any]]:
        self._ensure_default_canned(owner_id)
        with self._db.connect() as conn:
            if company_id:
                rows = conn.execute(
                    "SELECT * FROM canned_responses WHERE owner_id = ? AND (company_id IS NULL OR company_id = ?) ORDER BY short_code ASC",
                    (owner_id, company_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM canned_responses WHERE owner_id = ? ORDER BY short_code ASC",
                    (owner_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def create_canned_response(
        self,
        owner_id: str,
        *,
        short_code: str,
        title: str,
        content: str,
        company_id: str | None = None,
    ) -> dict[str, Any]:
        cid = str(uuid4())
        clean_code = re.sub(r"[^a-zA-Z0-9_-]+", "", short_code.strip().lstrip("/")).lower()[:40]
        if not clean_code:
            raise ValueError("Short code must contain letters or numbers.")
        now = _now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO canned_responses (id, owner_id, company_id, short_code, title, content, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cid, owner_id, company_id or None, clean_code, title.strip(), content.strip(), now, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM canned_responses WHERE id = ?", (cid,)).fetchone()
            return dict(row)

    def delete_canned_response(self, owner_id: str, response_id: str) -> bool:
        with self._db.connect() as conn:
            cur = conn.execute("DELETE FROM canned_responses WHERE id = ? AND owner_id = ?", (response_id, owner_id))
            conn.commit()
            return cur.rowcount > 0

    def ai_draft_reply(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        style: str = "professional",
        gemini_agent: Any | None = None,
    ) -> dict[str, Any] | None:
        detail = self.get_conversation_detail(owner_id, conversation_id)
        if detail is None:
            return None
        public_msgs = [m for m in detail.get("messages", []) if not m.get("is_private")]
        thread_txt = "\n".join(f"{m['sender_type'].upper()} ({m['sender_name']}): {m['body']}" for m in public_msgs[-10:])
        fallback = (
            f"Hello {detail['contact_name']},\n\n"
            f"Thank you for contacting {detail['company_name']}. We have reviewed your message and are happy to help."
            + (" We really appreciate your feedback!" if detail.get("channel") == "website_review" else " Could you share any extra details so we can assist right away?")
            + f"\n\nBest regards,\n{detail['company_name']} Team"
        )
        if gemini_agent is None:
            return {"draft": fallback, "ai_powered": False, "style": style}
        prompt = (
            f"Write a {style}, helpful customer support reply for {detail['company_name']}.\n"
            + (f"Company info: {detail.get('company_description')}\n" if detail.get("company_description") else "")
            + f"Channel: {detail['channel']} | Sentiment: {detail['sentiment']} | Rating: {detail.get('rating') or 'N/A'}\n"
            f"Conversation:\n{thread_txt}\n\n"
            "Respond with ONLY the reply text ready to send (no subject line, no markdown fences, do not invent prices or promises)."
        )
        txt = _invoke_gemini_text(
            gemini_agent,
            prompt=prompt,
            system_instruction="You are a polite, accurate customer support representative.",
            temperature=0.35,
            max_output_tokens=700,
        )
        if txt:
            return {"draft": txt, "ai_powered": True, "style": style}
        return {"draft": fallback, "ai_powered": False, "style": style}

    def ai_triage_conversation(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        apply_changes: bool = True,
        gemini_agent: Any | None = None,
    ) -> dict[str, Any] | None:
        detail = self.get_conversation_detail(owner_id, conversation_id)
        if detail is None:
            return None
        public_msgs = [m for m in detail.get("messages", []) if not m.get("is_private")]
        combined_body = "\n".join(str(m.get("body") or "") for m in public_msgs if m.get("sender_type") == "customer") or str(detail.get("subject") or "")
        base_sent, base_prio = _score_sentiment_and_priority(combined_body, str(detail.get("channel") or "website_chat"), detail.get("rating"))
        existing_labels = list(detail.get("labels") or [])
        base_labels = list(dict.fromkeys([*existing_labels, str(detail.get("channel") or "inquiry").replace("website_", "")]))[:6]
        summary = combined_body.replace("\n", " ").strip()[:240] or f"Customer inquiry on {detail.get('channel')}."
        next_action = (
            "Respond immediately and address the customer's concern."
            if base_prio == "urgent" or base_sent == "negative"
            else "Review message details and send a helpful reply."
        )
        sentiment = base_sent
        priority = base_prio
        labels = base_labels
        ai_powered = False

        if gemini_agent is not None:
            thread_txt = "\n".join(f"{m['sender_type'].upper()} ({m['sender_name']}): {m['body']}" for m in public_msgs[-10:])
            prompt = (
                f"Triage this customer conversation for company '{detail['company_name']}'.\n"
                "Respond ONLY with valid JSON containing keys:\n"
                '- "sentiment": "positive" | "neutral" | "negative"\n'
                '- "priority": "low" | "normal" | "high" | "urgent"\n'
                '- "labels": array of 1-4 concise lowercase tags (e.g. ["pricing", "partnership", "bug"])\n'
                '- "summary": 1-2 concise sentences summarizing what the customer wants\n'
                '- "next_action": 1 concrete recommended next step\n\n'
                f"Channel: {detail['channel']} | Rating: {detail.get('rating') or 'N/A'}\n"
                f"Subject: {detail.get('subject') or ''}\n"
                f"Thread:\n{thread_txt[:3500]}"
            )
            txt = _invoke_gemini_text(
                gemini_agent,
                prompt=prompt,
                system_instruction="You are MARDA's customer support triage specialist. Return valid JSON only.",
                temperature=0.15,
                max_output_tokens=500,
                response_mime_type="application/json",
            )
            if txt and "{" in txt and "}" in txt:
                try:
                    parsed = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
                    if isinstance(parsed, dict):
                        p_sent = str(parsed.get("sentiment") or "").strip().lower()
                        if p_sent in {"positive", "neutral", "negative"}:
                            sentiment = p_sent
                        p_prio = str(parsed.get("priority") or "").strip().lower()
                        if p_prio in {"low", "normal", "high", "urgent"}:
                            priority = p_prio
                        if isinstance(parsed.get("labels"), list):
                            cleaned = [re.sub(r"[^a-zA-Z0-9_-]+", "-", str(x).strip().lower()).strip("-") for x in parsed["labels"]]
                            labels = list(dict.fromkeys([*existing_labels, *[c for c in cleaned if c]]))[:6]
                        if str(parsed.get("summary") or "").strip():
                            summary = str(parsed["summary"]).strip()[:400]
                        if str(parsed.get("next_action") or "").strip():
                            next_action = str(parsed["next_action"]).strip()[:300]
                        ai_powered = True
                except ValueError as exc:
                    logger.warning("CompanyDesk AI triage JSON parse failed: %s", exc)

        updated = detail
        if apply_changes:
            with self._db.connect() as conn:
                conn.execute(
                    """
                    UPDATE customer_conversations
                    SET sentiment = ?, priority = ?, labels_json = ?, updated_at = ?
                    WHERE id = ? AND owner_id = ?
                    """,
                    (sentiment, priority, json.dumps(labels), _now_iso(), conversation_id, owner_id),
                )
                conn.commit()
            updated = self.get_conversation_detail(owner_id, conversation_id) or detail

        return {
            "conversation_id": conversation_id,
            "sentiment": sentiment,
            "priority": priority,
            "labels": labels,
            "summary": summary,
            "next_action": next_action,
            "ai_powered": ai_powered,
            "applied": apply_changes,
            "conversation": updated,
        }

    def ai_summarize_contact(
        self,
        owner_id: str,
        contact_id: str,
        *,
        save_to_notes: bool = True,
        gemini_agent: Any | None = None,
    ) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            ct = conn.execute(
                """
                SELECT ct.*, co.name AS company_name
                FROM customer_contacts ct
                JOIN companies co ON co.id = ct.company_id
                WHERE ct.id = ? AND ct.owner_id = ?
                """,
                (contact_id, owner_id),
            ).fetchone()
            if ct is None:
                return None
            convs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, channel, subject, status, priority, rating, sentiment, created_at FROM customer_conversations WHERE owner_id = ? AND contact_id = ? ORDER BY updated_at DESC LIMIT 15",
                    (owner_id, contact_id),
                ).fetchall()
            ]
            msgs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT m.body, cc.channel, cc.rating
                    FROM customer_messages m
                    JOIN customer_conversations cc ON cc.id = m.conversation_id
                    WHERE cc.owner_id = ? AND cc.contact_id = ? AND m.sender_type = 'customer'
                    ORDER BY m.created_at DESC LIMIT 12
                    """,
                    (owner_id, contact_id),
                ).fetchall()
            ]

        channels = sorted({str(c.get("channel") or "") for c in convs if c.get("channel")})
        ratings = [int(c["rating"]) for c in convs if c.get("rating") is not None]
        open_cnt = sum(1 for c in convs if c.get("status") in {"open", "pending"})
        fallback = (
            f"{ct['name']} ({ct['company_name']}): {len(convs)} conversation(s) "
            f"({open_cnt} open) across {', '.join(channels) or 'none'}"
            + (f"; avg review rating {round(sum(ratings)/len(ratings), 1)}★." if ratings else ".")
        )
        summary = fallback
        ai_powered = False

        if gemini_agent is not None:
            hist = "\n".join(
                f"- [{m['channel']}, rating={m.get('rating') or '-'}]: {str(m['body'])[:220]}"
                for m in msgs[:10]
            )
            prompt = (
                f"Write a concise 2-3 sentence CRM profile & follow-up summary for customer '{ct['name']}' "
                f"at company '{ct['company_name']}'. Ground strictly in the real history below.\n"
                f"Email: {ct['email'] or 'N/A'} | Tickets: {len(convs)} ({open_cnt} open) | Channels: {', '.join(channels) or 'none'}\n"
                f"Recent customer messages:\n{hist or 'No messages yet.'}\n"
                "Respond with plain text only (no markdown headings)."
            )
            txt = _invoke_gemini_text(
                gemini_agent,
                prompt=prompt,
                system_instruction="You are MARDA's CRM analyst. Never invent facts or contact details.",
                temperature=0.25,
                max_output_tokens=300,
            )
            if txt:
                summary = txt[:1500]
                ai_powered = True

        updated = dict(ct)
        if save_to_notes:
            updated = self.update_contact(owner_id, contact_id, notes=summary) or updated
        else:
            updated["tags"] = _parse_json_list(updated.pop("tags_json", "[]"))

        return {
            "contact_id": contact_id,
            "summary": summary,
            "ai_powered": ai_powered,
            "saved": save_to_notes,
            "contact": updated,
        }

    def sync_linked_channels(
        self,
        owner_id: str,
        *,
        company_id: str | None = None,
        limit_per_account: int = 30,
    ) -> dict[str, Any]:
        """Import linked Social Hub emails & messages into customer_conversations idempotently."""
        if self._social is None:
            return {
                "imported": 0,
                "skipped": 0,
                "companies_synced": 0,
                "linked_accounts_checked": 0,
                "message": "Social Hub service unavailable.",
            }
        companies = self.list_companies(owner_id)
        if company_id:
            companies = [c for c in companies if str(c["id"]) == str(company_id)]
        if not companies:
            return {
                "imported": 0,
                "skipped": 0,
                "companies_synced": 0,
                "linked_accounts_checked": 0,
                "message": "No matching company found.",
            }

        imported = 0
        skipped = 0
        checked = 0
        email_re = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

        for comp in companies:
            cid = str(comp["id"])
            linked_ids = list(comp.get("linked_account_ids") or [])
            if not linked_ids:
                continue
            for aid in linked_ids:
                checked += 1
                try:
                    items = self._social.list_inbox(owner_id, account_id=aid, limit=limit_per_account)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("CompanyDesk sync failed for account %s: %s", aid, exc)
                    continue
                with self._db.connect() as conn:
                    for it in items:
                        item_id = str(it.get("id") or "")
                        if not item_id:
                            continue
                        conv_id = str(uuid5(NAMESPACE_URL, f"marda-desk:{owner_id}:{cid}:{item_id}"))
                        exists = conn.execute(
                            "SELECT 1 FROM customer_conversations WHERE id = ?",
                            (conv_id,),
                        ).fetchone()
                        if exists is not None:
                            skipped += 1
                            continue
                        plat = str(it.get("platform") or "social").lower()
                        itype = str(it.get("item_type") or "message").lower()
                        desk_channel = "email" if (plat == "gmail" or itype == "email") else "social"
                        sender_name = str(it.get("sender_name") or it.get("sender_handle") or "Customer").strip()[:160]
                        sender_handle = str(it.get("sender_handle") or "").strip()[:180]
                        email_match = email_re.search(f"{sender_handle} {sender_name}")
                        sender_email = email_match.group(0).lower() if email_match else ""
                        body_txt = str(it.get("body") or "").strip() or "(Empty message)"
                        subject_txt = str(it.get("related_post_excerpt") or f"{plat.title()} {itype.replace('_', ' ')}").strip()[:200]
                        is_read = bool(it.get("is_read"))
                        raw_prio = str(it.get("priority") or "normal").lower()
                        prio = raw_prio if raw_prio in {"low", "normal", "high", "urgent"} else "normal"
                        raw_sent = str(it.get("sentiment") or "neutral").lower()
                        sent = raw_sent if raw_sent in {"positive", "neutral", "negative"} else "neutral"
                        src_url = str(it.get("original_url") or "")[:1000]
                        recv_at = str(it.get("received_at") or _now_iso())

                        contact_row = None
                        if sender_email:
                            contact_row = conn.execute(
                                "SELECT id FROM customer_contacts WHERE owner_id = ? AND company_id = ? AND LOWER(email) = ?",
                                (owner_id, cid, sender_email),
                            ).fetchone()
                        if contact_row is None and sender_handle:
                            contact_row = conn.execute(
                                "SELECT id FROM customer_contacts WHERE owner_id = ? AND company_id = ? AND handle = ?",
                                (owner_id, cid, sender_handle),
                            ).fetchone()
                        if contact_row is not None:
                            contact_id = str(contact_row["id"])
                            conn.execute(
                                "UPDATE customer_contacts SET last_seen_at = ? WHERE id = ?",
                                (recv_at, contact_id),
                            )
                        else:
                            contact_id = str(uuid4())
                            conn.execute(
                                """
                                INSERT INTO customer_contacts (id, owner_id, company_id, name, email, handle, channel_source, first_seen_at, last_seen_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (contact_id, owner_id, cid, sender_name, sender_email, sender_handle, desk_channel, recv_at, recv_at),
                            )

                        labels = list(dict.fromkeys([plat, itype.replace("_", "-")]))
                        conn.execute(
                            """
                            INSERT INTO customer_conversations (
                                id, owner_id, company_id, contact_id, channel, subject, status, priority,
                                labels_json, rating, sentiment, page_url, unread_count, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
                            """,
                            (
                                conv_id,
                                owner_id,
                                cid,
                                contact_id,
                                desk_channel,
                                subject_txt,
                                "resolved" if is_read else "open",
                                prio,
                                json.dumps(labels),
                                sent,
                                src_url,
                                0 if is_read else 1,
                                recv_at,
                                recv_at,
                            ),
                        )
                        conn.execute(
                            """
                            INSERT INTO customer_messages (id, conversation_id, owner_id, sender_type, sender_name, body, is_private, created_at)
                            VALUES (?, ?, ?, 'customer', ?, ?, 0, ?)
                            """,
                            (str(uuid4()), conv_id, owner_id, sender_name, body_txt[:8000], recv_at),
                        )
                        imported += 1
                    conn.commit()

        return {
            "imported": imported,
            "skipped": skipped,
            "companies_synced": len(companies),
            "linked_accounts_checked": checked,
        }

    # ------------------------------------------------------------------
    # Live Website Health Tracker & Combined Company Intelligence
    # ------------------------------------------------------------------
    def check_company_website(
        self,
        owner_id: str,
        company_id: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any] | None:
        comp = self.get_company(owner_id, company_id)
        if comp is None:
            return None
        url = str(comp.get("website_url") or "").strip()
        if not url:
            raise ValueError("Add a website URL to this company before running a website check.")

        now = _now_iso()
        status_code: int | None = None
        elapsed_ms: int | None = None
        title = ""
        meta_desc = ""
        excerpt = ""
        ssl_ok = 1 if url.lower().startswith("https://") else 0
        error_msg = ""

        t0 = time.monotonic()
        try:
            if http_client is not None:
                resp = http_client.get(url, follow_redirects=True, timeout=8.0)
            else:
                with httpx.Client(follow_redirects=True, timeout=8.0, headers={"User-Agent": "MARDA-CompanyDesk/1.0"}) as cli:
                    resp = cli.get(url)
            elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
            status_code = int(resp.status_code)
            ssl_ok = 1 if str(resp.url).lower().startswith("https://") else 0
            body = resp.text[:250_000]
            tm = re.search(r"(?is)<title[^>]*>(.*?)</title>", body)
            if tm:
                title = re.sub(r"\s+", " ", html.unescape(tm.group(1))).strip()[:200]
            mm = re.search(r'(?is)<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']', body)
            if not mm:
                mm = re.search(r'(?is)<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']description["\']', body)
            if mm:
                meta_desc = re.sub(r"\s+", " ", html.unescape(mm.group(1))).strip()[:400]
            excerpt = _strip_html_text(body)[:800]
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
            error_msg = str(exc)[:300]

        chk_id = str(uuid4())
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO company_website_checks (
                    id, company_id, owner_id, checked_url, http_status, response_ms,
                    page_title, meta_description, ssl_ok, content_excerpt, error, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (chk_id, company_id, owner_id, url, status_code, elapsed_ms, title, meta_desc, ssl_ok, excerpt, error_msg, now),
            )
            conn.commit()
        return {
            "id": chk_id,
            "company_id": company_id,
            "checked_url": url,
            "http_status": status_code,
            "response_ms": elapsed_ms,
            "page_title": title,
            "meta_description": meta_desc,
            "ssl_ok": bool(ssl_ok),
            "content_excerpt": excerpt,
            "error": error_msg,
            "checked_at": now,
        }

    def analyze_company(
        self,
        owner_id: str,
        company_id: str,
        *,
        gemini_agent: Any | None = None,
    ) -> dict[str, Any] | None:
        comp = self.get_company(owner_id, company_id)
        if comp is None:
            return None

        with self._db.connect() as conn:
            convs = [
                dict(r)
                for r in conn.execute(
                    "SELECT channel, status, priority, rating, sentiment, subject, created_at FROM customer_conversations WHERE owner_id = ? AND company_id = ?",
                    (owner_id, company_id),
                ).fetchall()
            ]
            recent_texts = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT m.body, cc.channel, cc.rating, cc.sentiment
                    FROM customer_messages m
                    JOIN customer_conversations cc ON cc.id = m.conversation_id
                    WHERE cc.owner_id = ? AND cc.company_id = ? AND m.sender_type = 'customer'
                    ORDER BY m.created_at DESC LIMIT 20
                    """,
                    (owner_id, company_id),
                ).fetchall()
            ]

        ratings = [int(c["rating"]) for c in convs if c.get("rating") is not None]
        rating_hist = {str(star): sum(1 for r in ratings if r == star) for star in range(1, 6)}
        sentiments = {
            "positive": sum(1 for c in convs if c.get("sentiment") == "positive"),
            "neutral": sum(1 for c in convs if c.get("sentiment") == "neutral"),
            "negative": sum(1 for c in convs if c.get("sentiment") == "negative"),
        }
        status_counts = {
            "open": sum(1 for c in convs if c.get("status") == "open"),
            "pending": sum(1 for c in convs if c.get("status") == "pending"),
            "snoozed": sum(1 for c in convs if c.get("status") == "snoozed"),
            "resolved": sum(1 for c in convs if c.get("status") == "resolved"),
        }

        # Aggregate linked Social Hub accounts & messages
        linked_ids = set(comp.get("linked_account_ids") or [])
        social_summary: dict[str, Any] = {
            "linked_accounts": len(linked_ids),
            "total_messages": 0,
            "unread_count": 0,
            "urgent_count": 0,
            "by_platform": {},
            "sample_excerpts": [],
        }
        if linked_ids and self._social is not None:
            try:
                all_accts = {str(a["id"]): a for a in self._social.list_accounts(owner_id)}
                for aid in linked_ids:
                    acc = all_accts.get(aid)
                    if not acc:
                        continue
                    plat = str(acc.get("platform") or "other")
                    items = self._social.list_inbox(owner_id, account_id=aid, limit=50)
                    p_entry = social_summary["by_platform"].setdefault(plat, {"total": 0, "unread": 0, "urgent": 0})
                    p_entry["total"] += len(items)
                    social_summary["total_messages"] += len(items)
                    for it in items:
                        if not it.get("is_read"):
                            p_entry["unread"] += 1
                            social_summary["unread_count"] += 1
                        if str(it.get("priority") or "").lower() in {"urgent", "high"}:
                            p_entry["urgent"] += 1
                            social_summary["urgent_count"] += 1
                        if len(social_summary["sample_excerpts"]) < 8:
                            social_summary["sample_excerpts"].append(
                                f"[{plat}] {it.get('sender_name', '')}: {str(it.get('body') or '')[:140]}"
                            )
            except Exception:
                pass

        avg_rating = round(sum(ratings) / len(ratings), 2) if ratings else None
        measured_facts = {
            "company_name": comp["name"],
            "website_url": comp["website_url"],
            "latest_website_check": comp.get("latest_website_check"),
            "total_desk_tickets": len(convs),
            "status_counts": status_counts,
            "review_count": len(ratings),
            "avg_rating": avg_rating,
            "rating_histogram": rating_hist,
            "sentiments": sentiments,
            "social": social_summary,
        }

        recs = []
        if status_counts["open"] > 0:
            recs.append(f"Respond to {status_counts['open']} open customer conversation(s).")
        if sentiments["negative"] > 0:
            recs.append(f"Investigate {sentiments['negative']} negative customer message(s)/review(s) urgently.")
        if comp.get("latest_website_check") and (comp["latest_website_check"].get("error") or (comp["latest_website_check"].get("http_status") or 0) >= 400):
            recs.append("Check website availability — latest probe reported an error.")
        if social_summary["unread_count"] > 0:
            recs.append(f"Triage {social_summary['unread_count']} unread linked social message(s).")
        if not recs:
            recs.append("Healthy state — keep monitoring incoming reviews, website status, and linked social channels.")

        report_summary = (
            f"{comp['name']}: {len(convs)} desk conversation(s) ({status_counts['open']} open), "
            f"{len(ratings)} review(s)"
            + (f" (avg {avg_rating}★)" if avg_rating is not None else "")
            + f", {social_summary['total_messages']} linked social message(s) ({social_summary['unread_count']} unread)."
        )
        ai_powered = False
        key_themes: list[str] = []
        if gemini_agent is not None:
            cust_samples = "\n".join(
                f"- ({t['channel']}, {t['sentiment']}, {t.get('rating') or '-'}★): {str(t['body'])[:180]}"
                for t in recent_texts[:12]
            )
            soc_samples = "\n".join(f"- {s}" for s in social_summary["sample_excerpts"][:8])
            prompt = (
                f"Produce a concise executive customer & social intelligence report for company '{comp['name']}'.\n"
                "Respond ONLY with valid JSON containing keys:\n"
                '- "executive_summary": 2-3 sentences grounded strictly in the provided data\n'
                '- "key_themes": list of 2-5 short topic/theme strings seen in feedback or social messages\n'
                '- "recommendations": list of 2-4 concrete action items\n\n'
                f"Measured metrics:\n{json.dumps(measured_facts)}\n\n"
                f"Recent customer messages/reviews:\n{cust_samples or 'None yet.'}\n\n"
                f"Recent linked social messages:\n{soc_samples or 'None linked/synced yet.'}"
            )
            txt = _invoke_gemini_text(
                gemini_agent,
                prompt=prompt,
                system_instruction="You are MARDA's company intelligence analyst. Never invent metrics or fake reviews. Output JSON only.",
                temperature=0.25,
                max_output_tokens=900,
                response_mime_type="application/json",
            )
            if txt and "{" in txt and "}" in txt:
                try:
                    parsed = json.loads(txt[txt.find("{") : txt.rfind("}") + 1])
                    if isinstance(parsed, dict):
                        if parsed.get("executive_summary"):
                            report_summary = str(parsed["executive_summary"]).strip()
                        if isinstance(parsed.get("key_themes"), list):
                            key_themes = [str(x).strip() for x in parsed["key_themes"][:6] if str(x).strip()]
                        if isinstance(parsed.get("recommendations"), list):
                            recs = [str(x).strip() for x in parsed["recommendations"][:5] if str(x).strip()]
                        ai_powered = True
                except ValueError as exc:
                    logger.warning("CompanyDesk analysis JSON parse failed: %s", exc)

        return {
            "measured_facts": measured_facts,
            "executive_summary": report_summary,
            "key_themes": key_themes,
            "recommendations": recs,
            "ai_powered": ai_powered,
            "generated_at": _now_iso(),
        }
