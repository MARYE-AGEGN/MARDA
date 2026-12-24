import secrets

import uvicorn

from backend.core.config import Settings
from backend.main import create_app
from backend.services.personal.desktop_bridge import acquire_named_mutex, release_mutex


def main() -> None:
    backend_mutex = acquire_named_mutex("Local\\MARDA_Backend_Mutex")
    if backend_mutex is None:
        print("MARDA backend is already running (Local\\MARDA_Backend_Mutex held).", flush=True)
        return
    try:
        settings = Settings.from_environment()
        bootstrap_token = secrets.token_urlsafe(32)
        app = create_app(settings, bootstrap_token=bootstrap_token)

        dashboard_url = f"http://127.0.0.1:{settings.port}/"
        print(f"MARDA dashboard: {dashboard_url}", flush=True)
        print(f"One-time local sign-in token: {bootstrap_token}", flush=True)
        print("Keep this token private; it is valid only until the first sign-in.", flush=True)

        uvicorn.run(
            app,
            host="127.0.0.1",
            port=settings.port,
            log_config=None,
            log_level=settings.log_level.lower(),
        )
    finally:
        release_mutex(backend_mutex)


if __name__ == "__main__":
    main()
