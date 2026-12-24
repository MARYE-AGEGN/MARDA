"""Tests for audio, video, document & image auto-publishing and website forwarding."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core.config import Settings
from backend.database.connection import Database
from backend.main import create_app
from backend.services.social_media.adapters import (
    FacebookAdapter,
    LinkedInAdapter,
    TelegramAdapter,
)
from backend.services.social_media.base import PlatformAdapterError


def test_telegram_multipart_audio_video_document_and_photo(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert b"multipart/form-data" in request.headers.get("content-type", "").encode()
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    adapter = TelegramAdapter(http_transport=httpx.MockTransport(handler))
    acc = {"account_identifier": "@demo_channel", "metadata": {"default_chat_id": "@demo_channel"}}

    vid = tmp_path / "mri.mp4"
    aud = tmp_path / "voice.mp3"
    doc = tmp_path / "brief.pdf"
    img = tmp_path / "cover.jpg"
    for p in (vid, aud, doc, img):
        p.write_bytes(b"DATA_" + p.name.encode())

    res = adapter.publish_post(
        "tok",
        acc,
        title="MRI Explainer",
        content="Watch, listen, and read the PDF guide.",
        media=[
            {"path": str(vid), "kind": "video", "filename": "mri.mp4", "mime_type": "video/mp4"},
            {"path": str(aud), "kind": "audio", "filename": "voice.mp3", "mime_type": "audio/mpeg"},
            {"path": str(doc), "kind": "document", "filename": "brief.pdf", "mime_type": "application/pdf"},
            {"path": str(img), "kind": "image", "filename": "cover.jpg", "mime_type": "image/jpeg"},
        ],
    )
    assert res["external_post_id"] == "@demo_channel:77"
    assert res["external_url"] == "https://t.me/demo_channel/77"
    assert calls == [
        "/bottok/sendVideo",
        "/bottok/sendAudio",
        "/bottok/sendDocument",
        "/bottok/sendPhoto",
    ]


def test_linkedin_and_facebook_media_uploads_and_honest_audio_doc_errors(tmp_path: Path) -> None:
    li_calls: list[tuple[str, str]] = []

    def li_handler(request: httpx.Request) -> httpx.Response:
        li_calls.append((request.method, request.url.path))
        if request.url.path == "/rest/documents":
            return httpx.Response(
                200,
                json={"value": {"uploadUrl": "https://upload.example/doc", "document": "urn:li:document:99"}},
            )
        if request.url.host == "upload.example":
            return httpx.Response(201, headers={"etag": "etag1"})
        if request.url.path == "/rest/posts":
            body = json.loads(request.content)
            assert body["content"]["media"]["id"] == "urn:li:document:99"
            return httpx.Response(201, json={"id": "urn:li:share:123"})
        return httpx.Response(404)

    pdf = tmp_path / "whitepaper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    mp3 = tmp_path / "podcast.mp3"
    mp3.write_bytes(b"ID3")
    jpg = tmp_path / "photo.jpg"
    jpg.write_bytes(b"JPG")

    li = LinkedInAdapter(http_transport=httpx.MockTransport(li_handler))
    li_res = li.publish_post(
        "tok",
        {"metadata": {"external_id": "abc"}},
        title="Biomedical PDF",
        content="See attached PDF",
        media=[{"path": str(pdf), "kind": "document", "filename": "whitepaper.pdf", "mime_type": "application/pdf"}],
    )
    assert li_res["external_post_id"] == "urn:li:share:123"
    assert ("PUT", "/doc") in li_calls

    with pytest.raises(PlatformAdapterError, match="standalone audio"):
        li.publish_post(
            "tok",
            {"metadata": {"external_id": "abc"}},
            title="Audio",
            content="Audio post",
            media=[{"path": str(mp3), "kind": "audio", "filename": "podcast.mp3", "mime_type": "audio/mpeg"}],
        )

    fb_calls: list[str] = []

    def fb_handler(request: httpx.Request) -> httpx.Response:
        fb_calls.append(request.url.path)
        return httpx.Response(200, json={"id": "fb_555", "post_id": "page_555"})

    fb = FacebookAdapter(http_transport=httpx.MockTransport(fb_handler))
    fb_res = fb.publish_post(
        "tok",
        {"metadata": {"external_id": "page1"}},
        title="Photo",
        content="Clinical update",
        media=[{"path": str(jpg), "kind": "image", "filename": "photo.jpg", "mime_type": "image/jpeg"}],
    )
    assert fb_res["external_post_id"] == "page_555"
    assert fb_calls == ["/v21.0/page1/photos"]

    with pytest.raises(PlatformAdapterError, match="Photos, Videos, and Links"):
        fb.publish_post(
            "tok",
            {"metadata": {"external_id": "page1"}},
            title="Doc",
            content="PDF post",
            media=[{"path": str(pdf), "kind": "document", "filename": "whitepaper.pdf", "mime_type": "application/pdf"}],
        )


def test_upload_library_autopost_media_and_forward_to_website_api(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    settings = Settings(project_root=repo_root, data_dir=tmp_path / "data")
    db = Database(settings)
    db.initialize()
    app = create_app(settings, bootstrap_token="m" * 40, database=db)

    with TestClient(app) as client:
        hdrs = {"Origin": f"http://127.0.0.1:{settings.port}"}
        assert client.post("/api/v1/session", json={"bootstrap_token": "m" * 40}, headers=hdrs).status_code == 200

        up = client.post(
            "/api/v1/social-hub/media/upload",
            files={"file": ("mri_guide.pdf", b"%PDF-1.4 TEST", "application/pdf")},
            headers=hdrs,
        )
        assert up.status_code == 201
        media_item = up.json()
        assert media_item["kind"] == "document"
        assert client.get(media_item["url"]).status_code == 200
        assert client.get("/api/v1/social-hub/media/uploads/..%2Fsecret.pdf").status_code in {400, 404}

        lib = client.get("/api/v1/social-hub/media/library")
        assert lib.status_code == 200 and lib.json()["count"] == 1

        fwd = client.post(
            "/api/v1/social-hub/forward-to-website",
            json={
                "website_url": "https://portfolio.example.org/",
                "brand_name": "Personal Website",
                "title": "MRI Engineering Guide",
                "content": "Download the attached biomedical engineering PDF.",
                "media": [media_item],
                "hashtags": ["#MedTech", "#MRI"],
            },
            headers=hdrs,
        )
        assert fwd.status_code == 200
        data = fwd.json()
        assert "utm_source=marda_forward" in data["tracked_url"]
        assert "marda-forwarded-post" in data["embed_html"]
        assert "Download mri_guide.pdf" in data["embed_html"]


def test_linkedin_chunked_video_upload_finalize_and_poll(tmp_path: Path) -> None:
    events: list[tuple[str, str, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        has_auth = "authorization" in {k.lower() for k in request.headers.keys()}
        events.append((request.method, request.url.path, has_auth))
        if request.url.path == "/rest/videos" and request.method == "POST":
            if "initializeUpload" in str(request.url):
                return httpx.Response(
                    200,
                    json={
                        "value": {
                            "video": "urn:li:video:42",
                            "uploadToken": "utok-1",
                            "uploadInstructions": [
                                {"uploadUrl": "https://dms.example.s3/part1", "firstByte": 0, "lastByte": 4},
                                {"uploadUrl": "https://dms.example.s3/part2", "firstByte": 5, "lastByte": 9},
                            ],
                        }
                    },
                )
            if "finalizeUpload" in str(request.url):
                body = json.loads(request.content)
                assert body["finalizeUploadRequest"]["uploadedPartIds"] == ['"etag-part1"', '"etag-part2"']
                return httpx.Response(200, json={})
        if request.url.host == "dms.example.s3":
            part_no = "1" if request.url.path.endswith("1") else "2"
            assert not has_auth, "External S3 uploadUrl must not receive LinkedIn Bearer token"
            return httpx.Response(200, headers={"ETag": f'"etag-part{part_no}"'})
        if request.url.path.startswith("/rest/videos/urn"):
            return httpx.Response(200, json={"status": "AVAILABLE"})
        if request.url.path == "/rest/posts":
            body = json.loads(request.content)
            assert body["content"]["media"]["id"] == "urn:li:video:42"
            return httpx.Response(201, json={"id": "urn:li:share:999"})
        return httpx.Response(404)

    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"0123456789")
    li = LinkedInAdapter(http_transport=httpx.MockTransport(handler))
    res = li.publish_post(
        "secret-token",
        {"metadata": {"external_id": "person1"}},
        title="MRI Demo",
        content="Full MRI animation",
        media=[{"path": str(mp4), "kind": "video", "filename": "clip.mp4", "mime_type": "video/mp4"}],
    )
    assert res["external_post_id"] == "urn:li:share:999"
    assert ("PUT", "/part1", False) in events
    assert ("PUT", "/part2", False) in events

