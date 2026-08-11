"""Contract tests for the Telegram/Buzz alert-parity canary (#1539).

The canary exists because every per-host signal said the sink was healthy while
it dropped 235 alerts. So the tests that matter are the ones that prove it can
still see the drop through the real message format the sink emits — not that the
plumbing runs. Each case below is built from a message shape captured from the
live #ralph-alerts channel, and the reconciliation is exercised end-to-end
against a stub `buzz` binary so the pagination and the label parsing are checked
by the same path production uses.
"""
from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "buzz_telegram_parity_canary", SCRIPTS_DIR / "buzz_telegram_parity_canary.py"
)
canary = importlib.util.module_from_spec(_SPEC)
sys.modules["buzz_telegram_parity_canary"] = canary
assert _SPEC.loader is not None
_SPEC.loader.exec_module(canary)


# Verbatim first lines from the live channel. The fallback label (a caller
# passing its own script path as --source) is by far the common shape.
FALLBACK_MESSAGE = (
    "**⚙️ scripts/dark-follower-liveness-wrapper.sh** · vps-20eea485\n\n"
    "**WARNING** · dark_follower\n✅ RESOLVED"
)
KNOWN_LABEL_MESSAGE = "**🔴 live executor** · vps-20eea485\n\n**CRITICAL** · exec\nboom"
AMBIGUOUS_LABEL_MESSAGE = "**📊 post-market audit** · vps-20eea485\n\nAUDIT_VERDICT: clean"


def test_fallback_label_maps_back_to_the_source_string():
    assert canary.source_from_message(FALLBACK_MESSAGE) == (
        "scripts/dark-follower-liveness-wrapper.sh",
    )


def test_known_label_maps_back_to_its_closed_set_source():
    assert canary.source_from_message(KNOWN_LABEL_MESSAGE) == ("live-executor",)


def test_ambiguous_label_credits_every_candidate_source():
    # `audit` and `post-market` share one label, so crediting both keeps the
    # canary a lower bound on missing alerts rather than inventing one.
    assert set(canary.source_from_message(AMBIGUOUS_LABEL_MESSAGE)) == {"audit", "post-market"}


@pytest.mark.parametrize(
    "content",
    ["", "a human typed this into the channel", "**no separator here**", "· leading separator"],
)
def test_unparseable_messages_are_not_credited_to_any_source(content):
    assert canary.source_from_message(content) is None


def test_reconcile_flags_a_source_with_telegram_fires_and_zero_buzz():
    # The exact #1539 shape: the money-path watchdog was the largest source on
    # the box and had zero Buzz messages for five days.
    rows = canary.reconcile(
        {"scripts/ralph-live-heartbeat.sh": 235, "scripts/l3-monitor-wrapper.sh": 6},
        {"scripts/l3-monitor-wrapper.sh": 6},
    )
    missing = [row.source for row in rows if row.missing]
    assert missing == ["scripts/ralph-live-heartbeat.sh"]
    # Missing sources sort first so a truncated report still leads with the loss.
    assert rows[0].source == "scripts/ralph-live-heartbeat.sh"


def test_reconcile_does_not_flag_a_source_that_reached_both_surfaces():
    rows = canary.reconcile({"a": 12}, {"a": 12})
    assert [row for row in rows if row.missing] == []


def test_reconcile_excludes_the_sanctioned_money_path_exceptions():
    # engine/src/live/{executor,risk}.py write their own Telegram call and an
    # alert_fires row but never invoke buzz_alert.sh, so scoring them would be a
    # permanent false alarm.
    rows = canary.reconcile({"engine/src/live/executor.py": 40}, {})
    assert rows == []


def test_reconcile_honours_an_explicit_empty_exclusion_list():
    rows = canary.reconcile({"engine/src/live/executor.py": 40}, {}, excluded=())
    assert [row.source for row in rows if row.missing] == ["engine/src/live/executor.py"]


def _write_stub_buzz(tmp_path: Path, pages: list[list[dict]]) -> Path:
    """A stub `buzz` that replays fixed pages and records the argv it received."""
    payload = tmp_path / "pages.json"
    payload.write_text(json.dumps(pages), encoding="utf-8")
    calls = tmp_path / "calls.txt"
    stub = tmp_path / "buzz"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"pages = json.load(open({str(payload)!r}))\n"
        f"open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + chr(10))\n"
        f"n = sum(1 for _ in open({str(calls)!r})) - 1\n"
        "print(json.dumps(pages[n] if n < len(pages) else []))\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    return stub


