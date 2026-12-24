import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque


class SessionManager:
    _MAX_BOOTSTRAP_ATTEMPTS = 5
    _BOOTSTRAP_WINDOW_SECONDS = 60

    def __init__(self, bootstrap_token: str, ttl_seconds: int) -> None:
        self._bootstrap_token: str | None = bootstrap_token
        self._ttl_seconds = ttl_seconds
        self._sessions: dict[str, float] = {}
        self._bootstrap_attempts: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def exchange_bootstrap_token(
        self,
        candidate: str,
        *,
        client_key: str = "local",
        now: float | None = None,
    ) -> str | None:
        moment = time.monotonic() if now is None else now
        with self._lock:
            attempts = self._bootstrap_attempts[client_key]
            cutoff = moment - self._BOOTSTRAP_WINDOW_SECONDS
            while attempts and attempts[0] <= cutoff:
                attempts.popleft()
            if len(attempts) >= self._MAX_BOOTSTRAP_ATTEMPTS:
                return None

            if self._bootstrap_token is None or not hmac.compare_digest(
                self._bootstrap_token,
                candidate,
            ):
                attempts.append(moment)
                return None

            self._bootstrap_token = None
            session_id = secrets.token_urlsafe(32)
            self._bootstrap_attempts.pop(client_key, None)
            self._sessions[self._digest(session_id)] = moment + self._ttl_seconds
            return session_id

    def is_authenticated(
        self,
        session_id: str | None,
        *,
        now: float | None = None,
    ) -> bool:
        if not session_id:
            return False

        digest = self._digest(session_id)
        moment = time.monotonic() if now is None else now
        with self._lock:
            expires_at = self._sessions.get(digest)
            if expires_at is None:
                return False
            if moment >= expires_at:
                self._sessions.pop(digest, None)
                return False
            return True

    def issue_local_session(self, *, now: float | None = None) -> str:
        moment = time.monotonic() if now is None else now
        session_id = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions[self._digest(session_id)] = moment + self._ttl_seconds
        return session_id

    def touch(self, session_id: str | None, *, now: float | None = None) -> bool:
        if not session_id:
            return False
        digest = self._digest(session_id)
        moment = time.monotonic() if now is None else now
        with self._lock:
            expires_at = self._sessions.get(digest)
            if expires_at is None or moment >= expires_at:
                self._sessions.pop(digest, None)
                return False
            self._sessions[digest] = moment + self._ttl_seconds
            return True

    def revoke(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(self._digest(session_id), None)

    @staticmethod
    def _digest(session_id: str) -> str:
        return hashlib.sha256(session_id.encode("utf-8")).hexdigest()
