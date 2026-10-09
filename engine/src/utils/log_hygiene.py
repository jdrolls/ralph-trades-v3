"""Keep credential-bearing URLs out of logs (issue #2117).

Two secrets ride in request URLs on this codebase:

* the Telegram bot token — ``https://api.telegram.org/bot<TOKEN>/sendMessage``
* the CrossTrade webhook secret path — ``https://app.crosstrade.io/v1/send/<id>/<secret>``

They reached the ralph-live journal two ways:

1. httpx logs every request at INFO (``HTTP Request: POST <full url> ...``), and
   every entrypoint that runs ``logging.basicConfig(level=INFO)`` lets that through.
2. Exception strings: ``httpx.HTTPStatusError`` and ``requests.ConnectionError``
   both embed the request URL in ``str(exc)``, and alert senders log ``%s`` of it.

``apply_log_hygiene()`` closes both: it raises the httpx/httpcore loggers to
WARNING and installs a redacting filter on every root handler. Call it once,
immediately after ``logging.basicConfig(...)`` in an entrypoint. It is logging-only:
it never touches control flow, and the filter never raises.

``urllib3`` (used by ``requests``) logs request URLs only at DEBUG, so it is safe
at INFO and is left alone.
"""

from __future__ import annotations

import logging
import re

NOISY_HTTP_LOGGERS = ("httpx", "httpcore")

# bot<digits>:<token> — matches both full URLs and requests' path-only form.
# The lookbehind and token-length floor keep ordinary words ("robot123:ok") intact;
# real tokens follow "/" and carry a 35-char secret.
_TELEGRAM_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])bot\d+:[A-Za-z0-9_-]{20,}")
# /v1/send/<id>/<secret> — the CrossTrade webhook path.
_CROSSTRADE_SEND_RE = re.compile(r"/v1/send/[^/\s'\"?#]+/[^/\s'\"?#]+")


def redact_secrets(text: str) -> str:
    """Mask the Telegram bot token and the CrossTrade webhook id/secret in *text*."""
    if not text:
        return text
    text = _TELEGRAM_TOKEN_RE.sub("bot<redacted>", text)
    return _CROSSTRADE_SEND_RE.sub("/v1/send/<redacted>/<redacted>", text)


def _safe_text(render, obj) -> str:
    """``render(obj)`` that never raises — fallback paths must not drop a record."""
    try:
        return render(obj)
    except Exception:
        return f"<unrenderable {type(obj).__name__}>"


class SecretRedactingFilter(logging.Filter):
    """Handler filter that redacts secrets from the rendered message and traceback.

    Attached to handlers (not loggers) so it sees records propagated from every
    child logger. Always returns True — it rewrites, it never drops.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._redact(record)
        except Exception:
            # Logging hygiene must never break the caller (money path).
            pass
        return True

    @staticmethod
    def _redact(record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:
            # Malformed %-args: logging's handleError would print the raw msg and
            # args to stderr (the journal). Collapse them into one redacted string.
            args = record.args
            if isinstance(args, tuple):
                args_text = "(" + ", ".join(_safe_text(repr, a) for a in args) + ")"
            else:
                args_text = _safe_text(repr, args)
            record.msg = redact_secrets(
                f"{_safe_text(str, record.msg)} (unformattable log args: {args_text})"
            )
            record.args = None
        else:
            # Freeze the rendered text so the handler never re-renders the args
            # (an arg whose __str__ is not repeatable would otherwise drop the record).
            record.msg = redact_secrets(message)
            record.args = None
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)
        if record.exc_info and not record.exc_text:
            # Pre-render the traceback so Formatter.format uses the redacted text.
            try:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            except Exception:
                # Unrenderable exc_info would make the handler drop the record;
                # keep the message and a redacted summary instead.
                exc_info, record.exc_info = record.exc_info, None
                record.exc_text = f"(unrenderable exc_info: {_safe_text(repr, exc_info)})"
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)


def quiet_http_client_loggers(level: int = logging.WARNING) -> None:
    """Raise httpx/httpcore so their INFO request lines (full URL) are dropped."""
    for name in NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(level)


def apply_log_hygiene() -> None:
    """Quiet httpx/httpcore and install the redacting filter on root handlers.

    Idempotent. Call immediately after ``logging.basicConfig(...)``.
    """
    quiet_http_client_loggers()
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
            handler.addFilter(SecretRedactingFilter())
