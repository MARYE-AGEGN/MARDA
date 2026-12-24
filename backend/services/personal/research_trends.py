from __future__ import annotations

import json
import logging
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode
from uuid import uuid4

import httpx

from backend.database.connection import DatabaseService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.projects import ProjectService
from backend.services.personal.text import extractive_summary, overlap_terms, rank, tokenize

logger = logging.getLogger(__name__)

_ATOM_NS = "{http://www.w3.org/2005/Atom}"

_DOMAIN_CATEGORIES: dict[str, tuple[str, ...]] = {
    "medical_devices": (
        "medical device", "biomedical", "sensor", "wearable", "implant", "diagnostic",
        "fda", "510k", "iso 13485", "iec 60601", "catheter", "monitor", "ecg", "eeg",
        "ultrasound", "prosthetic", "insulin", "pacemaker", "point-of-care",
    ),
    "ai_healthcare": (
        "clinical ai", "medical ai", "healthcare", "radiology", "pathology", "triage",
        "llm", "foundation model", "multimodal", "ehr", "diagnosis", "prognosis",
        "clinical trial", "biomarker", "genomics", "patient", "telehealth",
    ),
    "new_technology": (
        "edge ai", "tinyml", "quantum", "solid-state", "photonics", "mems", "graphene",
        "neuromorphic", "transformer", "diffusion", "robotics", "autonomous", "federated",
    ),
    "industry_problems": (
        "latency", "false positive", "recall", "regulatory", "interoperability",
        "privacy", "reimbursement", "battery", "drift", "calibration", "shortage",
        "bottleneck", "cost", "bias", "compliance",
    ),
    "research_gaps": (
        "gap", "underexplored", "limited data", "open question", "lack of", "benchmark",
        "generalization", "real-world", "longitudinal", "validation needed", "scarce",
    ),
    "product_opportunities": (
        "product", "mvp", "workflow", "tool", "dashboard", "saas", "copilot",
        "automation", "integration", "prototype", "user pain", "feature request",
    ),
    "business_opportunities": (
        "partner", "collaboration", "pilot", "grant", "funding", "rfp", "procurement",
        "enterprise", "sponsor", "licensing", "commercial", "consulting", "contract",
    ),
    "competitor_developments": (
        "competitor", "launch", "acquired", "clearance", "series a", "series b",
        "released", "announced", "market share",
    ),
    "professional_discussions": (
        "discussion", "thread", "comment", "linkedin", "reddit", "telegram", "panel",
        "conference", "workshop", "debate",
    ),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _strip_text(node: ET.Element | None) -> str:
    if node is None:
        return ""
    return " ".join("".join(node.itertext()).split())


class ResearchError(ValueError):
    pass


class ResearchAndTrendsService:
    """Monitors RSS & arXiv sources, ingests findings into Knowledge, and builds evidence-linked trend analyses."""

    def __init__(
        self,
        database: DatabaseService,
        knowledge: KnowledgeLibraryService,
        projects: ProjectService,
        notifications: NotificationService,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._db = database
        self._knowledge = knowledge
        self._projects = projects
        self._notifications = notifications
        self._transport = transport

    # --------------------------------------------------------- source management
    def list_sources(self, owner_id: str) -> list[dict[str, Any]]:
        with self._db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM research_sources WHERE owner_id = ? ORDER BY created_at DESC",
                (owner_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["enabled"] = bool(d["enabled"])
            out.append(d)
        return out

    def add_source(
        self,
        owner_id: str,
        *,
        kind: str,
        label: str,
        target: str,
        topic: str = "",
        enabled: bool = True,
    ) -> dict[str, Any]:
        if kind not in {"rss", "arxiv"}:
            raise ResearchError("Source kind must be 'rss' or 'arxiv'.")
        clean_label = (label or "").strip()
        clean_target = (target or "").strip()
        if not clean_label or not clean_target:
            raise ResearchError("Source label and target are required.")
        if kind == "rss" and not clean_target.startswith(("http://", "https://")):
            raise ResearchError("RSS target must start with http:// or https://.")
        source_id = str(uuid4())
        try:
            with self._db.connect() as connection:
                connection.execute(
                    """
                    INSERT INTO research_sources (id, owner_id, kind, label, target, topic, enabled)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (source_id, owner_id, kind, clean_label[:120], clean_target[:500], topic.strip()[:120], 1 if enabled else 0),
                )
        except Exception as exc:  # noqa: BLE001
            raise ResearchError("This research source already exists or is invalid.") from exc
        return next(s for s in self.list_sources(owner_id) if s["id"] == source_id)

    def update_source(
        self,
        owner_id: str,
        source_id: str,
        *,
        enabled: bool | None = None,
        label: str | None = None,
        topic: str | None = None,
    ) -> dict[str, Any] | None:
        sets, params = [], []
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if label is not None and label.strip():
            sets.append("label = ?")
            params.append(label.strip()[:120])
        if topic is not None:
            sets.append("topic = ?")
            params.append(topic.strip()[:120])
        with self._db.connect() as connection:
            if connection.execute("SELECT 1 FROM research_sources WHERE id = ? AND owner_id = ?", (source_id, owner_id)).fetchone() is None:
                return None
            if sets:
                connection.execute(f"UPDATE research_sources SET {', '.join(sets)} WHERE id = ? AND owner_id = ?", [*params, source_id, owner_id])
        return next((s for s in self.list_sources(owner_id) if s["id"] == source_id), None)

    def delete_source(self, owner_id: str, source_id: str) -> bool:
        with self._db.connect() as connection:
            return connection.execute("DELETE FROM research_sources WHERE id = ? AND owner_id = ?", (source_id, owner_id)).rowcount == 1

    # --------------------------------------------------------------- retrieval
    def fetch_source(self, owner_id: str, source_id: str, *, max_items: int = 15) -> dict[str, Any]:
        with self._db.connect() as connection:
            row = connection.execute("SELECT * FROM research_sources WHERE id = ? AND owner_id = ?", (source_id, owner_id)).fetchone()
        if row is None:
            raise ResearchError("Research source not found.")
        source = dict(row)
        url = source["target"]
        if source["kind"] == "arxiv":
            query = urlencode({"search_query": source["target"], "start": 0, "max_results": max_items, "sortBy": "submittedDate", "sortOrder": "descending"})
            url = f"https://export.arxiv.org/api/query?{query}"
        try:
            with httpx.Client(transport=self._transport, timeout=20.0, follow_redirects=True) as client:
                resp = client.get(url, headers={"User-Agent": "MARDA-Research/1.0"})
                resp.raise_for_status()
            entries = self._parse_feed(resp.text, kind=source["kind"])[:max_items]
        except (httpx.HTTPError, ET.ParseError, ValueError) as exc:
            err = f"Fetch failed: {exc}"[:400]
            with self._db.connect() as connection:
                connection.execute(
                    "UPDATE research_sources SET last_fetch_at = ?, last_status = 'failed', last_error = ? WHERE id = ?",
                    (_now(), err, source_id),
                )
            return {"source_id": source_id, "label": source["label"], "status": "failed", "error": err, "fetched": 0, "added": 0, "duplicates": 0, "suggestions": []}

        added = duplicates = 0
        suggestions: list[dict[str, Any]] = []
        new_titles: list[str] = []
        for entry in entries:
            before = len(self._knowledge.list_items(owner_id, query=entry["url"] or entry["title"], semantic=False, limit=1)) if False else None
            _ = before
            item_kind = "paper" if source["kind"] == "arxiv" else "article"
            tags = [t for t in [source["topic"].lower(), source["kind"], *entry.get("tags", [])] if t]
            existing_hits = []
            try:
                created = self._knowledge.create_item(
                    owner_id,
                    title=entry["title"][:300],
                    kind=item_kind,
                    content=entry["content"],
                    summary=entry["summary"] or extractive_summary(entry["content"]),
                    url=entry["url"],
                    origin=f"research:{source['kind']}",
                    origin_ref=source["label"],
                    topic=str((entry["tags"][0] if entry.get("tags") else "") or source["topic"] or source["label"])[:120],
                    source_date=entry["published"] or _now(),
                    tags=tags[:8],
                    on_duplicate="reject",
                )
                added += 1
                new_titles.append(created["title"])
                existing_hits = self._projects.suggest_links_for_item(owner_id, created["id"])
                suggestions.extend(existing_hits)
            except Exception as exc:  # noqa: BLE001
                if "already in the knowledge library" in str(exc).lower():
                    duplicates += 1
                else:
                    logger.warning("Skipping research entry '%s': %s", entry.get("title"), exc)

        with self._db.connect() as connection:
            connection.execute(
                "UPDATE research_sources SET last_fetch_at = ?, last_status = 'succeeded', last_error = '', items_total = items_total + ? WHERE id = ?",
                (_now(), added, source_id),
            )
        if added > 0:
            self._notifications.publish(
                owner_id,
                source="research",
                category="research_update",
                priority="high" if suggestions else "normal",
                title=f"{added} new research finding(s) from {source['label']}",
                body=f"Top item: {new_titles[0]}" + (f" ({len(suggestions)} project relevance suggestion(s))" if suggestions else ""),
                reference_type="research_source",
                reference_id=source_id,
                recommendation="Review new items in Research & Trends and accept/reject any project suggestions.",
                event_key=f"research:{source_id}:{new_titles[0][:60]}",
            )
        return {
            "source_id": source_id, "label": source["label"], "status": "succeeded",
            "error": "", "fetched": len(entries), "added": added, "duplicates": duplicates,
            "suggestions": suggestions,
        }

    def fetch_all(self, owner_id: str, *, only_enabled: bool = True) -> list[dict[str, Any]]:
        sources = self.list_sources(owner_id)
        if only_enabled:
            sources = [s for s in sources if s["enabled"]]
        return [self.fetch_source(owner_id, s["id"]) for s in sources]

    @staticmethod
    def _first_child(parent: ET.Element, *tags: str) -> ET.Element | None:
        for tag in tags:
            found = parent.find(tag)
            if found is not None:
                return found
        return None

    @classmethod
    def _parse_feed(cls, xml_text: str, *, kind: str) -> list[dict[str, Any]]:
        root = ET.fromstring(xml_text.strip())
        entries: list[dict[str, Any]] = []
        # Atom / arXiv
        atom_entries = root.findall(f"{_ATOM_NS}entry") or root.findall("entry")
        if atom_entries:
            for e in atom_entries:
                title = _strip_text(cls._first_child(e, f"{_ATOM_NS}title", "title"))
                if not title:
                    continue
                summary = _strip_text(
                    cls._first_child(e, f"{_ATOM_NS}summary", "summary", f"{_ATOM_NS}content", "content")
                )
                link_el = cls._first_child(e, f"{_ATOM_NS}link[@rel='alternate']", f"{_ATOM_NS}link", "link")
                url = (link_el.attrib.get("href", "") if link_el is not None else "") or _strip_text(
                    cls._first_child(e, f"{_ATOM_NS}id", "id")
                )
                pub = _strip_text(
                    cls._first_child(e, f"{_ATOM_NS}published", f"{_ATOM_NS}updated", "published", "updated")
                )
                cats = [
                    c.attrib.get("term", "")
                    for c in (e.findall(f"{_ATOM_NS}category") + e.findall("category"))
                    if c.attrib.get("term")
                ]
                entries.append({"title": title, "content": summary, "summary": extractive_summary(summary), "url": url, "published": pub, "tags": cats[:4]})
            return entries
        # RSS 2.0
        for item in root.findall(".//item"):
            title = _strip_text(item.find("title"))
            if not title:
                continue
            desc = _strip_text(item.find("description"))
            url = _strip_text(item.find("link")) or _strip_text(item.find("guid"))
            pub = _strip_text(item.find("pubDate"))
            cats = [_strip_text(c) for c in item.findall("category") if _strip_text(c)]
            entries.append({"title": title, "content": desc, "summary": extractive_summary(desc), "url": url, "published": pub, "tags": cats[:4]})
        return entries

    # --------------------------------------------------------- trend analysis
    def analyze_trends(self, owner_id: str, *, window_days: int = 30) -> dict[str, Any]:
        cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
        knowledge_items = self._knowledge.list_items(owner_id, limit=500)
        recent_items = [
            i for i in knowledge_items
            if (_parse_dt(i.get("source_date") or i.get("created_at")) or datetime.now(timezone.utc)) >= cutoff
        ]
        with self._db.connect() as connection:
            social_rows = [
                dict(r) for r in connection.execute(
                    """
                    SELECT i.id, i.platform, i.item_type, i.sender_name, i.body, i.intent, i.is_opportunity, i.received_at, i.original_url
                    FROM social_inbox_items i WHERE i.owner_id = ? ORDER BY i.received_at DESC LIMIT 200
                    """,
                    (owner_id,),
                ).fetchall()
            ]
        recent_social = [
            s for s in social_rows
            if (_parse_dt(s.get("received_at")) or datetime.now(timezone.utc)) >= cutoff
        ]

        records: list[dict[str, Any]] = []
        for item in recent_items:
            records.append({
                "id": item["id"], "source_type": "knowledge", "origin": item["origin"],
                "date": item.get("source_date") or item.get("created_at"), "title": item["title"],
                "text": f"{item['title']} {item['summary']} {item['content'][:1200]} {item['topic']} {' '.join(item['tags'])}",
                "url": item.get("url", ""),
            })
        for msg in recent_social:
            records.append({
                "id": msg["id"], "source_type": "social", "origin": msg["platform"],
                "date": msg["received_at"], "title": f"{msg['platform']} ({msg['item_type']}): {msg['body'][:80]}",
                "text": f"{msg['body']} {msg['intent']} {'opportunity' if msg['is_opportunity'] else ''}",
                "url": msg.get("original_url", ""),
            })

        category_evidence: dict[str, list[dict[str, Any]]] = {k: [] for k in _DOMAIN_CATEGORIES}
        term_counts: Counter[str] = Counter()
        term_origins: dict[str, set[str]] = {}
        for rec in records:
            lowered = rec["text"].lower()
            for tok in set(tokenize(rec["text"])):
                term_counts[tok] += 1
                term_origins.setdefault(tok, set()).add(rec["origin"])
            for cat, kws in _DOMAIN_CATEGORIES.items():
                matched = [kw for kw in kws if kw in lowered]
                if matched:
                    category_evidence[cat].append({
                        "title": rec["title"], "origin": rec["origin"], "date": rec["date"],
                        "url": rec["url"], "matched_terms": matched[:4],
                    })

        facts_topics = [
            {
                "term": term, "mentions": count, "origins": sorted(term_origins.get(term, set())),
            }
            for term, count in term_counts.most_common(15)
            if count >= 2 or len(records) <= 5
        ]
        signals = []
        for cat, evs in category_evidence.items():
            if not evs:
                continue
            signals.append({
                "category": cat,
                "label": cat.replace("_", " ").title(),
                "facts": {
                    "evidence_count": len(evs),
                    "origins": sorted({e["origin"] for e in evs}),
                    "latest_date": max((str(e["date"] or "") for e in evs), default=""),
                    "sources": evs[:5],
                },
                "interpretation": {
                    "summary": self._interpret_signal(cat, evs),
                    "confidence": "moderate" if len(evs) >= 3 else "preliminary",
                },
            })
        signals.sort(key=lambda s: s["facts"]["evidence_count"], reverse=True)

        report = {
            "id": str(uuid4()),
            "window_days": window_days,
            "generated_at": _now(),
            "facts": {
                "knowledge_items_analyzed": len(recent_items),
                "social_items_analyzed": len(recent_social),
                "total_sources_analyzed": len(records),
                "recurring_terms": facts_topics,
                "date_range": {"from": cutoff.isoformat(), "to": _now()},
            },
            "interpretation": {
                "overview": (
                    f"Analyzed {len(records)} real saved item(s) across {len({r['origin'] for r in records})} origin(s) in the last {window_days} days. "
                    + (f"Strongest observed signal is {signals[0]['label']} ({signals[0]['facts']['evidence_count']} item(s))."
                       if signals else "No domain-specific keyword clusters reached threshold yet.")
                ),
                "distinction_note": "Facts list observed records, counts, dates and origins; Interpretation states tentative patterns and opportunities.",
            },
            "signals": signals,
        }
        with self._db.connect() as connection:
            connection.execute(
                "INSERT INTO trend_reports (id, owner_id, window_days, payload_json) VALUES (?, ?, ?, ?)",
                (report["id"], owner_id, window_days, json.dumps(report)),
            )
        return report

    @staticmethod
    def _interpret_signal(category: str, evidence: list[dict[str, Any]]) -> str:
        origins = ", ".join(sorted({e["origin"] for e in evidence}))
        terms = ", ".join(sorted({t for e in evidence for t in e["matched_terms"]})[:4])
        if category in {"research_gaps", "industry_problems"}:
            return f"Multiple sources ({origins}) mention recurring constraints ({terms}); verify whether this defines a concrete unmet gap."
        if category in {"product_opportunities", "business_opportunities"}:
            return f"Observed {len(evidence)} commercial/product signal(s) ({terms}) from {origins}; worth qualifying before committing resources."
        return f"Cluster of {len(evidence)} item(s) across {origins} around {terms}."

    def latest_trend_report(self, owner_id: str) -> dict[str, Any] | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM trend_reports WHERE owner_id = ? ORDER BY created_at DESC LIMIT 1",
                (owner_id,),
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def compare_directions(
        self,
        owner_id: str,
        *,
        project_id: str | None = None,
        topic: str = "",
        limit: int = 3,
    ) -> dict[str, Any]:
        """Compare up to 3 evidence-backed research/opportunity directions."""
        query = topic.strip()
        if project_id:
            proj = self._projects.get_project(owner_id, project_id)
            if proj:
                query = f"{query} {proj['name']} {proj['description']} {' '.join(proj['goals'])}".strip()
        items = self._knowledge.list_items(owner_id, query=query, limit=80) if query else self._knowledge.list_items(owner_id, limit=80)
        if not items:
            return {"directions": [], "facts": {"items_considered": 0}, "interpretation": "No saved knowledge items yet. Save papers, articles or notes first."}

        # Cluster items by primary topic or top shared term
        clusters: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            key = (item.get("topic") or "").strip().lower()
            if not key:
                toks = tokenize(f"{item['title']} {item['summary']}")
                key = toks[0] if toks else "general"
            clusters.setdefault(key, []).append(item)

        directions = []
        for cluster_key, group in sorted(clusters.items(), key=lambda kv: len(kv[1]), reverse=True)[:limit]:
            all_text = " ".join(f"{g['title']} {g['summary']} {g['content'][:400]}" for g in group)
            gaps = [kw for kw in _DOMAIN_CATEGORIES["research_gaps"] + _DOMAIN_CATEGORIES["industry_problems"] if kw in all_text.lower()]
            origins = sorted({g["origin"] for g in group})
            directions.append({
                "direction": cluster_key.title(),
                "facts": {
                    "evidence_count": len(group),
                    "origins": origins,
                    "latest_date": max((str(g.get("source_date") or g.get("created_at") or "") for g in group), default=""),
                    "evidence": [
                        {"id": g["id"], "title": g["title"], "origin": g["origin"], "date": g.get("source_date"), "url": g.get("url", "")}
                        for g in group[:5]
                    ],
                },
                "interpretation": {
                    "strength": "strong" if len(group) >= 3 and len(origins) >= 2 else ("moderate" if len(group) >= 2 else "single-source"),
                    "identified_gaps": gaps[:5],
                    "comparison_note": (
                        f"Supported by {len(group)} item(s) across {len(origins)} origin(s). "
                        + (f"Mentions gap/constraint signals: {', '.join(gaps[:3])}." if gaps else "No explicit gap keywords extracted yet.")
                    ),
                },
            })
        if query:
            docs = [(d["direction"], " ".join(e["title"] for e in d["facts"]["evidence"])) for d in directions]
            rel = rank(query, docs)
            for d in directions:
                d["relevance_to_query"] = round(rel.get(d["direction"], 0.0), 4)
        return {
            "query": query,
            "directions": directions,
            "facts": {"items_considered": len(items), "clusters_found": len(clusters)},
            "interpretation": f"Compared {len(directions)} candidate direction(s) using strictly retrieved library evidence.",
        }
