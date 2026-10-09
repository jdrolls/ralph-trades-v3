"""Issue #2117: credential-bearing URLs must never reach the journal.

Two secrets ride in request URLs: the Telegram bot token
(``https://api.telegram.org/bot<TOKEN>/sendMessage``) and the CrossTrade webhook
secret path (``https://app.crosstrade.io/v1/send/<id>/<secret>``). With the root
logger at INFO, httpx's own ``HTTP Request: POST <url>`` INFO line leaked both into
the ralph-live journal hundreds of times a week. A second, quieter path is an
exception string: ``httpx.HTTPStatusError`` and ``requests.ConnectionError`` both
embed the request URL in ``str(exc)``, and several alert senders log ``%s`` of it.

These tests pin:
  * ``redact_secrets`` masks both secret forms and leaves ordinary text alone;
  * ``apply_log_hygiene`` raises httpx/httpcore above INFO and installs a
    redacting filter on the root handlers (message args AND tracebacks);
  * the executor entrypoint's ``_configure_logging`` applies it;
  * every swept entrypoint calls the helper (static guard, no heavy imports).
"""
from __future__ import annotations

import ast
import io
import logging
import pathlib

import pytest

from src.utils.log_hygiene import (
    SecretRedactingFilter,
    apply_log_hygiene,
    quiet_http_client_loggers,
    redact_secrets,
)

ENGINE = pathlib.Path(__file__).resolve().parents[1]
REPO = ENGINE.parent

TG_TOKEN = "123456789:AAH-fake_Token-value_0123456789abcdefXYZ"
CT_ID = "acct-42"
CT_SECRET = "s3cr3t-Webhook_Value"


@pytest.fixture
def isolated_root():
    """Give the test a handler-less root logger and restore everything after.

    pytest attaches its capture handler to root only for the *call* phase, which
    would make ``basicConfig`` a no-op. So the fixture yields a callable that the
    test invokes in its own body to empty root right before configuring it.
    """
    root = logging.getLogger()
    saved_level = root.level
    saved_http = {n: logging.getLogger(n).level for n in ("httpx", "httpcore")}
    state: dict = {}

    def _clear():
        state["handlers"] = root.handlers[:]
        root.handlers = []
        return root

    try:
        yield _clear
    finally:
        for h in root.handlers:
            if h not in state.get("handlers", []):
                h.close()
        root.handlers = state.get("handlers", root.handlers)
        root.setLevel(saved_level)
        for name, lvl in saved_http.items():
            logging.getLogger(name).setLevel(lvl)


# ---------------------------------------------------------------- redaction


def test_redacts_telegram_bot_token():
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    out = redact_secrets(f"Client error '401 Unauthorized' for url '{url}'")
    assert TG_TOKEN not in out
    assert "123456789" not in out
    assert "https://api.telegram.org/bot<redacted>/sendMessage" in out


def test_redacts_requests_style_path_only_url():
    # requests.ConnectionError: "... Max retries exceeded with url: /bot<TOKEN>/sendMessage"
    out = redact_secrets(f"Max retries exceeded with url: /bot{TG_TOKEN}/sendMessage (Caused by ...)")
    assert TG_TOKEN not in out
    assert "/bot<redacted>/sendMessage" in out


def test_redacts_crosstrade_webhook_secret_path():
    url = f"https://app.crosstrade.io/v1/send/{CT_ID}/{CT_SECRET}"
    out = redact_secrets(f"HTTP Request: POST {url} \"HTTP/1.1 200 OK\"")
    assert CT_SECRET not in out
    assert CT_ID not in out
    assert "https://app.crosstrade.io/v1/send/<redacted>/<redacted>" in out
    assert '"HTTP/1.1 200 OK"' in out


def test_leaves_ordinary_text_untouched():
    for text in (
        "ralph_live_executor_starting",
        "crosstrade_api_error: status=500 path=/v1/api/accounts",
        "robot 42 ran",  # "bot" not followed by a token
        "",
    ):
        assert redact_secrets(text) == text


# ------------------------------------------------------------ helper behaviour


