"""Automated Anvil dry-run verification tests for BF-36 benchmark & deployment scripts.

Validates:
- scripts/benchmark_t501_anvil.py (deploy + 6 operational paths x 10 calls, H5 gas <= 130,000)
- scripts/deploy_sepolia.py (chain_id guard, locked ABI sha256 check, public metadata without secrets)
- scripts/benchmark_sepolia.py (clean BF-33 174D / fixture submission, ALLOW/WARN/BLOCK on-chain
  revert status=0 with tx_hash, window splitting, ETH/USD conversion, fail-loudly CoinGecko guard)
"""

import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ape_bridge import (  # noqa: E402
    FEE_BUMP_MULTIPLIER,
    ComplianceWeb3Client,
)
from scripts.benchmark_sepolia import (  # noqa: E402
    CSV_FIELDNAMES as SEPOLIA_CSV_FIELDS,
    _split_into_windows,
    _to_repo_relative_posix,
    resolve_eth_usd_price,
    run_sepolia_benchmark,
)
from scripts.benchmark_t501_anvil import (  # noqa: E402
    ANVIL_DEV_KEY_0,
    CSV_FIELDNAMES as T501_CSV_FIELDS,
    H5_GAS_LIMIT,
    launch_ephemeral_anvil,
    run_t501_anvil_benchmark,
)
from scripts.deploy_sepolia import (  # noqa: E402
    connect_web3_client,
    deploy_gatekeeper,
)

BF33_REAL_PATH = REPO_ROOT / "data" / "bf33_screening_records.json"
T406_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "screening_records_t406.json"


def _select_test_screening_input() -> Path:
    return BF33_REAL_PATH if BF33_REAL_PATH.is_file() else T406_FIXTURE_PATH


def test_t501_anvil_benchmark_script_all_6_groups(tmp_path: Path) -> None:
    """T5-01 script produces 61 rows (1 deploy + 6 groups x 10), verified BLOCK reverts, H5 PASS."""
    out_csv = tmp_path / "anvil_t501_gas_profile.csv"
    summary = run_t501_anvil_benchmark(output_csv=out_csv, calls_per_group=10)

    assert out_csv.is_file()
    assert summary["t_warn"] == 40
    assert summary["t_block"] == 75
    assert summary["total_rows"] == 61
    assert summary["h5_pass"] is True
    assert summary["stats_by_group"]["submitAssessment"]["mean"] <= H5_GAS_LIMIT

    with out_csv.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == T501_CSV_FIELDS
        rows = list(reader)

    assert len(rows) == 61
    expected_counts = {
        "deploy": 1,
        "submitAssessment": 10,
        "requestDemoTransaction_ALLOW": 10,
        "requestDemoTransaction_WARN": 10,
        "requestDemoTransaction_BLOCK": 10,
        "setThresholds": 10,
        "setOperator": 10,
    }
    for group, count in expected_counts.items():
        grp_rows = [r for r in rows if r["operation_group"] == group]
        assert len(grp_rows) == count, f"Group {group} count mismatch"
        for row in grp_rows:
            assert int(row["gas_used"]) > 0
            assert row["tx_hash"].startswith("0x") and len(row["tx_hash"]) == 66
            if group == "requestDemoTransaction_BLOCK":
                assert int(row["status"]) == 0
                assert row["revert_reason"] == "AML: transaction blocked"
            else:
                assert int(row["status"]) == 1
                assert row["revert_reason"] == ""


