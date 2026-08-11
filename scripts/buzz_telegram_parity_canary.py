#!/usr/bin/env python3
"""Telegram/Buzz alert-parity canary (#1539).

Both alert chokepoints — ``scripts/notify.sh`` and ``scripts/notify.py`` — send
to Telegram AND to the Buzz ``#ralph-alerts`` channel. The Buzz leg is
deliberately fail-open and fail-silent: an absent local config is a no-op, and
``notify.sh`` swallows the sink's status so a chat outage can never take down the
job that alerted.

That combination lost 235 alerts for five days with no observable signal
anywhere (#1539). The Buzz sink resolved its config from ``$HOME``;
``ralph-live-heartbeat.service`` runs as ``User=root`` and ``/root/.config/ralph``
does not exist on ralph-live, so the money-path watchdog's alerts — the single
largest source on the box — reached Telegram and never reached Buzz. Every signal
we would normally trust said things were fine:

* ``~/logs/ralph-buzz-alert.log`` had zero failures (the no-op returns before the
  logger can run, and root's log path is not the one we read)
* ``alert_fires`` rows were written normally with ``delivered=t`` — that column
  tracks *Telegram*
* ``notify.sh`` swallowed the sink's exit status by design

So the only way to see the gap is to reconcile the two surfaces against each
other. This routine does exactly that: count ``alert_fires`` rows per ``source``
over a rolling window, count ``#ralph-alerts`` messages per source over the same
window, and alarm on any source with a nonzero Telegram count and a **zero** Buzz
count. That is the exact shape of a silently-dropped sink, and it is the shape
that no per-host log can show.

The reverse direction — Buzz messages with a **zero** ``alert_fires`` count — is
reported separately as an ``orphan`` warning (#1549). Every chokepoint writes the
audit row unconditionally, so that shape means the row was rejected or the
publish never went through a chokepoint at all; either way ``alert_fires`` stops
being a complete census of what alerted, which is what #1311/#1312 read. It warns
rather than pages: an incomplete audit log is a hygiene defect, not a lost alert.

Posture
-------
* **Read-only.** The Postgres session is opened read-only; the Buzz leg only
  calls ``messages get``. This routine never sends an alert itself — the wrapper
  does, through the normal chokepoint.
* **Lower bound, never a false alarm.** Everything ambiguous resolves toward
  "matched": unmappable Buzz labels are dropped rather than counted against a
  source, and the window excludes the most recent ``--lag-minutes`` so an alert
  still in flight is never scored as missing.
* **Stdlib only for the reconciliation.** ``psycopg2`` is imported lazily inside
  the DB helper, so :func:`reconcile`, :func:`source_from_message` and the label
  table are unit-testable on a box with no driver and no database.

Usage::

    python3 scripts/buzz_telegram_parity_canary.py                 # 24h window
    python3 scripts/buzz_telegram_parity_canary.py --window-hours 72 --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence

# Mirror of the closed source->label table in scripts/buzz_alert.sh. Any source
# outside it renders as the fallback "⚙️ <source>", which is the common case
# because callers pass their own script path as --source.
KNOWN_SOURCE_LABELS: dict[str, str] = {
    "live-executor": "🔴 live executor",
    "risk": "🛡️ risk manager",
    "audit": "📊 post-market audit",
    "post-market": "📊 post-market audit",
    "forward-test": "🧪 forward test",
    "watchdog": "🐕 watchdog",
    "parity": "🔁 deploy parity",
    "engine": "⚙️ engine",
    "payout": "💰 payout",
    "test": "🧪 self-test",
}

# `audit` and `post-market` share one label, so the reverse map is ambiguous for
# that label alone. Resolving it to a set (rather than picking one arbitrarily)
# lets a Buzz message credit BOTH candidate sources — which keeps the canary a
# lower bound on missing alerts instead of inventing one.
LABEL_TO_SOURCES: dict[str, tuple[str, ...]] = {}
for _source, _label in KNOWN_SOURCE_LABELS.items():
    LABEL_TO_SOURCES.setdefault(_label, ())
    LABEL_TO_SOURCES[_label] = LABEL_TO_SOURCES[_label] + (_source,)

# The sink's first line is: **<label>** · <hostname>
_HEADER = re.compile(r"^\*\*(?P<label>.+?)\*\*[ \t]*·")
# Fallback labels are "⚙️ <source>"; strip that one leading marker + space.
_FALLBACK_PREFIX = "⚙️ "

# Sources that legitimately never reach Buzz. engine/src/live/{executor,risk}.py
# are the two sanctioned money-path exceptions to the chokepoint: they write
# their own Telegram call and an alert_fires row but never invoke buzz_alert.sh,
# so scoring them would produce a permanent false alarm.
DEFAULT_EXCLUDED_SOURCES: tuple[str, ...] = (
    "engine/src/live/executor.py",
    "engine/src/live/risk.py",
)

DEFAULT_WINDOW_HOURS = 24
# An alert fired seconds ago may not have reached the relay yet, and Buzz's own
# read path is eventually consistent. Score only fires older than this.
DEFAULT_LAG_MINUTES = 20
DEFAULT_BUZZ_PAGE = 200
DEFAULT_BUZZ_MAX_PAGES = 40
DEFAULT_BUZZ_TIMEOUT = 45


@dataclass
class SourceParity:
    source: str
    telegram: int
    buzz: int

    @property
    def missing(self) -> bool:
        return self.telegram > 0 and self.buzz == 0

    @property
    def orphaned(self) -> bool:
        """Reached Buzz and left no ``alert_fires`` row (issue #1549).

        The mirror image of :attr:`missing`, and a different defect: every
        chokepoint writes the audit row unconditionally, so a source that
        published to Buzz without one either had its row rejected (a DB outage,
        or the #1335 test guard refusing a production database) or never went
        through a chokepoint at all. Both make ``alert_fires`` an incomplete
        census, which starves the #1311 repeat-alert killer and the #1312
        critical-alert promoter of their only input.

        Reported, never paged: this shape is a bookkeeping/hygiene defect rather
        than a lost alert, and the wrapper's page is reserved for :attr:`missing`.
        """
        return self.buzz > 0 and self.telegram == 0

    def shortfall(self) -> int:
        return max(0, self.telegram - self.buzz)


@dataclass
class ParityReport:
    window_start: int
    window_end: int
    rows: list[SourceParity] = field(default_factory=list)
    unmapped_buzz_messages: int = 0
    buzz_messages_seen: int = 0
    truncated: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def alarms(self) -> list[SourceParity]:
        return [row for row in self.rows if row.missing]

    @property
    def orphans(self) -> list[SourceParity]:
        return [row for row in self.rows if row.orphaned]


def source_from_message(content: str) -> Optional[tuple[str, ...]]:
    """Return the candidate ``alert_fires.source`` values a Buzz message credits.

    ``None`` means the message header could not be parsed at all — a hand-typed
    message in the channel, say. Those are counted separately and never held
    against a source.
    """
    if not content:
        return None
    first_line = content.split("\n", 1)[0].strip()
    match = _HEADER.match(first_line)
    if not match:
        return None
    label = match.group("label").strip()
    known = LABEL_TO_SOURCES.get(label)
    if known:
        return known
    if label.startswith(_FALLBACK_PREFIX):
        candidate = label[len(_FALLBACK_PREFIX):].strip()
        return (candidate,) if candidate else None
    return None


def reconcile(
    telegram_counts: dict[str, int],
    buzz_counts: dict[str, int],
    *,
    excluded: Sequence[str] = DEFAULT_EXCLUDED_SOURCES,
    min_fires: int = 1,
) -> list[SourceParity]:
    """Join the two per-source count maps into a ranked parity table.

    Ranked missing-first, then orphaned (#1549: reached Buzz with no audit row),
    then by how many alerts the shortfall represents, so a truncated report still
    leads with the worst loss.
    """
    excluded_set = set(excluded)
    sources = (set(telegram_counts) | set(buzz_counts)) - excluded_set
    rows = [
        SourceParity(source=source, telegram=telegram_counts.get(source, 0), buzz=buzz_counts.get(source, 0))
        for source in sources
    ]
    rows = [row for row in rows if row.telegram >= min_fires or row.buzz > 0]
    rows.sort(key=lambda row: (not row.missing, not row.orphaned, -row.shortfall(), row.source))
    return rows


def db_connect():
    """psycopg2 connection using the repo-wide env convention (lazy import)."""
    import psycopg2  # type: ignore  # lazy: this module imports without it

    return psycopg2.connect(
        host=os.environ.get("POSTGRES_HOST", "localhost"),
        port=int(os.environ.get("POSTGRES_PORT", "5432")),
        user=os.environ.get("POSTGRES_USER", "ralph"),
        password=os.environ.get("POSTGRES_PASSWORD", "ralph"),
        dbname=os.environ.get("POSTGRES_DB", "ralph"),
    )


def fetch_telegram_counts(conn, window_start: int, window_end: int) -> dict[str, int]:
    try:
        conn.set_session(readonly=True)
    except Exception:  # pragma: no cover - older drivers / pooled connections
        pass
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT source, count(*)
            FROM alert_fires
            WHERE fired_at >= to_timestamp(%s) AND fired_at < to_timestamp(%s)
            GROUP BY source
            """,
            (window_start, window_end),
        )
        return {row[0]: int(row[1]) for row in cur.fetchall()}


def resolve_buzz_config(explicit_env: Optional[str] = None) -> dict[str, str]:
    """Resolve relay/channel/key/binary the same way scripts/buzz_alert.sh does.

    Deliberately duplicated in miniature rather than shelling out to the sink:
    the sink is a *writer*, and this canary must be able to read the channel on a
    box where the sink itself is misconfigured — that is the failure it exists to
    catch.
    """
    home = os.environ.get("HOME", "")
    etc_dir = os.environ.get("RALPH_BUZZ_ALERT_ETC", "/etc/ralph")
    candidates = [explicit_env] if explicit_env else [
        os.environ.get("RALPH_BUZZ_ALERT_ENV") or "",
        os.path.join(home, ".config", "ralph", "buzz-alerts.env"),
        os.path.join(etc_dir, "buzz-alerts.env"),
    ]
    config: dict[str, str] = {}
    chosen = ""
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            chosen = candidate
            break
    if not chosen:
        return config
    with open(chosen, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            # The per-user file writes $HOME-relative paths; expand against the
            # config's own account, not the running process's (that indirection
            # is half of #1539).
            config_home = os.path.dirname(os.path.dirname(os.path.dirname(chosen)))
            value = value.replace("${HOME}", config_home).replace("$HOME", config_home)
            config[key.strip()] = value.strip()
    config["_path"] = chosen
    return config


def resolve_buzz_bin(config: dict[str, str]) -> Optional[str]:
    home = os.environ.get("HOME", "")
    for candidate in (
        os.environ.get("RALPH_BUZZ_BIN", ""),
        config.get("ALERT_BUZZ_BIN", ""),
        os.path.join(home, ".local", "bin", "buzz"),
        "/usr/local/bin/buzz",
        "/usr/bin/buzz",
        "/opt/buzz/bin/buzz",
    ):
        if candidate and os.access(candidate, os.X_OK):
            return candidate
    return None


def fetch_buzz_messages(
    buzz_bin: str,
    relay_url: str,
    channel: str,
    private_key: str,
    window_start: int,
    window_end: int,
    *,
    page_size: int = DEFAULT_BUZZ_PAGE,
    max_pages: int = DEFAULT_BUZZ_MAX_PAGES,
    timeout: int = DEFAULT_BUZZ_TIMEOUT,
) -> tuple[list[dict], bool]:
    """Page backwards through the channel and return messages inside the window.

    Returns ``(messages, truncated)``. ``truncated`` is True when the page cap was
    hit before reaching ``window_start`` — the Buzz counts are then a LOWER bound,
    which can only produce a false ALARM, so the caller downgrades the verdict.
    """
    env = dict(os.environ)
    env["BUZZ_RELAY_URL"] = relay_url
    env["BUZZ_PRIVATE_KEY"] = private_key

    collected: dict[str, dict] = {}
    before: Optional[int] = window_end
    truncated = False
    for _ in range(max_pages):
        cmd = [buzz_bin, "messages", "get", "--channel", channel,
               "--limit", str(page_size), "--since", str(window_start)]
        if before is not None:
            cmd += ["--before", str(before)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        if result.returncode != 0:
            raise RuntimeError(f"buzz messages get failed (exit {result.returncode}): {result.stderr.strip()[:400]}")
        try:
            page = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"buzz messages get returned non-JSON: {exc}") from exc
        if not isinstance(page, list) or not page:
            break

        fresh = 0
        oldest = before
        for message in page:
            identifier = str(message.get("id", ""))
            created = int(message.get("created_at", 0) or 0)
            if oldest is None or created < oldest:
                oldest = created
            if not identifier or identifier in collected:
                continue
            if not (window_start <= created < window_end):
                continue
            collected[identifier] = message
            fresh += 1

        if len(page) < page_size:
            break
        if fresh == 0 and oldest == before:
            # The relay is not advancing the cursor; stop rather than spin.
            break
        before = oldest
    else:
        truncated = True

    return list(collected.values()), truncated


def count_buzz_sources(messages: Iterable[dict]) -> tuple[dict[str, int], int]:
    counts: dict[str, int] = {}
    unmapped = 0
    for message in messages:
        sources = source_from_message(str(message.get("content", "")))
        if not sources:
            unmapped += 1
            continue
        for source in sources:
            counts[source] = counts.get(source, 0) + 1
    return counts, unmapped


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Reconcile alert_fires against the Buzz #ralph-alerts channel (#1539)")
    parser.add_argument("--window-hours", type=int, default=DEFAULT_WINDOW_HOURS)
    parser.add_argument("--lag-minutes", type=int, default=DEFAULT_LAG_MINUTES,
                        help="exclude fires newer than this so in-flight alerts are never scored missing")
    parser.add_argument("--min-fires", type=int, default=1,
                        help="minimum Telegram count for a source to be scored")
    parser.add_argument("--exclude-source", action="append", default=None,
                        help="repeatable; defaults to the two sanctioned money-path exceptions")
    parser.add_argument("--buzz-env", default=None, help="explicit buzz-alerts.env path")
    parser.add_argument("--buzz-page-size", type=int, default=DEFAULT_BUZZ_PAGE)
    parser.add_argument("--buzz-max-pages", type=int, default=DEFAULT_BUZZ_MAX_PAGES)
    parser.add_argument("--json", action="store_true", help="emit the full report as JSON on stdout")
    return parser


def render(report: ParityReport, as_json: bool) -> str:
    if as_json:
        return json.dumps(
            {
                "window_start": report.window_start,
                "window_end": report.window_end,
                "buzz_messages_seen": report.buzz_messages_seen,
                "unmapped_buzz_messages": report.unmapped_buzz_messages,
                "truncated": report.truncated,
                "notes": report.notes,
                "sources": [
                    {
                        "source": row.source,
                        "telegram": row.telegram,
                        "buzz": row.buzz,
                        "missing": row.missing,
                        "orphaned": row.orphaned,
                    }
                    for row in report.rows
                ],
            },
            indent=2,
        )
    lines = []
    # A truncated page walk makes the Buzz counts a lower bound, so a zero there
    # may be an artifact of the cap rather than a dropped alert. Render those as
    # warnings, matching the exit status — the wrapper pages on ALARM lines, and
    # a canary that cries wolf gets muted, which would cost more than it saves.
    alarm_prefix = "⚠️ WARN: buzz-parity (unconfirmed, truncated walk)" if report.truncated else "🚨 ALARM: buzz-parity"
    for row in report.alarms:
        lines.append(f"{alarm_prefix} source={row.source} telegram={row.telegram} buzz=0")
    # The reverse direction (#1549). Deliberately a WARN, never an ALARM: the
    # wrapper pages on `^🚨 ALARM: buzz-parity ` lines only, and an incomplete
    # audit log is a hygiene defect rather than an alert that never arrived.
    for row in report.orphans:
        lines.append(
            f"⚠️ WARN: buzz-parity-orphan source={row.source} telegram=0 buzz={row.buzz} "
            "(published to Buzz with no alert_fires row — audit log is incomplete)"
        )
    for note in report.notes:
        lines.append(f"⚠️ WARN: buzz-parity {note}")
    for row in report.rows:
        lines.append(f"  {row.source}\ttelegram={row.telegram}\tbuzz={row.buzz}")
    window_hours = (report.window_end - report.window_start) / 3600.0
    lines.append(
        f"SUMMARY: window={window_hours:.1f}h sources={len(report.rows)} "
        f"missing={len(report.alarms)} orphaned={len(report.orphans)} "
        f"buzz_messages={report.buzz_messages_seen} "
        f"unmapped={report.unmapped_buzz_messages} truncated={str(report.truncated).lower()}"
    )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    excluded = args.exclude_source if args.exclude_source is not None else list(DEFAULT_EXCLUDED_SOURCES)

    now = int(time.time())
    window_end = now - args.lag_minutes * 60
    window_start = window_end - args.window_hours * 3600
    if window_start >= window_end:
        print("buzz-parity: lag-minutes consumed the whole window", file=sys.stderr)
        return 2

    report = ParityReport(window_start=window_start, window_end=window_end)

    config = resolve_buzz_config(args.buzz_env)
    if not config:
        # No local config at all is the dev-machine state; on a production box the
        # sink itself is unprovisioned, which IS the #1539 defect. Either way the
        # canary cannot answer the question, so it fails loudly rather than
        # reporting a clean parity it never measured.
        print("buzz-parity: no buzz-alerts.env found — cannot read the channel", file=sys.stderr)
        return 2
    buzz_bin = resolve_buzz_bin(config)
    if not buzz_bin:
        print("buzz-parity: no buzz binary found", file=sys.stderr)
        return 2
    key_file = config.get("ALERT_KEY_FILE", "")
    if not key_file or not os.path.isfile(key_file):
        print(f"buzz-parity: key file unreadable ({key_file or '<unset>'})", file=sys.stderr)
        return 2
    with open(key_file, "r", encoding="utf-8") as handle:
        private_key = handle.read().strip()

    conn = db_connect()
    try:
        telegram_counts = fetch_telegram_counts(conn, window_start, window_end)
    finally:
        conn.close()

    messages, truncated = fetch_buzz_messages(
        buzz_bin,
        config.get("ALERT_RELAY_URL", ""),
        config.get("ALERT_CHANNEL", ""),
        private_key,
        window_start,
        window_end,
        page_size=args.buzz_page_size,
        max_pages=args.buzz_max_pages,
    )
    buzz_counts, unmapped = count_buzz_sources(messages)

    report.rows = reconcile(telegram_counts, buzz_counts, excluded=excluded, min_fires=args.min_fires)
    report.buzz_messages_seen = len(messages)
    report.unmapped_buzz_messages = unmapped
    report.truncated = truncated
    if truncated:
        report.notes.append(
            f"buzz page cap ({args.buzz_max_pages}) hit before the window start — "
            "buzz counts are a lower bound, so ALARMs are downgraded to warnings this run"
        )

    print(render(report, args.json))

    if report.alarms and not report.truncated:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
