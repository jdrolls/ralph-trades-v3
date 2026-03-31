"""
CrossTrade Authentication

CrossTrade uses a static secret key (Bearer token) for REST API auth
and a webhook URL with embedded token for webhook-style signals.
No OAuth2 flow — the key doesn't expire.
"""

import logging
from typing import Optional

from src.config import get_settings

log = logging.getLogger(__name__)


class CrossTradeAuth:
    """Manages CrossTrade API authentication.

    CrossTrade uses a static secret key as Bearer token.
    The webhook URL contains its own embedded auth token.
    """

    def __init__(
        self,
        secret_key: Optional[str] = None,
        webhook_url: Optional[str] = None,
    ):
        settings = get_settings()
        self.secret_key = secret_key or getattr(settings, "crosstrade_secret_key", "")
        self.webhook_url = webhook_url or getattr(settings, "crosstrade_webhook_url", "")

        if not self.secret_key:
            log.warning("crosstrade_no_secret_key: set CROSSTRADE_SECRET_KEY in .env")

    @property
    def base_url(self) -> str:
        """CrossTrade REST API base URL (cloud-hosted)."""
        return "https://app.crosstrade.io/v1/api"

    async def get_token(self) -> str:
        """Return the static secret key (no refresh needed)."""
        return self.secret_key

    def invalidate(self) -> None:
        """No-op for CrossTrade (static key, no expiry)."""
        pass
