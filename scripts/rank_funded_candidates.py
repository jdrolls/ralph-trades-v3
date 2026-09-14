#!/usr/bin/env python3
"""Read the canonical opportunity contract without implementing ranking policy.

This CLI is deliberately an authenticated HTTP adapter. It has no database
fallback and performs no scoring, filtering, or rank mutation of its own.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


POLICY_VERSION = "net-received-cash/v1"
CONTRACT_VERSION = "opportunity-contract/v1"
STRATEGY_SCOPE_VERSION = "published-strategy-session-sizing/v1"


def validated_base_url(base_url: str) -> str:
    parsed = urlsplit(base_url)
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("--base-url must be an absolute HTTP(S) URL")
    if parsed.scheme != "https" and parsed.hostname not in local_hosts:
        raise ValueError("--base-url must use HTTPS except for localhost")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("--base-url cannot contain credentials, a query, or a fragment")
    return base_url.rstrip("/")


def build_url(base_url: str, values: dict[str, object]) -> str:
    query = urlencode({key: value for key, value in values.items() if value is not None})
    return f"{validated_base_url(base_url)}/api/opportunities?{query}"


def fetch_contract(url: str, token: str, timeout: float = 30.0) -> dict:
    request = Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = response.read().decode("utf-8")
    except HTTPError as error:
        payload = error.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(payload)
        except json.JSONDecodeError:
            detail = {"error": "opportunity request failed", "detail": payload}
        if error.code == 409 and isinstance(detail, dict) and detail.get(
            "contract_version"
        ) == CONTRACT_VERSION:
            result = detail
        else:
            raise RuntimeError(
                f"opportunity API returned HTTP {error.code}: {json.dumps(detail)}"
            ) from error
    except URLError as error:
        raise RuntimeError(f"opportunity API is unavailable: {error.reason}") from error
    else:
        try:
            result = json.loads(payload)
        except json.JSONDecodeError as error:
            raise RuntimeError("opportunity API returned invalid JSON") from error
    if not isinstance(result, dict):
        raise RuntimeError("opportunity API response must be a JSON object")
    if result.get("contract_version") != CONTRACT_VERSION:
        raise RuntimeError("opportunity API returned an unsupported contract version")
    if result.get("ranking_policy_version") != POLICY_VERSION:
        raise RuntimeError("opportunity API returned an unsupported ranking policy version")
    return result


def render_table(contract: dict) -> str:
    availability = contract.get("availability", {})
    lines = [
        f"availability: healthy={availability.get('healthy')} "
        f"status={availability.get('status', 'unknown')}",
        "rank  winner_id                             net_cash  readiness           reasons",
    ]
    for item in contract.get("items", []):
        rank = "-" if item.get("rank") is None else str(item["rank"])
        net_cash = item.get("economics", {}).get("net_received")
        cash_text = "NULL" if net_cash is None else f"{float(net_cash):.2f}"
        reasons = ",".join(item.get("reasons", [])) or "none"
        lines.append(
            f"{rank:<5} {str(item.get('winner_id', '')):<36} "
            f"{cash_text:>9}  {str(item.get('readiness', '')):<19} {reasons}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read the versioned net-received-cash opportunity ranking",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("RALPH_API_URL", "http://127.0.0.1:4000"),
    )
    parser.add_argument("--as-of", required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--snapshot-hash", required=True)
    parser.add_argument("--strategy-scope-fingerprint", required=True)
    parser.add_argument("--firm", required=True)
    parser.add_argument("--product", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--account-size", required=True, type=int)
    parser.add_argument(
        "--stage",
        required=True,
        choices=("new_eval_attempt", "fresh_pa_conditional"),
    )
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--horizon-days", required=True, type=int)
    parser.add_argument("--model-version", required=True)
    parser.add_argument("--cost-model-version", required=True)
    parser.add_argument("--fill-model-version", required=True)
    parser.add_argument("--rule-version", required=True)
    parser.add_argument(
        "--evidence-tier",
        choices=("actionable", "experimental", "all"),
        default="actionable",
    )
    parser.add_argument("--max-data-age-days", type=int, default=7)
    parser.add_argument("--portfolio-snapshot-id")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--cursor")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--format", choices=("json", "table"), default="json")
    args = parser.parse_args(argv)

    token = os.environ.get("RALPH_API_INTERNAL_SECRET", "")
    if not token:
        parser.error(
            "RALPH_API_INTERNAL_SECRET must be set; there is no database fallback"
        )
    if args.limit < 1 or args.limit > 100:
        parser.error("--limit must be between 1 and 100")
    if args.max_data_age_days < 1:
        parser.error("--max-data-age-days must be positive")

    try:
        url = build_url(
            args.base_url,
            {
                "as_of": args.as_of,
                "snapshot_id": args.snapshot_id,
                "snapshot_hash": args.snapshot_hash,
                "ranking_policy_version": POLICY_VERSION,
                "strategy_scope_version": STRATEGY_SCOPE_VERSION,
                "strategy_scope_fingerprint": args.strategy_scope_fingerprint,
                "firm": args.firm,
                "product": args.product,
                "plan": args.plan,
                "account_size": args.account_size,
                "stage": args.stage,
                "currency": args.currency,
                "horizon_days": args.horizon_days,
                "model_version": args.model_version,
                "cost_model_version": args.cost_model_version,
                "fill_model_version": args.fill_model_version,
                "rule_version": args.rule_version,
                "evidence_tier": args.evidence_tier,
                "max_data_age_days": args.max_data_age_days,
                "portfolio_snapshot_id": args.portfolio_snapshot_id,
                "limit": args.limit,
                "cursor": args.cursor,
            },
        )
    except ValueError as error:
        parser.error(str(error))
    try:
        contract = fetch_contract(url, token, args.timeout)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2

    if args.format == "table":
        print(render_table(contract))
    else:
        print(json.dumps(contract, indent=2, sort_keys=True))
    return 0 if contract.get("availability", {}).get("healthy") is not False else 3


if __name__ == "__main__":
    raise SystemExit(main())
