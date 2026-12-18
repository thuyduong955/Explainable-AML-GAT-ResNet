"""Automated black-box functional, security, and gas test suite for AMLComplianceGatekeeper.vy.

Covers Jira BF-35 (SPEC.md section 5):
- Local Foundry Anvil (`127.0.0.1:<ephemeral_port>`) + Web3.py 7.16.0 HTTP RPC
- T3-01..T3-08: 8 valid/invalid functional test pairs + all 6 canonical events
- T4-01..T4-06: 6 security & Hypothesis fuzzing scenarios (>= 200 examples for T4-01, T4-03, T4-04)
- H5-Gas: 10 cold submitAssessment() calls asserting mean <= 130,000 gas

Note: Intentionally avoids Ape pytest11 reserved fixture names (`project`, `accounts`, `networks`, `chain`).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import runpy
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Sequence
from urllib.parse import urlparse

import eth_utils
import pytest
import requests
from eth_account import Account
from eth_account.signers.local import LocalAccount
from hypothesis import given, settings
from hypothesis import strategies as st
from web3 import Web3
from web3.contract import Contract
from web3.exceptions import ContractLogicError, Web3RPCError
from web3.logs import DISCARD


REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_ARTIFACT_PATH = REPO_ROOT / ".build" / "__local__.json"
CALIBRATION_CONFIG_PATH = REPO_ROOT / "data" / "calibration_config.json"
LOCKED_ABI_PATH = REPO_ROOT / "abi" / "AMLComplianceGatekeeper.json"
CONTRACT_SOURCE_PATH = REPO_ROOT / "contracts" / "AMLComplianceGatekeeper.vy"
T406_FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "screening_records_t406.json"
OPTIONAL_BF33_RECORDS_PATHS = (
    REPO_ROOT / "data" / "screening_records.json",
    REPO_ROOT / "data" / "bf33_screening_records.json",
)

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
ZERO_BYTES32 = b"\x00" * 32

DEFAULT_WARN_THRESHOLD = 40
DEFAULT_BLOCK_THRESHOLD = 75

DECISION_ALLOW = 0
DECISION_WARN = 1
DECISION_BLOCK = 2

SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
H5_GAS_LIMIT = 130_000

# Standard Anvil deterministic dev keys (accounts[0..4])
ANVIL_DEV_KEYS = [
    "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80",
    "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d",
    "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a",
    "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6",
    "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a",
]


@dataclass(frozen=True)
class AnvilRoleAccounts:
    owner: LocalAccount
    operator_a: LocalAccount
    attacker_b: LocalAccount
    new_owner: LocalAccount
    compromised_op: LocalAccount


# ---------------------------------------------------------------------------
# Pure Utility Helpers
# ---------------------------------------------------------------------------


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _resolve_anvil_executable() -> str:
    venv_anvil = REPO_ROOT / ".venv" / "Scripts" / "anvil.exe"
    if venv_anvil.exists():
        return str(venv_anvil)
    return "anvil"


def keccak_tx_id(tx_id: int | str) -> bytes:
    return bytes(eth_utils.keccak(text=str(tx_id)))


def keccak_tx_id_hex(tx_id: int | str) -> str:
    return "0x" + keccak_tx_id(tx_id).hex()


def compute_feature_hash_bytes(feature_vector: Sequence[float]) -> bytes:
    payload = json.dumps(
        [float(v) for v in feature_vector], separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).digest()


def compute_feature_hash_hex(feature_vector: Sequence[float]) -> str:
    return "0x" + compute_feature_hash_bytes(feature_vector).hex()


def hex_to_bytes32(value: str) -> bytes:
    cleaned = value[2:] if value.startswith(("0x", "0X")) else value
    raw = bytes.fromhex(cleaned)
    assert len(raw) == 32, f"Expected 32 bytes, got {len(raw)}"
    return raw


def reference_decision(
    risk_score: int,
    t_warn: int = DEFAULT_WARN_THRESHOLD,
    t_block: int = DEFAULT_BLOCK_THRESHOLD,
) -> int:
    if risk_score < t_warn:
        return DECISION_ALLOW
    if risk_score < t_block:
        return DECISION_WARN
    return DECISION_BLOCK


def _extract_error_text(exc: BaseException) -> str:
    parts = [str(exc)]
    for attr in ("message", "data", "args"):
        val = getattr(exc, attr, None)
        if val is not None:
            parts.append(repr(val))
    return " | ".join(parts)


@contextmanager
def evm_snapshot_scope(w3: Web3) -> Iterator[None]:
    snap_resp = w3.provider.make_request("evm_snapshot", [])
    if "error" in snap_resp:
        raise RuntimeError(f"evm_snapshot failed: {snap_resp['error']}")
    snap_id = snap_resp["result"]
    try:
        yield
    finally:
        rev_resp = w3.provider.make_request("evm_revert", [snap_id])
        if "error" in rev_resp or not rev_resp.get("result"):
            raise RuntimeError(f"evm_revert({snap_id}) failed: {rev_resp}")


def fund_address(w3: Web3, address: str, balance_wei: int = 10 * 10**18) -> None:
    resp = w3.provider.make_request("anvil_setBalance", [address, hex(balance_wei)])
    if "error" in resp:
        raise RuntimeError(f"anvil_setBalance failed: {resp['error']}")


def _build_tx_fees(w3: Web3) -> dict[str, int]:
    latest_block = w3.eth.get_block("latest")
    if "baseFeePerGas" in latest_block and latest_block["baseFeePerGas"] is not None:
        priority_fee = w3.to_wei(1, "gwei")
        max_fee = int(latest_block["baseFeePerGas"]) * 2 + priority_fee
        return {
            "maxPriorityFeePerGas": priority_fee,
            "maxFeePerGas": max_fee,
        }
    return {"gasPrice": int(w3.eth.gas_price)}


def send_raw_tx(
    w3: Web3,
    fn_or_ctor: Any,
    acct: LocalAccount,
    *,
    gas: int | None = None,
) -> Any:
    tx_params: dict[str, Any] = {
        "from": acct.address,
        "nonce": w3.eth.get_transaction_count(acct.address, "pending"),
        "chainId": w3.eth.chain_id,
        **_build_tx_fees(w3),
    }
    if gas is not None:
        tx_params["gas"] = gas
    else:
        estimated = fn_or_ctor.estimate_gas({"from": acct.address})
        tx_params["gas"] = max(int(estimated * 1.25), estimated + 25_000)

    tx = fn_or_ctor.build_transaction(tx_params)
    signed = Account.sign_transaction(tx, acct.key)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)


def assert_call_reverts(fn: Any, sender: str, expected_reason: str) -> str:
    with pytest.raises((ContractLogicError, Web3RPCError, ValueError)) as exc_info:
        fn.call({"from": sender})
    text = _extract_error_text(exc_info.value)
    assert expected_reason in text, (
        f"Expected revert reason {expected_reason!r}, got: {text}"
    )
    return text


def assert_reverts(
    w3: Web3,
    fn: Any,
    acct: LocalAccount,
    expected_reason: str,
    *,
    gas: int = 200_000,
) -> Any:
    """Verify exact Vyper revert string via eth_call AND on-chain status == 0 via send_raw_transaction."""
    assert_call_reverts(fn, acct.address, expected_reason)
    receipt = send_raw_tx(w3, fn, acct, gas=gas)
    assert receipt.status == 0, (
        f"Expected on-chain revert (status == 0) for {expected_reason!r}, got status={receipt.status}"
    )
    return receipt


def assert_constructor_reverts(
    w3: Web3,
    factory: Any,
    args: Sequence[Any],
    acct: LocalAccount,
    expected_reason: str,
    *,
    gas: int = 1_500_000,
) -> Any:
    ctor = factory.constructor(*args)
    with pytest.raises((ContractLogicError, Web3RPCError, ValueError)) as exc_info:
        w3.eth.call({"from": acct.address, "data": ctor.data_in_transaction})
    text = _extract_error_text(exc_info.value)
    assert expected_reason in text, (
        f"Expected constructor revert {expected_reason!r}, got: {text}"
    )
    receipt = send_raw_tx(w3, ctor, acct, gas=gas)
    assert receipt.status == 0, (
        f"Expected constructor on-chain revert (status == 0), got status={receipt.status}"
    )
    return receipt


# ---------------------------------------------------------------------------
# Module & Function Fixtures (No Ape pytest11 Reserved Names)
# ---------------------------------------------------------------------------


def _make_local_w3(rpc_url: str, timeout: int = 30) -> Web3:
    host = (urlparse(rpc_url).hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        sess = requests.Session()
        sess.trust_env = False
        return Web3(Web3.HTTPProvider(rpc_url, session=sess, request_kwargs={"timeout": timeout}))
    return Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": timeout}))


@pytest.fixture(scope="module")
def anvil_rpc_url() -> Iterator[str]:
    external_url = os.environ.get("ANVIL_RPC_URL")
    if external_url:
        w3 = _make_local_w3(external_url, timeout=15)
        if not w3.is_connected():
            raise RuntimeError(f"Unable to connect to ANVIL_RPC_URL={external_url}")
        yield external_url
        return

    port = _find_free_port()
    rpc_url = f"http://127.0.0.1:{port}"
    anvil_exe = _resolve_anvil_executable()
    proc = subprocess.Popen(
        [anvil_exe, "--host", "127.0.0.1", "--port", str(port), "--silent"],
        cwd=str(REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        w3 = _make_local_w3(rpc_url, timeout=15)
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                raise RuntimeError(
                    f"Anvil exited early with code {proc.returncode}: {stderr_out}"
                )
            if w3.is_connected():
                break
            time.sleep(0.1)
        else:
            raise TimeoutError(f"Timed out waiting for Anvil at {rpc_url}")

        yield rpc_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture(scope="module")
def w3_client(anvil_rpc_url: str) -> Web3:
    w3 = _make_local_w3(anvil_rpc_url, timeout=30)
    assert w3.is_connected(), f"Web3 failed to connect to {anvil_rpc_url}"
    return w3


@pytest.fixture(scope="module")
def gatekeeper_artifact() -> dict[str, Any]:
    if not BUILD_ARTIFACT_PATH.exists():
        pytest.fail(
            f"Compiled build artifact missing at {BUILD_ARTIFACT_PATH}. "
            "Run `.venv\\Scripts\\ape.exe compile` first."
        )
    data = json.loads(BUILD_ARTIFACT_PATH.read_text(encoding="utf-8"))
    contract_types = data.get("contractTypes", {})
    if "AMLComplianceGatekeeper" not in contract_types:
        pytest.fail(
            "AMLComplianceGatekeeper not found in .build/__local__.json. "
            "Run `.venv\\Scripts\\ape.exe compile` first."
        )
    artifact = contract_types["AMLComplianceGatekeeper"]
    bytecode = artifact.get("deploymentBytecode", {}).get("bytecode")
    if not bytecode:
        pytest.fail("AMLComplianceGatekeeper deploymentBytecode.bytecode is empty.")
    return {
        "abi": artifact["abi"],
        "bytecode": bytecode,
    }


@pytest.fixture(scope="module")
def anvil_accounts(w3_client: Web3) -> AnvilRoleAccounts:
    signers = [Account.from_key(k) for k in ANVIL_DEV_KEYS]
    for signer in signers:
        fund_address(w3_client, signer.address, 100 * 10**18)
    return AnvilRoleAccounts(
        owner=signers[0],
        operator_a=signers[1],
        attacker_b=signers[2],
        new_owner=signers[3],
        compromised_op=signers[4],
    )


@pytest.fixture(scope="module")
def base_deployment(
    w3_client: Web3,
    gatekeeper_artifact: dict[str, Any],
    anvil_accounts: AnvilRoleAccounts,
) -> tuple[Contract, Any]:
    factory = w3_client.eth.contract(
        abi=gatekeeper_artifact["abi"],
        bytecode=gatekeeper_artifact["bytecode"],
    )
    receipt = send_raw_tx(
        w3_client,
        factory.constructor(DEFAULT_WARN_THRESHOLD, DEFAULT_BLOCK_THRESHOLD),
        anvil_accounts.owner,
    )
    assert receipt.status == 1, "Initial AMLComplianceGatekeeper deployment failed"
    contract = w3_client.eth.contract(
        address=receipt.contractAddress,
        abi=gatekeeper_artifact["abi"],
    )
    return contract, receipt


@pytest.fixture(scope="function")
def gatekeeper(
    w3_client: Web3,
    base_deployment: tuple[Contract, Any],
) -> Iterator[Contract]:
    contract, _ = base_deployment
    with evm_snapshot_scope(w3_client):
        yield contract


# ---------------------------------------------------------------------------
# T3 Functional Tests (T3-01 .. T3-08)
# ---------------------------------------------------------------------------


def test_t3_01_constructor_valid_and_invalid(
    w3_client: Web3,
    gatekeeper_artifact: dict[str, Any],
    anvil_accounts: AnvilRoleAccounts,
    base_deployment: tuple[Contract, Any],
) -> None:
    """T3-01: __init__(40, 75) initializes state & events; invalid thresholds revert."""
    contract, deploy_receipt = base_deployment
    owner = anvil_accounts.owner

    assert contract.functions.MAX_SCORE().call() == 100
    assert contract.functions.DECISION_ALLOW().call() == DECISION_ALLOW
    assert contract.functions.DECISION_WARN().call() == DECISION_WARN
    assert contract.functions.DECISION_BLOCK().call() == DECISION_BLOCK

    assert contract.functions.owner().call() == owner.address
    assert contract.functions.warning_threshold().call() == DEFAULT_WARN_THRESHOLD
    assert contract.functions.blocking_threshold().call() == DEFAULT_BLOCK_THRESHOLD
    assert contract.functions.authorized_operators(owner.address).call() is True
    assert contract.functions.latest_tx_id_hash().call() == ZERO_BYTES32
    assert contract.functions.latest_risk_score().call() == 0
    assert contract.functions.latest_decision().call() == 0
    assert contract.functions.total_assessments().call() == 0

    op_events = contract.events.OperatorUpdated().process_receipt(
        deploy_receipt, errors=DISCARD
    )
    assert len(op_events) == 1
    assert op_events[0]["args"]["operator"] == owner.address
    assert op_events[0]["args"]["status"] is True
    assert op_events[0]["args"]["caller"] == owner.address

    thresh_events = contract.events.ThresholdsUpdated().process_receipt(
        deploy_receipt, errors=DISCARD
    )
    assert len(thresh_events) == 1
    assert thresh_events[0]["args"]["old_warn"] == 0
    assert thresh_events[0]["args"]["old_block"] == 0
    assert thresh_events[0]["args"]["new_warn"] == DEFAULT_WARN_THRESHOLD
    assert thresh_events[0]["args"]["new_block"] == DEFAULT_BLOCK_THRESHOLD
    assert thresh_events[0]["args"]["caller"] == owner.address

    factory = w3_client.eth.contract(
        abi=gatekeeper_artifact["abi"],
        bytecode=gatekeeper_artifact["bytecode"],
    )
    with evm_snapshot_scope(w3_client):
        for bad_warn, bad_block in [(75, 40), (0, 75), (40, 101), (50, 50)]:
            assert_constructor_reverts(
                w3_client,
                factory,
                (bad_warn, bad_block),
                owner,
                "AML: invalid thresholds",
            )


def test_t3_02_submit_assessment_valid_and_invalid(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-02: Authorized operator submits assessment; duplicates & zero inputs revert."""
    owner = anvil_accounts.owner
    op_a = anvil_accounts.operator_a

    auth_receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(op_a.address, True),
        owner,
    )
    assert auth_receipt.status == 1

    tx_id_hash = keccak_tx_id("t3-02-tx-001")
    feature_hash = compute_feature_hash_bytes([1.0, 2.0, 3.0])

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id_hash, feature_hash, 85),
        op_a,
    )
    assert receipt.status == 1

    assessed = gatekeeper.functions.getAssessment(tx_id_hash).call()
    assert assessed[0] == 85
    assert assessed[1] == DECISION_BLOCK
    assert assessed[2] == feature_hash
    assert assessed[3] > 0
    assert assessed[4] is True

    assert gatekeeper.functions.total_assessments().call() == 1
    assert gatekeeper.functions.latest_tx_id_hash().call() == tx_id_hash
    assert gatekeeper.functions.latest_risk_score().call() == 85
    assert gatekeeper.functions.latest_decision().call() == DECISION_BLOCK

    events = gatekeeper.events.AssessmentRecorded().process_receipt(receipt)
    assert len(events) == 1
    args = events[0]["args"]
    assert args["tx_id_hash"] == tx_id_hash
    assert args["operator"] == op_a.address
    assert args["risk_score"] == 85
    assert args["decision"] == DECISION_BLOCK
    assert args["feature_hash"] == feature_hash
    assert args["timestamp"] == assessed[3]

    # Invalid cases
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id_hash, feature_hash, 10),
        op_a,
        "AML: already assessed",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(ZERO_BYTES32, feature_hash, 10),
        op_a,
        "AML: empty id",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(
            keccak_tx_id("t3-02-empty-hash"), ZERO_BYTES32, 10
        ),
        op_a,
        "AML: empty hash",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(
            keccak_tx_id("t3-02-score-101"), feature_hash, 101
        ),
        op_a,
        "AML: score > 100",
    )