def _message(identifier: str, created: int, content: str) -> dict:
    return {"id": identifier, "created_at": created, "content": content, "kind": 9}


def test_fetch_buzz_messages_pages_dedupes_and_filters_the_window(tmp_path):
    start, end = 1_000, 2_000
    pages = [
        [
            _message("a", 1_900, FALLBACK_MESSAGE),
            _message("b", 1_800, KNOWN_LABEL_MESSAGE),
        ],
        [
            # `b` repeats across the page boundary (the relay is inclusive on
            # --before) and must not be double-counted.
            _message("b", 1_800, KNOWN_LABEL_MESSAGE),
            _message("c", 1_100, FALLBACK_MESSAGE),
            _message("old", 500, FALLBACK_MESSAGE),
        ],
    ]
    stub = _write_stub_buzz(tmp_path, pages)
    messages, truncated = canary.fetch_buzz_messages(
        str(stub), "https://relay.invalid", "chan", "deadbeef", start, end,
        page_size=2, max_pages=5,
    )
    assert truncated is False
    assert {m["id"] for m in messages} == {"a", "b", "c"}, "out-of-window and duplicate messages must be dropped"


def test_fetch_buzz_messages_reports_truncation_when_the_page_cap_is_hit(tmp_path):
    # Every page is full, so the walk never reaches the window start. The counts
    # are then a lower bound and the caller must downgrade its verdict rather
    # than page on a zero it did not really measure.
    pages = [[_message(f"m{page}{i}", 1_900 - page * 10 - i, FALLBACK_MESSAGE) for i in range(2)]
             for page in range(6)]
    stub = _write_stub_buzz(tmp_path, pages)
    _, truncated = canary.fetch_buzz_messages(
        str(stub), "https://relay.invalid", "chan", "deadbeef", 1_000, 2_000,
        page_size=2, max_pages=3,
    )
    assert truncated is True


