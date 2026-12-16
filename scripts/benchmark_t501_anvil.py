"""BF-36 T5-01 Anvil gas profiling benchmark for AMLComplianceGatekeeper.vy.

Launches an isolated local Foundry Anvil instance on an ephemeral port, deploys
AMLComplianceGatekeeper(T_warn, T_block) using thresholds from data/calibration_config.json,
and profiles all 6 operational paths (10 calls each = 60 calls + 1 deploy):
  1. submitAssessment (10 cold storage writes -> asserts H5 mean <= 130,000 gas)
  2. requestDemoTransaction_ALLOW (10 calls)
  3. requestDemoTransaction_WARN (10 calls)
  4. requestDemoTransaction_BLOCK (10 explicit-gas on-chain revert calls, status=0)
  5. setThresholds (10 owner calls)
  6. setOperator (10 owner calls on distinct addresses)

Outputs a per-transaction CSV to results/anvil_t501_gas_profile.csv (default).
"""

import argparse
import csv
import hashlib
import shutil
import socket
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from eth_account import Account
from eth_utils import keccak, to_checksum_address
from web3.exceptions import ContractLogicError as Web3ContractLogicError
from web3.exceptions import Web3RPCError
from web3.logs import DISCARD

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ape_bridge import (  # noqa: E402
    DECISION_LABELS,
    DEFAULT_BUILD_ARTIFACT_PATH,
    DEFAULT_CALIBRATION_CONFIG_PATH,
    ComplianceWeb3Client,
    _bytes32_to_hex,
    _extract_revert_reason,
    load_calibration_thresholds,
)

DEFAULT_OUTPUT_CSV = REPO_ROOT / "results" / "anvil_t501_gas_profile.csv"
ANVIL_DEV_KEY_0 = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
H5_GAS_LIMIT = 130_000
BLOCK_REVERT_GAS_LIMIT = 60_000
DEFAULT_CALLS_PER_GROUP = 10

CSV_FIELDNAMES = [
    "operation_group",
    "call_index",
    "tx_id",
    "risk_score",
    "decision_expected",
    "status",
    "gas_used",
    "tx_hash",
    "block_number",
    "revert_reason",
]


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout_sec: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex((host, port)) == 0:
                return
        time.sleep(0.1)
    raise TimeoutError(f"Timed out waiting for Anvil RPC at {host}:{port}")


def _resolve_anvil_binary() -> str:
    found = shutil.which("anvil")
    if found:
        return found
    venv_anvil = REPO_ROOT / ".venv" / "Scripts" / "anvil.exe"
    if venv_anvil.is_file():
        return str(venv_anvil)
    return "anvil"


