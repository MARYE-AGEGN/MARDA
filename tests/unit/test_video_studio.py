"""Unit and API tests for MARDA AI Medical-Tech & Concept Video Studio and attribution tracking."""

from __future__ import annotations

import io
import json
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.services.personal.video_studio import VideoStudioService, build_attribution_links


def _sample_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (640, 360), color=(14, 165, 233)).save(buf, format="PNG")
    return buf.getvalue()


class _FakeGeminiProvider:
    def generate_with_tools(self, contents, tools, **kwargs):
        return {
            "text": json.dumps(
                {
                    "title": "How an MRI Scanner Works",
                    "social_caption": "Inside a 3T superconducting MRI scanner.",
                    "hashtags": ["#MRI", "#BiomedicalEngineering", "#MedTech"],
                    "scenes": [
                        {
                            "title": "Superconducting Magnet",
                            "badge": "PHYSICS",
                            "narration": "A superconducting magnet creates a strong uniform static magnetic field inside the bore.",
                            "bullets": ["3.0 Tesla field strength", "Liquid helium cooled coils"],
                            "animation_type": "mri_magnetic_coil",
                            "callouts": [{"label": "B0 Field", "detail": "Uniform core", "x_pct": 50, "y_pct": 42}],
                            "key_metric": {"label": "FIELD", "value": "3.0", "unit": "T"},
                            "image_prompt": "Photorealistic cutaway of an MRI scanner, no text",
                        },
                        {
                            "title": "Signal Acquisition",
                            "badge": "IMAGING",
                            "narration": "Radiofrequency pulses tip hydrogen protons and receiver coils detect the returning echo.",
                            "bullets": ["Larmor precession", "Gradient spatial encoding"],
                            "animation_type": "circuit_signal_flow",
                            "callouts": [{"label": "RF Coil", "detail": "Detects resonance", "x_pct": 45, "y_pct": 55}],
                            "key_metric": {"label": "FREQ", "value": "127.7", "unit": "MHz"},
                            "image_prompt": "Close-up of medical RF receiver coil array, no text",
                        },
                        {
                            "title": "Clinical Takeaway",
                            "badge": "DIAGNOSTICS",
                            "narration": "Soft-tissue contrast helps clinicians diagnose neurological and cardiac conditions safely.",
                            "bullets": ["Non-ionizing radiation", "High soft-tissue contrast"],
                            "animation_type": "medical_process_steps",
                            "callouts": [{"label": "Safe", "detail": "Zero ionizing dose", "x_pct": 60, "y_pct": 40}],
                            "key_metric": {"label": "DOSE", "value": "0", "unit": "mSv"},
                            "image_prompt": "Clean hospital MRI suite with diagnostic display, no text",
                        },
                    ],
                }
            )
        }