def test_t3_03_request_demo_transaction_allow_and_unassessed(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-03: ALLOW transaction returns True & emits DemoTransactionExecuted; unseen reverts."""
    owner = anvil_accounts.owner
    caller = anvil_accounts.attacker_b

    allow_id = keccak_tx_id("t3-03-allow")
    feature_hash = compute_feature_hash_bytes([0.1, 0.2])
    send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(allow_id, feature_hash, 20),
        owner,
    )

    call_result = gatekeeper.functions.requestDemoTransaction(allow_id).call(
        {"from": caller.address}
    )
    assert call_result is True

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(allow_id),
        caller,
    )
    assert receipt.status == 1

    events = gatekeeper.events.DemoTransactionExecuted().process_receipt(receipt)
    assert len(events) == 1
    assert events[0]["args"]["tx_id_hash"] == allow_id
    assert events[0]["args"]["caller"] == caller.address
    assert events[0]["args"]["timestamp"] > 0

    unseen_id = keccak_tx_id("t3-03-unseen")
    assert_reverts(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(unseen_id),
        caller,
        "AML: not assessed",
    )


def test_t3_04_request_demo_transaction_warn_and_block(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-04: WARN emits 4-arg DemoTransactionWarned & returns True; BLOCK reverts."""
    owner = anvil_accounts.owner
    caller = anvil_accounts.attacker_b

    warn_id = keccak_tx_id("t3-04-warn")
    block_id = keccak_tx_id("t3-04-block")
    feature_hash = compute_feature_hash_bytes([0.5, 0.6])

    send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(warn_id, feature_hash, 55),
        owner,
    )
    send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(block_id, feature_hash, 85),
        owner,
    )

    call_result = gatekeeper.functions.requestDemoTransaction(warn_id).call(
        {"from": caller.address}
    )
    assert call_result is True

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(warn_id),
        caller,
    )
    assert receipt.status == 1

    warn_events = gatekeeper.events.DemoTransactionWarned().process_receipt(receipt)
    assert len(warn_events) == 1
    args = warn_events[0]["args"]
    assert args["tx_id_hash"] == warn_id
    assert args["caller"] == caller.address
    assert args["risk_score"] == 55
    assert args["timestamp"] > 0

    assert_reverts(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(block_id),
        caller,
        "AML: transaction blocked",
    )