def test_deploy_sepolia_chain_guard_and_dry_run_on_anvil(tmp_path: Path) -> None:
    """deploy_sepolia.py refuses non-Sepolia chain by default and succeeds with --allow-local-chain."""
    deploy_out = tmp_path / "sepolia.json"

    with launch_ephemeral_anvil() as rpc_url:
        # Must refuse local Anvil chain_id=31337 unless --allow-local-chain is set
        with pytest.raises(ValueError, match="11155111"):
            deploy_gatekeeper(
                out_path=deploy_out,
                rpc_url=rpc_url,
                private_key=ANVIL_DEV_KEY_0,
                allow_local_chain=False,
            )

        meta = deploy_gatekeeper(
            out_path=deploy_out,
            rpc_url=rpc_url,
            private_key=ANVIL_DEV_KEY_0,
            allow_local_chain=True,
        )

    assert deploy_out.is_file()
    raw_text = deploy_out.read_text(encoding="utf-8")
    # Public artifact must never leak private key or RPC URL
    assert ANVIL_DEV_KEY_0[2:] not in raw_text
    assert "http://127.0.0.1" not in raw_text

    saved = json.loads(raw_text)
    assert saved["contract_name"] == "AMLComplianceGatekeeper"
    assert saved["chain_id"] == 31337
    assert saved["t_warn"] == 40
    assert saved["t_block"] == 75
    assert saved["deploy_gas"] > 0
    assert saved["deploy_tx_hash"].startswith("0x") and len(saved["deploy_tx_hash"]) == 66
    assert saved["abi_path"] == "abi/AMLComplianceGatekeeper.json"
    assert saved["source_sha256"].startswith("0x") and len(saved["source_sha256"]) == 66
    assert saved["contract_address"] == meta["contract_address"]


def test_benchmark_sepolia_end_to_end_dry_run_on_anvil(tmp_path: Path) -> None:
    """Full deploy + benchmark dry-run on Anvil using real BF-33 174D JSON (or T4-06 fixture)."""
    input_path = _select_test_screening_input()
    deploy_out = tmp_path / "sepolia.json"
    csv_out = tmp_path / "sepolia_benchmark_results.csv"
    summary_out = tmp_path / "sepolia_benchmark_summary.json"
    eth_usd = 3000.0

    with launch_ephemeral_anvil() as rpc_url:
        deploy_gatekeeper(
            out_path=deploy_out,
            rpc_url=rpc_url,
            private_key=ANVIL_DEV_KEY_0,
            allow_local_chain=True,
        )

        # Must refuse non-Sepolia chain unless --allow-local-chain is passed
        with pytest.raises(ValueError, match="11155111"):
            run_sepolia_benchmark(
                input_path=input_path,
                deployment_path=deploy_out,
                out_csv=csv_out,
                summary_json=summary_out,
                rpc_url=rpc_url,
                private_key=ANVIL_DEV_KEY_0,
                eth_usd_price=eth_usd,
                allow_local_chain=False,
            )

        summary = run_sepolia_benchmark(
            input_path=input_path,
            deployment_path=deploy_out,
            out_csv=csv_out,
            summary_json=summary_out,
            rpc_url=rpc_url,
            private_key=ANVIL_DEV_KEY_0,
            eth_usd_price=eth_usd,
            windows=2,
            window_pause_sec=0.0,
            allow_local_chain=True,
        )

    assert csv_out.is_file()
    assert summary_out.is_file()

    assert summary["clean_records_count"] == 6
    assert summary["tampered_records_skipped"] == 5
    assert summary["windows_used"] == 2
    assert summary["eth_usd_rate"] == eth_usd
    assert summary["eth_usd_source"] == "cli_override"
    assert summary["inclusion_rate_pct"] == 100.0
    assert summary["expected_outcome_rate_pct"] == 100.0
    assert summary["record_gas"]["count"] == 6
    assert summary["record_gas"]["h5_pass"] is True
    assert summary["deploy_gas"] > 0

    with csv_out.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == SEPOLIA_CSV_FIELDS
        rows = list(reader)

    # 1 deploy + 6 submitAssessment + 6 requestDemoTransaction = 13 rows
    assert len(rows) == 13
    assert rows[0]["operation"] == "deploy"
    assert int(rows[0]["window_index"]) == 0

    submit_rows = [r for r in rows if r["operation"] == "submitAssessment"]
    demo_rows = [r for r in rows if r["operation"] == "requestDemoTransaction"]
    assert len(submit_rows) == 6
    assert len(demo_rows) == 6
    assert {int(r["window_index"]) for r in submit_rows} == {1, 2}

    allow_demos = [r for r in demo_rows if r["decision_label"] == "ALLOW"]
    warn_demos = [r for r in demo_rows if r["decision_label"] == "WARN"]
    block_demos = [r for r in demo_rows if r["decision_label"] == "BLOCK"]
    assert len(allow_demos) == 2
    assert len(warn_demos) == 2
    assert len(block_demos) == 2

    for row in allow_demos:
        assert int(row["status"]) == 1
        assert row["event_name"] == "DemoTransactionExecuted"
    for row in warn_demos:
        assert int(row["status"]) == 1
        assert row["event_name"] == "DemoTransactionWarned"
    for row in block_demos:
        assert int(row["status"]) == 0
        assert row["revert_reason"] == "AML: transaction blocked"
        assert row["tx_hash"].startswith("0x") and len(row["tx_hash"]) == 66
        assert int(row["gas_used"]) > 0

    for row in rows:
        fee_eth = float(row["fee_eth"])
        fee_usd = float(row["fee_usd"])
        assert abs(fee_usd - (fee_eth * eth_usd)) < 1e-4
        assert float(row["confirmation_latency_sec"]) >= 0.0


