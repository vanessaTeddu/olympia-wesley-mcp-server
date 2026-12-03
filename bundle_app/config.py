"""Settings for the bundle web app. The portal settings (PORTAL_ENV, PORTAL_BASE_URL, ...) are shared with the MCP server."""

import os
from urllib.parse import urlsplit

from pydantic import BaseModel

from portal.client import PortalSettings

DEFAULT_IDLE_SECONDS = 3600
DEFAULT_MAX_SESSIONS = 500


class AppSettings(BaseModel):
    portal: PortalSettings
    cookie_secure: bool = True
    session_idle_seconds: int = DEFAULT_IDLE_SECONDS
    max_sessions: int = DEFAULT_MAX_SESSIONS
    # Browser origins allowed to make changes, besides the host the request was sent to. Full origins, e.g. https://bundles.example.com.
    allowed_origins: tuple[str, ...] = ()

    @property
    def environment(self) -> str:
        return self.portal.environment

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "AppSettings":
        """One app process serves one portal environment, chosen by PORTAL_ENV and PORTAL_BASE_URL (both required).

        The session cookie is Secure unless APP_COOKIE_SECURE=false, which production refuses.
        """
        env = os.environ if env is None else env
        portal = PortalSettings.from_env(env)
        secure = env.get("APP_COOKIE_SECURE", "true").strip().lower() not in {"0", "false", "no"}
        if not secure and portal.environment == "production":
            raise ValueError("APP_COOKIE_SECURE=false is not allowed for production.")
        origins = tuple(o.strip().rstrip("/") for o in env.get("APP_ALLOWED_ORIGINS", "").split(",") if o.strip())
        for origin in origins:
            parts = urlsplit(origin)
            if parts.scheme not in {"http", "https"} or not parts.netloc or parts.path:
                raise ValueError(f"APP_ALLOWED_ORIGINS must be full origins such as https://bundles.example.com, not {origin!r}.")
        return cls(
            portal=portal,
            cookie_secure=secure,
            session_idle_seconds=int(env.get("APP_SESSION_IDLE_SECONDS", DEFAULT_IDLE_SECONDS)),
            max_sessions=int(env.get("APP_MAX_SESSIONS", DEFAULT_MAX_SESSIONS)),
            allowed_origins=origins,
        )