def test_t3_05_set_thresholds_owner_and_non_owner(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-05: Owner updates thresholds & emits ThresholdsUpdated; non-owner reverts."""
    owner = anvil_accounts.owner
    op_a = anvil_accounts.operator_a
    attacker = anvil_accounts.attacker_b

    send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(op_a.address, True),
        owner,
    )

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setThresholds(30, 80),
        owner,
    )
    assert receipt.status == 1
    assert gatekeeper.functions.warning_threshold().call() == 30
    assert gatekeeper.functions.blocking_threshold().call() == 80

    events = gatekeeper.events.ThresholdsUpdated().process_receipt(receipt)
    assert len(events) == 1
    assert events[0]["args"]["old_warn"] == 40
    assert events[0]["args"]["old_block"] == 75
    assert events[0]["args"]["new_warn"] == 30
    assert events[0]["args"]["new_block"] == 80
    assert events[0]["args"]["caller"] == owner.address

    for non_owner in (attacker, op_a):
        assert_reverts(
            w3_client,
            gatekeeper.functions.setThresholds(25, 70),
            non_owner,
            "AML: only owner",
        )


def test_t3_06_set_operator_valid_and_invalid(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-06: Owner authorizes operator & emits OperatorUpdated; zero addr & non-owner revert."""
    owner = anvil_accounts.owner
    op_a = anvil_accounts.operator_a
    attacker = anvil_accounts.attacker_b

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(op_a.address, True),
        owner,
    )
    assert receipt.status == 1
    assert gatekeeper.functions.authorized_operators(op_a.address).call() is True

    events = gatekeeper.events.OperatorUpdated().process_receipt(receipt)
    assert len(events) == 1
    assert events[0]["args"]["operator"] == op_a.address
    assert events[0]["args"]["status"] is True
    assert events[0]["args"]["caller"] == owner.address

    assert_reverts(
        w3_client,
        gatekeeper.functions.setOperator(ZERO_ADDRESS, True),
        owner,
        "AML: zero address",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.setOperator(attacker.address, True),
        attacker,
        "AML: only owner",
    )


