"""BF-36 On-chain Sepolia Testnet Benchmark (T5-01 Gas & T5-02 Confirmation Latency).

Submits clean 174D screening records from data/bf33_screening_records.json (automatically
skipping is_tampered=True T4-06 records) to the deployed AMLComplianceGatekeeper contract:
  - Step 1: submitAssessment(txIdHash, featureHash, riskScore) -> records gas_used, fee ETH/USD, latency
  - Step 2: requestDemoTransaction(txIdHash):
      * ALLOW / WARN -> verifies DemoTransactionExecuted / DemoTransactionWarned (status=1)
      * BLOCK -> verifies 'AML: transaction blocked' via eth_call AND sends a real on-chain tx
        with fixed gas_limit=60,000 (status=0) so Sepolia Etherscan records a verifiable tx_hash

Supports:
  - Live ETH/USD spot price from CoinGecko API with --eth-usd-price / ETH_USD_PRICE override
    (fails explicitly if unavailable; never fabricates a price)
  - Automatic 2-window splitting (e.g. 15 + 15) when >= 20 records are present, or single window
    for smaller cohorts (e.g. current 6 clean BF-33 records)
  - Outputs results/sepolia_benchmark_results.csv and results/sepolia_benchmark_summary.json
"""

import argparse
import csv
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests
from dotenv import load_dotenv
from web3.exceptions import ContractLogicError as Web3ContractLogicError
from web3.exceptions import Web3RPCError
from web3.logs import DISCARD

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ape_bridge import (  # noqa: E402
    DECISION_ALLOW,
    DECISION_BLOCK,
    DECISION_LABELS,
    DECISION_WARN,
    DEFAULT_BUILD_ARTIFACT_PATH,
    DEFAULT_LOCKED_ABI_PATH,
    AIRiskPrediction,
    ComplianceWeb3Client,
    _bytes32_to_hex,
    _extract_revert_reason,
    _hex_to_bytes32,
    load_screening_records,
)
from scripts.deploy_sepolia import (  # noqa: E402
    DEFAULT_DEPLOYMENT_OUT,
    SEPOLIA_CHAIN_ID,
    SEPOLIA_ETHERSCAN_BASE,
    _extract_effective_gas_price_wei,
    connect_web3_client,
)

COINGECKO_ETH_USD_URL = (
    "https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=usd"
)
BLOCK_REVERT_GAS_LIMIT = 60_000
H5_GAS_LIMIT = 130_000

DEFAULT_INPUT_CANDIDATES = (
    REPO_ROOT / "data" / "screening_records.json",
    REPO_ROOT / "data" / "bf33_screening_records.json",
)
DEFAULT_RESULTS_CSV = REPO_ROOT / "results" / "sepolia_benchmark_results.csv"
DEFAULT_SUMMARY_JSON = REPO_ROOT / "results" / "sepolia_benchmark_summary.json"

CSV_FIELDNAMES = [
    "window_index",
    "operation",
    "tx_id",
    "tx_id_hash",
    "risk_score",
    "decision_label",
    "status",
    "event_name",
    "revert_reason",
    "tx_hash",
    "etherscan_tx_url",
    "block_number",
    "gas_used",
    "effective_gas_price_gwei",
    "fee_eth",
    "fee_usd",
    "eth_usd_rate",
    "eth_usd_source",
    "confirmation_latency_sec",
    "timestamp_utc",
]


def resolve_input_path(explicit_path: Optional[Path] = None) -> Path:
    if explicit_path is not None:
        if not explicit_path.is_file():
            raise FileNotFoundError(f"Screening records input not found: {explicit_path}")
        return explicit_path
    for candidate in DEFAULT_INPUT_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        "No BF-33 screening records JSON found. Checked: "
        + ", ".join(str(p) for p in DEFAULT_INPUT_CANDIDATES)
    )


