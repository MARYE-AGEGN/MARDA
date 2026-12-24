from backend.security.sessions import SessionManager


def test_bootstrap_token_is_one_time_and_sessions_expire() -> None:
    sessions = SessionManager("bootstrap-token-value", ttl_seconds=60)

    session_id = sessions.exchange_bootstrap_token(
        "bootstrap-token-value",
        now=100.0,
    )

    assert session_id is not None
    assert sessions.exchange_bootstrap_token(
        "bootstrap-token-value",
        now=101.0,
    ) is None
    assert sessions.is_authenticated(session_id, now=159.0)
    assert not sessions.is_authenticated(session_id, now=160.0)


def test_invalid_bootstrap_token_does_not_consume_valid_token() -> None:
    sessions = SessionManager("bootstrap-token-value", ttl_seconds=60)

    assert sessions.exchange_bootstrap_token("incorrect-token") is None
    assert sessions.exchange_bootstrap_token("bootstrap-token-value") is not None


def test_revoking_a_session_invalidates_it() -> None:
    sessions = SessionManager("bootstrap-token-value", ttl_seconds=60)
    session_id = sessions.exchange_bootstrap_token("bootstrap-token-value")
    assert session_id is not None

    sessions.revoke(session_id)

    assert not sessions.is_authenticated(session_id)


def test_invalid_bootstrap_attempts_are_rate_limited_per_client() -> None:
    sessions = SessionManager("bootstrap-token-value", ttl_seconds=60)

    for _ in range(5):
        assert sessions.exchange_bootstrap_token(
            "incorrect-token",
            client_key="127.0.0.1",
            now=100.0,
        ) is None

    assert sessions.exchange_bootstrap_token(
        "bootstrap-token-value",
        client_key="127.0.0.1",
        now=101.0,
    ) is None
    assert sessions.exchange_bootstrap_token(
        "bootstrap-token-value",
        client_key="127.0.0.1",
        now=161.0,
    ) is not None


def test_local_session_issue_touch_and_auto_login_routes(tmp_path) -> None:
    from pathlib import Path

    from fastapi.testclient import TestClient

    from backend.core.config import Settings
    from backend.database.connection import Database
    from backend.main import create_app

    repo_root = Path(__file__).resolve().parents[2]
    sessions = SessionManager("tok", ttl_seconds=60)
    sid = sessions.issue_local_session(now=10.0)
    assert sessions.is_authenticated(sid, now=65.0)
    assert sessions.touch(sid, now=65.0)
    assert sessions.is_authenticated(sid, now=120.0)

    # When local_auto_login is False (default), auto-login and local-unlock stay strictly disabled
    strict_settings = Settings(project_root=repo_root, data_dir=tmp_path / "strict", local_auto_login=False)
    strict_app = create_app(strict_settings, bootstrap_token="strict-bootstrap-token-value-123456", database=Database(strict_settings))
    with TestClient(strict_app) as c:
        c.headers.update({"Origin": "http://127.0.0.1:8000"})
        assert c.get("/api/v1/session").json()["authenticated"] is False
        assert c.post("/api/v1/session/local-unlock").status_code == 403

    # When local_auto_login is True, loopback GET /api/v1/session auto-issues HttpOnly session cookie
    auto_settings = Settings(project_root=repo_root, data_dir=tmp_path / "auto", local_auto_login=True, session_ttl_seconds=3600)
    auto_app = create_app(auto_settings, bootstrap_token="auto-bootstrap-token-value-1234567", database=Database(auto_settings))
    with TestClient(auto_app) as c:
        c.headers.update({"Origin": "http://127.0.0.1:8000"})
        r1 = c.get("/api/v1/session")
        assert r1.status_code == 200 and r1.json()["authenticated"] is True
        assert "marda_session=" in r1.headers.get("set-cookie", "")
        assert "httponly" in r1.headers.get("set-cookie", "").lower()

        # Explicit Sign out keeps user signed out until Quick Unlock
        assert c.delete("/api/v1/session").status_code == 200
        assert c.get("/api/v1/session").json()["authenticated"] is False

        # One-click Local Unlock restores session cleanly without needing a bootstrap token
        unlock = c.post("/api/v1/session/local-unlock")
        assert unlock.status_code == 200 and unlock.json()["authenticated"] is True
        assert c.get("/api/v1/session").json()["authenticated"] is True

