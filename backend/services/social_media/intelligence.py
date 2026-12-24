from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any

from backend.database.connection import DatabaseService


RESPONSE_STYLES = (
    "professional",
    "friendly",
    "concise",
    "detailed",
    "technical",
    "appreciative",
    "diplomatic",
    "business",
)

HARD_BLOCKED_RISK_CATEGORIES = (
    "legal_threat",
    "medical_advice",
    "sensitive_pii",
    "financial_commitment",
    "serious_complaint",
    "security_incident",
    "ambiguous_high_risk",
)

_RISK_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("legal_threat", ("lawsuit", "sue ", "attorney", "lawyer", "legal action", "gdpr violation", "cease and desist", "court", "subpoena")),
    ("medical_advice", ("dosage", "diagnose", "prescription", "medication", "symptom", "medical advice", "should i take", "chest pain", "treatment plan")),
    ("sensitive_pii", ("ssn", "social security", "credit card", "bank account", "password", "passport number", "cvv", "pin code")),
    ("financial_commitment", ("refund $", "wire transfer", "invoice", "contract price", "guarantee return", "compensate", "binding quote", "payment dispute")),
    ("serious_complaint", ("fraud", "scam", "unacceptable", "worst experience", "report you", "terrible service", "broken promise", "harassment")),
    ("security_incident", ("data breach", "hacked", "compromised", "vulnerability", "leaked", "unauthorized access", "phishing")),
)

_POSITIVE_WORDS = {"great", "love", "awesome", "helpful", "excellent", "thanks", "thank", "amazing", "clear", "brilliant", "impressed", "appreciate", "wonderful"}
_NEGATIVE_WORDS = {"bad", "broken", "hate", "terrible", "issue", "problem", "disappointed", "wrong", "confusing", "slow", "fail", "failed", "awful", "frustrated"}
_HARMFUL_WORDS = {"scam", "fraud", "idiot", "stupid", "threat", "kill", "attack", "abuse"}
_SPAM_PATTERNS = ("buy followers", "crypto giveaway", "dm for promo", "click my bio", "100x returns", "whatsapp me +")
_OPPORTUNITY_WORDS = ("collaborate", "collaboration", "partnership", "sponsor", "consulting", "project", "hire", "speaking", "opportunity", "business", "proposal", "demo", "pricing", "enquiry", "inquiry")
_TECHNICAL_WORDS = {"api", "sensor", "calibration", "latency", "firmware", "signal", "electrode", "algorithm", "model", "architecture", "protocol", "biomedical", "eeg", "ecg", "python", "integration"}

_STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "from", "have", "your", "about",
    "what", "when", "where", "which", "would", "could", "should", "there", "their",
    "they", "been", "being", "into", "more", "some", "just", "like", "very", "also",
    "will", "hello", "thanks", "thank", "please", "really", "post", "video",
}