def test_t3_07_transfer_ownership_valid_and_invalid(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-07: Owner transfers ownership & emits OwnershipTransferred; non-owner & zero addr revert."""
    owner = anvil_accounts.owner
    new_owner = anvil_accounts.new_owner
    attacker = anvil_accounts.attacker_b

    assert_reverts(
        w3_client,
        gatekeeper.functions.transferOwnership(attacker.address),
        attacker,
        "AML: only owner",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.transferOwnership(ZERO_ADDRESS),
        owner,
        "AML: zero address",
    )

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.transferOwnership(new_owner.address),
        owner,
    )
    assert receipt.status == 1
    assert gatekeeper.functions.owner().call() == new_owner.address

    events = gatekeeper.events.OwnershipTransferred().process_receipt(receipt)
    assert len(events) == 1
    assert events[0]["args"]["previous_owner"] == owner.address
    assert events[0]["args"]["new_owner"] == new_owner.address

    # Previous owner loses owner privileges; new owner holds them
    assert_reverts(
        w3_client,
        gatekeeper.functions.setThresholds(35, 70),
        owner,
        "AML: only owner",
    )
    receipt2 = send_raw_tx(
        w3_client,
        gatekeeper.functions.setThresholds(35, 70),
        new_owner,
    )
    assert receipt2.status == 1


def test_t3_08_get_assessment_and_preview_decision(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T3-08: getAssessment returns 5-tuple & default exists=False; previewDecision enforces <= 100."""
    owner = anvil_accounts.owner

    assessed_id = keccak_tx_id("t3-08-assessed")
    unassessed_id = keccak_tx_id("t3-08-unassessed")
    feature_hash = compute_feature_hash_bytes([9.9, 8.8, 7.7])

    send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(assessed_id, feature_hash, 75),
        owner,
    )

    rec = gatekeeper.functions.getAssessment(assessed_id).call()
    assert rec[0] == 75
    assert rec[1] == DECISION_BLOCK
    assert rec[2] == feature_hash
    assert rec[3] > 0
    assert rec[4] is True

    empty_rec = gatekeeper.functions.getAssessment(unassessed_id).call()
    assert empty_rec[0] == 0
    assert empty_rec[1] == 0
    assert empty_rec[2] == ZERO_BYTES32
    assert empty_rec[3] == 0
    assert empty_rec[4] is False

    assert gatekeeper.functions.previewDecision(0).call() == DECISION_ALLOW
    assert gatekeeper.functions.previewDecision(39).call() == DECISION_ALLOW
    assert gatekeeper.functions.previewDecision(40).call() == DECISION_WARN
    assert gatekeeper.functions.previewDecision(74).call() == DECISION_WARN
    assert gatekeeper.functions.previewDecision(75).call() == DECISION_BLOCK
    assert gatekeeper.functions.previewDecision(100).call() == DECISION_BLOCK

    assert_call_reverts(
        gatekeeper.functions.previewDecision(105),
        owner.address,
        "AML: score > 100",
    )


# ---------------------------------------------------------------------------
# T4 Security & Hypothesis Fuzzing Tests (T4-01 .. T4-06)
# ---------------------------------------------------------------------------


def test_t4_01_unauthorized_operator_deterministic(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T4-01 (Deterministic): Unlisted attacker_b cannot submitAssessment; state stays intact."""
    tx_id = keccak_tx_id("t4-01-det")
    feature_hash = compute_feature_hash_bytes([1.23, 4.56])

    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id, feature_hash, 50),
        anvil_accounts.attacker_b,
        "AML: unauthorized",
    )

    assert gatekeeper.functions.total_assessments().call() == 0
    assert gatekeeper.functions.getAssessment(tx_id).call()[4] is False


@settings(max_examples=200, deadline=None)
@given(
    pk_int=st.integers(min_value=1, max_value=SECP256K1_N - 1),
    tx_id=st.binary(min_size=32, max_size=32).filter(lambda b: b != ZERO_BYTES32),
    feature_hash=st.binary(min_size=32, max_size=32).filter(lambda b: b != ZERO_BYTES32),
    risk_score=st.integers(min_value=0, max_value=100),
)
def test_t4_01_unauthorized_operator_fuzz(
    w3_client: Web3,
    base_deployment: tuple[Contract, Any],
    anvil_accounts: AnvilRoleAccounts,
    pk_int: int,
    tx_id: bytes,
    feature_hash: bytes,
    risk_score: int,
) -> None:
    """T4-01 (Hypothesis >= 200 examples): Random secp256k1 keys fail with 'AML: unauthorized'."""
    contract, _ = base_deployment
    attacker_acct = Account.from_key(pk_int.to_bytes(32, "big"))
    if attacker_acct.address in {
        anvil_accounts.owner.address,
        anvil_accounts.operator_a.address,
    }:
        return

    with evm_snapshot_scope(w3_client):
        fund_address(w3_client, attacker_acct.address, 10**18)
        assert_reverts(
            w3_client,
            contract.functions.submitAssessment(tx_id, feature_hash, risk_score),
            attacker_acct,
            "AML: unauthorized",
        )
        assert contract.functions.total_assessments().call() == 0
        assert contract.functions.getAssessment(tx_id).call()[4] is False


def test_t4_02_replay_duplicate_overwrite_rejected(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T4-02: Duplicate txIdHash overwrite attempt reverts and preserves original BLOCK record."""
    owner = anvil_accounts.owner
    op_a = anvil_accounts.operator_a
    send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(op_a.address, True),
        owner,
    )

    tx_id = keccak_tx_id("t4-02-replay")
    orig_hash = compute_feature_hash_bytes([10.0, 20.0, 30.0])
    new_hash = compute_feature_hash_bytes([0.0, 0.0, 0.0])

    first_receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id, orig_hash, 92),
        op_a,
    )
    assert first_receipt.status == 1

    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id, new_hash, 10),
        op_a,
        "AML: already assessed",
    )

    stored = gatekeeper.functions.getAssessment(tx_id).call()
    assert stored[0] == 92
    assert stored[1] == DECISION_BLOCK
    assert stored[2] == orig_hash
    assert stored[4] is True
    assert gatekeeper.functions.total_assessments().call() == 1


