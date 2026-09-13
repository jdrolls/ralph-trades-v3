"""GitHub issue writes needing only Issues permission, with no payload in argv.

Also owns the closed-issue / relapse decision used by both R1 and R2 (#1857):
a closed tracking issue with no fire after ``closedAt`` + grace must not mint
a second number; a later fire reopens the original.
"""
from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

# Last fire of a crash storm can land seconds after the close comment
# (#1747 closed 17:33:18, last fire 17:33:51). Treat that as the same
# incident, not a relapse. A fire after this grace reopens.
CLOSED_REOPEN_GRACE = timedelta(hours=1)

ISSUE_SCAN_JSON_FIELDS = "number,body,state,closedAt"


@dataclass(frozen=True)
class TrackedIssue:
    """One GitHub issue that carries a routine marker."""

    number: int
    state: str  # "OPEN" or "CLOSED"
    closed_at: Optional[datetime] = None

    @property
    def is_open(self) -> bool:
        return self.state == "OPEN"


def post_json(run, endpoint: str, payload: dict):
    # NamedTemporaryFile is owner-only and is removed on success and failure.
    # gh issue create on older hosts queries defaultBranchRef (Contents access).
    # The REST issues endpoint needs only the intended Issues permission.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".json") as body:
        json.dump(payload, body, ensure_ascii=False)
        body.flush()
        return run(["api", "--method", "POST", endpoint, "--input", body.name])


def issue_number(raw: str) -> int:
    payload = json.loads(raw)
    number = payload.get("number") if isinstance(payload, dict) else None
    if type(number) is not int or number <= 0:
        raise ValueError("GitHub issue response lacks a positive integer number")
    return number


def parse_github_datetime(raw) -> Optional[datetime]:
    """Parse a GitHub ``closedAt`` ISO stamp into aware UTC, or None."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def issue_state(raw) -> str:
    """Normalise gh ``state`` (GraphQL OPEN/CLOSED or REST open/closed)."""
    text = str(raw or "open").strip().upper()
    return "CLOSED" if text == "CLOSED" else "OPEN"


def parse_closed_at(item: dict) -> Optional[datetime]:
    """Parse GraphQL ``closedAt``, falling back to REST ``closed_at``."""
    return parse_github_datetime(item.get("closedAt")) or parse_github_datetime(
        item.get("closed_at")
    )


def tracked_issue_from_gh(item: dict) -> Optional[TrackedIssue]:
    """Build a :class:`TrackedIssue` from a ``gh issue list --json`` row."""
    try:
        number = int(item.get("number"))
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    state = issue_state(item.get("state"))
    closed_at = parse_closed_at(item) if state == "CLOSED" else None
    return TrackedIssue(number=number, state=state, closed_at=closed_at)


def is_closed_stale(
    last_seen: datetime,
    closed_at: Optional[datetime],
    *,
    grace: timedelta = CLOSED_REOPEN_GRACE,
) -> bool:
    """True when ``last_seen`` is not a relapse after close.

    Missing or unparseable ``closedAt`` is relapse-eligible: a closed issue we
    cannot date must be reopened rather than silencing the alert key.
    """
    if closed_at is None:
        return False
    last = last_seen if last_seen.tzinfo else last_seen.replace(tzinfo=timezone.utc)
    closed = closed_at if closed_at.tzinfo else closed_at.replace(tzinfo=timezone.utc)
    return last <= closed + grace