@contextmanager
def launch_ephemeral_anvil() -> Iterator[str]:
    """Start an isolated local Foundry Anvil node and tear it down cleanly."""
    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [_resolve_anvil_binary(), "--host", "127.0.0.1", "--port", str(port), "--silent"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        _wait_for_port("127.0.0.1", port, timeout_sec=15.0)
        yield rpc_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


def _deterministic_tx_id_hash(tx_id: str) -> bytes:
    return bytes(keccak(text=tx_id))


def _deterministic_feature_hash(label: str) -> bytes:
    return hashlib.sha256(label.encode("utf-8")).digest()


def _deterministic_operator_address(index: int) -> str:
    priv_key = hashlib.sha256(f"bf36-t501-operator-{index}".encode("utf-8")).digest()
    return to_checksum_address(Account.from_key(priv_key).address)


def _verify_block_revert_via_eth_call(client: ComplianceWeb3Client, tx_id_b32: bytes) -> str:
    """Confirm requestDemoTransaction reverts with canonical 'AML: transaction blocked'."""
    assert client.contract is not None
    try:
        client.contract.functions.requestDemoTransaction(tx_id_b32).call(
            {"from": client.operator_address}
        )
    except (Web3ContractLogicError, Web3RPCError) as exc:
        reason = _extract_revert_reason(exc)
        if "AML: transaction blocked" not in reason:
            raise AssertionError(
                f"Expected revert 'AML: transaction blocked', got {reason!r}"
            ) from exc
        return "AML: transaction blocked"
    raise AssertionError("Expected BLOCK requestDemoTransaction eth_call to revert, but it succeeded")


def _compute_group_stats(values: Sequence[int]) -> Dict[str, float]:
    if not values:
        return {"count": 0, "mean": 0.0, "std": 0.0, "min": 0.0, "max": 0.0}
    mean_val = statistics.fmean(values)
    std_val = statistics.stdev(values) if len(values) > 1 else 0.0
    return {
        "count": len(values),
        "mean": round(mean_val, 2),
        "std": round(std_val, 2),
        "min": float(min(values)),
        "max": float(max(values)),
    }


def _classify_score(score: int, t_warn: int, t_block: int) -> str:
    if score < t_warn:
        return DECISION_LABELS[0]
    if score < t_block:
        return DECISION_LABELS[1]
    return DECISION_LABELS[2]


def run_t501_anvil_benchmark(
    output_csv: Path = DEFAULT_OUTPUT_CSV,
    calls_per_group: int = DEFAULT_CALLS_PER_GROUP,
    config_path: Path = DEFAULT_CALIBRATION_CONFIG_PATH,
    artifact_path: Path = DEFAULT_BUILD_ARTIFACT_PATH,
    rpc_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Run T5-01 gas profiling across deploy + 6 operational groups on Anvil."""
    if calls_per_group < 3:
        raise ValueError("calls_per_group must be >= 3 to cover ALLOW, WARN, and BLOCK tiers")

    t_warn, t_block = load_calibration_thresholds(config_path)

    @contextmanager
    def _rpc_context() -> Iterator[str]:
        if rpc_url:
            yield rpc_url
        else:
            with launch_ephemeral_anvil() as local_url:
                yield local_url

    rows: List[Dict[str, Any]] = []

    with _rpc_context() as active_rpc:
        client = ComplianceWeb3Client(
            rpc_url=active_rpc,
            private_key=ANVIL_DEV_KEY_0,
            artifact_path=artifact_path,
        )

        # 0. Deploy AMLComplianceGatekeeper(T_warn, T_block)
        contract, deploy_rcpt, deploy_latency = client.deploy_contract_with_receipt(
            t_warn=t_warn,
            t_block=t_block,
        )
        rows.append(
            {
                "operation_group": "deploy",
                "call_index": 1,
                "tx_id": "",
                "risk_score": "",
                "decision_expected": "",
                "status": int(deploy_rcpt.status),
                "gas_used": int(deploy_rcpt.gasUsed),
                "tx_hash": _bytes32_to_hex(bytes(deploy_rcpt.transactionHash)),
                "block_number": int(deploy_rcpt.blockNumber),
                "revert_reason": "",
            }
        )

        # 1. submitAssessment x N cold storage writes (cycling ALLOW / WARN / BLOCK)
        tier_scores = [14, 52, 85]
        allow_tx_id = ""
        allow_tx_b32 = b""
        warn_tx_id = ""
        warn_tx_b32 = b""
        block_tx_id = ""
        block_tx_b32 = b""

        for idx in range(1, calls_per_group + 1):
            score = tier_scores[(idx - 1) % 3]
            decision_label = _classify_score(score, t_warn, t_block)
            tx_id = f"anvil_t501_submit_{idx:02d}"
            tx_b32 = _deterministic_tx_id_hash(tx_id)
            feat_b32 = _deterministic_feature_hash(f"bf36_t501_174d_vec_{idx:02d}")

            rcpt = client.submit_assessment(tx_b32, feat_b32, score)
            events = contract.events.AssessmentRecorded().process_receipt(rcpt, errors=DISCARD)
            if len(events) != 1:
                raise AssertionError(f"Expected 1 AssessmentRecorded event for {tx_id}, got {len(events)}")

            if idx == 1:
                allow_tx_id, allow_tx_b32 = tx_id, tx_b32
            elif idx == 2:
                warn_tx_id, warn_tx_b32 = tx_id, tx_b32
            elif idx == 3:
                block_tx_id, block_tx_b32 = tx_id, tx_b32

            rows.append(
                {
                    "operation_group": "submitAssessment",
                    "call_index": idx,
                    "tx_id": tx_id,
                    "risk_score": score,
                    "decision_expected": decision_label,
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": "",
                }
            )

        # 2. requestDemoTransaction_ALLOW x N
        for idx in range(1, calls_per_group + 1):
            rcpt = client.request_demo_transaction(allow_tx_b32)
            events = contract.events.DemoTransactionExecuted().process_receipt(rcpt, errors=DISCARD)
            if len(events) != 1:
                raise AssertionError("Expected 1 DemoTransactionExecuted event on ALLOW call")
            rows.append(
                {
                    "operation_group": "requestDemoTransaction_ALLOW",
                    "call_index": idx,
                    "tx_id": allow_tx_id,
                    "risk_score": 14,
                    "decision_expected": "ALLOW",
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": "",
                }
            )

        # 3. requestDemoTransaction_WARN x N
        for idx in range(1, calls_per_group + 1):
            rcpt = client.request_demo_transaction(warn_tx_b32)
            events = contract.events.DemoTransactionWarned().process_receipt(rcpt, errors=DISCARD)
            if len(events) != 1:
                raise AssertionError("Expected 1 DemoTransactionWarned event on WARN call")
            rows.append(
                {
                    "operation_group": "requestDemoTransaction_WARN",
                    "call_index": idx,
                    "tx_id": warn_tx_id,
                    "risk_score": 52,
                    "decision_expected": "WARN",
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": "",
                }
            )

        # 4. requestDemoTransaction_BLOCK x N (verified eth_call + explicit-gas on-chain revert)
        revert_reason = _verify_block_revert_via_eth_call(client, block_tx_b32)
        block_fn = contract.functions.requestDemoTransaction(block_tx_b32)
        for idx in range(1, calls_per_group + 1):
            rcpt = client.send_explicit_gas_tx(block_fn, gas_limit=BLOCK_REVERT_GAS_LIMIT)
            if int(rcpt.status) != 0:
                raise AssertionError(
                    f"Expected BLOCK requestDemoTransaction to revert on-chain (status=0), got {rcpt.status}"
                )
            rows.append(
                {
                    "operation_group": "requestDemoTransaction_BLOCK",
                    "call_index": idx,
                    "tx_id": block_tx_id,
                    "risk_score": 85,
                    "decision_expected": "BLOCK",
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": revert_reason,
                }
            )

        # 5. setThresholds x N (alternating valid pairs, ending back on (t_warn, t_block))
        alt_warn = max(1, t_warn - 5)
        alt_block = min(100, t_block + 5)
        for idx in range(1, calls_per_group + 1):
            pair_warn, pair_block = (alt_warn, alt_block) if idx % 2 == 1 else (t_warn, t_block)
            fn_call = contract.functions.setThresholds(pair_warn, pair_block)
            rcpt = client._send_contract_tx(fn_call)
            events = contract.events.ThresholdsUpdated().process_receipt(rcpt, errors=DISCARD)
            if len(events) != 1:
                raise AssertionError("Expected 1 ThresholdsUpdated event")
            rows.append(
                {
                    "operation_group": "setThresholds",
                    "call_index": idx,
                    "tx_id": f"thresholds_{pair_warn}_{pair_block}",
                    "risk_score": "",
                    "decision_expected": "",
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": "",
                }
            )

        # 6. setOperator x N (distinct cold operator addresses)
        for idx in range(1, calls_per_group + 1):
            op_addr = _deterministic_operator_address(idx)
            fn_call = contract.functions.setOperator(op_addr, True)
            rcpt = client._send_contract_tx(fn_call)
            events = contract.events.OperatorUpdated().process_receipt(rcpt, errors=DISCARD)
            if len(events) != 1:
                raise AssertionError("Expected 1 OperatorUpdated event")
            rows.append(
                {
                    "operation_group": "setOperator",
                    "call_index": idx,
                    "tx_id": op_addr,
                    "risk_score": "",
                    "decision_expected": "",
                    "status": int(rcpt.status),
                    "gas_used": int(rcpt.gasUsed),
                    "tx_hash": _bytes32_to_hex(bytes(rcpt.transactionHash)),
                    "block_number": int(rcpt.blockNumber),
                    "revert_reason": "",
                }
            )

    output_csv = Path(output_csv)
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)

    groups_order = [
        "deploy",
        "submitAssessment",
        "requestDemoTransaction_ALLOW",
        "requestDemoTransaction_WARN",
        "requestDemoTransaction_BLOCK",
        "setThresholds",
        "setOperator",
    ]
    stats_by_group: Dict[str, Dict[str, float]] = {}
    for group in groups_order:
        gas_vals = [int(r["gas_used"]) for r in rows if r["operation_group"] == group]
        stats_by_group[group] = _compute_group_stats(gas_vals)

    submit_mean = stats_by_group["submitAssessment"]["mean"]
    h5_pass = submit_mean <= H5_GAS_LIMIT
    if not h5_pass:
        raise AssertionError(
            f"H5 gas limit exceeded on Anvil T5-01: mean(submitAssessment)={submit_mean} > {H5_GAS_LIMIT}"
        )

    return {
        "output_csv": str(output_csv),
        "t_warn": t_warn,
        "t_block": t_block,
        "calls_per_group": calls_per_group,
        "total_rows": len(rows),
        "deploy_latency_sec": round(deploy_latency, 4),
        "h5_limit": H5_GAS_LIMIT,
        "h5_pass": h5_pass,
        "stats_by_group": stats_by_group,
    }


def _print_summary(summary: Dict[str, Any]) -> None:
    print(f"\n[T5-01 Anvil Gas Profile] Output CSV: {summary['output_csv']}")
    print(
        f"[T5-01 Anvil Gas Profile] Thresholds: T_warn={summary['t_warn']}, "
        f"T_block={summary['t_block']} | Rows: {summary['total_rows']}"
    )
    print(
        f"{'Operation Group':<30} {'Count':>5} {'Mean Gas':>11} {'Std Gas':>10} {'Min Gas':>10} {'Max Gas':>10}"
    )
    print("-" * 82)
    for group, st in summary["stats_by_group"].items():
        print(
            f"{group:<30} {int(st['count']):>5} {st['mean']:>11.2f} "
            f"{st['std']:>10.2f} {int(st['min']):>10} {int(st['max']):>10}"
        )
    submit_mean = summary["stats_by_group"]["submitAssessment"]["mean"]
    status = "PASS" if summary["h5_pass"] else "FAIL"
    print(
        f"\n[H5 Verification] mean(submitAssessment) = {submit_mean:.2f} gas "
        f"<= {summary['h5_limit']} gas -> {status}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BF-36 T5-01: Profile AMLComplianceGatekeeper.vy gas on local Foundry Anvil."
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUTPUT_CSV),
        help="Output CSV path (default: results/anvil_t501_gas_profile.csv)",
    )
    parser.add_argument(
        "--calls",
        type=int,
        default=DEFAULT_CALLS_PER_GROUP,
        help="Number of calls per operational group (default: 10)",
    )
    parser.add_argument(
        "--rpc-url",
        default=None,
        help="Optional pre-running Anvil HTTP RPC URL (default: launches ephemeral Anvil)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    summary = run_t501_anvil_benchmark(
        output_csv=Path(args.out),
        calls_per_group=args.calls,
        rpc_url=args.rpc_url,
    )
    _print_summary(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