@pytest.mark.parametrize(
    ("risk_score", "expected_decision"),
    [
        (0, DECISION_ALLOW),
        (39, DECISION_ALLOW),
        (40, DECISION_WARN),
        (74, DECISION_WARN),
        (75, DECISION_BLOCK),
        (100, DECISION_BLOCK),
    ],
)
def test_t4_03_threshold_boundaries_deterministic_valid(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
    risk_score: int,
    expected_decision: int,
) -> None:
    """T4-03 (Deterministic Valid): Exact threshold boundaries map cleanly to 0/1/2."""
    owner = anvil_accounts.owner
    tx_id = keccak_tx_id(f"t4-03-det-{risk_score}")
    feature_hash = compute_feature_hash_bytes([float(risk_score)])

    assert gatekeeper.functions.previewDecision(risk_score).call() == expected_decision

    receipt = send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id, feature_hash, risk_score),
        owner,
    )
    assert receipt.status == 1

    stored = gatekeeper.functions.getAssessment(tx_id).call()
    assert stored[0] == risk_score
    assert stored[1] == expected_decision
    assert stored[4] is True


@pytest.mark.parametrize("invalid_score", [101, 255])
def test_t4_03_threshold_overflow_deterministic_invalid(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
    invalid_score: int,
) -> None:
    """T4-03 (Deterministic Invalid): Scores 101 and 255 revert with 'AML: score > 100'."""
    owner = anvil_accounts.owner
    tx_id = keccak_tx_id(f"t4-03-inv-{invalid_score}")
    feature_hash = compute_feature_hash_bytes([float(invalid_score)])

    assert_call_reverts(
        gatekeeper.functions.previewDecision(invalid_score),
        owner.address,
        "AML: score > 100",
    )
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_id, feature_hash, invalid_score),
        owner,
        "AML: score > 100",
    )
    assert gatekeeper.functions.getAssessment(tx_id).call()[4] is False


_T403_COUNTER = itertools.count(1)


@settings(max_examples=200, deadline=None)
@given(risk_score=st.integers(min_value=0, max_value=255))
def test_t4_03_threshold_boundary_and_overflow_fuzz(
    w3_client: Web3,
    base_deployment: tuple[Contract, Any],
    anvil_accounts: AnvilRoleAccounts,
    risk_score: int,
) -> None:
    """T4-03 (Hypothesis >= 200 examples): Full uint8 (0..255) range matches reference decision or reverts."""
    contract, _ = base_deployment
    owner = anvil_accounts.owner
    idx = next(_T403_COUNTER)
    tx_id = keccak_tx_id(f"t4-03-fuzz-{idx}-{risk_score}")
    feature_hash = compute_feature_hash_bytes([float(idx), float(risk_score)])

    with evm_snapshot_scope(w3_client):
        if risk_score <= 100:
            expected = reference_decision(risk_score)
            assert contract.functions.previewDecision(risk_score).call() == expected
            receipt = send_raw_tx(
                w3_client,
                contract.functions.submitAssessment(tx_id, feature_hash, risk_score),
                owner,
            )
            assert receipt.status == 1
            stored = contract.functions.getAssessment(tx_id).call()
            assert stored[0] == risk_score
            assert stored[1] == expected
            assert stored[2] == feature_hash
            assert stored[4] is True
        else:
            assert_call_reverts(
                contract.functions.previewDecision(risk_score),
                owner.address,
                "AML: score > 100",
            )
            assert_reverts(
                w3_client,
                contract.functions.submitAssessment(tx_id, feature_hash, risk_score),
                owner,
                "AML: score > 100",
            )
            assert contract.functions.getAssessment(tx_id).call()[4] is False


@pytest.mark.parametrize("bad_pair", [(0, 75), (75, 75), (80, 40), (40, 101)])
def test_t4_04_invalid_thresholds_deterministic(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
    bad_pair: tuple[int, int],
) -> None:
    """T4-04 (Deterministic): Invalid threshold pairs revert and keep (40, 75) intact."""
    owner = anvil_accounts.owner
    w_val, b_val = bad_pair

    assert_reverts(
        w3_client,
        gatekeeper.functions.setThresholds(w_val, b_val),
        owner,
        "AML: invalid thresholds",
    )
    assert gatekeeper.functions.warning_threshold().call() == DEFAULT_WARN_THRESHOLD
    assert gatekeeper.functions.blocking_threshold().call() == DEFAULT_BLOCK_THRESHOLD


@settings(max_examples=200, deadline=None)
@given(
    pair=st.tuples(
        st.integers(min_value=0, max_value=255),
        st.integers(min_value=0, max_value=255),
    ).filter(lambda p: not (0 < p[0] < p[1] <= 100))
)
def test_t4_04_invalid_thresholds_fuzz(
    w3_client: Web3,
    base_deployment: tuple[Contract, Any],
    anvil_accounts: AnvilRoleAccounts,
    pair: tuple[int, int],
) -> None:
    """T4-04 (Hypothesis >= 200 examples): All invalid (w, b) uint8 pairs revert & preserve (40, 75)."""
    contract, _ = base_deployment
    owner = anvil_accounts.owner
    w_val, b_val = pair

    with evm_snapshot_scope(w3_client):
        assert_reverts(
            w3_client,
            contract.functions.setThresholds(w_val, b_val),
            owner,
            "AML: invalid thresholds",
        )
        assert contract.functions.warning_threshold().call() == DEFAULT_WARN_THRESHOLD
        assert contract.functions.blocking_threshold().call() == DEFAULT_BLOCK_THRESHOLD