def test_quiet_http_client_loggers_raises_above_info(isolated_root):
    logging.getLogger("httpx").setLevel(logging.NOTSET)
    logging.getLogger("httpcore").setLevel(logging.DEBUG)
    quiet_http_client_loggers()
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() > logging.INFO
        assert not logging.getLogger(name).isEnabledFor(logging.INFO)


def test_apply_log_hygiene_drops_httpx_info_and_redacts_messages(isolated_root):
    stream = io.StringIO()
    isolated_root()
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s", stream=stream)
    apply_log_hygiene()

    logging.getLogger("httpx").info(
        "HTTP Request: POST %s", f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    )
    logging.getLogger("src.live.executor").warning(
        "telegram_notify_failed: %s",
        f"Client error '404' for url 'https://api.telegram.org/bot{TG_TOKEN}/sendMessage'",
    )
    logging.getLogger("src.crosstrade.client").error(
        f"webhook to https://app.crosstrade.io/v1/send/{CT_ID}/{CT_SECRET} failed"
    )

    out = stream.getvalue()
    assert "HTTP Request" not in out, "httpx INFO request line must be suppressed"
    assert TG_TOKEN not in out
    assert CT_SECRET not in out
    assert "telegram_notify_failed: Client error '404' for url 'https://api.telegram.org/bot<redacted>/sendMessage'" in out
    assert "/v1/send/<redacted>/<redacted> failed" in out


def test_apply_log_hygiene_redacts_tracebacks(isolated_root):
    stream = io.StringIO()
    isolated_root()
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=stream)
    apply_log_hygiene()
    try:
        raise RuntimeError(f"for url 'https://api.telegram.org/bot{TG_TOKEN}/sendMessage'")
    except RuntimeError:
        logging.getLogger("x").error("send_failed", exc_info=True)
    out = stream.getvalue()
    assert "RuntimeError" in out
    assert TG_TOKEN not in out
    assert "bot<redacted>" in out


def test_apply_log_hygiene_is_idempotent(isolated_root):
    isolated_root()
    logging.basicConfig(level=logging.INFO, stream=io.StringIO())
    apply_log_hygiene()
    apply_log_hygiene()
    handler = logging.getLogger().handlers[0]
    assert sum(isinstance(f, SecretRedactingFilter) for f in handler.filters) == 1


def test_filter_never_raises_on_bad_format_args(isolated_root):
    stream = io.StringIO()
    isolated_root()
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=stream)
    apply_log_hygiene()
    # Mismatched args: logging itself reports this via handleError; the filter
    # must not turn it into an exception at the call site.
    logging.getLogger("x").info("needs two %s %s", "only-one")


# --------------------------------------------------------- executor entrypoint


def test_executor_entrypoint_configure_logging_quiets_httpx(isolated_root, monkeypatch):
    # Load the real entrypoint source with a stub executor module, so the test
    # needs neither ib_async nor a clean src.database.connection (other suites
    # stub it in sys.modules, which made a real executor import order-dependent).
    import importlib.util
    import sys
    import types

    stub = types.ModuleType("src.live.executor")
    stub.start_executor = lambda: None
    monkeypatch.setitem(sys.modules, "src.live.executor", stub)
    spec = importlib.util.spec_from_file_location(
        "_ralph_live_main_2117", ENGINE / "src" / "live" / "__main__.py"
    )
    live_main = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live_main)

    logging.getLogger("httpx").setLevel(logging.NOTSET)
    logging.getLogger("httpcore").setLevel(logging.NOTSET)
    isolated_root()
    live_main._configure_logging()

    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).getEffectiveLevel() > logging.INFO
    root = logging.getLogger()
    assert root.level == logging.INFO
    assert any(
        isinstance(f, SecretRedactingFilter) for h in root.handlers for f in h.filters
    )


# ----------------------------------------------------- static coverage guard