def test_video_studio_generation_attribution_editing_and_cleanup(tmp_path: Path) -> None:
    settings = Settings(project_root=tmp_path, data_dir=tmp_path / "data")
    db = Database(settings)
    db.initialize()
    png = _sample_png_bytes()

    svc = VideoStudioService(
        settings,
        db,
        gemini_provider=_FakeGeminiProvider(),
        enable_network_calls=True,
        image_fetcher=lambda _prompt, _ar: png,
        tts_synth=lambda _text, _voice, out: (out.write_bytes(b"ID3FAKEAUDIO" * 40), True)[1],
    )

    proj = svc.generate_project(
        "local",
        topic="How an MRI Scanner Works",
        domain="medical_tech",
        aspect_ratio="16:9",
        scene_count=3,
        brand_name="MedTech Lab",
        brand_website="https://medtechlab.example.org",
        cta_text="Visit MedTech Lab for technical guides",
    )
    assert proj["title"] == "How an MRI Scanner Works"
    assert proj["scene_count"] == 3
    assert proj["ai_images_count"] == 3
    assert proj["attribution_links"]["linkedin"].startswith("https://medtechlab.example.org?utm_source=linkedin")
    assert "marda-video-embed" in proj["embed_html"]
    assert svc.get_srt("local", proj["id"])

    # Update scene narration & animation
    updated = svc.update_scene(
        "local",
        proj["id"],
        0,
        {"narration": "Updated superconducting magnet explanation for clinical engineers.", "animation_type": "ecg_waveform"},
        resynthesize_audio=True,
    )
    assert updated is not None
    assert updated["scenes"][0]["animation_type"] == "ecg_waveform"

    # Save rendered video & verify asset path-traversal protection
    vid = svc.save_rendered_video("local", proj["id"], "mri.webm", b"WEBM_BYTES")
    assert vid is not None and vid["rendered_video_url"].endswith(".webm")
    assert svc.resolve_asset(proj["id"], "../secret.txt") is None

    # Track social & website publication links + metrics
    tracked = svc.record_publication_link(
        "local",
        proj["id"],
        platform="linkedin",
        url="https://www.linkedin.com/posts/medtech-mri-demo",
        views=1200,
        clicks=85,
        engagement=64,
    )
    assert tracked is not None and len(tracked["published_links"]) == 1
    pub_id = tracked["published_links"][0]["id"]
    patched = svc.update_publication_metrics("local", proj["id"], pub_id, {"views": 1500, "clicks": 110})
    assert patched is not None and patched["published_links"][0]["views"] == 1500

    summary = svc.get_attribution_summary("local")
    assert summary["total_projects"] == 1
    assert summary["rendered_videos"] == 1
    assert summary["total_views"] == 1500
    assert summary["total_clicks"] == 110
    assert summary["brands"][0]["brand_name"] == "MedTech Lab"

    # Delete publication and entire project
    removed = svc.delete_publication_link("local", proj["id"], pub_id)
    assert removed is not None and removed["published_links"] == []
    assert svc.delete_project("local", proj["id"]) is True
    assert svc.get_project("local", proj["id"]) is None


def test_build_attribution_links_and_api_routes(tmp_path: Path) -> None:
    links = build_attribution_links("https://example.org/devices", "marda_ecg_202612")
    assert set(links.keys()) == {"website", "linkedin", "youtube", "instagram", "facebook", "telegram", "x"}
    assert "utm_campaign=marda_ecg_202612" in links["youtube"]

    repo_root = Path(__file__).resolve().parents[2]
    settings = Settings(project_root=repo_root, data_dir=tmp_path / "data")
    app = create_app(settings, bootstrap_token="v" * 40)
    with TestClient(app) as client:
        assert client.get("/api/v1/personal/video-studio/projects").status_code == 401
        hdrs = {"Origin": f"http://127.0.0.1:{settings.port}"}
        assert client.post("/api/v1/session", json={"bootstrap_token": "v" * 40}, headers=hdrs).status_code == 200

        # Create fallback offline project via API (pytest disables network calls)
        gen = client.post(
            "/api/v1/personal/video-studio/projects/generate",
            json={
                "topic": "Pulse Oximeter SpO2 Sensor",
                "aspect_ratio": "9:16",
                "scene_count": 3,
                "generate_ai_images": False,
                "brand_name": "Personal Lab",
                "brand_website": "https://personal.example.org",
            },
            headers=hdrs,
        )
        assert gen.status_code == 200
        pid = gen.json()["id"]
        assert gen.json()["aspect_ratio"] == "9:16"
        assert "utm_source=instagram" in gen.json()["attribution_links"]["instagram"]

        srt = client.get(f"/api/v1/personal/video-studio/projects/{pid}/srt")
        assert srt.status_code == 200 and "-->" in srt.text

        pub = client.post(
            f"/api/v1/personal/video-studio/projects/{pid}/publications",
            json={"platform": "youtube", "url": "https://youtube.com/watch?v=demo123", "views": 400, "clicks": 25},
            headers=hdrs,
        )
        assert pub.status_code == 200 and pub.json()["published_links"][0]["views"] == 400

        summary = client.get("/api/v1/personal/video-studio/attribution/summary")
        assert summary.status_code == 200 and summary.json()["total_views"] == 400

        up = client.post(
            f"/api/v1/personal/video-studio/projects/{pid}/video",
            files={"file": ("demo.webm", b"WEBMVIDEO", "video/webm")},
            headers=hdrs,
        )
        assert up.status_code == 200 and up.json()["rendered_video_url"].endswith(".webm")

        assert client.delete(f"/api/v1/personal/video-studio/projects/{pid}", headers=hdrs).status_code == 200
