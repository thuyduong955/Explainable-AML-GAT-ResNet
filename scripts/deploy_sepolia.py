"""BF-36 Deployment script for AMLComplianceGatekeeper.vy on Ethereum Sepolia Testnet.

Features:
- Loads SEPOLIA_RPC_URL (with optional SEPOLIA_FALLBACK_RPC_URL) and OPERATOR_PRIVATE_KEY from .env
- Enforces Sepolia chain_id == 11155111 by default (use --allow-local-chain for Anvil dry-runs)
- Verifies locked abi/AMLComplianceGatekeeper.json matches contracts/AMLComplianceGatekeeper.vy sha256
  and compiled .build/__local__.json ABI
- Deploys AMLComplianceGatekeeper(T_warn=40, T_block=75) from data/calibration_config.json
- Verifies on-chain state (owner, warning_threshold, blocking_threshold, authorized_operators)
- Saves public metadata (never RPC secrets or private keys) to deployments/sepolia.json
"""

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from dotenv import load_dotenv
from web3.exceptions import BadFunctionCallOutput

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.ape_bridge import (  # noqa: E402
    CONTRACT_NAME,
    DEFAULT_BUILD_ARTIFACT_PATH,
    DEFAULT_CALIBRATION_CONFIG_PATH,
    DEFAULT_LOCKED_ABI_PATH,
    ComplianceWeb3Client,
    _bytes32_to_hex,
    load_calibration_thresholds,
    load_contract_artifact,
)

SEPOLIA_CHAIN_ID = 11155111
SEPOLIA_ETHERSCAN_BASE = "https://sepolia.etherscan.io"
RECOMMENDED_MIN_SEPOLIA_ETH = 0.05

DEFAULT_CONTRACT_SOURCE_PATH = REPO_ROOT / "contracts" / "AMLComplianceGatekeeper.vy"
DEFAULT_DEPLOYMENT_OUT = REPO_ROOT / "deployments" / "sepolia.json"


def compute_source_sha256(source_path: Path = DEFAULT_CONTRACT_SOURCE_PATH) -> str:
    """Compute 0x-prefixed LF-normalized SHA-256 digest of AMLComplianceGatekeeper.vy."""
    if not source_path.is_file():
        raise FileNotFoundError(f"Contract source file not found: {source_path}")
    normalized = source_path.read_bytes().replace(b"\r\n", b"\n")
    digest = hashlib.sha256(normalized).hexdigest()
    return "0x" + digest


def verify_locked_abi_integrity(
    source_path: Path = DEFAULT_CONTRACT_SOURCE_PATH,
    locked_abi_path: Path = DEFAULT_LOCKED_ABI_PATH,
    build_artifact_path: Path = DEFAULT_BUILD_ARTIFACT_PATH,
) -> str:
    """Verify locked ABI metadata matches source_sha256 and compiled Ape build artifact."""
    if not locked_abi_path.is_file():
        raise FileNotFoundError(f"Locked ABI file not found: {locked_abi_path}")

    locked_data = json.loads(locked_abi_path.read_text(encoding="utf-8"))
    actual_sha256 = compute_source_sha256(source_path)
    expected_sha256 = str(locked_data.get("source_sha256", "")).lower()
    if expected_sha256 != actual_sha256:
        raise ValueError(
            f"Locked ABI source_sha256 mismatch: {locked_abi_path} has {expected_sha256!r}, "
            f"but {source_path} has {actual_sha256!r}. Re-verify and re-lock ABI before deploying."
        )

    compiled_abi, _ = load_contract_artifact(build_artifact_path, CONTRACT_NAME)
    if locked_data.get("abi") != compiled_abi:
        raise ValueError(
            f"Locked ABI in {locked_abi_path} differs from compiled ABI in {build_artifact_path}. "
            "Run `ape compile --force` and verify ABI alignment."
        )
    return actual_sha256