def test_t4_05_unassessed_bypass_and_operator_revocation(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T4-05: Unassessed requestDemoTransaction reverts; revoked operator cannot submit."""
    owner = anvil_accounts.owner
    compromised = anvil_accounts.compromised_op
    caller = anvil_accounts.attacker_b

    # (a) Unassessed fail-closed check
    unseen_tx = keccak_tx_id("t4-05-unseen")
    assert_reverts(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(unseen_tx),
        caller,
        "AML: not assessed",
    )

    # (b) Grant -> succeed -> revoke -> reject
    grant_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(compromised.address, True),
        owner,
    )
    assert grant_rcpt.status == 1
    assert gatekeeper.functions.authorized_operators(compromised.address).call() is True

    tx_1 = keccak_tx_id("t4-05-before-revoke")
    hash_1 = compute_feature_hash_bytes([1.0, 2.0])
    ok_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_1, hash_1, 30),
        compromised,
    )
    assert ok_rcpt.status == 1
    assert gatekeeper.functions.getAssessment(tx_1).call()[4] is True

    revoke_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(compromised.address, False),
        owner,
    )
    assert revoke_rcpt.status == 1
    assert gatekeeper.functions.authorized_operators(compromised.address).call() is False

    revoke_events = gatekeeper.events.OperatorUpdated().process_receipt(revoke_rcpt)
    assert len(revoke_events) == 1
    assert revoke_events[0]["args"]["operator"] == compromised.address
    assert revoke_events[0]["args"]["status"] is False
    assert revoke_events[0]["args"]["caller"] == owner.address

    tx_2 = keccak_tx_id("t4-05-after-revoke")
    assert_reverts(
        w3_client,
        gatekeeper.functions.submitAssessment(tx_2, hash_1, 30),
        compromised,
        "AML: unauthorized",
    )
    assert gatekeeper.functions.getAssessment(tx_2).call()[4] is False


def test_t4_06_offchain_271d_feature_tampering_detection(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """T4-06: 271D feature vector tamper (+1e-4 on local_feat_1) causes 5/5 SHA-256 mismatch vs Anvil."""
    owner = anvil_accounts.owner
    assert T406_FIXTURE_PATH.exists(), f"Missing T4-06 fixture at {T406_FIXTURE_PATH}"
    fixture_data = json.loads(T406_FIXTURE_PATH.read_text(encoding="utf-8"))

    clean_records = fixture_data["clean_records"]
    tampered_records = fixture_data["tampered_records"]
    assert len(clean_records) == 6
    assert len(tampered_records) == 5

    # Commit all 6 clean records (t=35..49 covering ALLOW/WARN/BLOCK) on Anvil
    for rec in clean_records:
        vec = rec["features"]
        assert len(vec) == 271
        expected_tx_id_hash = keccak_tx_id_hex(rec["txId"])
        assert rec["txIdHash"] == expected_tx_id_hash
        recomputed_clean_hash = compute_feature_hash_hex(vec)
        assert rec["featureHash"] == recomputed_clean_hash
        assert rec["original_featureHash"] == recomputed_clean_hash

        rcpt = send_raw_tx(
            w3_client,
            gatekeeper.functions.submitAssessment(
                hex_to_bytes32(rec["txIdHash"]),
                hex_to_bytes32(recomputed_clean_hash),
                int(rec["risk_score_uint8"]),
            ),
            owner,
        )
        assert rcpt.status == 1

    # Verify 5/5 tamper mismatch on Anvil
    mismatches = 0
    for tampered in tampered_records:
        vec = tampered["features"]
        assert len(vec) == 271
        recomputed_tampered_hash = compute_feature_hash_hex(vec)
        assert tampered["featureHash"] == recomputed_tampered_hash
        assert tampered["featureHash"] != tampered["original_featureHash"]

        onchain = gatekeeper.functions.getAssessment(
            hex_to_bytes32(tampered["txIdHash"])
        ).call()
        assert onchain[4] is True
        onchain_hash_hex = "0x" + onchain[2].hex()
        assert onchain_hash_hex == tampered["original_featureHash"]
        assert recomputed_tampered_hash != onchain_hash_hex
        mismatches += 1

    assert mismatches == 5

    # Conditional BF-33 data/bf33_screening_records.json (or screening_records.json) verification
    bf33_path = next((p for p in OPTIONAL_BF33_RECORDS_PATHS if p.exists()), None)
    if bf33_path is not None:
        raw = json.loads(bf33_path.read_text(encoding="utf-8"))
        rows = (
            raw
            if isinstance(raw, list)
            else raw.get(
                "screening_records",
                raw.get("predictions", raw.get("records", [])),
            )
        )
        tampered_rows = [
            r
            for r in rows
            if r.get("is_tampered") is True
            or (
                r.get("registered_onchain_featureHash")
                and r.get("recalculated_offchain_featureHash")
                and r.get("recalculated_offchain_featureHash")
                != r.get("registered_onchain_featureHash")
            )
            or (
                r.get("original_featureHash")
                and r.get("featureHash")
                and r.get("featureHash") != r.get("original_featureHash")
            )
        ]
        if tampered_rows:
            with evm_snapshot_scope(w3_client):
                committed: set[str] = set()
                for idx, row in enumerate(tampered_rows):
                    base_tx_id = row.get("txId", f"bf33-{idx}")
                    tx_id_hash = row.get("txIdHash") or keccak_tx_id_hex(base_tx_id)
                    orig_hash = row.get(
                        "registered_onchain_featureHash",
                        row.get("original_featureHash"),
                    )
                    recalc_hash = row.get(
                        "recalculated_offchain_featureHash",
                        row.get("featureHash"),
                    )
                    if not orig_hash or not recalc_hash:
                        continue
                    commit_key = tx_id_hash
                    if commit_key in committed:
                        commit_key = keccak_tx_id_hex(f"{tx_id_hash}-dup-{idx}")
                    committed.add(commit_key)

                    score = int(row.get("risk_score_uint8", row.get("risk_score", 50)))
                    rcpt = send_raw_tx(
                        w3_client,
                        gatekeeper.functions.submitAssessment(
                            hex_to_bytes32(commit_key),
                            hex_to_bytes32(orig_hash),
                            score,
                        ),
                        owner,
                    )
                    assert rcpt.status == 1
                    onchain_hash = "0x" + gatekeeper.functions.getAssessment(
                        hex_to_bytes32(commit_key)
                    ).call()[2].hex()
                    assert onchain_hash == orig_hash
                    assert recalc_hash != onchain_hash

                    vec = row.get("features") or row.get("feature_vector")
                    if isinstance(vec, list):
                        assert compute_feature_hash_hex(vec) != onchain_hash


def test_calibration_config_174d_and_locked_abi_alignment(
    gatekeeper: Contract,
) -> None:
    """BF-35 Sync: Verify contract defaults, locked ABI, and data/calibration_config.json (174D) match 100%."""
    assert CALIBRATION_CONFIG_PATH.exists(), f"Missing {CALIBRATION_CONFIG_PATH}"
    cal = json.loads(CALIBRATION_CONFIG_PATH.read_text(encoding="utf-8"))
    assert cal.get("feature_count") == 174
    assert "smart_contract" in cal, "Expected 'smart_contract' section in calibration_config.json"

    sc_cfg = cal["smart_contract"]
    assert sc_cfg["contract_file"] == "contracts/AMLComplianceGatekeeper.vy"
    t_warn = int(sc_cfg["T_warn"])
    t_block = int(sc_cfg["T_block"])
    mapping = sc_cfg["mapping"]

    assert (t_warn, t_block) == (40, 75)
    assert mapping == {"0": "ALLOW", "1": "WARN", "2": "BLOCK"}

    # Verify on-chain contract constants & initialized thresholds
    assert gatekeeper.functions.DEFAULT_WARN_THRESHOLD().call() == t_warn
    assert gatekeeper.functions.DEFAULT_BLOCK_THRESHOLD().call() == t_block
    assert gatekeeper.functions.warning_threshold().call() == t_warn
    assert gatekeeper.functions.blocking_threshold().call() == t_block
    assert gatekeeper.functions.DECISION_ALLOW().call() == 0
    assert gatekeeper.functions.DECISION_WARN().call() == 1
    assert gatekeeper.functions.DECISION_BLOCK().call() == 2
    assert gatekeeper.functions.MAX_SCORE().call() == 100

    # Verify locked ABI artifact matches compiled contract & source SHA-256
    assert LOCKED_ABI_PATH.exists(), f"Missing locked ABI at {LOCKED_ABI_PATH}"
    locked = json.loads(LOCKED_ABI_PATH.read_text(encoding="utf-8"))
    normalized_source = CONTRACT_SOURCE_PATH.read_bytes().replace(b"\r\n", b"\n")
    expected_sha256 = "0x" + hashlib.sha256(normalized_source).hexdigest()
    assert locked["source_sha256"] == expected_sha256
    assert locked["default_thresholds"] == {"T_warn": 40, "T_block": 75}
    assert locked["decision_enum"] == {"0": "ALLOW", "1": "WARN", "2": "BLOCK"}
    assert locked["feature_count"] == 174

    build = json.loads(BUILD_ARTIFACT_PATH.read_text(encoding="utf-8"))
    compiled_abi = build["contractTypes"]["AMLComplianceGatekeeper"]["abi"]
    assert locked["abi"] == compiled_abi

    ape_bridge = _import_ape_bridge()
    assert ape_bridge.load_calibration_thresholds(CALIBRATION_CONFIG_PATH) == (40, 75)


def test_t3_t406_bf33_174d_screening_records_end_to_end_on_anvil(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """BF-35 174D Audit: Run T3 clean flows (ALLOW/WARN/BLOCK) and T4-06 tamper checks on real BF-33 174D JSON."""
    bf33_path = next((p for p in OPTIONAL_BF33_RECORDS_PATHS if p.exists()), None)
    if bf33_path is None:
        pytest.skip("BF-33 174D screening records JSON not present in data/")

    payload = json.loads(bf33_path.read_text(encoding="utf-8"))
    if isinstance(payload, dict) and "audit_summary" in payload:
        assert payload["audit_summary"]["feature_dimensions"] in (172, 174)
        assert payload["audit_summary"]["nan_inf_count"] == 0

    rows = (
        payload
        if isinstance(payload, list)
        else payload.get("screening_records", payload.get("predictions", payload.get("records", [])))
    )
    clean_rows = [r for r in rows if not r.get("is_tampered", False)]
    tampered_rows = [r for r in rows if r.get("is_tampered", False)]
    assert len(clean_rows) >= 6, f"Expected >= 6 clean records in {bf33_path}, got {len(clean_rows)}"
    assert len(tampered_rows) >= 5, f"Expected >= 5 tampered T4-06 records in {bf33_path}, got {len(tampered_rows)}"

    owner = anvil_accounts.owner
    demo_caller = anvil_accounts.attacker_b
    seen_tiers: set[int] = set()

    # 1. Submit all clean 174D records and execute requestDemoTransaction across ALLOW / WARN / BLOCK
    for rec in clean_rows:
        assert int(rec["time_step"]) >= 35
        tx_id_str = str(rec["txId"])
        tx_id_hash_hex = rec["txIdHash"]
        assert tx_id_hash_hex == keccak_tx_id_hex(tx_id_str)
        score = int(rec["risk_score_uint8"])
        expected_dec = reference_decision(score, DEFAULT_WARN_THRESHOLD, DEFAULT_BLOCK_THRESHOLD)
        assert int(rec["decision"]) == expected_dec
        seen_tiers.add(expected_dec)

        feature_hash_hex = rec["featureHash"]
        rcpt = send_raw_tx(
            w3_client,
            gatekeeper.functions.submitAssessment(
                hex_to_bytes32(tx_id_hash_hex),
                hex_to_bytes32(feature_hash_hex),
                score,
            ),
            owner,
        )
        assert rcpt.status == 1
        events = gatekeeper.events.AssessmentRecorded().process_receipt(rcpt, errors=DISCARD)
        assert len(events) == 1
        assert events[0]["args"]["risk_score"] == score
        assert events[0]["args"]["decision"] == expected_dec

        stored = gatekeeper.functions.getAssessment(hex_to_bytes32(tx_id_hash_hex)).call()
        assert stored[0] == score
        assert stored[1] == expected_dec
        assert "0x" + stored[2].hex() == feature_hash_hex
        assert stored[4] is True

        if expected_dec == DECISION_ALLOW:
            demo_rcpt = send_raw_tx(
                w3_client,
                gatekeeper.functions.requestDemoTransaction(hex_to_bytes32(tx_id_hash_hex)),
                demo_caller,
            )
            assert demo_rcpt.status == 1
            exec_events = gatekeeper.events.DemoTransactionExecuted().process_receipt(
                demo_rcpt, errors=DISCARD
            )
            assert len(exec_events) == 1
        elif expected_dec == DECISION_WARN:
            demo_rcpt = send_raw_tx(
                w3_client,
                gatekeeper.functions.requestDemoTransaction(hex_to_bytes32(tx_id_hash_hex)),
                demo_caller,
            )
            assert demo_rcpt.status == 1
            warn_events = gatekeeper.events.DemoTransactionWarned().process_receipt(
                demo_rcpt, errors=DISCARD
            )
            assert len(warn_events) == 1
            assert warn_events[0]["args"]["risk_score"] == score
        else:
            assert_reverts(
                w3_client,
                gatekeeper.functions.requestDemoTransaction(hex_to_bytes32(tx_id_hash_hex)),
                demo_caller,
                "AML: transaction blocked",
            )

    assert seen_tiers == {DECISION_ALLOW, DECISION_WARN, DECISION_BLOCK}

    # 2. Verify 100% (5/5) T4-06 off-chain tampering detection on Anvil
    mismatch_count = 0
    for rec in tampered_rows:
        tx_id_hash_hex = rec["txIdHash"]
        assert tx_id_hash_hex == keccak_tx_id_hex(str(rec["txId"]))
        registered_hash = rec.get("registered_onchain_featureHash", rec.get("original_featureHash"))
        recalculated_hash = rec.get("recalculated_offchain_featureHash", rec.get("featureHash"))
        assert registered_hash and recalculated_hash
        assert recalculated_hash != registered_hash

        score = int(rec["risk_score_uint8"])
        rcpt = send_raw_tx(
            w3_client,
            gatekeeper.functions.submitAssessment(
                hex_to_bytes32(tx_id_hash_hex),
                hex_to_bytes32(registered_hash),
                score,
            ),
            owner,
        )
        assert rcpt.status == 1
        onchain_hash = "0x" + gatekeeper.functions.getAssessment(
            hex_to_bytes32(tx_id_hash_hex)
        ).call()[2].hex()
        assert onchain_hash == registered_hash
        assert recalculated_hash != onchain_hash
        mismatch_count += 1

    assert mismatch_count == len(tampered_rows)

    # 3. Verify ape_bridge.py parses BF-33 174D file cleanly (6 clean, 11 total)
    ape_bridge = _import_ape_bridge()
    loaded_clean = ape_bridge.load_screening_records(bf33_path, include_tampered=False)
    loaded_all = ape_bridge.load_screening_records(bf33_path, include_tampered=True)
    assert len(loaded_clean) == len(clean_rows)
    assert len(loaded_all) == len(rows)
    tampered_preds = [p for p in loaded_all if p.is_tampered]
    assert len(tampered_preds) == len(tampered_rows)
    for tp in tampered_preds:
        assert tp.registered_feature_hash is not None
        assert tp.recalculated_feature_hash is not None
        assert tp.recalculated_feature_hash != tp.registered_feature_hash


# ---------------------------------------------------------------------------
# H5 Gas Profiling Verification on Anvil
# ---------------------------------------------------------------------------


def test_h5_gas_profiling_submit_assessment_and_operations(
    w3_client: Web3,
    gatekeeper: Contract,
    anvil_accounts: AnvilRoleAccounts,
) -> None:
    """H5-Gas: 10 cold submitAssessment() calls average <= 130,000 gas on Anvil."""
    owner = anvil_accounts.owner
    caller = anvil_accounts.attacker_b

    submit_gases: list[int] = []
    allow_id = keccak_tx_id("h5-gas-0")
    warn_id = keccak_tx_id("h5-gas-4")
    block_id = keccak_tx_id("h5-gas-8")

    scores = [10, 20, 35, 39, 45, 60, 74, 75, 88, 99]
    for i, score in enumerate(scores):
        tx_id = keccak_tx_id(f"h5-gas-{i}")
        feature_hash = compute_feature_hash_bytes([float(i), float(score)])
        rcpt = send_raw_tx(
            w3_client,
            gatekeeper.functions.submitAssessment(tx_id, feature_hash, score),
            owner,
        )
        assert rcpt.status == 1
        submit_gases.append(int(rcpt.gasUsed))

    demo_allow_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(allow_id),
        caller,
    )
    demo_warn_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(warn_id),
        caller,
    )
    demo_block_rcpt = assert_reverts(
        w3_client,
        gatekeeper.functions.requestDemoTransaction(block_id),
        caller,
        "AML: transaction blocked",
    )
    set_thresh_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setThresholds(35, 80),
        owner,
    )
    set_op_rcpt = send_raw_tx(
        w3_client,
        gatekeeper.functions.setOperator(anvil_accounts.operator_a.address, True),
        owner,
    )

    mean_gas = sum(submit_gases) / len(submit_gases)
    steady_mean = sum(submit_gases[1:]) / len(submit_gases[1:])
    min_gas = min(submit_gases)
    max_gas = max(submit_gases)

    print(
        "\n[H5-Gas] submitAssessment() 10 cold calls:"
        f" call#1={submit_gases[0]}, steady_mean(2..10)={steady_mean:.1f},"
        f" min={min_gas}, mean={mean_gas:.1f}, max={max_gas} (target <= {H5_GAS_LIMIT})"
    )
    print(
        "[H5-Gas] other operations:"
        f" requestDemoTransaction(ALLOW)={demo_allow_rcpt.gasUsed},"
        f" requestDemoTransaction(WARN)={demo_warn_rcpt.gasUsed},"
        f" requestDemoTransaction(BLOCK revert)={demo_block_rcpt.gasUsed},"
        f" setThresholds={set_thresh_rcpt.gasUsed},"
        f" setOperator={set_op_rcpt.gasUsed}"
    )

    assert mean_gas <= H5_GAS_LIMIT, (
        f"H5 gas target exceeded: mean submitAssessment gas {mean_gas:.1f} > {H5_GAS_LIMIT}"
    )


# ---------------------------------------------------------------------------
# Integration Bridge Regression Tests (scripts/ape_bridge.py)
# ---------------------------------------------------------------------------


def _import_ape_bridge():
    root_str = str(REPO_ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    import scripts.ape_bridge as ape_bridge

    return ape_bridge


def test_bridge_load_screening_records_and_zero_hash_rejection() -> None:
    """Bridge regression: load_screening_records filters tampered rows & normalize_bytes32 rejects zero hash."""
    ape_bridge = _import_ape_bridge()

    clean_records = ape_bridge.load_screening_records(
        T406_FIXTURE_PATH, include_tampered=False
    )
    assert len(clean_records) == 6
    assert all(not r.is_tampered for r in clean_records)

    all_records = ape_bridge.load_screening_records(
        T406_FIXTURE_PATH, include_tampered=True
    )
    assert len(all_records) == 11
    assert sum(1 for r in all_records if r.is_tampered) == 5

    with pytest.raises(ValueError, match="zero-hash"):
        ape_bridge.normalize_bytes32("0x" + ("0" * 64))


def test_bridge_bytes32_to_hex_preserves_leading_zeros() -> None:
    """Bridge regression: _bytes32_to_hex preserves leading zero bytes without lstrip truncation."""
    ape_bridge = _import_ape_bridge()

    sample_bytes = b"\x00\x01" + (b"\x00" * 30)
    expected_hex = "0x0001" + ("00" * 30)

    out_from_bytes = ape_bridge._bytes32_to_hex(sample_bytes)
    assert out_from_bytes == expected_hex
    assert len(out_from_bytes) == 66

    out_from_str = ape_bridge._bytes32_to_hex("0001" + ("00" * 30))
    assert out_from_str == expected_hex
    assert len(out_from_str) == 66


def test_bridge_compliance_web3_client_end_to_end_on_anvil(
    anvil_rpc_url: str,
    gatekeeper: Contract,
) -> None:
    """Bridge regression: ComplianceWeb3Client submits ALLOW/WARN/BLOCK & executes demo txs cleanly."""
    ape_bridge = _import_ape_bridge()

    clean_records = ape_bridge.load_screening_records(
        T406_FIXTURE_PATH, include_tampered=False
    )
    # Pick 1 ALLOW (score=12), 1 WARN (score=45), 1 BLOCK (score=82)
    sample_preds = [clean_records[0], clean_records[2], clean_records[4]]

    client = ape_bridge.ComplianceWeb3Client(
        rpc_url=anvil_rpc_url,
        private_key=ANVIL_DEV_KEYS[0],
        contract_address=gatekeeper.address,
    )

    sub_results = [
        ape_bridge.submit_prediction_onchain(client, pred) for pred in sample_preds
    ]
    assert [r.decision_label for r in sub_results] == ["ALLOW", "WARN", "BLOCK"]
    for res in sub_results:
        assert res.event_verified is True
        assert res.state_verified is True
        assert res.tx_hash.startswith("0x")
        assert len(res.tx_hash) == 66

    demo_allow = ape_bridge.execute_demo_transaction(client, sub_results[0].tx_id_hash)
    assert demo_allow.allowed is True
    assert demo_allow.decision_label == "ALLOW"
    assert demo_allow.event_name == "DemoTransactionExecuted"
    assert demo_allow.tx_hash is not None and len(demo_allow.tx_hash) == 66

    demo_warn = ape_bridge.execute_demo_transaction(client, sub_results[1].tx_id_hash)
    assert demo_warn.allowed is True
    assert demo_warn.decision_label == "WARN"
    assert demo_warn.event_name == "DemoTransactionWarned"
    assert demo_warn.tx_hash is not None and len(demo_warn.tx_hash) == 66

    demo_block = ape_bridge.execute_demo_transaction(client, sub_results[2].tx_id_hash)
    assert demo_block.allowed is False
    assert demo_block.decision_label == "BLOCK"
    assert "AML: transaction blocked" in (demo_block.revert_reason or "")


def test_bridge_script_runner_compatibility() -> None:
    """Bridge regression: ape_bridge.py loads via runpy.run_path (ape_run style) without dataclass error."""
    bridge_path = REPO_ROOT / "scripts" / "ape_bridge.py"
    ns = runpy.run_path(str(bridge_path), run_name="ape_bridge_runpy_test")
    assert "main" in ns and callable(ns["main"])
    assert "AIRiskPrediction" in ns

    proc = subprocess.run(
        [sys.executable, str(bridge_path), "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--receipt-out" in proc.stdout
