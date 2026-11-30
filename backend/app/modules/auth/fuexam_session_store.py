"""In-memory per-client_id session store for Fuexam cookies.

Cookies are stored strictly in RAM keyed by `client_id` (from X-DocxStacked-Client).
No cookies are ever written to disk or database, and cookie values are never logged.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

CLIENT_ID_HEADER = "X-DocxStacked-Client"
DEFAULT_TTL_SECONDS = 7200  # 2 hours
MAX_SESSIONS = 1000


def mask_cookie_name(name: str) -> str:
    """Return a masked cookie name for safe logging (never logs values)."""
    if not name:
        return "***"
    if len(name) <= 3:
        return name[0] + "***"
    return name[:3] + "***"


@dataclass
class FuexamSession:
    cookies: list[dict[str, Any]]
    username: str | None
    auth_source: str
    created_at: float
    expires_at: float


class FuexamSessionStore:
    def __init__(
        self,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_sessions: int = MAX_SESSIONS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_sessions = max_sessions
        self._sessions: dict[str, FuexamSession] = {}
        self._lock = threading.RLock()

    def _cleanup_expired_locked(self, now: float) -> int:
        expired = [cid for cid, sess in self._sessions.items() if sess.expires_at <= now]
        for cid in expired:
            del self._sessions[cid]
        return len(expired)

    def cleanup_expired(self) -> int:
        with self._lock:
            return self._cleanup_expired_locked(time.time())

    def set_session(
        self,
        client_id: str,
        cookies: list[dict[str, Any]],
        username: str | None = None,
        auth_source: str = "extension",
        ttl_seconds: int | None = None,
    ) -> FuexamSession:
        if not client_id or not isinstance(client_id, str):
            raise ValueError("client_id must be a non-empty string")
        now = time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self._ttl_seconds
        with self._lock:
            self._cleanup_expired_locked(now)
            if client_id not in self._sessions and len(self._sessions) >= self._max_sessions:
                oldest_cid = min(self._sessions, key=lambda k: self._sessions[k].created_at)
                del self._sessions[oldest_cid]
                logger.warning("FuexamSessionStore max_sessions=%d reached, evicted oldest session", self._max_sessions)

            sess = FuexamSession(
                cookies=copy.deepcopy(cookies),
                username=username,
                auth_source=auth_source,
                created_at=now,
                expires_at=now + ttl,
            )
            self._sessions[client_id] = sess
            masked_names = [mask_cookie_name(str(c.get("name", ""))) for c in cookies]
            logger.info(
                "Stored Fuexam session in RAM for client=%s (cookies=%s, ttl=%ds)",
                client_id[:8],
                masked_names,
                ttl,
            )
            return copy.deepcopy(sess)

    def get_session(self, client_id: str | None) -> FuexamSession | None:
        if not client_id:
            return None
        now = time.time()
        with self._lock:
            sess = self._sessions.get(client_id)
            if sess is None:
                return None
            if sess.expires_at <= now:
                del self._sessions[client_id]
                return None
            return copy.deepcopy(sess)

    def get_cookies(self, client_id: str | None) -> list[dict[str, Any]] | None:
        sess = self.get_session(client_id)
        return sess.cookies if sess is not None else None

    def extend_ttl(self, client_id: str | None, extra_seconds: int | None = None) -> bool:
        if not client_id:
            return False
        now = time.time()
        ttl = extra_seconds if extra_seconds is not None else self._ttl_seconds
        with self._lock:
            sess = self._sessions.get(client_id)
            if sess is None or sess.expires_at <= now:
                if sess is not None:
                    del self._sessions[client_id]
                return False
            sess.expires_at = max(sess.expires_at, now + ttl)
            return True

    def delete_session(self, client_id: str | None) -> bool:
        if not client_id:
            return False
        with self._lock:
            existed = client_id in self._sessions
            if existed:
                del self._sessions[client_id]
                logger.info("Deleted Fuexam session from RAM for client=%s", client_id[:8])
            return existed

    def clear_all(self) -> None:
        with self._lock:
            self._sessions.clear()

    def count(self) -> int:
        with self._lock:
            self._cleanup_expired_locked(time.time())
            return len(self._sessions)


fuexam_session_store = FuexamSessionStore()
