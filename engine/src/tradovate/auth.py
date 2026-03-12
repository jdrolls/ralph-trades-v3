"""
Tradovate API Authentication Module

Handles bearer token lifecycle:
- Initial authentication via /v1/auth/accesstokenrequest
- Automatic token refresh before expiry (tokens last ~1 hour)
- Demo vs Live environment switching
"""

import time
import logging
from dataclasses import dataclass
from typing import Optional

import httpx

from src.config import get_settings

log = logging.getLogger(__name__)

# Base URLs
DEMO_BASE = "https://demo.tradovateapi.com/v1"
LIVE_BASE = "https://live.tradovateapi.com/v1"
DEMO_MD_BASE = "https://md-demo.tradovateapi.com/v1"
LIVE_MD_BASE = "https://md.tradovateapi.com/v1"

# Market Data WebSocket URL — shared between demo and live environments.
# There is no separate demo WS for market data; the same endpoint accepts
# tokens obtained from either demo or live auth.
MD_WS_URL = "wss://md.tradovateapi.com/v1/websocket"


@dataclass
class TradovateToken:
    """Represents an active Tradovate API token."""

    access_token: str
    expiration_time: float  # Unix timestamp
    user_id: int
    name: str

    @property
    def is_expired(self) -> bool:
        """Check if token is expired or will expire within 5 minutes."""
        return time.time() >= (self.expiration_time - 300)


class TradovateAuth:
    """Manages Tradovate API authentication and token lifecycle."""

    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        app_id: Optional[str] = None,
        app_version: Optional[str] = None,
        cid: Optional[str] = None,
        secret: Optional[str] = None,
        environment: str = "demo",
    ):
        settings = get_settings()
        self.username = username or getattr(settings, "tradovate_username", "")
        self.password = password or getattr(settings, "tradovate_password", "")
        self.app_id = app_id or getattr(settings, "tradovate_app_id", "RalphV4")
        self.app_version = app_version or getattr(
            settings, "tradovate_app_version", "1.0.0"
        )
        self.cid = cid or getattr(settings, "tradovate_cid", "")
        self.secret = secret or getattr(settings, "tradovate_secret", "")
        self.environment = environment or getattr(
            settings, "tradovate_environment", "demo"
        )

        self._token: Optional[TradovateToken] = None

    @property
    def base_url(self) -> str:
        return LIVE_BASE if self.environment == "live" else DEMO_BASE

    @property
    def md_base_url(self) -> str:
        return LIVE_MD_BASE if self.environment == "live" else DEMO_MD_BASE

    @property
    def md_ws_url(self) -> str:
        """Market data WebSocket URL (same for demo and live)."""
        return MD_WS_URL

    async def get_token(self) -> str:
        """Get a valid access token, refreshing if needed."""
        if self._token is None or self._token.is_expired:
            await self._authenticate()
        return self._token.access_token

    async def _authenticate(self) -> None:
        """Authenticate with Tradovate and obtain a new token."""
        url = f"{self.base_url}/auth/accesstokenrequest"
        payload = {
            "name": self.username,
            "password": self.password,
            "appId": self.app_id,
            "appVersion": self.app_version,
            "cid": self.cid,
            "sec": self.secret,
        }

        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json=payload, timeout=30)
            resp.raise_for_status()
            data = resp.json()

        if "errorText" in data:
            raise AuthenticationError(f"Tradovate auth failed: {data['errorText']}")

        # Parse expiration - Tradovate returns ISO timestamp
        # Convert to unix timestamp for easy comparison
        exp_str = data.get("expirationTime", "")
        if exp_str:
            from datetime import datetime, timezone

            exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            exp_unix = exp_dt.timestamp()
        else:
            # Default: 1 hour from now
            exp_unix = time.time() + 3600

        self._token = TradovateToken(
            access_token=data["accessToken"],
            expiration_time=exp_unix,
            user_id=data.get("userId", 0),
            name=data.get("name", ""),
        )

        log.info(
            "tradovate_authenticated: user_id=%d environment=%s expires_in_seconds=%d",
            self._token.user_id,
            self.environment,
            int(exp_unix - time.time()),
        )

    async def renew_token(self) -> None:
        """Renew the current access token."""
        if self._token is None:
            await self._authenticate()
            return

        url = f"{self.base_url}/auth/renewaccesstoken"
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {self._token.access_token}"},
                timeout=30,
            )

        if resp.status_code != 200:
            log.warning("token_renewal_failed, re-authenticating")
            await self._authenticate()
            return

        data = resp.json()
        exp_str = data.get("expirationTime", "")
        if exp_str:
            from datetime import datetime

            exp_dt = datetime.fromisoformat(exp_str.replace("Z", "+00:00"))
            exp_unix = exp_dt.timestamp()
        else:
            exp_unix = time.time() + 3600

        self._token = TradovateToken(
            access_token=data["accessToken"],
            expiration_time=exp_unix,
            user_id=self._token.user_id,
            name=self._token.name,
        )
        log.info("tradovate_token_renewed: expires_in=%d", int(exp_unix - time.time()))

    def invalidate(self) -> None:
        """Clear the current token."""
        self._token = None


class AuthenticationError(Exception):
    """Raised when Tradovate authentication fails."""

    pass
