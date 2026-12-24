import pytest

from backend.core.config import LegacyMySQLSettings, Settings


def test_settings_uses_local_sqlite_path(tmp_path) -> None:
    settings = Settings(
        project_root=tmp_path,
        data_dir=tmp_path / "local-data",
    )

    assert settings.database_path == (
        tmp_path / "local-data" / "data" / "marda.sqlite3"
    )
    assert settings.log_dir == tmp_path / "local-data" / "logs"
    assert settings.ai_provider == "none"


def test_environment_settings_use_local_app_data_without_database_credentials(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "WindowsData"))
    monkeypatch.delenv("MARDA_DATA_DIR", raising=False)

    settings = Settings.from_environment(tmp_path)

    assert settings.database_path == (
        tmp_path / "WindowsData" / "MARDA" / "data" / "marda.sqlite3"
    )


@pytest.mark.parametrize("provider", ["local", "invalid", ""])
def test_only_supported_ai_provider_modes_are_accepted(
    tmp_path,
    provider,
) -> None:
    with pytest.raises(ValueError, match="AI_PROVIDER"):
        Settings(
            project_root=tmp_path,
            ai_provider=provider,
        )


def test_legacy_mysql_credentials_are_separate_from_runtime_settings() -> None:
    settings = LegacyMySQLSettings(
        host="127.0.0.1",
        name="marda",
        user="marda_user",
        password="private-test-password",
    )

    assert settings.name == "marda"
    assert "private-test-password" not in repr(settings)


def test_remote_legacy_mysql_hosts_are_rejected() -> None:
    with pytest.raises(ValueError, match="loopback"):
        LegacyMySQLSettings(
            host="db.example.com",
            user="marda_user",
            password="private-test-password",
        )