def test_resolve_eth_usd_price_sources_and_fail_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    """ETH/USD resolution supports CLI/env/CoinGecko and refuses to fabricate on network failure."""
    monkeypatch.delenv("ETH_USD_PRICE", raising=False)

    # 1. CLI override takes highest precedence
    assert resolve_eth_usd_price(cli_price=3125.5) == (3125.5, "cli_override")

    # 2. Env override works when CLI is omitted
    monkeypatch.setenv("ETH_USD_PRICE", "2950.25")
    assert resolve_eth_usd_price(cli_price=None) == (2950.25, "env_override")
    monkeypatch.delenv("ETH_USD_PRICE", raising=False)

    # 3. Mocked CoinGecko live spot response
    class _OkResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> Dict[str, Any]:
            return {"ethereum": {"usd": 3420.75}}

    monkeypatch.setattr(requests, "get", lambda url, timeout=15.0: _OkResp())
    assert resolve_eth_usd_price(cli_price=None) == (3420.75, "coingecko_spot")

    # 4. Network error must raise explicitly (never fabricate a fallback price)
    def _fail_get(url: str, timeout: float = 15.0):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(requests, "get", _fail_get)
    with pytest.raises(RuntimeError, match="--eth-usd-price"):
        resolve_eth_usd_price(cli_price=None)


def test_window_splitting_auto_scales_6_vs_30_records() -> None:
    """Auto-windowing keeps 6 records in 1 window and splits 30 records into 2x15 windows."""
    six = [object()] * 6
    thirty = [object()] * 30

    chunks_6 = _split_into_windows(six, windows=0)  # type: ignore[arg-type]
    assert [len(c) for c in chunks_6] == [6]

    chunks_30 = _split_into_windows(thirty, windows=0)  # type: ignore[arg-type]
    assert [len(c) for c in chunks_30] == [15, 15]


