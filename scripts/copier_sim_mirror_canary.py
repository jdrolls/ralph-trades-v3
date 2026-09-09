#!/usr/bin/env python3
"""Isolated simulation mirrored-fill canary for copier repair (#1617).

This is not copy_path_canary. It refuses any non-Sim account so a repaired
sim follower can be proven without targeting a prop account.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Sequence

_SIM = re.compile(r"^Sim", re.IGNORECASE)
PASS = "PASS"
FAIL_NO_MIRROR = "FAIL_NO_MIRROR"
FAIL_PARITY = "FAIL_MIRROR_PARITY"


@dataclass(frozen=True)
class SimFill:
    account: str
    instrument: str
    side: str
    quantity: int
    epoch_ms: int


def _require_sim(account: str, label: str) -> str:
    if not isinstance(account, str) or not account.strip() or not _SIM.match(account.strip()):
        raise ValueError(f"{label} must be a simulation account")
    return account.strip()


def prove_sim_mirror(
    *,
    leader_account: str,
    follower_account: str,
    instrument: str,
    leader_fills: Sequence[SimFill],
    follower_fills: Sequence[SimFill],
) -> str:
    """Compare one isolated sim leader/follower fill pair."""
    leader_account = _require_sim(leader_account, "leader")
    follower_account = _require_sim(follower_account, "follower")
    if leader_account.casefold() == follower_account.casefold():
        raise ValueError("leader and follower must be distinct simulation accounts")
    if not isinstance(instrument, str) or not instrument.strip():
        raise ValueError("instrument is required")
    expected = [
        fill for fill in leader_fills
        if fill.account == leader_account and fill.instrument == instrument
    ]
    observed = [
        fill for fill in follower_fills
        if fill.account == follower_account and fill.instrument == instrument
    ]
    if not expected:
        raise ValueError("leader fills do not include the canary instrument")
    if not observed:
        return FAIL_NO_MIRROR
    if len(observed) != len(expected):
        return FAIL_PARITY
    for leader, follower in zip(expected, observed, strict=True):
        if (leader.side, leader.quantity) != (follower.side, follower.quantity):
            return FAIL_PARITY
        if follower.epoch_ms < leader.epoch_ms:
            return FAIL_PARITY
    return PASS


def main() -> int:
    raise SystemExit("copier_sim_mirror_canary is imported by tests; live dispatch is opt-in")


if __name__ == "__main__":
    print(json.dumps({"status": "library"}))
    raise SystemExit(main())