# Entrypoints that configure root logging at INFO AND transitively make httpx
# requests (Telegram from the executor, CrossTrade REST/webhook, Tradovate).
SWEPT_ENTRYPOINTS = [
    "engine/src/live/__main__.py",
    "engine/src/live/clear_orphan.py",
    "engine/src/jobs/eval_threshold_monitor.py",
    "engine/src/jobs/data_refresh.py",
    "scripts/mark_eval_passed.py",
]


@pytest.mark.parametrize("rel", SWEPT_ENTRYPOINTS)
def test_swept_entrypoint_calls_apply_log_hygiene(rel):
    tree = ast.parse((REPO / rel).read_text())
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (
            (isinstance(n.func, ast.Name) and n.func.id == "apply_log_hygiene")
            or (isinstance(n.func, ast.Attribute) and n.func.attr == "apply_log_hygiene")
        )
    ]
    assert calls, f"{rel} configures INFO logging and uses httpx but never calls apply_log_hygiene()"

    # And it must come after basicConfig, or basicConfig's handler won't get the filter.
    basic = [
        n.lineno for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "basicConfig"
    ]
    assert basic, f"{rel} no longer calls basicConfig — re-check this guard"
    assert min(c.lineno for c in calls) > min(basic), f"{rel}: apply_log_hygiene() must follow basicConfig"


# ------------------------------------------- Sol review hardening (#2117)

def test_redaction_leaves_ordinary_bot_words_alone():
    text = "robot123:running chatbot42:ready bot7:short"
    assert redact_secrets(text) == text


def _record(msg, args=(), **kw):
    return logging.LogRecord("t", logging.WARNING, __file__, 1, msg, args, None, **kw)


def test_unformattable_args_fallback_is_redacted():
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    rec = _record("failed %s %s", (url,))
    assert SecretRedactingFilter().filter(rec) is True
    rendered = rec.getMessage()
    assert TG_TOKEN not in rendered
    assert "bot<redacted>" in rendered


def test_stack_info_is_redacted():
    rec = _record("x", sinfo=f"Stack: /v1/send/{CT_ID}/{CT_SECRET} here")
    SecretRedactingFilter().filter(rec)
    assert CT_SECRET not in rec.stack_info and CT_ID not in rec.stack_info


def test_filter_never_raises_on_malformed_exc_info():
    rec = _record("x")
    rec.exc_info = (ValueError, ValueError("x"), "invalid-tb")
    assert SecretRedactingFilter().filter(rec) is True
    # The record must still format (not be dropped by the handler).
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter())
    handler.handle(rec)
    assert "unrenderable exc_info" in stream.getvalue()


def test_handle_error_path_does_not_leak_to_stderr(isolated_root, capsys):
    root = isolated_root()
    stream = io.StringIO()
    logging.basicConfig(level=logging.INFO, stream=stream)
    apply_log_hygiene()
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    logging.getLogger("leak").warning("failed %s %s", url)
    out = stream.getvalue() + capsys.readouterr().err
    assert TG_TOKEN not in out
    assert root.handlers


def test_filter_keeps_record_with_bad_repr_exc_and_flaky_str_arg():
    class BadRepr(Exception):
        def __repr__(self):
            raise RuntimeError("no repr")

    class Flaky:
        calls = 0

        def __str__(self):
            Flaky.calls += 1
            if Flaky.calls > 1:
                raise RuntimeError("second render")
            return "order rejected"

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter())
    rec = _record("x")
    rec.exc_info = (BadRepr, BadRepr(), "invalid-tb")
    handler.handle(rec)
    handler.handle(_record("execution %s", (Flaky(),)))
    out = stream.getvalue()
    assert "unrenderable exc_info" in out
    assert "execution order rejected" in out


def test_fallback_survives_unrenderable_msg_and_args():
    class BadStr:
        def __str__(self):
            raise RuntimeError("no str")

    class BadRepr:
        def __repr__(self):
            raise RuntimeError("no repr")

        __str__ = __repr__

    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretRedactingFilter())
    handler.handle(_record(BadStr(), (url,)))
    handler.handle(_record("a %s %s", (BadRepr(), url, "extra")))
    out = stream.getvalue()
    assert out.count("unformattable log args") == 2
    assert TG_TOKEN not in out
