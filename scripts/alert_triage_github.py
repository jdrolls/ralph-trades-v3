"""GitHub issue writes needing only Issues permission, with no payload in argv."""
from __future__ import annotations

import json
import tempfile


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