def connect_web3_client(
    rpc_url: Optional[str] = None,
    fallback_rpc_url: Optional[str] = None,
    private_key: Optional[str] = None,
    contract_address: Optional[str] = None,
    artifact_path: Path = DEFAULT_BUILD_ARTIFACT_PATH,
    abi_path: Optional[Path] = None,
    env_file: Optional[Path] = None,
) -> ComplianceWeb3Client:
    """Connect ComplianceWeb3Client trying primary RPC then optional fallback RPC."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    primary_rpc = (
        rpc_url
        or os.environ.get("SEPOLIA_RPC_URL", "")
        or os.environ.get("RPC_URL", "")
    ).strip()
    # Only use SEPOLIA_FALLBACK_RPC_URL from env when caller did not override --rpc-url
    secondary_rpc = (
        fallback_rpc_url
        if fallback_rpc_url is not None
        else ("" if rpc_url else os.environ.get("SEPOLIA_FALLBACK_RPC_URL", ""))
    ).strip()
    resolved_pk = (private_key or os.environ.get("OPERATOR_PRIVATE_KEY", "")).strip()

    candidates = [url for url in (primary_rpc, secondary_rpc) if url]
    if not candidates:
        raise ValueError(
            "No RPC URL configured. Set SEPOLIA_RPC_URL in .env or pass --rpc-url."
        )
    if not resolved_pk:
        raise ValueError(
            "No private key configured. Set OPERATOR_PRIVATE_KEY in .env or pass --private-key."
        )

    last_err: Optional[Exception] = None
    for idx, candidate in enumerate(candidates):
        try:
            return ComplianceWeb3Client(
                rpc_url=candidate,
                private_key=resolved_pk,
                contract_address=contract_address,
                artifact_path=artifact_path,
                abi_path=abi_path,
                env_path=env_file,
            )
        except ConnectionError as exc:
            last_err = exc
            if idx < len(candidates) - 1:
                print("[WARN] Primary RPC connection failed; trying fallback RPC endpoint...")
                continue
            raise

    assert last_err is not None
    raise last_err


def _extract_effective_gas_price_wei(client: ComplianceWeb3Client, receipt: Any) -> int:
    gas_price = receipt.get("effectiveGasPrice") if hasattr(receipt, "get") else getattr(
        receipt, "effectiveGasPrice", None
    )
    if gas_price is not None and int(gas_price) > 0:
        return int(gas_price)
    tx = client.w3.eth.get_transaction(receipt.transactionHash)
    tx_price = tx.get("gasPrice") if hasattr(tx, "get") else getattr(tx, "gasPrice", 0)
    return int(tx_price or 0)


def deploy_gatekeeper(
    out_path: Path = DEFAULT_DEPLOYMENT_OUT,
    rpc_url: Optional[str] = None,
    fallback_rpc_url: Optional[str] = None,
    private_key: Optional[str] = None,
    t_warn: Optional[int] = None,
    t_block: Optional[int] = None,
    allow_local_chain: bool = False,
    config_path: Path = DEFAULT_CALIBRATION_CONFIG_PATH,
    source_path: Path = DEFAULT_CONTRACT_SOURCE_PATH,
    locked_abi_path: Path = DEFAULT_LOCKED_ABI_PATH,
    artifact_path: Path = DEFAULT_BUILD_ARTIFACT_PATH,
    env_file: Optional[Path] = None,
) -> Dict[str, Any]:
    """Deploy AMLComplianceGatekeeper.vy and persist public deployment metadata."""
    source_sha256 = verify_locked_abi_integrity(
        source_path=source_path,
        locked_abi_path=locked_abi_path,
        build_artifact_path=artifact_path,
    )

    default_warn, default_block = load_calibration_thresholds(config_path)
    warn_val = default_warn if t_warn is None else int(t_warn)
    block_val = default_block if t_block is None else int(t_block)

    client = connect_web3_client(
        rpc_url=rpc_url,
        fallback_rpc_url=fallback_rpc_url,
        private_key=private_key,
        artifact_path=artifact_path,
        env_file=env_file,
    )

    chain_id = int(client.w3.eth.chain_id)
    if chain_id != SEPOLIA_CHAIN_ID and not allow_local_chain:
        raise ValueError(
            f"Refusing to deploy to chain_id={chain_id} (expected Sepolia {SEPOLIA_CHAIN_ID}). "
            "Pass --allow-local-chain explicitly for Anvil dry-runs."
        )

    balance_wei = int(client.w3.eth.get_balance(client.operator_address))
    balance_eth = float(client.w3.from_wei(balance_wei, "ether"))
    if balance_wei == 0:
        raise RuntimeError(
            f"Deployer wallet {client.operator_address} has 0 ETH on chain_id={chain_id}."
        )
    if chain_id == SEPOLIA_CHAIN_ID and balance_eth < RECOMMENDED_MIN_SEPOLIA_ETH:
        print(
            f"[WARN] Deployer balance is {balance_eth:.6f} SepoliaETH "
            f"(< recommended {RECOMMENDED_MIN_SEPOLIA_ETH} ETH)."
        )

    print(
        f"[INFO] Deploying {CONTRACT_NAME}(T_warn={warn_val}, T_block={block_val}) "
        f"from {client.operator_address} on chain_id={chain_id} "
        f"(balance={balance_eth:.6f} ETH)..."
    )

    contract, receipt, latency_sec = client.deploy_contract_with_receipt(
        t_warn=warn_val,
        t_block=block_val,
    )

    # Immediate post-deploy on-chain verification (with brief retry for load-balanced RPC lag)
    onchain_owner = ""
    onchain_warn = -1
    onchain_block = -1
    onchain_is_op = False
    last_read_err: Optional[Exception] = None
    for attempt in range(6):
        try:
            onchain_owner = str(contract.functions.owner().call())
            onchain_warn = int(contract.functions.warning_threshold().call())
            onchain_block = int(contract.functions.blocking_threshold().call())
            onchain_is_op = bool(contract.functions.authorized_operators(client.operator_address).call())
            last_read_err = None
            break
        except (BadFunctionCallOutput, ValueError) as exc:
            last_read_err = exc
            if attempt < 5:
                time.sleep(2.0)
    if last_read_err is not None:
        raise last_read_err

    if onchain_owner.lower() != client.operator_address.lower():
        raise AssertionError(f"Owner mismatch after deploy: {onchain_owner} != {client.operator_address}")
    if (onchain_warn, onchain_block) != (warn_val, block_val):
        raise AssertionError(
            f"Threshold mismatch after deploy: ({onchain_warn}, {onchain_block}) != ({warn_val}, {block_val})"
        )
    if not onchain_is_op:
        raise AssertionError("Deployer is not registered as authorized operator after deploy")

    deploy_gas = int(receipt.gasUsed)
    gas_price_wei = _extract_effective_gas_price_wei(client, receipt)
    gas_price_gwei = gas_price_wei / 1e9
    deploy_fee_eth = (deploy_gas * gas_price_wei) / 1e18
    tx_hash = _bytes32_to_hex(bytes(receipt.transactionHash))
    contract_address = str(contract.address)

    is_sepolia = chain_id == SEPOLIA_CHAIN_ID
    network_name = "sepolia" if is_sepolia else f"local-{chain_id}"
    etherscan_address_url = f"{SEPOLIA_ETHERSCAN_BASE}/address/{contract_address}" if is_sepolia else ""
    etherscan_tx_url = f"{SEPOLIA_ETHERSCAN_BASE}/tx/{tx_hash}" if is_sepolia else ""

    try:
        rel_abi_path = str(locked_abi_path.resolve().relative_to(REPO_ROOT.resolve())).replace("\\", "/")
    except ValueError:
        rel_abi_path = str(locked_abi_path).replace("\\", "/")

    metadata: Dict[str, Any] = {
        "network": network_name,
        "chain_id": chain_id,
        "contract_name": CONTRACT_NAME,
        "contract_address": contract_address,
        "deployer_address": client.operator_address,
        "etherscan_address_url": etherscan_address_url,
        "deploy_tx_hash": tx_hash,
        "etherscan_tx_url": etherscan_tx_url,
        "deploy_block_number": int(receipt.blockNumber),
        "deploy_gas": deploy_gas,
        "effective_gas_price_wei": gas_price_wei,
        "effective_gas_price_gwei": round(gas_price_gwei, 6),
        "deploy_fee_eth": round(deploy_fee_eth, 12),
        "deploy_latency_sec": round(latency_sec, 4),
        "t_warn": onchain_warn,
        "t_block": onchain_block,
        "abi_path": rel_abi_path,
        "source_sha256": source_sha256,
        "deployed_at_utc": datetime.now(timezone.utc).isoformat(),
    }

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    print(f"[OK] Deployed {CONTRACT_NAME} at {contract_address}")
    print(f"[OK] Deploy tx: {tx_hash} (block={metadata['deploy_block_number']}, gas={deploy_gas})")
    print(
        f"[OK] Fee: {deploy_fee_eth:.9f} ETH @ {gas_price_gwei:.4f} gwei "
        f"| Latency: {latency_sec:.3f}s"
    )
    if etherscan_address_url:
        print(f"[OK] Etherscan: {etherscan_address_url}")
    print(f"[OK] Saved public deployment metadata -> {out_path}")
    return metadata


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="BF-36: Deploy AMLComplianceGatekeeper.vy to Ethereum Sepolia Testnet."
    )
    parser.add_argument(
        "--out",
        default=str(DEFAULT_DEPLOYMENT_OUT),
        help="Path to write public deployment JSON (default: deployments/sepolia.json)",
    )
    parser.add_argument("--rpc-url", default=None, help="Override SEPOLIA_RPC_URL")
    parser.add_argument("--fallback-rpc-url", default=None, help="Override SEPOLIA_FALLBACK_RPC_URL")
    parser.add_argument("--t-warn", type=int, default=None, help="Override T_warn (default: from calibration_config.json)")
    parser.add_argument("--t-block", type=int, default=None, help="Override T_block (default: from calibration_config.json)")
    parser.add_argument("--env-file", default=None, help="Optional path to .env file")
    parser.add_argument(
        "--allow-local-chain",
        action="store_true",
        help="Allow deploying to a non-Sepolia chain (e.g., Anvil dry-run)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    deploy_gatekeeper(
        out_path=Path(args.out),
        rpc_url=args.rpc_url,
        fallback_rpc_url=args.fallback_rpc_url,
        t_warn=args.t_warn,
        t_block=args.t_block,
        allow_local_chain=bool(args.allow_local_chain),
        env_file=Path(args.env_file) if args.env_file else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