def resolve_eth_usd_price(
    cli_price: Optional[float] = None,
    timeout_sec: float = 15.0,
) -> Tuple[float, str]:
    """Resolve ETH/USD rate via CLI override, ETH_USD_PRICE env var, or CoinGecko spot API.

    Raises RuntimeError if no override is provided and CoinGecko cannot be reached.
    Never fabricates a placeholder price.
    """
    if cli_price is not None:
        val = float(cli_price)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"--eth-usd-price must be a finite positive number, got {cli_price!r}")
        return val, "cli_override"

    env_val = os.environ.get("ETH_USD_PRICE", "").strip()
    if env_val:
        val = float(env_val)
        if not math.isfinite(val) or val <= 0:
            raise ValueError(f"ETH_USD_PRICE must be a finite positive number, got {env_val!r}")
        return val, "env_override"

    try:
        resp = requests.get(COINGECKO_ETH_USD_URL, timeout=timeout_sec)
        resp.raise_for_status()
        payload = resp.json()
        spot = float(payload["ethereum"]["usd"])
        if not math.isfinite(spot) or spot <= 0:
            raise ValueError(f"Invalid spot price from CoinGecko: {payload!r}")
        return spot, "coingecko_spot"
    except Exception as exc:
        raise RuntimeError(
            f"Failed to fetch live ETH/USD price from CoinGecko ({exc}). "
            "Pass --eth-usd-price <PRICE> or set ETH_USD_PRICE in .env explicitly."
        ) from exc


def _split_into_windows(
    records: Sequence[AIRiskPrediction],
    windows: int = 0,
) -> List[List[AIRiskPrediction]]:
    """Split records into 1 or more windows (auto: 2 windows when >= 20 records, else 1)."""
    items = list(records)
    if not items:
        return []
    if windows < 0:
        raise ValueError(f"windows must be >= 0, got {windows}")
    num_windows = windows if windows > 0 else (2 if len(items) >= 20 else 1)
    num_windows = min(num_windows, len(items))

    base, rem = divmod(len(items), num_windows)
    chunks: List[List[AIRiskPrediction]] = []
    start = 0
    for idx in range(num_windows):
        size = base + (1 if idx < rem else 0)
        chunks.append(items[start : start + size])
        start += size
    return chunks


def _verify_block_revert_via_eth_call(
    client: ComplianceWeb3Client,
    tx_id_b32: bytes,
    max_lag_retries: int = 6,
) -> str:
    assert client.contract is not None
    for attempt in range(max_lag_retries):
        try:
            client.contract.functions.requestDemoTransaction(tx_id_b32).call(
                {"from": client.operator_address}
            )
        except (Web3ContractLogicError, Web3RPCError) as exc:
            reason = _extract_revert_reason(exc)
            if "AML: transaction blocked" in reason:
                return "AML: transaction blocked"
            if "AML: not assessed" in reason and attempt < max_lag_retries - 1:
                # Load-balanced public RPC replica may lag 1 block behind submitAssessment
                time.sleep(2.0)
                continue
            raise AssertionError(
                f"Expected revert 'AML: transaction blocked', got {reason!r}"
            ) from exc
        raise AssertionError("Expected BLOCK requestDemoTransaction eth_call to revert, but it succeeded")
    raise AssertionError("Timed out waiting for RPC replica to observe assessed BLOCK transaction")


def _get_assessment_with_lag_retry(
    client: ComplianceWeb3Client,
    tx_id_hash: str,
    max_lag_retries: int = 6,
) -> Tuple[int, int, str, int, bool]:
    last_state = (0, 0, "", 0, False)
    for attempt in range(max_lag_retries):
        last_state = client.get_assessment(tx_id_hash)
        if last_state[4]:
            return last_state
        if attempt < max_lag_retries - 1:
            time.sleep(2.0)
    return last_state


