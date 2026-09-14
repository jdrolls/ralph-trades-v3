import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "rank_funded_candidates", ROOT / "scripts" / "rank_funded_candidates.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(MODULE)
FIXTURE = json.loads((ROOT / "fixtures" / "opportunity-contract-v1.json").read_text())


def cli_args():
    request = FIXTURE["request"]
    return [
        "--as-of", request["as_of"],
        "--snapshot-id", request["snapshot_id"],
        "--snapshot-hash", request["snapshot_hash"],
        "--strategy-scope-fingerprint", request["strategy_scope_fingerprint"],
        "--firm", request["firm"],
        "--product", request["product"],
        "--plan", request["plan"],
        "--account-size", str(request["account_size"]),
        "--stage", request["stage"],
        "--horizon-days", str(request["horizon_days"]),
        "--model-version", request["model_version"],
        "--cost-model-version", request["cost_model_version"],
        "--fill-model-version", request["fill_model_version"],
        "--rule-version", request["rule_version"],
        "--max-data-age-days", str(request["max_data_age_days"]),
    ]


def test_cli_is_a_lossless_http_adapter_for_golden_contract():
    response = {
        "contract_version": "opportunity-contract/v1",
        "ranking_policy_version": FIXTURE["request"]["ranking_policy_version"],
        "request": FIXTURE["request"],
        "snapshot": {
            "id": FIXTURE["request"]["snapshot_id"],
            "source_snapshot_hash": FIXTURE["request"]["snapshot_hash"],
        },
        "items": [
            {"winner_id": winner_id, "rank": rank, "reasons": []}
            for winner_id, rank in zip(
                FIXTURE["expected"]["ordered_winner_ids"], FIXTURE["expected"]["ranks"]
            )
        ],
    }
    output = io.StringIO()
    with patch.dict("os.environ", {"RALPH_API_INTERNAL_SECRET": "x" * 32}), patch.object(
        MODULE, "fetch_contract", return_value=response
    ) as fetch, redirect_stdout(output):
        assert MODULE.main(cli_args()) == 0
    assert json.loads(output.getvalue()) == response
    url = fetch.call_args.args[0]
    assert "ranking_policy_version=net-received-cash%2Fv1" in url
    assert "stage=fresh_pa_conditional" in url
    assert "min_survival" not in url


def test_build_url_preserves_exact_product_stage_and_snapshot_identity():
    request = FIXTURE["request"]
    url = MODULE.build_url("https://api.example/", request)
    assert url.startswith("https://api.example/api/opportunities?")
    for token in ("snapshot_id=", "snapshot_hash=", "product=performance-account", "horizon_days=90"):
        assert token in url


def test_source_contains_no_database_fallback_or_legacy_score():
    source = (ROOT / "scripts" / "rank_funded_candidates.py").read_text()
    assert "get_db" not in source
    assert "winner_firm_scores" not in source
    assert "pa_score" not in source
    assert "min_survival" not in source


def test_bearer_token_can_only_be_sent_over_https_or_to_localhost():
    request = FIXTURE["request"]
    assert MODULE.build_url("http://127.0.0.1:4000", request).startswith(
        "http://127.0.0.1:4000/api/opportunities?"
    )
    for base_url in ("http://api.example", "ftp://api.example", "https://user@api.example"):
        try:
            MODULE.build_url(base_url, request)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unsafe base URL was accepted: {base_url}")


def test_conflict_contract_remains_visible_instead_of_becoming_an_empty_result():
    diagnostic = {
        "contract_version": "opportunity-contract/v1",
        "ranking_policy_version": "net-received-cash/v1",
        "availability": {"healthy": False, "status": "no_compatible_evidence"},
        "items": [],
    }
    error = HTTPError(
        "https://api.example/api/opportunities",
        409,
        "Conflict",
        {},
        io.BytesIO(json.dumps(diagnostic).encode()),
    )
    with patch.object(MODULE, "urlopen", side_effect=error):
        assert MODULE.fetch_contract(error.url, "x" * 32) == diagnostic

    output = io.StringIO()
    with patch.dict("os.environ", {"RALPH_API_INTERNAL_SECRET": "x" * 32}), patch.object(
        MODULE, "fetch_contract", return_value=diagnostic
    ), redirect_stdout(output):
        assert MODULE.main(cli_args()) == 3
    assert json.loads(output.getvalue())["availability"]["healthy"] is False
