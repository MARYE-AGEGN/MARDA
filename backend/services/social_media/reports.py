from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from openpyxl import Workbook
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from backend.database.connection import DatabaseService


class SocialReportGenerator:
    """Generates daily, weekly, and monthly Social Hub reports and CSV/XLSX/PDF exports."""

    def __init__(self, database: DatabaseService) -> None:
        self._database = database

    def build_report_payload(
        self,
        owner_id: str,
        *,
        period_type: str,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        days = {"daily": 1, "weekly": 7, "monthly": 30}.get(period_type, 7)
        start_dt = (
            datetime.fromisoformat(date_from)
            if date_from
            else (now - timedelta(days=days))
        )
        end_dt = datetime.fromisoformat(date_to) if date_to else now
        start_iso = start_dt.astimezone(timezone.utc).isoformat()
        end_iso = end_dt.astimezone(timezone.utc).isoformat()

        with self._database.connect() as connection:
            accounts = [
                dict(r)
                for r in connection.execute(
                    """
                    SELECT id, platform, account_identifier, display_name, username,
                           connection_status, auth_status, followers_count,
                           last_synced_at, last_error, api_limitations
                    FROM connected_accounts
                    WHERE owner_id = ?
                    ORDER BY platform, display_name
                    """,
                    (owner_id,),
                ).fetchall()
            ]
            posts = [
                dict(r)
                for r in connection.execute(
                    """
                    SELECT p.id, p.platform, p.title, p.content, p.status, p.published_at,
                           p.external_url, m.impressions, m.reach, m.likes,
                           m.comments_count, m.shares, m.views, m.engagement_rate
                    FROM social_posts AS p
                    LEFT JOIN social_post_metrics AS m
                      ON m.id = (
                          SELECT id FROM social_post_metrics
                          WHERE post_id = p.id
                          ORDER BY measured_at DESC LIMIT 1
                      )
                    WHERE p.owner_id = ?
                      AND COALESCE(p.published_at, p.created_at) >= ?
                      AND COALESCE(p.published_at, p.created_at) <= ?
                    ORDER BY COALESCE(p.published_at, p.created_at) DESC
                    """,
                    (owner_id, start_iso, end_iso),
                ).fetchall()
            ]
            inbox = [
                dict(r)
                for r in connection.execute(
                    """
                    SELECT id, platform, item_type, sender_name, body, sentiment,
                           intent, priority, is_answered, is_opportunity, received_at
                    FROM social_inbox_items
                    WHERE owner_id = ?
                      AND received_at >= ? AND received_at <= ?
                    ORDER BY received_at DESC
                    """,
                    (owner_id, start_iso, end_iso),
                ).fetchall()
            ]
            snapshots = [
                dict(r)
                for r in connection.execute(
                    """
                    SELECT platform, account_id, snapshot_date, followers_count,
                           followers_delta, impressions, reach, likes,
                           comments_count, shares, views, engagement_rate,
                           unavailable_metrics_json
                    FROM social_analytics_snapshots
                    WHERE owner_id = ?
                      AND snapshot_date >= ? AND snapshot_date <= ?
                    ORDER BY snapshot_date DESC
                    """,
                    (owner_id, start_iso[:10], end_iso[:10]),
                ).fetchall()
            ]
            failed_scheduled = [
                dict(r)
                for r in connection.execute(
                    """
                    SELECT id, platform, adapted_title, last_error, updated_at
                    FROM social_scheduled_posts
                    WHERE owner_id = ? AND status = 'failed'
                    ORDER BY updated_at DESC
                    LIMIT 20
                    """,
                    (owner_id,),
                ).fetchall()
            ]

        data_sources = sorted(
            {
                f"{a['platform']}:{a['display_name'] or a['account_identifier']} ({a['connection_status']})"
                for a in accounts
            }
        )
        unavailable_metrics: set[str] = set()
        for snap in snapshots:
            try:
                unavailable_metrics.update(json.loads(snap["unavailable_metrics_json"]))
            except (json.JSONDecodeError, TypeError):
                pass
        if not accounts:
            unavailable_metrics.add("no_connected_accounts")

        follower_values = [a["followers_count"] for a in accounts if a["followers_count"] is not None]
        total_audience_aggregate = sum(follower_values) if follower_values else None
        follower_deltas = [s["followers_delta"] for s in snapshots if s["followers_delta"] is not None]

        unanswered = [i for i in inbox if not i["is_answered"]]
        opportunities = [i for i in inbox if i["is_opportunity"]]
        important_feedback = [
            i for i in inbox
            if i["priority"] in {"high", "urgent"} or i["sentiment"] in {"negative", "harmful"}
        ]
        integration_problems = [
            {
                "platform": a["platform"],
                "account": a["display_name"] or a["account_identifier"],
                "status": a["connection_status"],
                "error": a["last_error"] or "Not authenticated / pending configuration",
            }
            for a in accounts
            if a["connection_status"] != "connected" or a["last_error"]
        ] + [
            {
                "platform": f["platform"],
                "account": f["adapted_title"],
                "status": "publish_failed",
                "error": f["last_error"],
            }
            for f in failed_scheduled
        ]

        best_posts = sorted(
            posts,
            key=lambda p: (p.get("likes") or 0) + (p.get("comments_count") or 0) * 2 + (p.get("shares") or 0) * 3,
            reverse=True,
        )[:5]

        recommended_actions: list[str] = []
        if unanswered:
            recommended_actions.append(f"Review and reply to {len(unanswered)} unanswered inbox item(s).")
        if opportunities:
            recommended_actions.append(f"Follow up on {len(opportunities)} business/collaboration enquiry item(s).")
        if integration_problems:
            recommended_actions.append(f"Resolve {len(integration_problems)} account integration or publishing issue(s).")
        if not accounts:
            recommended_actions.append("Connect at least one social media account in Connected Accounts to begin syncing live metrics.")
        if not recommended_actions:
            recommended_actions.append("All synced queues are up to date; review upcoming scheduled posts in Publishing Calendar.")

        return {
            "period_type": period_type,
            "date_from": start_iso,
            "date_to": end_iso,
            "generated_at": now.isoformat(),
            "data_sources": data_sources,
            "unavailable_metrics": sorted(unavailable_metrics),
            "summary": {
                "total_accounts": len(accounts),
                "connected_accounts": sum(1 for a in accounts if a["connection_status"] == "connected"),
                "simple_aggregate_audience": total_audience_aggregate,
                "audience_note": "Simple aggregate across connected accounts where reported; does not represent unique people.",
                "net_follower_growth": sum(follower_deltas) if follower_deltas else None,
                "published_posts": len(posts),
                "inbox_items_total": len(inbox),
                "unanswered_items": len(unanswered),
                "business_opportunities": len(opportunities),
                "integration_issues": len(integration_problems),
            },
            "best_performing_posts": best_posts,
            "unanswered_preview": unanswered[:10],
            "important_feedback": important_feedback[:10],
            "business_opportunities": opportunities[:10],
            "integration_problems": integration_problems,
            "recommended_actions": recommended_actions,
        }

    @staticmethod
    def export_csv(report: dict[str, Any]) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["MARDA Social Media Report"])
        writer.writerow(["Period Type", report.get("period_type")])
        writer.writerow(["Date From", report.get("date_from")])
        writer.writerow(["Date To", report.get("date_to")])
        writer.writerow(["Data Sources", "; ".join(report.get("data_sources") or ["None"])])
        writer.writerow(["Unavailable Metrics", "; ".join(report.get("unavailable_metrics") or ["None"])])
        writer.writerow([])
        writer.writerow(["Summary Metric", "Value"])
        for k, v in (report.get("summary") or {}).items():
            writer.writerow([k, "" if v is None else v])
        writer.writerow([])
        writer.writerow(["Best Performing Posts"])
        writer.writerow(["Platform", "Title", "Likes", "Comments", "Shares", "Impressions", "Published At"])
        for post in report.get("best_performing_posts") or []:
            writer.writerow([
                post.get("platform"),
                post.get("title"),
                post.get("likes"),
                post.get("comments_count"),
                post.get("shares"),
                post.get("impressions"),
                post.get("published_at"),
            ])
        writer.writerow([])
        writer.writerow(["Recommended Actions"])
        for action in report.get("recommended_actions") or []:
            writer.writerow([action])
        return buf.getvalue().encode("utf-8")

    @staticmethod
    def export_xlsx(report: dict[str, Any]) -> bytes:
        wb = Workbook()
        ws = wb.active
        ws.title = "Summary"
        ws.append(["MARDA Social Media Report", report.get("period_type", "").upper()])
        ws.append(["Date From", report.get("date_from")])
        ws.append(["Date To", report.get("date_to")])
        ws.append(["Data Sources", ", ".join(report.get("data_sources") or ["None"])])
        ws.append(["Unavailable Metrics", ", ".join(report.get("unavailable_metrics") or ["None"])])
        ws.append([])
        ws.append(["Metric", "Value"])
        for k, v in (report.get("summary") or {}).items():
            ws.append([k, "" if v is None else str(v)])

        ws_posts = wb.create_sheet("Top Posts")
        ws_posts.append(["Platform", "Title", "Likes", "Comments", "Shares", "Impressions", "URL"])
        for post in report.get("best_performing_posts") or []:
            ws_posts.append([
                post.get("platform"),
                post.get("title"),
                post.get("likes"),
                post.get("comments_count"),
                post.get("shares"),
                post.get("impressions"),
                post.get("external_url"),
            ])

        ws_inbox = wb.create_sheet("Opportunities & Unanswered")
        ws_inbox.append(["Platform", "Type", "Sender", "Sentiment", "Priority", "Answered", "Body"])
        for item in (report.get("business_opportunities") or []) + (report.get("unanswered_preview") or []):
            ws_inbox.append([
                item.get("platform"),
                item.get("item_type"),
                item.get("sender_name"),
                item.get("sentiment"),
                item.get("priority"),
                item.get("is_answered"),
                item.get("body"),
            ])

        ws_issues = wb.create_sheet("Limitations & Actions")
        ws_issues.append(["Category", "Detail"])
        for prob in report.get("integration_problems") or []:
            ws_issues.append([f"{prob.get('platform')}:{prob.get('status')}", prob.get("error")])
        for action in report.get("recommended_actions") or []:
            ws_issues.append(["Recommended Action", action])

        out = io.BytesIO()
        wb.save(out)
        return out.getvalue()

    @staticmethod
    def export_pdf(report: dict[str, Any]) -> bytes:
        out = io.BytesIO()
        doc = SimpleDocTemplate(out, pagesize=letter, title="MARDA Social Media Report")
        styles = getSampleStyleSheet()
        story = [
            Paragraph(
                f"MARDA Social Media Report ({str(report.get('period_type', 'weekly')).upper()})",
                styles["Title"],
            ),
            Paragraph(
                f"Date Range: {report.get('date_from', '')[:19]} to {report.get('date_to', '')[:19]} UTC",
                styles["Normal"],
            ),
            Paragraph(
                f"Data Sources: {', '.join(report.get('data_sources') or ['No connected accounts'])}",
                styles["Normal"],
            ),
            Paragraph(
                f"Unavailable Metrics: {', '.join(report.get('unavailable_metrics') or ['None'])}",
                styles["Normal"],
            ),
            Spacer(1, 12),
            Paragraph("Account & Engagement Summary", styles["Heading2"]),
        ]
        summary_rows = [["Metric", "Value"]]
        for k, v in (report.get("summary") or {}).items():
            summary_rows.append([k.replace("_", " ").title(), "Unavailable" if v is None else str(v)])
        table = Table(summary_rows, colWidths=[220, 310])
        table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#222a3a")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                ]
            )
        )
        story.extend([table, Spacer(1, 14), Paragraph("Recommended Actions", styles["Heading2"])])
        for action in report.get("recommended_actions") or []:
            story.append(Paragraph(f"• {action}", styles["Normal"]))
        doc.build(story)
        return out.getvalue()