def _percentile(sorted_vals: Sequence[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    low = math.floor(k)
    high = math.ceil(k)
    if low == high:
        return float(sorted_vals[int(k)])
    return float(sorted_vals[low] + (sorted_vals[high] - sorted_vals[low]) * (k - low))


def _numeric_stats(values: Sequence[float], digits: int = 4) -> Dict[str, float]:
    if not values:
        return {"count": 0, "mean": 0.0, "std": 0.0, "median": 0.0, "p95": 0.0, "min": 0.0, "max": 0.0}
    ordered = sorted(float(v) for v in values)
    mean_val = statistics.fmean(ordered)
    std_val = statistics.stdev(ordered) if len(ordered) > 1 else 0.0
    median_val = statistics.median(ordered)
    p95_val = _percentile(ordered, 95.0)
    return {
        "count": len(ordered),
        "mean": round(mean_val, digits),
        "std": round(std_val, digits),
        "median": round(median_val, digits),
        "p95": round(p95_val, digits),
        "min": round(ordered[0], digits),
        "max": round(ordered[-1], digits),
    }


def _etherscan_tx_url(chain_id: int, tx_hash: str) -> str:
    if chain_id == SEPOLIA_CHAIN_ID and tx_hash:
        return f"{SEPOLIA_ETHERSCAN_BASE}/tx/{tx_hash}"
    return ""


def _etherscan_address_url(chain_id: int, address: str) -> str:
    if chain_id == SEPOLIA_CHAIN_ID and address:
        return f"{SEPOLIA_ETHERSCAN_BASE}/address/{address}"
    return ""


def _to_repo_relative_posix(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT.resolve())).replace("\\", "/")
    except ValueError:
        return str(path).replace("\\", "/")


def run_sepolia_benchmark(
    input_path: Optional[Path] = None,
    deployment_path: Optional[Path] = DEFAULT_DEPLOYMENT_OUT,
    contract_address: Optional[str] = None,
    out_csv: Path = DEFAULT_RESULTS_CSV,
    summary_json: Optional[Path] = DEFAULT_SUMMARY_JSON,
    rpc_url: Optional[str] = None,
    fallback_rpc_url: Optional[str] = None,
    private_key: Optional[str] = None,
    eth_usd_price: Optional[float] = None,
    windows: int = 0,
    window_pause_sec: Optional[float] = None,
    allow_local_chain: bool = False,
    artifact_path: Path = DEFAULT_BUILD_ARTIFACT_PATH,
    abi_path: Path = DEFAULT_LOCKED_ABI_PATH,
    env_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute BF-36 T5-01 & T5-02 benchmark against deployed AMLComplianceGatekeeper."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    resolved_input = resolve_input_path(input_path)
    all_records = load_screening_records(resolved_input, include_tampered=True)
    clean_records = [r for r in all_records if not r.is_tampered]
    tampered_skipped = len(all_records) - len(clean_records)
    if not clean_records:
        raise ValueError(f"No clean (non-tampered) screening records found in {resolved_input}")

    deployment_meta: Optional[Dict[str, Any]] = None
    if deployment_path is not None and Path(deployment_path).is_file():
        deployment_meta = json.loads(Path(deployment_path).read_text(encoding="utf-8"))

    resolved_contract_addr = (
        contract_address
        or (deployment_meta.get("contract_address") if deployment_meta else "")
        or os.environ.get("CONTRACT_ADDRESS", "")
    ).strip()
    if not resolved_contract_addr:
        raise ValueError(
            "Contract address not found. Run scripts/deploy_sepolia.py first or pass --contract-address."
        )

    eth_usd_rate, eth_usd_source = resolve_eth_usd_price(cli_price=eth_usd_price)

    client = connect_web3_client(
        rpc_url=rpc_url,
        fallback_rpc_url=fallback_rpc_url,
        private_key=private_key,
        contract_address=resolved_contract_addr,
        artifact_path=artifact_path,
        abi_path=abi_path,
        env_file=env_file,
    )
    assert client.contract is not None

    chain_id = int(client.w3.eth.chain_id)
    if chain_id != SEPOLIA_CHAIN_ID and not allow_local_chain:
        raise ValueError(
            f"Refusing to run Sepolia benchmark on chain_id={chain_id} "
            f"(expected Sepolia {SEPOLIA_CHAIN_ID}). Pass --allow-local-chain for Anvil dry-runs."
        )

    is_sepolia = chain_id == SEPOLIA_CHAIN_ID
    network_name = "sepolia" if is_sepolia else f"local-{chain_id}"
    pause_sec = (
        float(window_pause_sec)
        if window_pause_sec is not None
        else (30.0 if is_sepolia else 0.0)
    )

    chunks = _split_into_windows(clean_records, windows=windows)
    rows: List[Dict[str, Any]] = []

    out_csv = Path(out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    # Only include deploy row if deployment_meta matches both active chain_id and contract_address
    deploy_gas: Optional[int] = None
    deploy_fee_eth: Optional[float] = None
    deploy_fee_usd: Optional[float] = None
    deploy_latency_sec: Optional[float] = None
    deploy_meta_matches = bool(
        deployment_meta
        and deployment_meta.get("deploy_tx_hash")
        and int(deployment_meta.get("chain_id", -1)) == chain_id
        and str(deployment_meta.get("contract_address", "")).lower()
        == str(client.contract.address).lower()
    )

    print(
        f"[INFO] Running BF-36 benchmark on {network_name} (chain_id={chain_id}) | "
        f"input={_to_repo_relative_posix(resolved_input)} | "
        f"contract={client.contract.address} | clean_records={len(clean_records)} "
        f"(skipped tampered={tampered_skipped}) | windows={len(chunks)} | "
        f"ETH/USD={eth_usd_rate:.2f} ({eth_usd_source})"
    )

    attempted_txs = 0
    mined_txs = 0
    expected_outcome_txs = 0

    with out_csv.open("w", encoding="utf-8", newline="") as csv_fh:
        writer = csv.DictWriter(csv_fh, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        csv_fh.flush()

        def _append_row(row: Dict[str, Any]) -> None:
            rows.append(row)
            writer.writerow(row)
            csv_fh.flush()

        if deploy_meta_matches and deployment_meta is not None:
            deploy_gas = int(deployment_meta["deploy_gas"])
            deploy_fee_eth = float(deployment_meta["deploy_fee_eth"])
            deploy_fee_usd = round(deploy_fee_eth * eth_usd_rate, 6)
            deploy_latency_sec = float(deployment_meta.get("deploy_latency_sec", 0.0))
            deploy_tx_hash = str(deployment_meta["deploy_tx_hash"])
            _append_row(
                {
                    "window_index": 0,
                    "operation": "deploy",
                    "tx_id": "",
                    "tx_id_hash": "",
                    "risk_score": "",
                    "decision_label": "",
                    "status": 1,
                    "event_name": "OperatorUpdated+ThresholdsUpdated",
                    "revert_reason": "",
                    "tx_hash": deploy_tx_hash,
                    "etherscan_tx_url": _etherscan_tx_url(chain_id, deploy_tx_hash),
                    "block_number": int(deployment_meta["deploy_block_number"]),
                    "gas_used": deploy_gas,
                    "effective_gas_price_gwei": round(
                        float(deployment_meta.get("effective_gas_price_gwei", 0.0)), 6
                    ),
                    "fee_eth": round(deploy_fee_eth, 12),
                    "fee_usd": deploy_fee_usd,
                    "eth_usd_rate": round(eth_usd_rate, 4),
                    "eth_usd_source": eth_usd_source,
                    "confirmation_latency_sec": round(deploy_latency_sec, 4),
                    "timestamp_utc": str(
                        deployment_meta.get("deployed_at_utc", datetime.now(timezone.utc).isoformat())
                    ),
                }
            )

        for win_idx, batch in enumerate(chunks, start=1):
            if win_idx > 1 and pause_sec > 0:
                print(
                    f"[INFO] Window pause: sleeping {pause_sec:.1f}s before window {win_idx}/{len(chunks)}..."
                )
                time.sleep(pause_sec)

            for pred in batch:
                tx_id_b32 = _hex_to_bytes32(pred.tx_id_hash)

                # 1. submitAssessment(txIdHash, featureHash, riskScore)
                attempted_txs += 1
                t0 = time.perf_counter()
                try:
                    sub_rcpt = client.submit_assessment(
                        pred.tx_id_hash,
                        pred.feature_hash,
                        pred.risk_score,
                    )
                    sub_latency = time.perf_counter() - t0
                    mined_txs += 1

                    sub_events = client.contract.events.AssessmentRecorded().process_receipt(
                        sub_rcpt, errors=DISCARD
                    )
                    if len(sub_events) != 1:
                        raise AssertionError(
                            f"Expected 1 AssessmentRecorded event for tx_id={pred.tx_id}, got {len(sub_events)}"
                        )

                    onchain_score, onchain_dec, onchain_fhash, _, exists = _get_assessment_with_lag_retry(
                        client, pred.tx_id_hash
                    )
                    if not exists or onchain_score != pred.risk_score or onchain_fhash != pred.feature_hash:
                        raise AssertionError(
                            f"On-chain state verification failed for tx_id={pred.tx_id}: "
                            f"exists={exists}, score={onchain_score}, fhash={onchain_fhash}"
                        )
                    dec_label = DECISION_LABELS[onchain_dec]
                    if int(sub_rcpt.status) == 1:
                        expected_outcome_txs += 1

                    sub_gas = int(sub_rcpt.gasUsed)
                    sub_gas_price_wei = _extract_effective_gas_price_wei(client, sub_rcpt)
                    sub_gas_price_gwei = sub_gas_price_wei / 1e9
                    sub_fee_eth = (sub_gas * sub_gas_price_wei) / 1e18
                    sub_fee_usd = sub_fee_eth * eth_usd_rate
                    sub_tx_hash = _bytes32_to_hex(bytes(sub_rcpt.transactionHash))

                    _append_row(
                        {
                            "window_index": win_idx,
                            "operation": "submitAssessment",
                            "tx_id": pred.tx_id,
                            "tx_id_hash": pred.tx_id_hash,
                            "risk_score": pred.risk_score,
                            "decision_label": dec_label,
                            "status": int(sub_rcpt.status),
                            "event_name": "AssessmentRecorded",
                            "revert_reason": "",
                            "tx_hash": sub_tx_hash,
                            "etherscan_tx_url": _etherscan_tx_url(chain_id, sub_tx_hash),
                            "block_number": int(sub_rcpt.blockNumber),
                            "gas_used": sub_gas,
                            "effective_gas_price_gwei": round(sub_gas_price_gwei, 6),
                            "fee_eth": round(sub_fee_eth, 12),
                            "fee_usd": round(sub_fee_usd, 6),
                            "eth_usd_rate": round(eth_usd_rate, 4),
                            "eth_usd_source": eth_usd_source,
                            "confirmation_latency_sec": round(sub_latency, 4),
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    print(
                        f"  [W{win_idx}] submitAssessment tx_id={pred.tx_id} score={pred.risk_score} "
                        f"({dec_label}) gas={sub_gas} latency={sub_latency:.2f}s tx={sub_tx_hash[:12]}..."
                    )
                except Exception as exc:
                    sub_latency = time.perf_counter() - t0
                    err_msg = f"ERROR: {_extract_revert_reason(exc)}"
                    _append_row(
                        {
                            "window_index": win_idx,
                            "operation": "submitAssessment",
                            "tx_id": pred.tx_id,
                            "tx_id_hash": pred.tx_id_hash,
                            "risk_score": pred.risk_score,
                            "decision_label": "",
                            "status": -1,
                            "event_name": "",
                            "revert_reason": err_msg,
                            "tx_hash": "",
                            "etherscan_tx_url": "",
                            "block_number": "",
                            "gas_used": 0,
                            "effective_gas_price_gwei": 0.0,
                            "fee_eth": 0.0,
                            "fee_usd": 0.0,
                            "eth_usd_rate": round(eth_usd_rate, 4),
                            "eth_usd_source": eth_usd_source,
                            "confirmation_latency_sec": round(sub_latency, 4),
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    print(f"  [W{win_idx}] submitAssessment FAILED tx_id={pred.tx_id}: {err_msg}")
                    continue

                # 2. requestDemoTransaction(txIdHash)
                attempted_txs += 1
                t0 = time.perf_counter()
                try:
                    if onchain_dec in (DECISION_ALLOW, DECISION_WARN):
                        # Guard against lagging load-balanced RPC replicas seeing 'AML: not assessed'
                        demo_rcpt = None
                        for lag_attempt in range(6):
                            try:
                                demo_rcpt = client.request_demo_transaction(pred.tx_id_hash)
                                break
                            except Web3ContractLogicError as exc:
                                if "AML: not assessed" in str(exc) and lag_attempt < 5:
                                    time.sleep(2.0)
                                    continue
                                raise
                        assert demo_rcpt is not None
                        demo_latency = time.perf_counter() - t0
                        mined_txs += 1

                        if onchain_dec == DECISION_ALLOW:
                            evts = client.contract.events.DemoTransactionExecuted().process_receipt(
                                demo_rcpt, errors=DISCARD
                            )
                            if len(evts) != 1:
                                raise AssertionError(
                                    f"Expected DemoTransactionExecuted event for ALLOW tx_id={pred.tx_id}"
                                )
                            demo_event_name = "DemoTransactionExecuted"
                        else:
                            evts = client.contract.events.DemoTransactionWarned().process_receipt(
                                demo_rcpt, errors=DISCARD
                            )
                            if len(evts) != 1:
                                raise AssertionError(
                                    f"Expected DemoTransactionWarned event for WARN tx_id={pred.tx_id}"
                                )
                            demo_event_name = "DemoTransactionWarned"

                        demo_revert_reason = ""
                        if int(demo_rcpt.status) == 1:
                            expected_outcome_txs += 1
                    else:
                        # BLOCK tier: confirm canonical revert via eth_call AND send real tx (gas=60,000, status=0)
                        demo_revert_reason = _verify_block_revert_via_eth_call(client, tx_id_b32)
                        demo_event_name = ""
                        block_fn = client.contract.functions.requestDemoTransaction(tx_id_b32)
                        t0 = time.perf_counter()
                        demo_rcpt = client.send_explicit_gas_tx(
                            block_fn,
                            gas_limit=BLOCK_REVERT_GAS_LIMIT,
                        )
                        demo_latency = time.perf_counter() - t0
                        mined_txs += 1

                        if int(demo_rcpt.status) != 0:
                            raise AssertionError(
                                f"Expected on-chain revert (status=0) for BLOCK tx_id={pred.tx_id}, "
                                f"got status={demo_rcpt.status}"
                            )
                        expected_outcome_txs += 1

                    demo_gas = int(demo_rcpt.gasUsed)
                    demo_gas_price_wei = _extract_effective_gas_price_wei(client, demo_rcpt)
                    demo_gas_price_gwei = demo_gas_price_wei / 1e9
                    demo_fee_eth = (demo_gas * demo_gas_price_wei) / 1e18
                    demo_fee_usd = demo_fee_eth * eth_usd_rate
                    demo_tx_hash = _bytes32_to_hex(bytes(demo_rcpt.transactionHash))

                    _append_row(
                        {
                            "window_index": win_idx,
                            "operation": "requestDemoTransaction",
                            "tx_id": pred.tx_id,
                            "tx_id_hash": pred.tx_id_hash,
                            "risk_score": pred.risk_score,
                            "decision_label": dec_label,
                            "status": int(demo_rcpt.status),
                            "event_name": demo_event_name,
                            "revert_reason": demo_revert_reason,
                            "tx_hash": demo_tx_hash,
                            "etherscan_tx_url": _etherscan_tx_url(chain_id, demo_tx_hash),
                            "block_number": int(demo_rcpt.blockNumber),
                            "gas_used": demo_gas,
                            "effective_gas_price_gwei": round(demo_gas_price_gwei, 6),
                            "fee_eth": round(demo_fee_eth, 12),
                            "fee_usd": round(demo_fee_usd, 6),
                            "eth_usd_rate": round(eth_usd_rate, 4),
                            "eth_usd_source": eth_usd_source,
                            "confirmation_latency_sec": round(demo_latency, 4),
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    print(
                        f"  [W{win_idx}] requestDemoTransaction tx_id={pred.tx_id} ({dec_label}) "
                        f"status={int(demo_rcpt.status)} gas={demo_gas} latency={demo_latency:.2f}s "
                        f"tx={demo_tx_hash[:12]}..."
                    )
                except Exception as exc:
                    demo_latency = time.perf_counter() - t0
                    err_msg = f"ERROR: {_extract_revert_reason(exc)}"
                    _append_row(
                        {
                            "window_index": win_idx,
                            "operation": "requestDemoTransaction",
                            "tx_id": pred.tx_id,
                            "tx_id_hash": pred.tx_id_hash,
                            "risk_score": pred.risk_score,
                            "decision_label": dec_label,
                            "status": -1,
                            "event_name": "",
                            "revert_reason": err_msg,
                            "tx_hash": "",
                            "etherscan_tx_url": "",
                            "block_number": "",
                            "gas_used": 0,
                            "effective_gas_price_gwei": 0.0,
                            "fee_eth": 0.0,
                            "fee_usd": 0.0,
                            "eth_usd_rate": round(eth_usd_rate, 4),
                            "eth_usd_source": eth_usd_source,
                            "confirmation_latency_sec": round(demo_latency, 4),
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    print(f"  [W{win_idx}] requestDemoTransaction FAILED tx_id={pred.tx_id}: {err_msg}")

    submit_rows = [r for r in rows if r["operation"] == "submitAssessment" and int(r["status"]) >= 0]
    demo_rows = [r for r in rows if r["operation"] == "requestDemoTransaction" and int(r["status"]) >= 0]
    benchmark_tx_rows = [r for r in rows if r["operation"] != "deploy" and int(r["status"]) >= 0]

    record_gas_stats = _numeric_stats([int(r["gas_used"]) for r in submit_rows], digits=2)
    record_gas_stats["h5_limit"] = H5_GAS_LIMIT
    record_gas_stats["h5_pass"] = bool(submit_rows) and record_gas_stats["mean"] <= H5_GAS_LIMIT

    demo_gas_by_tier = {
        "ALLOW": _numeric_stats(
            [int(r["gas_used"]) for r in demo_rows if r["decision_label"] == "ALLOW"], digits=2
        ),
        "WARN": _numeric_stats(
            [int(r["gas_used"]) for r in demo_rows if r["decision_label"] == "WARN"], digits=2
        ),
        "BLOCK_revert": _numeric_stats(
            [int(r["gas_used"]) for r in demo_rows if r["decision_label"] == "BLOCK"], digits=2
        ),
        "overall": _numeric_stats([int(r["gas_used"]) for r in demo_rows], digits=2),
    }

    latency_all = _numeric_stats(
        [float(r["confirmation_latency_sec"]) for r in benchmark_tx_rows], digits=4
    )
    latency_submit = _numeric_stats(
        [float(r["confirmation_latency_sec"]) for r in submit_rows], digits=4
    )
    latency_demo = _numeric_stats(
        [float(r["confirmation_latency_sec"]) for r in demo_rows], digits=4
    )

    total_gas_used = sum(int(r["gas_used"]) for r in rows)
    total_fee_eth = sum(float(r["fee_eth"]) for r in rows)
    total_fee_usd = sum(float(r["fee_usd"]) for r in rows)
    inclusion_rate_pct = round((mined_txs / attempted_txs) * 100.0, 2) if attempted_txs else 0.0
    expected_outcome_rate_pct = (
        round((expected_outcome_txs / attempted_txs) * 100.0, 2) if attempted_txs else 0.0
    )

    rel_input = _to_repo_relative_posix(resolved_input)
    rel_out_csv = _to_repo_relative_posix(out_csv)

    summary: Dict[str, Any] = {
        "network": network_name,
        "chain_id": chain_id,
        "contract_address": str(client.contract.address),
        "etherscan_address_url": _etherscan_address_url(chain_id, str(client.contract.address)),
        "operator_address": client.operator_address,
        "input_file": rel_input,
        "clean_records_count": len(clean_records),
        "tampered_records_skipped": tampered_skipped,
        "windows_used": len(chunks),
        "eth_usd_rate": round(eth_usd_rate, 4),
        "eth_usd_source": eth_usd_source,
        "deploy_gas": deploy_gas,
        "deploy_fee_eth": round(deploy_fee_eth, 12) if deploy_fee_eth is not None else None,
        "deploy_fee_usd": deploy_fee_usd,
        "deploy_latency_sec": round(deploy_latency_sec, 4) if deploy_latency_sec is not None else None,
        "record_gas": record_gas_stats,
        "demo_gas": demo_gas_by_tier,
        "confirmation_latency_sec": {
            "overall": latency_all,
            "submitAssessment": latency_submit,
            "requestDemoTransaction": latency_demo,
        },
        "attempted_benchmark_txs": attempted_txs,
        "mined_benchmark_txs": mined_txs,
        "inclusion_rate_pct": inclusion_rate_pct,
        "expected_outcome_rate_pct": expected_outcome_rate_pct,
        "total_rows_in_csv": len(rows),
        "total_gas_used": total_gas_used,
        "total_fee_eth": round(total_fee_eth, 12),
        "total_fee_usd": round(total_fee_usd, 6),
        "results_csv": rel_out_csv,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }

    if summary_json is not None:
        summary_path = Path(summary_json)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print(f"[OK] Saved benchmark summary JSON -> {summary_path}")

    print(f"[OK] Saved benchmark CSV ({len(rows)} rows) -> {out_csv}")
    print(
        f"[SUMMARY] deploy_gas={deploy_gas} | record_gas mean={record_gas_stats['mean']:.2f} "
        f"(std={record_gas_stats['std']:.2f}, H5={'PASS' if record_gas_stats['h5_pass'] else 'FAIL'}) | "
        f"latency mean={latency_all['mean']:.3f}s (p95={latency_all['p95']:.3f}s) | "
        f"inclusion={inclusion_rate_pct:.1f}% | total_fee={total_fee_eth:.9f} ETH (${total_fee_usd:.4f})"
    )
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BF-36 T5-01 & T5-02: Benchmark AMLComplianceGatekeeper.vy on Ethereum Sepolia."
    )
    parser.add_argument(
        "--input",
        default=None,
        help="Path to BF-33 screening records JSON (default: data/bf33_screening_records.json)",
    )
    parser.add_argument(
        "--deployment",
        default=str(DEFAULT_DEPLOYMENT_OUT),
        help="Path to deployment JSON (default: deployments/sepolia.json)",
    )
    parser.add_argument("--contract-address", default=None, help="Override deployed contract address")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_RESULTS_CSV),
        help="Output CSV path (default: results/sepolia_benchmark_results.csv)",
    )
    parser.add_argument(
        "--summary-out",
        default=str(DEFAULT_SUMMARY_JSON),
        help="Output summary JSON path (default: results/sepolia_benchmark_summary.json)",
    )
    parser.add_argument("--rpc-url", default=None, help="Override SEPOLIA_RPC_URL")
    parser.add_argument("--fallback-rpc-url", default=None, help="Override SEPOLIA_FALLBACK_RPC_URL")
    parser.add_argument(
        "--eth-usd-price",
        type=float,
        default=None,
        help="Explicit ETH/USD spot price override (otherwise fetched live from CoinGecko)",
    )
    parser.add_argument(
        "--windows",
        type=int,
        default=0,
        help="Number of benchmark windows (0=auto: 1 if <20 records, 2 if >=20 records)",
    )
    parser.add_argument(
        "--window-pause-sec",
        type=float,
        default=None,
        help="Pause in seconds between windows (default: 30s on Sepolia, 0s on local chain)",
    )
    parser.add_argument("--env-file", default=None, help="Optional path to .env file")
    parser.add_argument(
        "--allow-local-chain",
        action="store_true",
        help="Allow running against a non-Sepolia chain (e.g., Anvil dry-run)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    run_sepolia_benchmark(
        input_path=Path(args.input) if args.input else None,
        deployment_path=Path(args.deployment) if args.deployment else None,
        contract_address=args.contract_address,
        out_csv=Path(args.out),
        summary_json=Path(args.summary_out) if args.summary_out else None,
        rpc_url=args.rpc_url,
        fallback_rpc_url=args.fallback_rpc_url,
        eth_usd_price=args.eth_usd_price,
        windows=args.windows,
        window_pause_sec=args.window_pause_sec,
        allow_local_chain=bool(args.allow_local_chain),
        env_file=Path(args.env_file) if args.env_file else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