def test_fetch_buzz_messages_raises_on_a_failing_buzz_call(tmp_path):
    stub = tmp_path / "buzz"
    stub.write_text("#!/bin/sh\necho 'relay unreachable' >&2\nexit 7\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    with pytest.raises(RuntimeError, match="exit 7"):
        canary.fetch_buzz_messages(str(stub), "u", "c", "k", 1_000, 2_000)


def test_end_to_end_counting_sees_the_1539_drop(tmp_path):
    """Plumbing-correct but payload-broken: the channel is readable and full of
    messages, yet the watchdog's source is absent from every one of them."""
    pages = [[
        _message("x1", 1_900, FALLBACK_MESSAGE),
        _message("x2", 1_800, FALLBACK_MESSAGE),
        _message("x3", 1_700, "a human typed this"),
    ]]
    stub = _write_stub_buzz(tmp_path, pages)
    messages, _ = canary.fetch_buzz_messages(
        str(stub), "u", "chan", "k", 1_000, 2_000, page_size=10, max_pages=3
    )
    buzz_counts, unmapped = canary.count_buzz_sources(messages)
    assert unmapped == 1
    assert buzz_counts == {"scripts/dark-follower-liveness-wrapper.sh": 2}

    rows = canary.reconcile(
        {"scripts/ralph-live-heartbeat.sh": 233, "scripts/dark-follower-liveness-wrapper.sh": 2},
        buzz_counts,
    )
    report = canary.ParityReport(window_start=1_000, window_end=2_000, rows=rows)
    assert [row.source for row in report.alarms] == ["scripts/ralph-live-heartbeat.sh"]
    rendered = canary.render(report, as_json=False)
    assert "🚨 ALARM: buzz-parity source=scripts/ralph-live-heartbeat.sh telegram=233 buzz=0" in rendered
    assert "SUMMARY:" in rendered


def test_reconcile_flags_a_source_that_reached_buzz_with_no_audit_row():
    # The #1549 shape, and the mirror image of #1539's: engine/tests published
    # 31 fixture-date messages as scripts/post_market_audit.py while the #1335 DB
    # guard correctly refused every alert_fires row.
    rows = canary.reconcile({}, {"scripts/post_market_audit.py": 31})
    orphaned = [row.source for row in rows if row.orphaned]
    assert orphaned == ["scripts/post_market_audit.py"]
    # An orphan is a bookkeeping defect, not a lost alert — it must never be
    # scored as the #1539 shape, which is what the wrapper pages on.
    assert [row for row in rows if row.missing] == []


def test_orphaned_and_missing_are_mutually_exclusive_and_ignore_matched_sources():
    rows = canary.reconcile({"matched": 4, "missing": 4}, {"matched": 4, "orphan": 4})
    by_source = {row.source: row for row in rows}
    assert by_source["matched"].missing is False and by_source["matched"].orphaned is False
    assert by_source["missing"].missing is True and by_source["missing"].orphaned is False
    assert by_source["orphan"].missing is False and by_source["orphan"].orphaned is True


def test_orphans_sort_after_missing_so_a_truncated_report_still_leads_with_the_loss():
    rows = canary.reconcile({"lost": 9}, {"orphan": 2})
    assert [row.source for row in rows] == ["lost", "orphan"]


def test_render_reports_orphans_as_warnings_not_alarms():
    rows = canary.reconcile({}, {"scripts/post_market_audit.py": 31})
    report = canary.ParityReport(window_start=0, window_end=3_600, rows=rows)
    rendered = canary.render(report, as_json=False)
    # The wrapper pages on `^🚨 ALARM: buzz-parity ` lines, so an orphan must not
    # produce one — a stray test run is not worth a phone push.
    assert "🚨 ALARM" not in rendered
    assert (
        "⚠️ WARN: buzz-parity-orphan source=scripts/post_market_audit.py telegram=0 buzz=31"
        in rendered
    )
    assert "orphaned=1" in rendered


def test_orphans_do_not_change_the_exit_status_contract():
    rows = canary.reconcile({}, {"scripts/post_market_audit.py": 31})
    report = canary.ParityReport(window_start=0, window_end=3_600, rows=rows)
    assert report.alarms == []
    assert [row.source for row in report.orphans] == ["scripts/post_market_audit.py"]


def test_json_render_exposes_the_orphan_flag():
    rows = canary.reconcile({"lost": 3}, {"orphan": 2})
    report = canary.ParityReport(window_start=0, window_end=3_600, rows=rows)
    payload = json.loads(canary.render(report, as_json=True))
    flags = {row["source"]: (row["missing"], row["orphaned"]) for row in payload["sources"]}
    assert flags == {"lost": (True, False), "orphan": (False, True)}


def test_render_downgrades_alarms_to_warnings_on_a_truncated_walk():
    rows = canary.reconcile({"s": 5}, {})
    report = canary.ParityReport(window_start=0, window_end=3_600, rows=rows, truncated=True)
    rendered = canary.render(report, as_json=False)
    assert "🚨 ALARM" not in rendered
    assert "⚠️ WARN: buzz-parity (unconfirmed, truncated walk) source=s" in rendered


def test_resolve_buzz_config_prefers_the_per_user_file_then_falls_back_to_etc(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".config" / "ralph").mkdir(parents=True)
    etc = tmp_path / "etc-ralph"
    etc.mkdir()
    (etc / "buzz-alerts.env").write_text("ALERT_CHANNEL=from-etc\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RALPH_BUZZ_ALERT_ETC", str(etc))
    monkeypatch.delenv("RALPH_BUZZ_ALERT_ENV", raising=False)

    # Only /etc exists: this is the root-run case that #1539 could not serve.
    assert canary.resolve_buzz_config().get("ALERT_CHANNEL") == "from-etc"

    (home / ".config" / "ralph" / "buzz-alerts.env").write_text(
        "ALERT_CHANNEL=from-home\nALERT_KEY_FILE=$HOME/.config/ralph/ralph-alerts.key\n", encoding="utf-8"
    )
    config = canary.resolve_buzz_config()
    assert config.get("ALERT_CHANNEL") == "from-home"
    # $HOME in the per-user file expands against the config's OWN account, not
    # the running process's — that indirection is half of the #1539 bug.
    assert config.get("ALERT_KEY_FILE") == os.path.join(str(home), ".config/ralph/ralph-alerts.key")
