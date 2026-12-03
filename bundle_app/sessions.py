"""Server-side sessions. The browser holds only an opaque id; the portal token never leaves the server.

Sessions live in this process's memory, so they end when it restarts and the app must run as a single process.
"""

import asyncio
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bundles.draft import BundleSpec

MAX_REVIEWS_PER_SESSION = 20


@dataclass
class Review:
    """A validated bundle the user has been shown. Confirming a review creates exactly this bundle."""

    review_id: str
    spec: BundleSpec
    validation_hash: str
    created: dict[str, Any] | None = None  # the portal's answer once created, so a retry returns the same bundle
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)  # a double click cannot create twice at once


@dataclass
class Session:
    token: str  # the portal token. Never sent to the browser, never logged.
    user: dict[str, Any]
    csrf_token: str
    expires_at: float  # absolute; matches the portal token's lifetime
    last_seen: float
    reviews: dict[str, Review] = field(default_factory=dict)

    def add_review(self, spec: BundleSpec, validation_hash: str) -> Review:
        review = Review(review_id=secrets.token_urlsafe(16), spec=spec, validation_hash=validation_hash)
        self.reviews[review.review_id] = review
        while len(self.reviews) > MAX_REVIEWS_PER_SESSION:
            del self.reviews[next(iter(self.reviews))]
        return review


class SessionStore:
    def __init__(self, idle_seconds: int, max_sessions: int, clock: Callable[[], float] = time.time) -> None:
        self._sessions: dict[str, Session] = {}
        self._idle = idle_seconds
        self._max = max_sessions
        self._clock = clock

    def create(self, token: str, user: dict[str, Any], lifetime_seconds: int) -> tuple[str, Session]:
        now = self._clock()
        self._sweep(now)
        session_id = secrets.token_urlsafe(32)
        session = Session(
            token=token, user=user, csrf_token=secrets.token_urlsafe(32),
            expires_at=now + lifetime_seconds, last_seen=now,
        )
        self._sessions[session_id] = session
        while len(self._sessions) > self._max:
            del self._sessions[next(iter(self._sessions))]  # the oldest goes first
        return session_id, session

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        now = self._clock()
        if now >= session.expires_at or now - session.last_seen > self._idle:
            del self._sessions[session_id]
            return None
        session.last_seen = now
        return session

    def delete(self, session_id: str | None) -> None:
        if session_id:
            self._sessions.pop(session_id, None)

    def _sweep(self, now: float) -> None:
        for session_id in [i for i, s in self._sessions.items() if now >= s.expires_at or now - s.last_seen > self._idle]:
            del self._sessions[session_id]


class RateLimiter:
    """At most `limit` events per key in any `window` seconds."""

    def __init__(self, limit: int, window_seconds: int, clock: Callable[[], float] = time.time) -> None:
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._events: dict[str, deque[float]] = {}

    def allow(self, key: str) -> bool:
        """Count one event for `key`. False when the key is over its limit; refused events are not counted."""
        now = self._clock()
        events = self._events.setdefault(key, deque())
        while events and now - events[0] >= self._window:
            events.popleft()
        if len(events) >= self._limit:
            return False
        events.append(now)
        if len(self._events) > 10_000:  # forget idle keys so the table cannot grow without limit
            for stale in [k for k, e in self._events.items() if not e or now - e[-1] >= self._window]:
                del self._events[stale]
        return True