def test_eip1559_fee_bump_monotonic_when_base_fee_drops_and_recovers_mined_tx() -> None:
    """EIP-1559 fee bump stays >= ceil(old * 1.15) when baseFee drops and recovers already-mined tx."""
    import math
    from types import SimpleNamespace
    from web3.exceptions import TimeExhausted, TransactionNotFound

    # Scenario A: baseFee drops from 20 gwei to 10 gwei during the 60s wait ->
    # replacement tx MUST still bump >= ceil(old * 1.15) so mempool never rejects as underpriced.
    built_params: list[Dict[str, Any]] = []
    sent_hashes = [b"\x11" * 32, b"\x22" * 32]
    send_idx = {"i": 0}
    base_fees = [20_000_000_000, 10_000_000_000]
    block_idx = {"i": 0}
    wait_calls = {"n": 0}

    class _FakeFnCall:
        def build_transaction(self, params: Dict[str, Any]) -> Dict[str, Any]:
            built_params.append(dict(params))
            return {
                "to": "0x000000000000000000000000000000000000dEaD",
                "value": 0,
                "data": "0x",
                "gas": params["gas"],
                "maxFeePerGas": params["maxFeePerGas"],
                "maxPriorityFeePerGas": params["maxPriorityFeePerGas"],
                "nonce": params["nonce"],
                "chainId": params["chainId"],
                "type": 2,
            }

    class _FakeEth:
        chain_id = 11155111

        def get_block(self, _tag: str) -> Dict[str, int]:
            idx = min(block_idx["i"], len(base_fees) - 1)
            block_idx["i"] += 1
            return {"baseFeePerGas": base_fees[idx]}

        def send_raw_transaction(self, _raw: bytes) -> bytes:
            h = sent_hashes[send_idx["i"]]
            send_idx["i"] += 1
            return h

        def wait_for_transaction_receipt(self, tx_hash: bytes, timeout: float):
            wait_calls["n"] += 1
            if wait_calls["n"] == 1:
                raise TimeExhausted("timed out at 60s")
            return SimpleNamespace(status=1, transactionHash=tx_hash)

        def get_transaction_receipt(self, _tx_hash: bytes):
            raise TransactionNotFound("still pending")

    fake_client = object.__new__(ComplianceWeb3Client)
    fake_client.operator_address = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
    fake_client._private_key = ANVIL_DEV_KEY_0
    fake_client.pending_bump_after_seconds = 60.0
    fake_client.receipt_timeout_seconds = 120.0
    fake_client.w3 = SimpleNamespace(
        eth=_FakeEth(),
        to_wei=lambda val, unit: int(val * 1_000_000_000),
    )

    rcpt = fake_client._sign_and_send_with_receipt(_FakeFnCall(), nonce=7, gas_limit=120_000)
    assert rcpt.transactionHash == sent_hashes[1]
    assert len(built_params) == 2

    orig_max_fee = built_params[0]["maxFeePerGas"]
    orig_priority = built_params[0]["maxPriorityFeePerGas"]
    bumped_max_fee = built_params[1]["maxFeePerGas"]
    bumped_priority = built_params[1]["maxPriorityFeePerGas"]
    assert bumped_max_fee >= math.ceil(orig_max_fee * FEE_BUMP_MULTIPLIER)
    assert bumped_priority >= math.ceil(orig_priority * FEE_BUMP_MULTIPLIER)
    assert bumped_max_fee >= bumped_priority

    # Scenario B: original tx landed right at the 60s boundary -> return original receipt, no replacement sent
    built_params.clear()
    send_idx["i"] = 0
    block_idx["i"] = 0
    wait_calls["n"] = 0
    fake_client.w3.eth.get_transaction_receipt = lambda tx_hash: SimpleNamespace(
        status=1, transactionHash=tx_hash
    )
    rcpt_recovered = fake_client._sign_and_send_with_receipt(_FakeFnCall(), nonce=8, gas_limit=120_000)
    assert rcpt_recovered.transactionHash == sent_hashes[0]
    assert len(built_params) == 1


def test_connect_web3_client_does_not_fallback_to_env_when_explicit_rpc_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit --rpc-url must never silently fall back to SEPOLIA_FALLBACK_RPC_URL from env."""
    attempted_urls: list[str] = []

    def _fake_init(self, rpc_url=None, **_kwargs):
        attempted_urls.append(str(rpc_url))
        raise ConnectionError(f"cannot connect to {rpc_url}")

    monkeypatch.setenv("SEPOLIA_FALLBACK_RPC_URL", "https://should-not-be-called.example")
    monkeypatch.setattr(ComplianceWeb3Client, "__init__", _fake_init)

    with pytest.raises(ConnectionError, match="127.0.0.1:19999"):
        connect_web3_client(
            rpc_url="http://127.0.0.1:19999",
            private_key=ANVIL_DEV_KEY_0,
        )
    assert attempted_urls == ["http://127.0.0.1:19999"]


def test_to_repo_relative_posix_strips_absolute_workspace_prefix() -> None:
    """Summary JSON paths inside repo are normalized to relative POSIX paths."""
    inside = REPO_ROOT / "results" / "sepolia_benchmark_results.csv"
    assert _to_repo_relative_posix(inside) == "results/sepolia_benchmark_results.csv"

