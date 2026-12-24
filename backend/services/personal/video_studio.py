"""AI Medical-Tech & Concept Video Studio with realistic Gemini visuals, neural narration, subtitles & brand attribution."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from backend.core.config import Settings
from backend.core.subprocess_utils import hidden_subprocess_kwargs
from backend.database.connection import DatabaseService

logger = logging.getLogger(__name__)

ANIMATION_TYPES: tuple[str, ...] = (
    "ecg_waveform",
    "mri_magnetic_coil",
    "ventilator_lung_flow",
    "ultrasound_beam",
    "ct_xray_gantry",
    "ppg_optical_sensor",
    "circuit_signal_flow",
    "medical_process_steps",
)

SUPPORTED_ASPECTS: dict[str, tuple[int, int]] = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (1080, 1080),
}

SUPPORTED_VOICES: tuple[str, ...] = (
    "en-GB-SoniaNeural",
    "en-GB-RyanNeural",
    "en-US-JennyNeural",
    "en-US-GuyNeural",
)

_IMAGE_MODELS: tuple[str, ...] = (
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image-preview",
)

_ATTRIBUTION_CHANNELS: tuple[str, ...] = (
    "website",
    "linkedin",
    "youtube",
    "instagram",
    "facebook",
    "telegram",
    "x",
)

_SAFE_ASSET_RE = re.compile(r"^[A-Za-z0-9_.\-]{3,120}$")
_SAFE_VIDEO_EXTS = frozenset({".webm", ".mp4"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _slugify(value: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")
    return slug[:max_len] or "concept"


def _normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return raw


def _with_utm(url: str, *, source: str, medium: str, campaign: str) -> str:
    norm = _normalize_url(url)
    if not norm:
        return ""
    parts = urlsplit(norm)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    q.extend([("utm_source", source), ("utm_medium", medium), ("utm_campaign", campaign)])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def build_attribution_links(brand_website: str, utm_campaign: str) -> dict[str, str]:
    base = _normalize_url(brand_website)
    if not base:
        return {}
    return {
        ch: _with_utm(base, source=ch, medium="video", campaign=utm_campaign)
        for ch in _ATTRIBUTION_CHANNELS
    }


def _infer_animation_type(text: str, index: int) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("ecg", "ekg", "heart", "cardiac", "qrs", "defibril")):
        return "ecg_waveform"
    if any(k in low for k in ("mri", "magnetic", "tesla", "spin", "rf coil", "resonance")):
        return "mri_magnetic_coil"
    if any(k in low for k in ("ventilat", "lung", "peep", "respir", "airflow", "oxygen")):
        return "ventilator_lung_flow"
    if any(k in low for k in ("ultrasound", "doppler", "transducer", "piezo", "echo", "sonograph")):
        return "ultrasound_beam"
    if any(k in low for k in ("ct ", "computed tomograph", "x-ray", "xray", "gantry", "attenuat", "radiation")):
        return "ct_xray_gantry"
    if any(k in low for k in ("oximet", "spo2", "ppg", "infrared", "photoplethysm", "led")):
        return "ppg_optical_sensor"
    if any(k in low for k in ("sensor", "amplifier", "filter", "adc", "circuit", "signal", "electrode", "pcb")):
        return "circuit_signal_flow"
    return ANIMATION_TYPES[index % len(ANIMATION_TYPES)]


def _estimate_mp3_duration_sec(mp3_bytes: bytes, fallback_text: str) -> float:
    """Pure-Python MPEG audio frame duration estimator with word-count fallback."""
    if len(mp3_bytes) >= 128:
        pos = 0
        # Skip ID3v2 header if present
        if mp3_bytes[:3] == b"ID3" and len(mp3_bytes) >= 10:
            sz = (
                ((mp3_bytes[6] & 0x7F) << 21)
                | ((mp3_bytes[7] & 0x7F) << 14)
                | ((mp3_bytes[8] & 0x7F) << 7)
                | (mp3_bytes[9] & 0x7F)
            )
            pos = 10 + sz
        br_v1_l3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
        br_v2_l3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
        sr_v1 = (44100, 48000, 32000, 0)
        sr_v2 = (22050, 24000, 16000, 0)
        sr_v25 = (11025, 12000, 8000, 0)
        total_sec = 0.0
        frames = 0
        data_len = len(mp3_bytes)
        while pos + 4 <= data_len:
            if mp3_bytes[pos] == 0xFF and (mp3_bytes[pos + 1] & 0xE0) == 0xE0:
                b1, b2 = mp3_bytes[pos + 1], mp3_bytes[pos + 2]
                ver_id = (b1 >> 3) & 0x03
                layer = (b1 >> 1) & 0x03
                br_idx = (b2 >> 4) & 0x0F
                sr_idx = (b2 >> 2) & 0x03
                padding = (b2 >> 1) & 0x01
                if ver_id != 1 and layer == 1 and 0 < br_idx < 15 and sr_idx < 3:
                    if ver_id == 3:
                        br = br_v1_l3[br_idx] * 1000
                        sr = sr_v1[sr_idx]
                        samples_per_frame = 1152
                        frame_len = int((144 * br) // sr + padding)
                    else:
                        br = br_v2_l3[br_idx] * 1000
                        sr = sr_v2[sr_idx] if ver_id == 2 else sr_v25[sr_idx]
                        samples_per_frame = 576
                        frame_len = int((72 * br) // sr + padding)
                    if frame_len > 0 and pos + frame_len <= data_len:
                        total_sec += samples_per_frame / float(sr)
                        pos += frame_len
                        frames += 1
                        continue
            pos += 1
        if frames >= 3 and total_sec > 0.4:
            return round(total_sec, 2)
    words = len((fallback_text or "").split())
    return round(max(4.5, words / 2.45), 2)


def _format_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hh = ms_total // 3_600_000
    mm = (ms_total % 3_600_000) // 60_000
    ss = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def _build_srt_and_cues(scenes: list[dict[str, Any]]) -> tuple[str, float]:
    """Populate per-scene start/end/captions and return (srt_text, total_duration)."""
    cursor = 0.0
    srt_blocks: list[str] = []
    cue_num = 1
    for scene in scenes:
        dur = max(3.5, float(scene.get("duration_sec") or 6.0))
        scene["start_sec"] = round(cursor, 2)
        scene["end_sec"] = round(cursor + dur, 2)
        words = str(scene.get("narration") or "").split()
        chunks: list[str] = []
        chunk_size = 7
        for i in range(0, len(words), chunk_size):
            chunks.append(" ".join(words[i : i + chunk_size]))
        if not chunks:
            chunks = [str(scene.get("title") or "")]
        cues: list[dict[str, Any]] = []
        total_chars = max(1, sum(len(c) for c in chunks))
        local_pos = 0.0
        for idx, text in enumerate(chunks):
            share = dur * (len(text) / float(total_chars))
            c_start = local_pos
            c_end = dur if idx == len(chunks) - 1 else min(dur, local_pos + share)
            cues.append({"start": round(c_start, 2), "end": round(c_end, 2), "text": text})
            srt_blocks.append(
                f"{cue_num}\n{_format_srt_time(cursor + c_start)} --> {_format_srt_time(cursor + c_end)}\n{text}\n"
            )
            cue_num += 1
            local_pos = c_end
        scene["captions"] = cues
        cursor += dur
    return ("\n".join(srt_blocks).strip() + "\n" if srt_blocks else "", round(cursor, 2))


def _extract_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        text = text[start : end + 1]
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object.")
    return parsed


def _resolve_api_key() -> str:
    return (
        os.getenv("GEMINI_API_KEY", "")
        or os.getenv("GOOGLE_API_KEY", "")
        or os.getenv("Gemini_API_Key", "")
    ).strip()


def _aspect_crop_save(raw_bytes: bytes, target_path: Path, size: tuple[int, int]) -> bool:
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    fitted = ImageOps.fit(img, size, method=Image.Resampling.LANCZOS)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fitted.save(target_path, format="JPEG", quality=86, optimize=True)
    return target_path.is_file()


def get_ffmpeg_exe() -> str | None:
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe
    except Exception:  # noqa: BLE001
        pass
    return shutil.which("ffmpeg")


def transcode_to_mp4(src_path: Path, dst_path: Path) -> bool:
    ffmpeg = get_ffmpeg_exe()
    if not ffmpeg or not src_path.is_file():
        return False
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(src_path),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        str(dst_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180.0, **hidden_subprocess_kwargs())
    return proc.returncode == 0 and dst_path.is_file() and dst_path.stat().st_size > 1000


def _load_font(size: int, *, bold: bool = False) -> ImageFont.ImageFont:
    candidates = (
        ("C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf", "DejaVuSans-Bold.ttf")
        if bold
        else ("C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf", "DejaVuSans.ttf")
    )
    for fp in candidates:
        try:
            return ImageFont.truetype(fp, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int] = (14, 165, 233)) -> tuple[int, int, int]:
    s = str(hex_color or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return fallback


def _wrap_pil_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> list[str]:
    words = str(text or "").split()
    lines: list[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if draw.textlength(cand, font=font) > max_w and cur:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines


def _draw_pil_biomed_animation(
    draw: ImageDraw.ImageDraw,
    anim_type: str,
    x: int,
    y: int,
    w: int,
    h: int,
    t: float,
    accent: tuple[int, int, int],
    accent2: tuple[int, int, int],
) -> None:
    draw.rounded_rectangle([x, y, x + w, y + h], radius=16, fill=(6, 16, 32), outline=(70, 95, 130), width=2)
    for gx in range(x + 48, x + w, 48):
        draw.line([(gx, y + 4), (gx, y + h - 4)], fill=(18, 42, 72), width=1)
    for gy in range(y + 48, y + h, 48):
        draw.line([(x + 4, gy), (x + w - 4, gy)], fill=(18, 42, 72), width=1)
    cx, cy = x + w // 2, y + h // 2
    ms = min(w, h)

    if anim_type == "ecg_waveform":
        def _ecg(ph: float) -> float:
            p = ph % 1.0
            if 0.12 < p < 0.22:
                return -0.15 * math.sin(((p - 0.12) / 0.10) * math.pi)
            if 0.28 < p < 0.31:
                return 0.18 * ((p - 0.28) / 0.03)
            if 0.31 <= p < 0.35:
                return 0.18 - 1.05 * ((p - 0.31) / 0.04)
            if 0.35 <= p < 0.39:
                return -0.87 + 1.2 * ((p - 0.35) / 0.04)
            if 0.39 <= p < 0.43:
                return 0.33 * (1.0 - (p - 0.39) / 0.04)
            if 0.56 < p < 0.72:
                return -0.26 * math.sin(((p - 0.56) / 0.16) * math.pi)
            return 0.0

        pts = []
        base_y = cy + 12
        for i in range(0, w - 44, 4):
            val = _ecg(i / 180.0 - t * 0.75)
            pts.append((x + 22 + i, base_y + val * ms * 0.40))
        if len(pts) >= 2:
            draw.line(pts, fill=accent2, width=4)
        sx = x + 22 + int((t * 140) % max(1, w - 44))
        sy = base_y + _ecg((sx - (x + 22)) / 180.0 - t * 0.75) * ms * 0.40
        draw.ellipse([sx - 6, sy - 6, sx + 6, sy + 6], fill=(255, 255, 255))
    elif anim_type == "mri_magnetic_coil":
        r = int(ms * 0.34)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=accent, width=10)
        r_in = int(r * 0.76)
        draw.ellipse([cx - r_in, cy - r_in, cx + r_in, cy + r_in], outline=accent2, width=3)
        for i in range(8):
            ang = i * (math.pi / 4.0)
            px = cx + math.cos(ang) * r * 0.42
            py = cy + math.sin(ang) * r * 0.42
            prec = t * 3.8 + i * 0.65
            tx = px + math.cos(prec) * 18
            ty = py + math.sin(prec) * 18 - 8
            draw.line([(px, py), (tx, ty)], fill=(250, 204, 21), width=3)
            draw.ellipse([tx - 4, ty - 4, tx + 4, ty + 4], fill=(250, 204, 21))
    elif anim_type == "ventilator_lung_flow":
        breath = 0.5 + 0.5 * math.sin(t * 2.0)
        sc = 0.78 + breath * 0.25
        draw.line([(cx, cy - int(ms * 0.35)), (cx, cy - int(ms * 0.12))], fill=accent, width=8)
        for side in (-1, 1):
            lx = cx + int(side * ms * 0.20 * sc)
            ly = cy + int(ms * 0.08)
            rx = int(ms * 0.14 * sc)
            ry = int(ms * 0.22 * sc)
            draw.ellipse([lx - rx, ly - ry, lx + rx, ly + ry], fill=(14, 92, 132), outline=accent2, width=3)
        bar_w = w - 60
        draw.rectangle([x + 30, y + h - 26, x + 30 + bar_w, y + h - 18], fill=(35, 52, 74))
        draw.rectangle([x + 30, y + h - 26, x + 30 + int(bar_w * breath), y + h - 18], fill=accent)
    elif anim_type == "ct_xray_gantry":
        r = int(ms * 0.34)
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(120, 140, 165), width=12)
        ang = t * 1.9
        sx, sy = cx + math.cos(ang) * r, cy + math.sin(ang) * r
        dx, dy = cx - math.cos(ang) * r, cy - math.sin(ang) * r
        draw.polygon(
            [(sx, sy), (dx + math.sin(ang) * 32, dy - math.cos(ang) * 32), (dx - math.sin(ang) * 32, dy + math.cos(ang) * 32)],
            fill=(24, 96, 148),
        )
        draw.ellipse([sx - 10, sy - 10, sx + 10, sy + 10], fill=(245, 158, 11))
        draw.ellipse([dx - 10, dy - 10, dx + 10, dy + 10], fill=(16, 185, 129))
        draw.ellipse([cx - int(r * 0.34), cy - int(r * 0.22), cx + int(r * 0.34), cy + int(r * 0.22)], outline=(226, 232, 240), width=3)
    elif anim_type == "ultrasound_beam":
        oy = y + 34
        spread = 36
        draw.pieslice([cx - (h - 70), oy - (h - 70), cx + (h - 70), oy + (h - 70)], start=90 - spread, end=90 + spread, fill=(14, 72, 112), outline=accent)
        for k in range(4):
            rr = int(((t * 85 + k * 55) % max(20, h - 80)) + 20)
            draw.arc([cx - rr, oy - rr, cx + rr, oy + rr], start=90 - spread, end=90 + spread, fill=accent2, width=3)
        draw.rounded_rectangle([cx - 46, y + 18, cx + 46, y + 38], radius=8, fill=(226, 232, 240))
    elif anim_type == "ppg_optical_sensor":
        pulse = 0.5 + 0.5 * math.sin(t * 4.2)
        rr = int(12 + pulse * 6)
        draw.ellipse([x + 60 - rr, y + 54 - rr, x + 60 + rr, y + 54 + rr], fill=(244, 63, 94))
        rr2 = int(12 + (1.0 - pulse) * 6)
        draw.ellipse([x + 115 - rr2, y + 54 - rr2, x + 115 + rr2, y + 54 + rr2], fill=(56, 189, 248))
        pts = []
        for i in range(0, w - 48, 5):
            ph = (i / 110.0 - t * 1.1) * math.pi * 2
            yv = math.sin(ph) * 0.65 + math.sin(ph * 2 - 0.8) * 0.25
            pts.append((x + 24 + i, cy + 28 - yv * ms * 0.24))
        if len(pts) >= 2:
            draw.line(pts, fill=(251, 113, 133), width=4)
    elif anim_type == "circuit_signal_flow":
        nodes = ["SENSOR", "AMP", "FILTER", "ADC", "DISPLAY"]
        pad = 48
        step = (w - pad * 2) / max(1, len(nodes) - 1)
        draw.line([(x + pad, cy), (x + w - pad, cy)], fill=accent, width=3)
        pkx = x + pad + int((t * 160) % max(1, w - pad * 2))
        draw.ellipse([pkx - 8, cy - 8, pkx + 8, cy + 8], fill=(250, 204, 21))
        fn = _load_font(13, bold=True)
        for idx, lbl in enumerate(nodes):
            nx = int(x + pad + idx * step)
            draw.rounded_rectangle([nx - 40, cy - 26, nx + 40, cy + 26], radius=10, fill=(15, 32, 53), outline=accent if idx % 2 == 0 else accent2, width=2)
            tw = draw.textlength(lbl, font=fn)
            draw.text((nx - tw / 2, cy - 8), lbl, fill=(248, 250, 252), font=fn)
    else:
        steps = ["1. Acquire", "2. Process", "3. Verify", "4. Deliver"]
        pad = 28
        bw = (w - pad * 2 - 30) // 4
        active = int(t * 0.9) % 4
        fn = _load_font(16, bold=True)
        for idx, lbl in enumerate(steps):
            bx = x + pad + idx * (bw + 10)
            draw.rounded_rectangle([bx, cy - 34, bx + bw, cy + 34], radius=12, fill=accent if idx == active else (15, 32, 53), outline=(255, 255, 255) if idx == active else accent2, width=2)
            tw = draw.textlength(lbl, font=fn)
            draw.text((bx + (bw - tw) / 2, cy - 10), lbl, fill=(255, 255, 255), font=fn)


def _synth_edge_tts_sync(text: str, voice: str, out_path: Path) -> bool:
    import edge_tts

    async def _run() -> None:
        comm = edge_tts.Communicate(text, voice)
        await comm.save(str(out_path))

    try:
        asyncio.run(_run())
    except RuntimeError:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_run())
        finally:
            loop.close()
    return out_path.is_file() and out_path.stat().st_size > 200


class VideoStudioService:
    """Generates realistic animated medical-tech & concept videos with voiceover, subtitles, and brand attribution."""

    def __init__(
        self,
        settings: Settings,
        database: DatabaseService,
        *,
        gemini_provider: Any | None = None,
        company_desk: Any | None = None,
        social_hub: Any | None = None,
        enable_network_calls: bool | None = None,
        image_fetcher: Any | None = None,
        tts_synth: Any | None = None,
    ) -> None:
        self._settings = settings
        self._db = database
        self._provider = gemini_provider
        self._company_desk = company_desk
        self._social = social_hub
        self._root_dir = settings.data_dir / "video_studio"
        self._root_dir.mkdir(parents=True, exist_ok=True)
        self._enable_network = (not bool(os.getenv("PYTEST_CURRENT_TEST"))) if enable_network_calls is None else bool(enable_network_calls)
        self._image_fetcher = image_fetcher
        self._tts_synth = tts_synth
        self._lock = threading.Lock()

    def _project_dir(self, project_id: str) -> Path:
        clean_id = re.sub(r"[^A-Za-z0-9\-]", "", str(project_id or ""))
        p = self._root_dir / clean_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _resolve_brand(
        self,
        owner_id: str,
        *,
        company_id: str = "",
        brand_name: str = "",
        brand_website: str = "",
        brand_color: str = "",
        cta_text: str = "",
    ) -> dict[str, Any]:
        resolved = {
            "company_id": str(company_id or "").strip(),
            "brand_name": str(brand_name or "").strip(),
            "brand_website": _normalize_url(brand_website),
            "brand_color": str(brand_color or "#0ea5e9").strip() or "#0ea5e9",
            "cta_text": str(cta_text or "").strip(),
            "linked_account_ids": [],
        }
        if resolved["company_id"] and self._company_desk is not None:
            try:
                comp = self._company_desk.get_company(owner_id, resolved["company_id"])
                if comp:
                    if not resolved["brand_name"]:
                        resolved["brand_name"] = str(comp.get("name") or "")
                    if not resolved["brand_website"]:
                        resolved["brand_website"] = _normalize_url(str(comp.get("website_url") or ""))
                    if not brand_color and comp.get("brand_color"):
                        resolved["brand_color"] = str(comp.get("brand_color"))
                    linked = comp.get("linked_account_ids") or []
                    if isinstance(linked, list):
                        resolved["linked_account_ids"] = [str(x) for x in linked]
            except Exception as exc:  # noqa: BLE001
                logger.debug("Company brand resolution skipped: %s", exc)
        if not resolved["cta_text"]:
            if resolved["brand_website"]:
                host = urlsplit(resolved["brand_website"]).netloc.replace("www.", "")
                resolved["cta_text"] = f"Learn more at {host}"
            elif resolved["brand_name"]:
                resolved["cta_text"] = f"Follow {resolved['brand_name']} for more"
        return resolved

    def _fallback_storyboard(
        self,
        topic: str,
        scene_count: int,
        brand_name: str,
        cta_text: str,
    ) -> dict[str, Any]:
        base_anim = _infer_animation_type(topic, 0)
        templates = [
            ("Clinical Overview", "INTRODUCTION", base_anim, f"{topic} plays a vital role in modern healthcare by translating physical measurements into clear clinical insight."),
            ("Core Physical Principle", "PHYSICS & MECHANISM", "circuit_signal_flow" if base_anim != "circuit_signal_flow" else "mri_magnetic_coil", f"At the core of {topic}, precision sensors and controlled energy interact with biological tissue to capture accurate signals."),
            ("Signal Processing & Control", "ENGINEERING", "ecg_waveform" if base_anim != "ecg_waveform" else "ppg_optical_sensor", "Acquired signals pass through low-noise amplification, filtering, and digital calibration to eliminate clinical artifacts."),
            ("Patient Safety & Accuracy", "SAFETY", "ventilator_lung_flow" if base_anim != "ventilator_lung_flow" else "ultrasound_beam", "Real-time alarms, redundancy checks, and standardized calibration protocols protect patients during continuous monitoring."),
            ("Key Takeaway & Next Steps", "SUMMARY", "medical_process_steps", f"Mastering {topic} bridges biomedical engineering and bedside care." + (f" {cta_text}." if cta_text else "")),
            ("Clinical Workflow Integration", "WORKFLOW", "ct_xray_gantry", "Modern systems export structured telemetry to hospital dashboards so clinicians act faster with reliable context."),
            ("Calibration & Maintenance", "QUALITY", "ppg_optical_sensor", "Routine preventive checks verify transducer accuracy, electrical safety, and optimal clinical uptime."),
        ]
        scenes = []
        for idx in range(scene_count):
            t_title, badge, anim, narr = templates[idx % len(templates)]
            scenes.append(
                {
                    "index": idx,
                    "title": t_title,
                    "badge": badge,
                    "narration": narr,
                    "bullets": [
                        f"Core concept: {topic[:42]}",
                        "Precision biomedical engineering workflow",
                        "Clinical safety & calibration focus",
                    ],
                    "animation_type": anim,
                    "callouts": [
                        {"label": "Primary Stage", "detail": badge.title(), "x_pct": 30, "y_pct": 36},
                        {"label": "Output Signal", "detail": "Calibrated Telemetry", "x_pct": 68, "y_pct": 62},
                    ],
                    "key_metric": {"label": "STAGE", "value": f"{idx + 1}/{scene_count}", "unit": ""},
                    "image_prompt": f"Photorealistic 3D medical technology visualization of {topic}, focus on {t_title.lower()}, studio clinical lighting, ultra-detailed hardware cutaway, dark blue-slate background, no text, no labels, no watermark, 8k",
                }
            )
        caption = f"Understanding {topic} — engineered for clinical precision."
        if brand_name:
            caption += f"\nPresented by {brand_name}."
        if cta_text:
            caption += f"\n{cta_text}"
        return {
            "title": topic[:90].strip().title(),
            "social_caption": caption,
            "hashtags": ["#BiomedicalEngineering", "#MedicalTechnology", "#MedTech", "#ClinicalEngineering", "#HealthcareInnovation"],
            "scenes": scenes,
        }

    def _generate_storyboard(
        self,
        *,
        topic: str,
        domain: str,
        visual_style: str,
        scene_count: int,
        brand_name: str,
        brand_website: str,
        cta_text: str,
    ) -> dict[str, Any]:
        if self._provider is None or not self._enable_network:
            return self._fallback_storyboard(topic, scene_count, brand_name, cta_text)
        sys_prompt = (
            "You are an expert Biomedical Engineering & Medical Technology Video Director. "
            "Produce accurate, realistic, scientifically grounded video storyboards ready for social media. "
            "Return STRICT JSON ONLY with keys: title, social_caption, hashtags (array of 5-7 #tags), scenes (array). "
            f"Each scene must have: title, badge (1-2 uppercase words), narration (22-36 crisp spoken words, natural British English explainer style), "
            f"bullets (2-3 short spec/key phrases), animation_type (ONE of: {', '.join(ANIMATION_TYPES)}), "
            "callouts (array of 2-3 objects with label, detail, x_pct 24-76, y_pct 24-72), "
            "key_metric (object with label, value, unit — realistic clinical numbers), "
            "image_prompt (detailed photorealistic visual prompt matching the requested visual style, explicitly stating 'no text, no words, no labels, no watermarks')."
        )
        brand_note = ""
        if brand_name or brand_website:
            brand_note = f" Brand attribution: {brand_name} ({brand_website}). CTA: {cta_text}."
        user_prompt = (
            f"Create a {scene_count}-scene explainer video storyboard about: {topic}\n"
            f"Domain: {domain}\nVisual style: {visual_style}.{brand_note}\n"
            "Make the final scene conclude cleanly with the clinical takeaway"
            + (f" and naturally reference {brand_name}." if brand_name else ".")
        )
        try:
            res = self._provider.generate_with_tools(
                [{"role": "user", "parts": [{"text": user_prompt}]}],
                tools=[],
                system_instruction=sys_prompt,
                temperature=0.35,
                max_output_tokens=2600,
                response_mime_type="application/json",
            )
            data = _extract_json_object(str((res or {}).get("text") or ""))
            raw_scenes = data.get("scenes") or []
            if not isinstance(raw_scenes, list) or not raw_scenes:
                raise ValueError("Storyboard missing scenes.")
            scenes = []
            for idx, item in enumerate(raw_scenes[:scene_count]):
                if not isinstance(item, dict):
                    continue
                anim = str(item.get("animation_type") or "").strip().lower()
                if anim not in ANIMATION_TYPES:
                    anim = _infer_animation_type(f"{item.get('title', '')} {item.get('narration', '')} {topic}", idx)
                callouts = []
                for c in (item.get("callouts") or [])[:3]:
                    if isinstance(c, dict) and c.get("label"):
                        callouts.append(
                            {
                                "label": str(c["label"])[:36],
                                "detail": str(c.get("detail") or "")[:64],
                                "x_pct": max(18, min(82, int(float(c.get("x_pct") or 35)))),
                                "y_pct": max(20, min(74, int(float(c.get("y_pct") or 40)))),
                            }
                        )
                km = item.get("key_metric") if isinstance(item.get("key_metric"), dict) else {}
                scenes.append(
                    {
                        "index": idx,
                        "title": str(item.get("title") or f"Scene {idx + 1}")[:80],
                        "badge": str(item.get("badge") or "CONCEPT")[:24].upper(),
                        "narration": str(item.get("narration") or "").strip()[:500],
                        "bullets": [str(b)[:80] for b in (item.get("bullets") or [])[:3] if str(b).strip()],
                        "animation_type": anim,
                        "callouts": callouts,
                        "key_metric": {
                            "label": str(km.get("label") or "")[:20].upper(),
                            "value": str(km.get("value") or "")[:16],
                            "unit": str(km.get("unit") or "")[:14],
                        },
                        "image_prompt": str(item.get("image_prompt") or f"Photorealistic {visual_style} illustration of {topic}, {item.get('title','')}, no text, no labels")[:600],
                    }
                )
            if not scenes:
                raise ValueError("No valid scenes parsed.")
            return {
                "title": str(data.get("title") or topic)[:120],
                "social_caption": str(data.get("social_caption") or f"Explaining {topic}.")[:1200],
                "hashtags": [
                    str(h) if str(h).startswith("#") else f"#{h}"
                    for h in (data.get("hashtags") or [])[:8]
                    if str(h).strip()
                ],
                "scenes": scenes,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("Gemini storyboard fallback used: %s", exc)
            return self._fallback_storyboard(topic, scene_count, brand_name, cta_text)

    def _generate_scene_image(
        self,
        prompt: str,
        target_path: Path,
        aspect_ratio: str,
    ) -> str:
        """Return 'gemini_image' on success, or 'procedural_animation' on fallback."""
        size = SUPPORTED_ASPECTS.get(aspect_ratio, (1280, 720))
        if self._image_fetcher is not None:
            raw = self._image_fetcher(prompt, aspect_ratio)
            if raw and _aspect_crop_save(raw, target_path, size):
                return "gemini_image"
            return "procedural_animation"
        if not self._enable_network:
            return "procedural_animation"
        api_key = _resolve_api_key()
        if not api_key:
            return "procedural_animation"
        enhanced = (
            f"{prompt}. Aspect ratio {aspect_ratio}. Clean composition with darker edges for overlay readability. "
            "No text, no typography, no labels, no logos, no watermark."
        )
        payload = {
            "contents": [{"parts": [{"text": enhanced}]}],
            "generationConfig": {"responseModalities": ["IMAGE", "TEXT"]},
        }
        for model in _IMAGE_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = httpx.post(url, params={"key": api_key}, json=payload, timeout=35.0)
                if resp.status_code != 200:
                    logger.debug("Image model %s returned %s", model, resp.status_code)
                    continue
                body = resp.json()
                for cand in body.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        inline = part.get("inlineData") or part.get("inline_data")
                        if isinstance(inline, dict) and inline.get("data"):
                            raw = base64.b64decode(inline["data"])
                            if _aspect_crop_save(raw, target_path, size):
                                return "gemini_image"
            except Exception as exc:  # noqa: BLE001
                logger.debug("Gemini image generation (%s) skipped: %s", model, exc)
        return "procedural_animation"

    def _synthesize_scene_audio(
        self,
        text: str,
        voice_name: str,
        out_path: Path,
    ) -> tuple[bool, float]:
        clean_text = str(text or "").strip()
        if not clean_text:
            return (False, 4.5)
        if self._tts_synth is not None:
            ok = bool(self._tts_synth(clean_text, voice_name, out_path))
            if ok and out_path.is_file():
                return (True, _estimate_mp3_duration_sec(out_path.read_bytes(), clean_text))
            return (False, _estimate_mp3_duration_sec(b"", clean_text))
        if not self._enable_network:
            return (False, _estimate_mp3_duration_sec(b"", clean_text))
        try:
            ok = _synth_edge_tts_sync(clean_text, voice_name, out_path)
            if ok:
                return (True, _estimate_mp3_duration_sec(out_path.read_bytes(), clean_text))
        except Exception as exc:  # noqa: BLE001
            logger.debug("edge-tts scene synthesis fallback: %s", exc)
        return (False, _estimate_mp3_duration_sec(b"", clean_text))

    # ------------------------------------------------------------------
    # Project Generation & CRUD
    # ------------------------------------------------------------------
    def generate_project(
        self,
        owner_id: str,
        *,
        topic: str,
        domain: str = "medical_tech",
        aspect_ratio: str = "16:9",
        visual_style: str = "realistic_3d_medical",
        voice_name: str = "en-GB-SoniaNeural",
        scene_count: int = 5,
        generate_ai_images: bool = True,
        company_id: str = "",
        brand_name: str = "",
        brand_website: str = "",
        brand_color: str = "",
        cta_text: str = "",
        show_marda_badge: bool = True,
    ) -> dict[str, Any]:
        clean_topic = str(topic or "").strip()
        if len(clean_topic) < 3:
            raise ValueError("Please provide a topic or medical equipment concept.")
        aspect = aspect_ratio if aspect_ratio in SUPPORTED_ASPECTS else "16:9"
        voice = voice_name if voice_name in SUPPORTED_VOICES else "en-GB-SoniaNeural"
        count = max(3, min(7, int(scene_count or 5)))

        brand = self._resolve_brand(
            owner_id,
            company_id=company_id,
            brand_name=brand_name,
            brand_website=brand_website,
            brand_color=brand_color,
            cta_text=cta_text,
        )
        utm_campaign = f"marda_{_slugify(clean_topic, 26)}_{_utc_now().strftime('%Y%m')}"
        attr_links = build_attribution_links(brand["brand_website"], utm_campaign)

        project_id = str(uuid.uuid4())
        pdir = self._project_dir(project_id)

        sb = self._generate_storyboard(
            topic=clean_topic,
            domain=domain,
            visual_style=visual_style,
            scene_count=count,
            brand_name=brand["brand_name"],
            brand_website=brand["brand_website"],
            cta_text=brand["cta_text"],
        )
        scenes = sb["scenes"]

        # Parallelize Gemini realistic images + neural voiceover synthesis per scene
        def _build_media(scene: dict[str, Any]) -> None:
            idx = int(scene["index"])
            img_name = f"scene_{idx}.jpg"
            aud_name = f"scene_{idx}.mp3"
            img_source = "procedural_animation"
            if generate_ai_images:
                img_source = self._generate_scene_image(scene["image_prompt"], pdir / img_name, aspect)
            has_audio, dur = self._synthesize_scene_audio(scene["narration"], voice, pdir / aud_name)
            scene["image_filename"] = img_name if img_source == "gemini_image" else ""
            scene["image_source"] = img_source
            scene["audio_filename"] = aud_name if has_audio else ""
            scene["duration_sec"] = dur

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(_build_media, scenes))

        srt_text, total_dur = _build_srt_and_cues(scenes)
        caption = sb["social_caption"]
        if attr_links.get("website") and attr_links["website"] not in caption and brand["brand_website"] not in caption:
            caption = f"{caption}\n\n🔗 {attr_links['website']}"
        stamp = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute(
                """
                INSERT INTO video_studio_projects (
                    id, owner_id, title, topic, domain, aspect_ratio, visual_style, voice_name,
                    company_id, brand_name, brand_website, brand_color, cta_text, show_marda_badge,
                    utm_campaign, scene_count, status, storyboard_json, srt_content,
                    social_caption, hashtags_json, published_links_json,
                    rendered_video_filename, total_duration_sec, error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?, ?, ?, ?, '[]', '', ?, '', ?, ?)
                """,
                (
                    project_id,
                    owner_id,
                    sb["title"],
                    clean_topic,
                    domain,
                    aspect,
                    visual_style,
                    voice,
                    brand["company_id"],
                    brand["brand_name"],
                    brand["brand_website"],
                    brand["brand_color"],
                    brand["cta_text"],
                    1 if show_marda_badge else 0,
                    utm_campaign,
                    len(scenes),
                    json.dumps(scenes),
                    srt_text,
                    caption,
                    json.dumps(sb["hashtags"]),
                    total_dur,
                    stamp,
                    stamp,
                ),
            )
        if self._enable_network and get_ffmpeg_exe():
            try:
                self.render_mp4_server_side(owner_id, project_id, fps=15)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Server-side MP4 render skipped for %s: %s", project_id, exc)
        return self.get_project(owner_id, project_id)  # type: ignore[return-value]

    def _hydrate_project(self, row: Any) -> dict[str, Any]:
        pid = str(row["id"])
        scenes = json.loads(str(row["storyboard_json"] or "[]"))
        for sc in scenes:
            img_fn = str(sc.get("image_filename") or "")
            aud_fn = str(sc.get("audio_filename") or "")
            sc["image_url"] = (
                f"/api/v1/personal/video-studio/projects/{pid}/assets/{img_fn}"
                if img_fn and self.resolve_asset(pid, img_fn)
                else ""
            )
            sc["audio_url"] = (
                f"/api/v1/personal/video-studio/projects/{pid}/assets/{aud_fn}"
                if aud_fn and self.resolve_asset(pid, aud_fn)
                else ""
            )
        vid_fn = str(row["rendered_video_filename"] or "")
        vid_url = (
            f"/api/v1/personal/video-studio/projects/{pid}/assets/{vid_fn}"
            if vid_fn and self.resolve_asset(pid, vid_fn)
            else ""
        )
        brand_website = str(row["brand_website"] or "")
        utm = str(row["utm_campaign"] or "")
        attr_links = build_attribution_links(brand_website, utm)
        pubs = json.loads(str(row["published_links_json"] or "[]"))
        linked_accounts: list[str] = []
        if row["company_id"] and self._company_desk is not None:
            try:
                comp = self._company_desk.get_company(str(row["owner_id"]), str(row["company_id"]))
                if comp:
                    linked_accounts = [str(x) for x in (comp.get("linked_account_ids") or [])]
            except Exception:  # noqa: BLE001
                pass
        embed_html = self._build_embed_html(
            title=str(row["title"]),
            brand_name=str(row["brand_name"] or ""),
            website_url=attr_links.get("website") or brand_website,
            video_url=vid_url,
            srt_url=f"/api/v1/personal/video-studio/projects/{pid}/srt",
        )
        return {
            "id": pid,
            "title": str(row["title"]),
            "topic": str(row["topic"]),
            "domain": str(row["domain"]),
            "aspect_ratio": str(row["aspect_ratio"]),
            "visual_style": str(row["visual_style"]),
            "voice_name": str(row["voice_name"]),
            "company_id": str(row["company_id"] or ""),
            "brand_name": str(row["brand_name"] or ""),
            "brand_website": brand_website,
            "brand_color": str(row["brand_color"] or "#0ea5e9"),
            "cta_text": str(row["cta_text"] or ""),
            "show_marda_badge": bool(row["show_marda_badge"]),
            "utm_campaign": utm,
            "attribution_links": attr_links,
            "linked_account_ids": linked_accounts,
            "embed_html": embed_html,
            "scene_count": len(scenes),
            "status": str(row["status"]),
            "scenes": scenes,
            "srt_url": f"/api/v1/personal/video-studio/projects/{pid}/srt",
            "social_caption": str(row["social_caption"] or ""),
            "hashtags": json.loads(str(row["hashtags_json"] or "[]")),
            "published_links": pubs,
            "rendered_video_filename": vid_fn,
            "rendered_video_url": vid_url,
            "total_duration_sec": float(row["total_duration_sec"] or 0.0),
            "ai_images_count": sum(1 for sc in scenes if sc.get("image_url")),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    @staticmethod
    def _build_embed_html(*, title: str, brand_name: str, website_url: str, video_url: str, srt_url: str) -> str:
        safe_title = title.replace('"', "&quot;")
        src_attr = video_url or "<UPLOADED_VIDEO_URL>"
        byline = f" by {brand_name}" if brand_name else ""
        link_part = f' — <a href="{website_url}" rel="noopener">{website_url}</a>' if website_url else ""
        return (
            f'<figure class="marda-video-embed">\n'
            f'  <video controls preload="metadata" width="100%" title="{safe_title}">\n'
            f'    <source src="{src_attr}" type="video/mp4">\n'
            f'    <track kind="subtitles" srclang="en" label="English" src="{srt_url}">\n'
            f'  </video>\n'
            f'  <figcaption>{safe_title}{byline}{link_part}</figcaption>\n'
            f'</figure>'
        )

    def list_projects(self, owner_id: str = "local", *, company_id: str = "") -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            if company_id:
                rows = conn.execute(
                    "SELECT * FROM video_studio_projects WHERE owner_id = ? AND company_id = ? ORDER BY created_at DESC LIMIT 60",
                    (owner_id, company_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM video_studio_projects WHERE owner_id = ? ORDER BY created_at DESC LIMIT 60",
                    (owner_id,),
                ).fetchall()
        return [self._hydrate_project(r) for r in rows]

    def get_project(self, owner_id: str, project_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
        return self._hydrate_project(row) if row is not None else None

    def get_srt(self, owner_id: str, project_id: str) -> str | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT srt_content FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
        return str(row["srt_content"] or "") if row is not None else None

    def resolve_asset(self, project_id: str, filename: str) -> Path | None:
        clean_pid = re.sub(r"[^A-Za-z0-9\-]", "", str(project_id or ""))
        clean_fn = str(filename or "").strip()
        if not clean_pid or not _SAFE_ASSET_RE.match(clean_fn):
            return None
        base = (self._root_dir / clean_pid).resolve()
        candidate = (base / clean_fn).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def update_scene(
        self,
        owner_id: str,
        project_id: str,
        scene_index: int,
        updates: dict[str, Any],
        *,
        resynthesize_audio: bool = True,
    ) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            scenes = json.loads(str(row["storyboard_json"] or "[]"))
            if not (0 <= scene_index < len(scenes)):
                raise IndexError("Scene index out of range.")
            sc = scenes[scene_index]
            narration_changed = False
            if "title" in updates and updates["title"] is not None:
                sc["title"] = str(updates["title"])[:80]
            if "badge" in updates and updates["badge"] is not None:
                sc["badge"] = str(updates["badge"])[:24].upper()
            if "animation_type" in updates and updates["animation_type"] in ANIMATION_TYPES:
                sc["animation_type"] = str(updates["animation_type"])
            if "bullets" in updates and isinstance(updates["bullets"], list):
                sc["bullets"] = [str(b)[:80] for b in updates["bullets"][:3] if str(b).strip()]
            if "narration" in updates and updates["narration"] is not None:
                new_n = str(updates["narration"]).strip()[:500]
                if new_n != sc.get("narration"):
                    sc["narration"] = new_n
                    narration_changed = True
            if narration_changed and resynthesize_audio:
                aud_name = f"scene_{scene_index}.mp3"
                has_aud, dur = self._synthesize_scene_audio(
                    sc["narration"],
                    str(row["voice_name"]),
                    self._project_dir(project_id) / aud_name,
                )
                sc["audio_filename"] = aud_name if has_aud else ""
                sc["duration_sec"] = dur
            srt_text, total_dur = _build_srt_and_cues(scenes)
            conn.execute(
                """
                UPDATE video_studio_projects
                SET storyboard_json = ?, srt_content = ?, total_duration_sec = ?, updated_at = ?
                WHERE id = ? AND owner_id = ?
                """,
                (json.dumps(scenes), srt_text, total_dur, _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    def regenerate_scene_image(
        self,
        owner_id: str,
        project_id: str,
        scene_index: int,
        custom_prompt: str = "",
    ) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            scenes = json.loads(str(row["storyboard_json"] or "[]"))
            if not (0 <= scene_index < len(scenes)):
                raise IndexError("Scene index out of range.")
            sc = scenes[scene_index]
            prompt = str(custom_prompt or sc.get("image_prompt") or "").strip()
            sc["image_prompt"] = prompt[:600]
            img_name = f"scene_{scene_index}.jpg"
            src = self._generate_scene_image(prompt, self._project_dir(project_id) / img_name, str(row["aspect_ratio"]))
            sc["image_filename"] = img_name if src == "gemini_image" else ""
            sc["image_source"] = src
            conn.execute(
                "UPDATE video_studio_projects SET storyboard_json = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (json.dumps(scenes), _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    def save_rendered_video(self, owner_id: str, project_id: str, filename: str, raw_bytes: bytes) -> dict[str, Any] | None:
        if not raw_bytes:
            raise ValueError("Video payload is empty.")
        ext = Path(str(filename or "video.webm")).suffix.lower()
        if ext not in _SAFE_VIDEO_EXTS:
            ext = ".webm"
        safe_name = f"rendered_{uuid.uuid4().hex[:8]}{ext}"
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT rendered_video_filename FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            old_fn = str(row["rendered_video_filename"] or "")
            pdir = self._project_dir(project_id)
            (pdir / safe_name).write_bytes(raw_bytes)
            if old_fn and old_fn != safe_name:
                old_p = self.resolve_asset(project_id, old_fn)
                if old_p is not None:
                    old_p.unlink(missing_ok=True)
            conn.execute(
                "UPDATE video_studio_projects SET rendered_video_filename = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (safe_name, _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    # ------------------------------------------------------------------
    # Website & Social Publication Attribution Tracking
    # ------------------------------------------------------------------
    def record_publication_link(
        self,
        owner_id: str,
        project_id: str,
        *,
        platform: str,
        url: str,
        website_page: str = "",
        views: int = 0,
        clicks: int = 0,
        engagement: int = 0,
        notes: str = "",
    ) -> dict[str, Any] | None:
        clean_plat = str(platform or "website").strip().lower()[:32]
        clean_url = _normalize_url(url)
        if not clean_url:
            raise ValueError("Provide a valid http:// or https:// published URL.")
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT published_links_json, utm_campaign FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            pubs = json.loads(str(row["published_links_json"] or "[]"))
            pubs.insert(
                0,
                {
                    "id": str(uuid.uuid4()),
                    "platform": clean_plat,
                    "url": clean_url,
                    "website_page": _normalize_url(website_page) if website_page else "",
                    "utm_campaign": str(row["utm_campaign"] or ""),
                    "views": max(0, int(views or 0)),
                    "clicks": max(0, int(clicks or 0)),
                    "engagement": max(0, int(engagement or 0)),
                    "notes": str(notes or "")[:200],
                    "published_at": _utc_now_iso(),
                },
            )
            conn.execute(
                "UPDATE video_studio_projects SET published_links_json = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (json.dumps(pubs), _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    def update_publication_metrics(
        self,
        owner_id: str,
        project_id: str,
        pub_id: str,
        updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT published_links_json FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            pubs = json.loads(str(row["published_links_json"] or "[]"))
            found = False
            for item in pubs:
                if item.get("id") == pub_id:
                    for k in ("views", "clicks", "engagement"):
                        if k in updates and updates[k] is not None:
                            item[k] = max(0, int(updates[k]))
                    if "url" in updates and updates["url"]:
                        norm = _normalize_url(str(updates["url"]))
                        if norm:
                            item["url"] = norm
                    if "notes" in updates and updates["notes"] is not None:
                        item["notes"] = str(updates["notes"])[:200]
                    found = True
                    break
            if not found:
                return None
            conn.execute(
                "UPDATE video_studio_projects SET published_links_json = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (json.dumps(pubs), _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    def delete_publication_link(self, owner_id: str, project_id: str, pub_id: str) -> dict[str, Any] | None:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT published_links_json FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            ).fetchone()
            if row is None:
                return None
            pubs = [p for p in json.loads(str(row["published_links_json"] or "[]")) if p.get("id") != pub_id]
            conn.execute(
                "UPDATE video_studio_projects SET published_links_json = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (json.dumps(pubs), _utc_now_iso(), project_id, owner_id),
            )
        return self.get_project(owner_id, project_id)

    def get_attribution_summary(self, owner_id: str = "local") -> dict[str, Any]:
        projects = self.list_projects(owner_id)
        by_brand: dict[str, dict[str, Any]] = {}
        total_views = 0
        total_clicks = 0
        total_engagement = 0
        total_pubs = 0
        rendered = 0
        for p in projects:
            if p["rendered_video_url"]:
                rendered += 1
            brand_key = p["brand_name"] or "Personal / Unassigned"
            entry = by_brand.setdefault(
                brand_key,
                {
                    "brand_name": brand_key,
                    "company_id": p["company_id"],
                    "brand_website": p["brand_website"],
                    "videos": 0,
                    "publications": 0,
                    "views": 0,
                    "clicks": 0,
                    "engagement": 0,
                },
            )
            entry["videos"] += 1
            for pub in p["published_links"]:
                total_pubs += 1
                entry["publications"] += 1
                v = int(pub.get("views") or 0)
                c = int(pub.get("clicks") or 0)
                e = int(pub.get("engagement") or 0)
                total_views += v
                total_clicks += c
                total_engagement += e
                entry["views"] += v
                entry["clicks"] += c
                entry["engagement"] += e
        return {
            "total_projects": len(projects),
            "rendered_videos": rendered,
            "total_publications": total_pubs,
            "total_views": total_views,
            "total_clicks": total_clicks,
            "total_engagement": total_engagement,
            "brands": sorted(by_brand.values(), key=lambda x: (-x["videos"], x["brand_name"])),
        }

    def render_mp4_server_side(self, owner_id: str, project_id: str, *, fps: int = 15) -> dict[str, Any] | None:
        """Render a real fast-start H.264/AAC MP4 with animated biomedical visuals, voiceover & burned subtitles."""
        ffmpeg = get_ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError("ffmpeg is not available. Install imageio-ffmpeg.")
        proj = self.get_project(owner_id, project_id)
        if proj is None:
            return None
        scenes = proj.get("scenes") or []
        if not scenes:
            raise ValueError("Project has no scenes to render.")

        W, H = SUPPORTED_ASPECTS.get(str(proj.get("aspect_ratio") or "16:9"), (1280, 720))
        is_portrait = H > W
        eff_fps = max(10, min(30, int(fps or 15)))
        accent = _hex_to_rgb(str(proj.get("brand_color") or "#0ea5e9"), (14, 165, 233))
        accent2 = (52, 211, 153)
        pdir = self._project_dir(project_id)

        f_badge = _load_font(15, bold=True)
        f_title = _load_font(34 if is_portrait else 38, bold=True)
        f_bullet = _load_font(17, bold=True)
        f_metric_lbl = _load_font(13, bold=True)
        f_metric_val = _load_font(28, bold=True)
        f_sub = _load_font(24 if is_portrait else 26, bold=True)
        f_cta = _load_font(21, bold=True)
        f_callout = _load_font(14, bold=True)

        # Pre-render static background gradient once
        base_bg = Image.new("RGB", (W, H), (6, 17, 33))
        bg_draw = ImageDraw.Draw(base_bg)
        for yy in range(H):
            ratio = yy / float(max(1, H - 1))
            bg_draw.line([(0, yy), (W, yy)], fill=(int(6 + 10 * ratio), int(17 + 20 * ratio), int(33 + 32 * ratio)))

        pad = int(W * 0.045)
        tmp_dir = Path(tempfile.mkdtemp(prefix="marda_vid_"))
        seg_files: list[Path] = []
        try:
            for s_idx, sc in enumerate(scenes):
                dur = max(3.5, float(sc.get("duration_sec") or 6.0))
                n_frames = max(15, int(round(dur * eff_fps)))
                seg_path = tmp_dir / f"seg_{s_idx}.mp4"
                audio_fn = str(sc.get("audio_filename") or "")
                audio_path = self.resolve_asset(project_id, audio_fn) if audio_fn else None

                sc_img_bg: Image.Image | None = None
                img_fn = str(sc.get("image_filename") or "")
                if img_fn:
                    ip = self.resolve_asset(project_id, img_fn)
                    if ip is not None:
                        try:
                            sc_img_bg = ImageOps.fit(Image.open(ip).convert("RGB"), (W, H), method=Image.Resampling.LANCZOS)
                        except OSError:
                            sc_img_bg = None

                cmd = [
                    ffmpeg,
                    "-y",
                    "-f",
                    "rawvideo",
                    "-vcodec",
                    "rawvideo",
                    "-s",
                    f"{W}x{H}",
                    "-pix_fmt",
                    "rgb24",
                    "-r",
                    str(eff_fps),
                    "-i",
                    "-",
                ]
                if audio_path is not None:
                    cmd.extend(["-i", str(audio_path)])
                else:
                    cmd.extend(["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
                cmd.extend(
                    [
                        "-c:v",
                        "libx264",
                        "-preset",
                        "veryfast",
                        "-pix_fmt",
                        "yuv420p",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "128k",
                        "-ar",
                        "44100",
                        "-ac",
                        "2",
                        "-t",
                        f"{dur:.2f}",
                        str(seg_path),
                    ]
                )
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    **hidden_subprocess_kwargs(),
                )
                assert proc.stdin is not None
                total_dur = max(1.0, float(proj.get("total_duration_sec") or dur))
                s_start = float(sc.get("start_sec") or 0.0)
                is_last = s_idx == len(scenes) - 1
                badge_txt = str(sc.get("badge") or "CONCEPT").upper()
                brand_txt = str(proj.get("brand_name") or "").strip()
                if not brand_txt and proj.get("brand_website"):
                    brand_txt = str(proj["brand_website"]).replace("https://", "").replace("http://", "").strip("/")
                km = sc.get("key_metric") if isinstance(sc.get("key_metric"), dict) else {}

                for f_idx in range(n_frames):
                    local_t = f_idx / float(eff_fps)
                    img = base_bg.copy()
                    if sc_img_bg is not None:
                        img = Image.blend(img, sc_img_bg, 0.42)
                    draw = ImageDraw.Draw(img)

                    # Badge
                    bw = int(draw.textlength(badge_txt, font=f_badge)) + 34
                    draw.rounded_rectangle([pad, pad - 6, pad + bw, pad + 28], radius=17, fill=accent)
                    draw.text((pad + 17, pad + 2), badge_txt, fill=(255, 255, 255), font=f_badge)

                    # Brand watermark pill
                    if proj.get("show_marda_badge") and brand_txt:
                        tw_b = int(draw.textlength(brand_txt, font=f_badge)) + 32
                        draw.rounded_rectangle([W - pad - tw_b, pad - 6, W - pad, pad + 28], radius=17, fill=(15, 23, 42), outline=accent, width=2)
                        draw.text((W - pad - tw_b + 16, pad + 2), brand_txt, fill=(248, 250, 252), font=f_badge)

                    # Title
                    title_y = pad + 56
                    t_lines = _wrap_pil_text(draw, str(sc.get("title") or ""), f_title, W - pad * 2 if is_portrait else int(W * 0.56))
                    for li, ln in enumerate(t_lines[:2]):
                        draw.text((pad, title_y + li * 44), ln, fill=(248, 250, 252), font=f_title)

                    # Key Metric HUD
                    if km.get("value"):
                        mw, mh = 200, 76
                        mx, my = W - pad - mw, pad + 42
                        draw.rounded_rectangle([mx, my, mx + mw, my + mh], radius=14, fill=(15, 23, 42), outline=accent2, width=2)
                        draw.text((mx + 14, my + 12), str(km.get("label") or "SPEC"), fill=(148, 163, 184), font=f_metric_lbl)
                        mv = f"{km.get('value')} {km.get('unit') or ''}".strip()
                        draw.text((mx + 14, my + 34), mv, fill=accent2, font=f_metric_val)

                    # Live Biomedical Animation Panel
                    ax = pad
                    ay = title_y + (98 if is_portrait else 92)
                    aw = (W - pad * 2) if is_portrait else int(W * 0.58)
                    ah = int(H * 0.31) if is_portrait else int(H * 0.44)
                    _draw_pil_biomed_animation(draw, str(sc.get("animation_type") or "mri_magnetic_coil"), ax, ay, aw, ah, local_t, accent, accent2)

                    # Bullet cards
                    bx = pad if is_portrait else ax + aw + 26
                    by0 = (ay + ah + 32) if is_portrait else ay + 8
                    bwid = (W - pad * 2) if is_portrait else W - bx - pad
                    for bi, btxt in enumerate((sc.get("bullets") or [])[:3]):
                        if local_t < bi * 0.35:
                            continue
                        by = by0 + bi * (56 if is_portrait else 76)
                        bh = 46 if is_portrait else 62
                        draw.rounded_rectangle([bx, by, bx + bwid, by + bh], radius=12, fill=(15, 28, 48))
                        draw.rectangle([bx, by + 10, bx + 5, by + bh - 10], fill=accent)
                        blines = _wrap_pil_text(draw, str(btxt), f_bullet, bwid - 28)
                        for bl_i, bl_s in enumerate(blines[:2]):
                            draw.text((bx + 16, by + 12 + bl_i * 21), bl_s, fill=(241, 245, 249), font=f_bullet)

                    # Callout pins
                    for ci, co in enumerate((sc.get("callouts") or [])[:3]):
                        if local_t < 0.3 + ci * 0.65:
                            continue
                        px = ax + int((float(co.get("x_pct") or 35) / 100.0) * aw)
                        py = ay + int((float(co.get("y_pct") or 45) / 100.0) * ah)
                        lbl = str(co.get("label") or "")
                        draw.ellipse([px - 6, py - 6, px + 6, py + 6], fill=(250, 204, 21))
                        cw = int(draw.textlength(lbl, font=f_callout)) + 16
                        lx = min(ax + aw - cw - 8, max(ax + 8, px + 10))
                        ly = max(ay + 10, py - 24)
                        draw.rounded_rectangle([lx, ly, lx + cw, ly + 24], radius=6, fill=(2, 6, 23), outline=(250, 204, 21), width=1)
                        draw.text((lx + 8, ly + 4), lbl, fill=(254, 249, 195), font=f_callout)

                    # End-card CTA banner
                    cta_txt = str(proj.get("cta_text") or proj.get("brand_website") or "").strip()
                    if is_last and proj.get("show_marda_badge") and cta_txt and local_t > dur * 0.5:
                        cw2 = min(W - pad * 2, 620)
                        cx2 = (W - cw2) // 2
                        cy2 = H - 188
                        draw.rounded_rectangle([cx2, cy2, cx2 + cw2, cy2 + 54], radius=14, fill=accent)
                        tw_c = draw.textlength(cta_txt, font=f_cta)
                        draw.text(((W - tw_c) / 2, cy2 + 14), cta_txt, fill=(255, 255, 255), font=f_cta)

                    # Burned-in synchronized subtitle
                    cues = sc.get("captions") or []
                    cue = next((c for c in cues if c["start"] <= local_t <= c["end"]), cues[-1] if cues else None)
                    if cue and cue.get("text"):
                        slines = _wrap_pil_text(draw, str(cue["text"]), f_sub, W - pad * 2 - 48)[:2]
                        sh = len(slines) * 34 + 22
                        sy = H - sh - 34
                        draw.rounded_rectangle([pad + 10, sy, W - pad - 10, sy + sh], radius=12, fill=(2, 6, 23))
                        for si, sl in enumerate(slines):
                            tw_s = draw.textlength(sl, font=f_sub)
                            draw.text(((W - tw_s) / 2, sy + 10 + si * 34), sl, fill=(248, 250, 252), font=f_sub)

                    # Overall progress bar
                    overall = min(1.0, (s_start + local_t) / total_dur)
                    draw.rectangle([0, H - 8, W, H], fill=(30, 41, 59))
                    draw.rectangle([0, H - 8, int(W * overall), H], fill=accent)

                    proc.stdin.write(img.tobytes())

                proc.stdin.close()
                stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                proc.wait(timeout=120.0)
                if proc.returncode != 0 or not seg_path.is_file():
                    raise RuntimeError(f"ffmpeg scene {s_idx} failed: {stderr_out[-240:]}")
                seg_files.append(seg_path)

            concat_list = tmp_dir / "concat.txt"
            concat_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in seg_files), encoding="utf-8")
            out_name = f"rendered_{uuid.uuid4().hex[:8]}.mp4"
            out_path = pdir / out_name
            c_cmd = [
                ffmpeg,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            c_proc = subprocess.run(c_cmd, capture_output=True, text=True, timeout=120.0, **hidden_subprocess_kwargs())
            if c_proc.returncode != 0 or not out_path.is_file():
                raise RuntimeError(f"ffmpeg concat failed: {(c_proc.stderr or '')[-240:]}")

            with self._db.connect() as conn:
                old = conn.execute(
                    "SELECT rendered_video_filename FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                    (project_id, owner_id),
                ).fetchone()
                if old and old["rendered_video_filename"]:
                    old_p = self.resolve_asset(project_id, str(old["rendered_video_filename"]))
                    if old_p is not None and old_p != out_path:
                        old_p.unlink(missing_ok=True)
                conn.execute(
                    "UPDATE video_studio_projects SET rendered_video_filename = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                    (out_name, _utc_now_iso(), project_id, owner_id),
                )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return self.get_project(owner_id, project_id)

    def delete_project(self, owner_id: str, project_id: str) -> bool:
        with self._db.connect() as conn:
            cur = conn.execute(
                "DELETE FROM video_studio_projects WHERE id = ? AND owner_id = ?",
                (project_id, owner_id),
            )
            deleted = int(cur.rowcount or 0) > 0
        if deleted:
            clean_id = re.sub(r"[^A-Za-z0-9\-]", "", str(project_id or ""))
            if clean_id:
                shutil.rmtree(self._root_dir / clean_id, ignore_errors=True)
        return deleted
