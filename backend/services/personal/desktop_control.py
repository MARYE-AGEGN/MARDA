from __future__ import annotations

import importlib.util
import os
import re
import sqlite3
import webbrowser
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.core.config import Settings
from backend.database.connection import DatabaseService
from backend.services.personal.knowledge import KnowledgeLibraryService
from backend.services.personal.notifications import NotificationService
from backend.services.personal.permissions import PermissionBroker
from backend.services.personal.projects import ProjectService
from backend.services.personal.text import extractive_summary


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._in_title = False
        self.title: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"}:
            self._skip = True
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg"}:
            self._skip = False
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        clean = " ".join(data.split())
        if not clean:
            return
        if self._in_title:
            self.title.append(clean)
        else:
            self.parts.append(clean)


class DesktopAndVoiceService:
    """Truthful Chrome inspection, desktop notification triage, voice availability check & SQLite backup/restore."""

    def __init__(
        self,
        settings: Settings,
        database: DatabaseService,
        knowledge: KnowledgeLibraryService,
        projects: ProjectService,
        notifications: NotificationService,
        broker: PermissionBroker,
        *,
        transport: httpx.BaseTransport | None = None,
        allow_browser_launch: bool = True,
    ) -> None:
        self._settings = settings
        self._db = database
        self._knowledge = knowledge
        self._projects = projects
        self._notifications = notifications
        self._broker = broker
        self._transport = transport
        self._allow_browser_launch = allow_browser_launch
        broker.register("browser.open_url", self._exec_open_url)
        broker.register("database.restore", lambda _o, p: self.restore_database(str(p["backup_name"])))

    # ------------------------------------------------------------ Chrome & Web
    def chrome_status(self, debug_port: int = 9222) -> dict[str, Any]:
        try:
            with httpx.Client(transport=self._transport, timeout=1.5) as client:
                resp = client.get(f"http://127.0.0.1:{debug_port}/json/list")
                resp.raise_for_status()
            pages = [
                {"title": p.get("title", ""), "url": p.get("url", ""), "type": p.get("type", "")}
                for p in (resp.json() or [])
                if str(p.get("type", "")).lower() == "page"
            ]
            return {"connected": True, "debug_port": debug_port, "tabs": pages[:25], "error": ""}
        except (httpx.HTTPError, ValueError) as exc:
            return {
                "connected": False, "debug_port": debug_port, "tabs": [],
                "error": f"Chrome DevTools is not listening on port {debug_port} ({type(exc).__name__}). Enable remote debugging in Chrome to inspect live tabs, or inspect any URL directly below.",
            }

    def inspect_url(
        self,
        owner_id: str,
        url: str,
        *,
        save_to_knowledge: bool = False,
        propose_followup: bool = False,
        topic: str = "",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        clean = (url or "").strip()
        parts = urlsplit(clean)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("URL must be a valid http:// or https:// address.")
        try:
            with httpx.Client(transport=self._transport, timeout=15.0, follow_redirects=True) as client:
                resp = client.get(clean, headers={"User-Agent": "MARDA-Inspector/1.0"})
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(f"Could not fetch page: {exc}") from exc

        ctype = resp.headers.get("content-type", "").lower()
        if "html" in ctype or "<html" in resp.text[:400].lower():
            parser = _TextExtractor()
            parser.feed(resp.text)
            title = " ".join(parser.title).strip() or parts.netloc
            body_text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
        else:
            title = parts.path.rsplit("/", 1)[-1] or parts.netloc
            body_text = re.sub(r"\s+", " ", resp.text).strip()

        summary = extractive_summary(body_text, max_sentences=3, max_chars=700)
        result: dict[str, Any] = {
            "url": clean, "title": title[:300], "summary": summary,
            "excerpt": body_text[:1500], "saved_item": None, "project_suggestions": [], "proposal": None,
        }
        if save_to_knowledge:
            saved = self._knowledge.create_item(
                owner_id,
                title=result["title"],
                kind="article",
                content=body_text[:12000],
                summary=summary,
                url=clean,
                origin="browser",
                origin_ref=parts.netloc,
                topic=topic.strip(),
                project_id=project_id,
                on_duplicate="merge",
            )
            result["saved_item"] = saved
            result["project_suggestions"] = self._projects.suggest_links_for_item(owner_id, saved["id"])
        if propose_followup:
            result["proposal"] = self._broker.request(
                owner_id,
                action_type="task.create",
                summary=f"Follow up on '{result['title'][:80]}'",
                payload={
                    "title": f"Follow up: {result['title'][:150]}",
                    "description": f"Source: {clean}\nSummary: {summary}",
                    "priority": "normal",
                    "project_id": project_id,
                },
                risk="low",
                requested_by="desktop_inspector",
            )
        return result

    def request_open_url(self, owner_id: str, url: str) -> dict[str, Any]:
        parts = urlsplit((url or "").strip())
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError("URL must be a valid http:// or https:// address.")
        return self._broker.request(
            owner_id,
            action_type="browser.open_url",
            summary=f"Open URL in Chrome/Browser: {url.strip()}",
            payload={"url": url.strip()},
            risk="low",
            requested_by="desktop_inspector",
        )

    def _exec_open_url(self, _owner_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = str(payload["url"])
        opened = webbrowser.open(url) if self._allow_browser_launch else True
        return {"url": url, "opened": bool(opened)}

    # ---------------------------------------------------- Desktop notifications
    def ingest_desktop_notification(
        self,
        owner_id: str,
        *,
        app_name: str,
        title: str,
        body: str = "",
        propose_reminder: bool = True,
        reminder_at: str | None = None,
    ) -> dict[str, Any]:
        app_clean = (app_name or "windows").strip() or "windows"
        notif, created = self._notifications.publish(
            owner_id,
            source=f"desktop:{app_clean}",
            source_app=app_clean,
            category="desktop_notification",
            title=title.strip()[:200],
            body=body.strip()[:1000],
            reference_type="desktop_app",
            reference_id=app_clean,
        )
        proposal = None
        if propose_reminder and notif["priority"] in {"normal", "high", "urgent"}:
            when = reminder_at or (
                datetime.now(timezone.utc) + timedelta(hours=1)
            ).replace(second=0, microsecond=0).isoformat()
            proposal = self._broker.request(
                owner_id,
                action_type="reminder.create",
                summary=f"Set reminder from {app_clean} notification: {title.strip()[:80]}",
                payload={
                    "title": f"{app_clean}: {title.strip()[:140]}",
                    "description": body.strip()[:400],
                    "scheduled_at": when,
                    "timezone": "UTC",
                },
                risk="low",
                requested_by="desktop_notifications",
            )
        return {"notification": notif, "created": created, "proposal": proposal}

    # ------------------------------------------------------------ Voice runtime
    def voice_status(self) -> dict[str, Any]:
        import ctypes

        pyttsx3_ok = importlib.util.find_spec("pyttsx3") is not None
        sr_ok = importlib.util.find_spec("speech_recognition") is not None
        win_speech_ok = os.name == "nt"
        wave_in = int(ctypes.windll.winmm.waveInGetNumDevs()) if os.name == "nt" else 0
        wave_out = int(ctypes.windll.winmm.waveOutGetNumDevs()) if os.name == "nt" else 0

        packages = {
            "pyttsx3": pyttsx3_ok,
            "SpeechRecognition": sr_ok,
            "WindowsSystemSpeech": win_speech_ok,
            "RealtimeSTT": importlib.util.find_spec("RealtimeSTT") is not None,
            "elevenlabs": importlib.util.find_spec("elevenlabs") is not None,
        }
        offline_ready = pyttsx3_ok and wave_in > 0 and wave_out > 0
        status = "available" if offline_ready else ("partial" if (pyttsx3_ok or sr_ok) else "unavailable")
        return {
            "status": status,
            "packages": packages,
            "keys": {
                "gemini_key": bool(os.getenv("GEMINI_API_KEY") or os.getenv("Gemini_API_Key")),
                "elevenlabs_key": bool(os.getenv("ELEVENLABS_API_KEY")),
            },
            "wave_in_count": wave_in,
            "wave_out_count": wave_out,
            "missing": [k for k, v in packages.items() if not v],
            "transcript_command_ready": True,
            "message": (
                f"Offline Windows voice & TTS ready (pyttsx3 + SAPI5, {wave_in} mic(s), {wave_out} speaker(s), browser push-to-talk enabled)."
                if offline_ready
                else "Audio hardware or offline speech runtime partially unavailable; text/browser voice console remains usable."
            ),
        }

    # --------------------------------------------------------- Backup / Restore
    def backup_dir(self) -> Path:
        path = self._settings.data_dir / "backups"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def list_backups(self) -> list[dict[str, Any]]:
        bdir = self.backup_dir()
        files = sorted(bdir.glob("*.sqlite3"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"name": f.name, "path": str(f), "size_bytes": f.stat().st_size} for f in files]

    def backup_database(self, label: str = "") -> dict[str, Any]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        safe_label = "".join(c for c in label if c.isalnum() or c in "-_")[:24]
        filename = f"marda-{safe_label + '-' if safe_label else ''}{stamp}.sqlite3"
        target = self.backup_dir() / filename
        with self._db.connect() as src:
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
                check = dst.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                dst.close()
        if check != "ok":
            raise RuntimeError(f"Backup integrity check failed: {check}")
        return {"name": filename, "path": str(target), "size_bytes": target.stat().st_size, "integrity": check}

    def restore_database(self, backup_name: str) -> dict[str, Any]:
        candidate = self.backup_dir() / Path(backup_name).name
        if not candidate.is_file():
            raise FileNotFoundError(f"Backup '{backup_name}' does not exist.")
        src = sqlite3.connect(candidate)
        try:
            check = src.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError("Backup failed integrity check.")
            safety = self.backup_database(label="pre-restore")
            with self._db.connect() as dst:
                src.backup(dst)
        finally:
            src.close()
        self._db.initialize()
        return {"restored_from": candidate.name, "safety_backup": safety["name"], "status": "restored"}