class SocialIntelligenceEngine:
    """Context-aware analysis, response drafting, content adaptation, and audience insights."""

    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def get_owner_profile(self, owner_id: str) -> dict[str, Any]:
        with self._database.connect() as connection:
            row = connection.execute(
                """
                SELECT professional_bio, expertise_topics_json, default_tone,
                       platform_tones_json, signature_notes, updated_at
                FROM social_owner_profile
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
        if row is None:
            return {
                "professional_bio": "Founder & builder focused on thoughtful technical and professional work.",
                "expertise_topics": [],
                "default_tone": "professional",
                "platform_tones": {
                    "linkedin": "professional",
                    "x": "concise",
                    "instagram": "friendly",
                    "youtube": "detailed",
                    "gmail": "business",
                },
                "signature_notes": "",
            }
        import json
        return {
            "professional_bio": row["professional_bio"],
            "expertise_topics": json.loads(row["expertise_topics_json"]),
            "default_tone": row["default_tone"],
            "platform_tones": json.loads(row["platform_tones_json"]),
            "signature_notes": row["signature_notes"],
            "updated_at": row["updated_at"],
        }

    def analyze_interaction(self, item: dict[str, Any]) -> dict[str, Any]:
        body = str(item.get("body") or "").strip()
        lower = body.lower()
        tokens = set(re.findall(r"[a-z0-9_]+", lower))

        risk_category = ""
        for category, needles in _RISK_PATTERNS:
            if any(needle in lower for needle in needles):
                risk_category = category
                break

        is_spam = any(pat in lower for pat in _SPAM_PATTERNS)
        is_question = "?" in body or lower.startswith(("how ", "what ", "why ", "when ", "where ", "can ", "could ", "do you", "is there"))
        is_opportunity = any(word in lower for word in _OPPORTUNITY_WORDS)
        requires_technical = bool(tokens & _TECHNICAL_WORDS)

        pos_hits = len(tokens & _POSITIVE_WORDS)
        neg_hits = len(tokens & _NEGATIVE_WORDS)
        harm_hits = len(tokens & _HARMFUL_WORDS)

        if risk_category in {"legal_threat", "security_incident"} or harm_hits > 0:
            sentiment = "harmful"
        elif neg_hits > pos_hits or risk_category == "serious_complaint":
            sentiment = "negative"
        elif pos_hits > neg_hits:
            sentiment = "positive"
        else:
            sentiment = "neutral"

        if risk_category:
            intent = "high_risk"
        elif is_spam:
            intent = "spam"
        elif is_opportunity and ("collaborat" in lower or "partner" in lower):
            intent = "collaboration"
        elif is_opportunity:
            intent = "business_enquiry"
        elif sentiment in {"negative", "harmful"}:
            intent = "complaint"
        elif is_question:
            intent = "question"
        elif requires_technical:
            intent = "technical"
        elif sentiment == "positive":
            intent = "appreciation"
        else:
            intent = "feedback"

        requires_response = (
            not is_spam
            and (
                is_question
                or is_opportunity
                or sentiment in {"negative", "harmful"}
                or bool(risk_category)
                or item.get("item_type") in {"direct_message", "email"}
            )
        )

        if risk_category or sentiment == "harmful" or ("urgent" in lower):
            priority = "urgent"
        elif is_opportunity or sentiment == "negative":
            priority = "high"
        elif requires_response:
            priority = "normal"
        else:
            priority = "low"

        topic = self._extract_topic(body, item.get("related_post_excerpt") or "")

        summary_parts = [f"Detected {intent.replace('_', ' ')} ({sentiment} sentiment)"]
        if topic:
            summary_parts.append(f"about '{topic}'")
        if is_question:
            summary_parts.append("containing a direct question")
        if is_opportunity:
            summary_parts.append("with potential professional/business opportunity")
        if risk_category:
            summary_parts.append(f"ESCALATED TO OWNER ({risk_category.replace('_', ' ')})")

        return {
            "sentiment": sentiment,
            "intent": intent,
            "topic": topic,
            "requires_response": requires_response,
            "is_question": is_question,
            "is_opportunity": is_opportunity,
            "requires_technical": requires_technical,
            "is_spam": is_spam,
            "priority": priority,
            "risk_category": risk_category,
            "escalated_to_owner": bool(risk_category),
            "summary": " ".join(summary_parts) + ".",
        }

    def generate_response(
        self,
        owner_id: str,
        *,
        inbox_item: dict[str, Any],
        conversation_history: list[dict[str, Any]] | None = None,
        style: str = "professional",
        variation: int = 0,
    ) -> dict[str, Any]:
        if style not in RESPONSE_STYLES:
            style = "professional"
        analysis = self.analyze_interaction(inbox_item)
        profile = self.get_owner_profile(owner_id)
        knowledge_snippets = self._lookup_relevant_notes(
            owner_id,
            f"{inbox_item.get('body', '')} {inbox_item.get('related_post_excerpt', '')}",
        )
        sender_name = (str(inbox_item.get("sender_name") or "").split() or ["there"])[0]
        platform = str(inbox_item.get("platform") or "linkedin")
        post_excerpt = str(inbox_item.get("related_post_excerpt") or "").strip()
        body = str(inbox_item.get("body") or "").strip()
        history_count = len(conversation_history or [])

        if analysis["risk_category"]:
            draft = (
                f"Thank you for reaching out, {sender_name}. I have noted your message carefully and am reviewing "
                f"the details directly so I can follow up with an accurate response."
            )
            context_note = (
                f"High-risk category detected ({analysis['risk_category']}). "
                "Escalated to owner; automatic sending is permanently blocked."
            )
            return {
                "suggested_content": draft,
                "style": style,
                "escalated_to_owner": True,
                "risk_category": analysis["risk_category"],
                "context_summary": context_note,
                "knowledge_used": [n["title"] for n in knowledge_snippets],
            }

        opening_variants = {
            "professional": [f"Thank you for your message, {sender_name}.", f"Appreciate you sharing this perspective, {sender_name}."],
            "friendly": [f"Thanks so much for reaching out, {sender_name}!", f"Great to hear from you, {sender_name}!"],
            "concise": [f"Thanks, {sender_name}.", f"Appreciate it, {sender_name}."],
            "detailed": [f"Thank you for raising this thoughtful point, {sender_name}.", f"I appreciate the thorough question, {sender_name}."],
            "technical": [f"Thanks for the technical question, {sender_name}.", f"Good catch on the implementation details, {sender_name}."],
            "appreciative": [f"I truly appreciate your kind words, {sender_name}.", f"Thank you sincerely for the encouragement, {sender_name}."],
            "diplomatic": [f"Thank you for sharing your feedback candidly, {sender_name}.", f"I value hearing your concern directly, {sender_name}."],
            "business": [f"Thank you for reaching out regarding this opportunity, {sender_name}.", f"Appreciate your enquiry, {sender_name}."],
        }
        openings = opening_variants.get(style, opening_variants["professional"])
        opening = openings[variation % len(openings)]

        middle_parts: list[str] = []
        if analysis["intent"] in {"collaboration", "business_enquiry"}:
            if knowledge_snippets and (analysis["is_question"] or style in {"technical", "detailed"}):
                middle_parts.append(
                    f"Regarding your question (from {knowledge_snippets[0]['title']}): {knowledge_snippets[0]['excerpt']}"
                )
            middle_parts.append(
                "I would be glad to explore how our goals align—feel free to share your timeline, scope, and preferred contact details so we can evaluate next steps."
            )
        elif analysis["intent"] == "complaint" or analysis["sentiment"] == "negative":
            middle_parts.append(
                "I understand why that felt frustrating, and I am looking into the specific issue you described so we can address it properly."
            )
        elif analysis["is_question"]:
            if knowledge_snippets:
                snippet = knowledge_snippets[0]["excerpt"]
                middle_parts.append(
                    f"Based on our notes ({knowledge_snippets[0]['title']}): {snippet}"
                )
            elif post_excerpt:
                middle_parts.append(
                    f"Regarding \"{post_excerpt[:90]}\", the key takeaway is focusing on reliability and measurable real-world validation."
                )
            else:
                middle_parts.append(
                    f"To answer your question on {analysis['topic'] or 'this topic'}: I focus on practical validation and clear documentation before scaling."
                )
        else:
            if post_excerpt:
                middle_parts.append(
                    f"It is encouraging to see the discussion around \"{post_excerpt[:75]}\" resonate."
                )
            else:
                middle_parts.append(
                    f"Glad this resonated with you on {analysis['topic'] or 'this topic'}."
                )

        if style == "detailed" and knowledge_snippets and not any("Based on our notes" in p for p in middle_parts):
            middle_parts.append(
                f"For additional context from my reference notes ({knowledge_snippets[0]['title']}): {knowledge_snippets[0]['excerpt']}"
            )
        if history_count > 1:
            middle_parts.append("Continuing from our earlier thread, happy to keep the conversation going.")

        closing = ""
        if style in {"professional", "business"} and platform in {"linkedin", "gmail"}:
            closing = "Best regards."
        elif style == "concise":
            closing = ""
        elif analysis["is_question"] or analysis["is_opportunity"]:
            closing = "Let me know if you would like to follow up further."

        composed = " ".join(part for part in [opening, *middle_parts, closing] if part).strip()
        if style == "concise" or platform == "x":
            composed = self._shorten_text(composed, 240 if platform == "x" else 180)
        if profile.get("signature_notes") and platform in {"linkedin", "gmail"} and style != "concise":
            sig = str(profile["signature_notes"]).strip()
            if sig and sig not in composed:
                composed = f"{composed}\n\n{sig}"

        context_summary = (
            f"Platform={platform}, intent={analysis['intent']}, style={style}, "
            f"history_items={history_count}, knowledge_refs={len(knowledge_snippets)}"
        )
        return {
            "suggested_content": composed,
            "style": style,
            "escalated_to_owner": False,
            "risk_category": "",
            "context_summary": context_summary,
            "knowledge_used": [n["title"] for n in knowledge_snippets],
        }

    def transform_response(
        self,
        owner_id: str,
        *,
        current_text: str,
        action: str,
        target_style: str | None = None,
        inbox_item: dict[str, Any] | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        variation: int = 1,
    ) -> dict[str, Any]:
        if action == "regenerate" and inbox_item is not None:
            return self.generate_response(
                owner_id,
                inbox_item=inbox_item,
                conversation_history=conversation_history,
                style=target_style or "professional",
                variation=variation,
            )
        if action == "change_tone" and inbox_item is not None:
            return self.generate_response(
                owner_id,
                inbox_item=inbox_item,
                conversation_history=conversation_history,
                style=target_style or "professional",
                variation=variation,
            )
        if action == "shorter":
            short = self._shorten_text(current_text, max(60, len(current_text) // 2))
            return {"suggested_content": short, "style": "concise"}
        if action == "detailed":
            note_extra = ""
            if inbox_item:
                notes = self._lookup_relevant_notes(owner_id, str(inbox_item.get("body") or ""))
                if notes:
                    note_extra = f" Additional context ({notes[0]['title']}): {notes[0]['excerpt']}"
            expanded = (
                f"{current_text.strip()} To elaborate further, I am happy to share concrete benchmarks, "
                f"workflow considerations, and next steps tailored to your use case.{note_extra}"
            ).strip()
            return {"suggested_content": expanded, "style": "detailed"}
        return {"suggested_content": current_text, "style": target_style or "professional"}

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
    ) -> dict[str, Any]:
        note_context: dict[str, str] | None = None
        if source_note_id:
            note_context = self._get_note_by_id(owner_id, source_note_id)
        elif topic:
            matches = self._lookup_relevant_notes(owner_id, topic)
            if matches:
                note_context = matches[0]

        subject = topic.strip() or draft_title.strip() or (note_context["title"] if note_context else "practical engineering & product insights")
        base_body = draft_content.strip() or (note_context["body"] if note_context else "")

        if mode == "ideas":
            ideas = [
                f"1. Lessons learned building {subject}: what broke first and how we fixed it",
                f"2. Common misconception about {subject} (and what real metrics show)",
                f"3. Practical checklist before deploying {subject} in production",
            ]
            return {"mode": mode, "result": "\n".join(ideas), "hashtags": self._suggest_hashtags(subject, platform), "source_note": note_context}

        if mode == "headline":
            headlines = [
                f"Why {subject} Matters More Than Ever in Practice",
                f"3 Practical Lessons From Working on {subject}",
                f"How to Approach {subject} Without Overcomplicating the Stack",
            ]
            return {"mode": mode, "result": "\n".join(headlines), "hashtags": [], "source_note": note_context}

        if mode == "hashtags":
            tags = self._suggest_hashtags(f"{subject} {base_body}", platform)
            return {"mode": mode, "result": " ".join(tags), "hashtags": tags, "source_note": note_context}

        if mode == "cta":
            ctas = {
                "linkedin": f"What challenges are you seeing with {subject}? Share your perspective in the comments.",
                "x": f"Curious how you handle {subject}—reply with your take.",
                "instagram": f"Save this post for your {subject} workflow and tell us which point stood out!",
                "youtube": f"Let us know in the comments what part of {subject} you want us to cover in the next deep dive.",
            }
            return {"mode": mode, "result": ctas.get(platform, ctas["linkedin"]), "hashtags": [], "source_note": note_context}

        if mode == "summarize":
            summary = self._shorten_text(base_body or subject, 280)
            return {"mode": mode, "result": summary, "hashtags": self._suggest_hashtags(subject, platform), "source_note": note_context}

        if mode == "video_metadata":
            title = f"{subject[:85]} — Practical Breakdown & Key Insights"
            desc = (
                f"In this video we examine {subject}.\n\n"
                f"Key takeaways:\n- Core architecture and constraints\n- Real-world trade-offs\n- Next steps for implementation\n\n"
                + (f"Reference notes: {note_context['excerpt']}\n\n" if note_context else "")
                + " ".join(self._suggest_hashtags(subject, "youtube"))
            )
            return {"mode": mode, "title": title[:100], "result": desc, "hashtags": self._suggest_hashtags(subject, "youtube"), "source_note": note_context}

        if mode == "rewrite" and base_body:
            rewritten = self._adapt_text_for_platform(subject, base_body, platform, self._suggest_hashtags(subject, platform))
            return {"mode": mode, "title": subject[:120], "result": rewritten["content"], "hashtags": rewritten["hashtags"], "source_note": note_context}

        # draft / from_note / linkedin_post / caption
        if note_context and base_body:
            draft = (
                f"Key insight from research on {note_context['title']}:\n\n"
                f"{self._shorten_text(base_body, 600)}\n\n"
                f"Practical takeaway: focus on measurable validation, clear constraints, and iterative feedback.\n\n"
                f"How are you applying {subject} in your own work?"
            )
        else:
            draft = (
                f"Working closely on {subject} highlights one consistent lesson: reliability matters far more than hype.\n\n"
                f"Three things worth keeping front and center:\n"
                f"1. Define clear real-world constraints early.\n"
                f"2. Measure actual outcomes rather than vanity metrics.\n"
                f"3. Keep humans in control of high-stakes decisions.\n\n"
                f"What has been your experience with {subject}?"
            )
        adapted = self._adapt_text_for_platform(subject, draft, platform, self._suggest_hashtags(subject, platform))
        return {
            "mode": mode,
            "title": subject[:120],
            "result": adapted["content"],
            "hashtags": adapted["hashtags"],
            "source_note": note_context,
        }

    def adapt_for_platforms(
        self,
        *,
        title: str,
        content: str,
        target_platforms: list[str],
        hashtags: list[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        results: dict[str, dict[str, Any]] = {}
        for platform in target_platforms:
            results[platform] = self._adapt_text_for_platform(
                title,
                content,
                platform,
                hashtags or self._suggest_hashtags(f"{title} {content}", platform),
            )
        return results

    def analyze_performance(
        self,
        posts: list[dict[str, Any]],
        snapshots: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if not posts and not snapshots:
            return {
                "status": "insufficient_data",
                "measured_results": {
                    "total_posts_measured": 0,
                    "average_engagement_rate": None,
                    "top_post": None,
                    "lowest_post": None,
                    "platform_breakdown": {},
                },
                "ai_interpretations": [
                    "No synchronized post or account analytics metrics are stored yet. Connect and synchronize an account before drawing performance conclusions."
                ],
                "disclaimer": "AI interpretations are exploratory hypotheses only; correlation does not prove causation.",
            }

        scored = []
        platform_totals: dict[str, list[float]] = {}
        for p in posts:
            likes = p.get("likes") or 0
            comments = p.get("comments_count") or 0
            shares = p.get("shares") or 0
            impressions = p.get("impressions") or 0
            views = p.get("views") or 0
            denom = impressions or views
            eng_rate = p.get("engagement_rate")
            if eng_rate is None and denom:
                eng_rate = round(((likes + comments + shares) / denom) * 100.0, 2)
            score = float(eng_rate) if eng_rate is not None else float(likes + comments * 2 + shares * 3)
            scored.append((score, eng_rate, p))
            platform_totals.setdefault(p["platform"], []).append(score)

        scored.sort(key=lambda entry: entry[0], reverse=True)
        top_post = scored[0][2] if scored else None
        lowest_post = scored[-1][2] if len(scored) > 1 else None
        rates = [entry[1] for entry in scored if entry[1] is not None]
        avg_rate = round(sum(rates) / len(rates), 2) if rates else None
        breakdown = {
            plat: {
                "post_count": len(vals),
                "average_score": round(sum(vals) / len(vals), 2),
            }
            for plat, vals in platform_totals.items()
        }

        interpretations: list[str] = []
        if top_post:
            interpretations.append(
                f"Top measured item is '{top_post.get('title')}' on {top_post.get('platform')} "
                f"(likes={top_post.get('likes')}, comments={top_post.get('comments_count')})."
            )
        if len(platform_totals) > 1:
            best_plat = max(platform_totals.items(), key=lambda kv: sum(kv[1]) / len(kv[1]))[0]
            interpretations.append(
                f"{best_plat} shows the highest average observed engagement score in the current sample; test whether topic depth or posting timing drives the difference."
            )
        question_posts = [p for p in posts if "?" in str(p.get("content") or "")]
        if question_posts:
            interpretations.append(
                f"{len(question_posts)} measured post(s) include direct questions, which may invite higher comment conversation rates (observational pattern, not proven causation)."
            )
        if not interpretations:
            interpretations.append("Collect additional post snapshots across multiple weeks to identify reliable topic and format patterns.")

        return {
            "status": "analyzed",
            "measured_results": {
                "total_posts_measured": len(posts),
                "average_engagement_rate": avg_rate,
                "top_post": top_post,
                "lowest_post": lowest_post,
                "platform_breakdown": breakdown,
            },
            "ai_interpretations": interpretations,
            "disclaimer": "Measured results reflect stored API metrics only. AI interpretations are observational hypotheses and do not claim causation.",
        }

    def generate_audience_insights(
        self,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not items:
            return []

        insights: list[dict[str, Any]] = []
        questions = [it for it in items if it.get("is_question")]
        complaints = [it for it in items if it.get("sentiment") in {"negative", "harmful"}]
        opportunities = [it for it in items if it.get("is_opportunity")]

        topic_groups: dict[str, list[dict[str, Any]]] = {}
        for it in items:
            topic = str(it.get("topic") or "").strip()
            if topic:
                topic_groups.setdefault(topic, []).append(it)

        for topic, group in sorted(topic_groups.items(), key=lambda kv: len(kv[1]), reverse=True)[:3]:
            q_count = sum(1 for g in group if g.get("is_question"))
            if len(group) >= 2 or q_count >= 1:
                insight_type = "frequently_asked_questions" if q_count >= 2 else "recurring_interest"
                insights.append(
                    {
                        "platform": group[0]["platform"] if len({g["platform"] for g in group}) == 1 else "all",
                        "insight_type": insight_type,
                        "title": f"Recurring audience focus on '{topic}'",
                        "summary": (
                            f"{len(group)} interaction(s) ({q_count} question(s)) referenced '{topic}'."
                        ),
                        "recommended_action": f"Consider preparing a dedicated educational post or FAQ addressing '{topic}'.",
                        "source_item_ids": [g["id"] for g in group],
                        "evidence_count": len(group),
                    }
                )

        if questions and not any(ins["insight_type"] == "frequently_asked_questions" for ins in insights):
            insights.append(
                {
                    "platform": "all",
                    "insight_type": "knowledge_gap",
                    "title": "Unaddressed audience questions detected",
                    "summary": f"{len(questions)} audience interaction(s) asked direct questions.",
                    "recommended_action": "Turn the most common question into a concise follow-up post or explainer.",
                    "source_item_ids": [q["id"] for q in questions],
                    "evidence_count": len(questions),
                }
            )

        if complaints:
            insights.append(
                {
                    "platform": "all",
                    "insight_type": "common_complaints",
                    "title": "Negative feedback or friction signals",
                    "summary": f"{len(complaints)} interaction(s) expressed dissatisfaction or reported an issue.",
                    "recommended_action": "Review the linked threads directly and publish a clear resolution or clarification.",
                    "source_item_ids": [c["id"] for c in complaints],
                    "evidence_count": len(complaints),
                }
            )

        if opportunities:
            insights.append(
                {
                    "platform": "all",
                    "insight_type": "collaboration_and_demand",
                    "title": "Collaboration & business demand signals",
                    "summary": f"{len(opportunities)} interaction(s) indicate partnership, consulting, or service demand.",
                    "recommended_action": "Prioritize personalized owner follow-ups on the linked conversations.",
                    "source_item_ids": [o["id"] for o in opportunities],
                    "evidence_count": len(opportunities),
                }
            )
        return insights

    def _lookup_relevant_notes(self, owner_id: str, query_text: str) -> list[dict[str, str]]:
        words = [
            w for w in re.findall(r"[a-zA-Z0-9]{4,}", query_text.lower())
            if w not in _STOPWORDS
        ]
        if not words:
            return []
        with self._database.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, title, body
                FROM knowledge_notes
                WHERE owner_id = ?
                ORDER BY updated_at DESC
                LIMIT 30
                """,
                (owner_id,),
            ).fetchall()
        scored: list[tuple[int, dict[str, str]]] = []
        for row in rows:
            haystack = f"{row['title']} {row['body']}".lower()
            hits = sum(1 for w in set(words) if w in haystack)
            if hits > 0:
                scored.append(
                    (
                        hits,
                        {
                            "id": row["id"],
                            "title": row["title"],
                            "body": row["body"],
                            "excerpt": self._shorten_text(row["body"], 160),
                        },
                    )
                )
        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:3]]

    def _get_note_by_id(self, owner_id: str, note_id: str) -> dict[str, str] | None:
        with self._database.connect() as connection:
            row = connection.execute(
                "SELECT id, title, body FROM knowledge_notes WHERE id = ? AND owner_id = ?",
                (note_id, owner_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "body": row["body"],
            "excerpt": self._shorten_text(row["body"], 180),
        }

    def _adapt_text_for_platform(
        self,
        title: str,
        content: str,
        platform: str,
        hashtags: list[str],
    ) -> dict[str, Any]:
        clean_content = content.strip()
        clean_title = title.strip()
        tags = hashtags[: (3 if platform == "x" else 5 if platform == "linkedin" else 12)]
        tag_str = " ".join(tags)

        if platform == "x":
            budget = 275 - (len(tag_str) + 2 if tag_str else 0)
            core = self._shorten_text(clean_content or clean_title, max(80, budget))
            final = f"{core}\n{tag_str}".strip() if tag_str and len(core) + len(tag_str) + 1 <= 280 else core[:280]
            return {"platform": platform, "title": clean_title[:100], "content": final, "hashtags": tags[:3]}

        if platform == "linkedin":
            body = clean_content
            if clean_title and clean_title.lower() not in body.lower():
                body = f"{clean_title}\n\n{body}".strip()
            if tag_str and tag_str not in body:
                body = f"{body}\n\n{tag_str}".strip()
            return {"platform": platform, "title": clean_title[:200], "content": body[:3000], "hashtags": tags[:5]}

        if platform == "instagram":
            hook = clean_title or "Quick insight"
            body = f"{hook}\n\n{self._shorten_text(clean_content, 1800)}"
            if tag_str:
                body = f"{body}\n\n.\n{tag_str}"
            return {"platform": platform, "title": clean_title[:150], "content": body[:2200], "hashtags": tags}

        if platform == "youtube":
            desc = f"{clean_content}\n\n{tag_str}".strip()
            return {"platform": platform, "title": clean_title[:100], "content": desc[:5000], "hashtags": tags}

        if platform == "tiktok":
            body = self._shorten_text(clean_content, 2000)
            if tag_str:
                body = f"{body} {tag_str}".strip()
            return {"platform": platform, "title": clean_title[:120], "content": body[:2200], "hashtags": tags}

        if platform == "telegram":
            body = f"{clean_title}\n\n{clean_content}".strip() if clean_title else clean_content
            return {"platform": platform, "title": clean_title[:200], "content": body[:4096], "hashtags": tags[:5]}

        if platform == "threads":
            budget = 490 - (len(tag_str) + 2 if tag_str else 0)
            core = self._shorten_text(clean_content or clean_title, max(120, budget))
            final = f"{core}\n{tag_str}".strip() if tag_str and len(core) + len(tag_str) + 1 <= 500 else core[:500]
            return {"platform": platform, "title": clean_title[:120], "content": final, "hashtags": tags[:4]}

        if platform == "reddit":
            body = f"{clean_content}".strip()
            return {"platform": platform, "title": (clean_title or self._shorten_text(clean_content, 120))[:300], "content": body[:40000], "hashtags": []}

        if platform == "whatsapp":
            body = f"*{clean_title}*\n{clean_content}".strip() if clean_title else clean_content
            return {"platform": platform, "title": clean_title[:120], "content": body[:4096], "hashtags": []}

        # facebook / default
        body = f"{clean_content}\n\n{tag_str}".strip() if tag_str else clean_content
        return {"platform": platform, "title": clean_title[:200], "content": body, "hashtags": tags}

    @staticmethod
    def _extract_topic(body: str, post_excerpt: str) -> str:
        words = [
            w.lower()
            for w in re.findall(r"[A-Za-z0-9]{4,}", f"{body} {post_excerpt}")
            if w.lower() not in _STOPWORDS
        ]
        if not words:
            return "general feedback"
        counts = Counter(words)
        top = [word for word, _ in counts.most_common(2)]
        return " ".join(top)

    @staticmethod
    def _suggest_hashtags(text: str, platform: str) -> list[str]:
        words = [
            w.capitalize()
            for w in re.findall(r"[A-Za-z]{4,}", text)
            if w.lower() not in _STOPWORDS
        ]
        seen: list[str] = []
        for w in words:
            tag = f"#{w}"
            if tag not in seen:
                seen.append(tag)
            if len(seen) >= (3 if platform == "x" else 5):
                break
        if not seen:
            seen = ["#MARDA", "#Insights"]
        return seen

    @staticmethod
    def _shorten_text(text: str, limit: int) -> str:
        clean = " ".join(text.split())
        if len(clean) <= limit:
            return clean
        if limit <= 3:
            return clean[:limit]
        cut = clean[: limit - 3].rsplit(" ", 1)[0]
        return f"{cut or clean[: limit - 3]}..."

    @staticmethod
    def content_hash(title: str, content: str) -> str:
        normalized = f"{title.strip().lower()}::{ ' '.join(content.lower().split()) }"
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()
