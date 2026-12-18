"""
Ape Framework & Web3.py v7 integration bridge between AI AML models and the on-chain
AMLComplianceGatekeeper Vyper smart contract.

Usage with Ape CLI:
    ape run ape_bridge

Direct Python execution (Ape local testnet or Web3.py HTTP RPC / Anvil / Sepolia):
    python scripts/ape_bridge.py
    python scripts/ape_bridge.py --rpc-url http://127.0.0.1:8545
"""

import argparse
import csv
import hashlib
import json
import math
import os
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from eth_account import Account
from eth_utils import keccak, to_checksum_address
from web3 import Web3
from web3.exceptions import ContractLogicError as Web3ContractLogicError
from web3.exceptions import TimeExhausted, TransactionNotFound, Web3RPCError
from web3.logs import DISCARD

try:
    from ape import accounts, networks, project
    from ape.exceptions import ContractLogicError as ApeContractLogicError

    APE_AVAILABLE = True
except ImportError:  # pragma: no cover - Ape is installed in .venv
    accounts = None  # type: ignore[assignment]
    networks = None  # type: ignore[assignment]
    project = None  # type: ignore[assignment]

    class ApeContractLogicError(Exception):
        """Fallback placeholder when Ape is unavailable."""

    APE_AVAILABLE = False


DECISION_ALLOW = 0
DECISION_WARN = 1
DECISION_BLOCK = 2

DECISION_LABELS: Dict[int, str] = {
    DECISION_ALLOW: "ALLOW",
    DECISION_WARN: "WARN",
    DECISION_BLOCK: "BLOCK",
}

DEFAULT_WARN_THRESHOLD = 40
DEFAULT_BLOCK_THRESHOLD = 75

ZERO_BYTES32 = "0x" + ("0" * 64)
CONTRACT_NAME = "AMLComplianceGatekeeper"

DEFAULT_MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = (2, 4, 8)
PENDING_BUMP_AFTER_SECONDS = 60
RECEIPT_TIMEOUT_SECONDS = 120
DEFAULT_PRIORITY_FEE_GWEI = 1.5
FEE_BUMP_MULTIPLIER = 1.15
GAS_LIMIT_BUFFER_MULTIPLIER = 1.15

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CALIBRATION_CONFIG_PATH = PROJECT_ROOT / "data" / "calibration_config.json"
DEFAULT_BUILD_ARTIFACT_PATH = PROJECT_ROOT / ".build" / "__local__.json"
DEFAULT_LOCKED_ABI_PATH = PROJECT_ROOT / "abi" / "AMLComplianceGatekeeper.json"

FeatureHashSource = Literal["vector_174d", "vector_271d", "screening_record", "fallback_payload"]


@dataclass(frozen=True)
class AIRiskPrediction:
    """Normalized AML risk prediction ready for AMLComplianceGatekeeper submission."""

    tx_id: str
    tx_id_hash: str
    feature_hash: str
    feature_hash_source: FeatureHashSource
    risk_score: int
    prob_illicit: Optional[float] = None
    predicted_label: str = "Licit"
    model_version: str = "hybrid-3d-174-rf"
    is_tampered: bool = False
    registered_feature_hash: Optional[str] = None
    recalculated_feature_hash: Optional[str] = None


@dataclass(frozen=True)
class OnChainSubmissionResult:
    """Confirmed on-chain assessment transaction and verified contract state."""

    tx_id: str
    tx_id_hash: str
    feature_hash: str
    risk_score: int
    decision_code: int
    decision_label: str
    is_blocked: bool
    tx_hash: str
    block_number: int
    gas_used: int
    chain_id: int
    contract_address: str
    submitter: str
    event_verified: bool
    state_verified: bool
    timestamp_utc: str


@dataclass(frozen=True)
class DemoExecutionResult:
    """Outcome of calling AMLComplianceGatekeeper.requestDemoTransaction(tx_id_hash)."""

    tx_id_hash: str
    allowed: bool
    decision_label: str
    revert_reason: Optional[str] = None
    event_name: Optional[str] = None
    tx_hash: Optional[str] = None
    block_number: Optional[int] = None
    gas_used: Optional[int] = None


def _bytes32_to_hex(value: Union[str, bytes, bytearray]) -> str:
    """Convert raw bytes or hex string into normalized lowercase 0x-prefixed 64-hex string."""
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) != 32:
            raise ValueError(f"Expected 32 bytes for bytes32, got {len(raw)} bytes")
        return "0x" + raw.hex().lower()

    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.startswith(("0x", "0X")):
            cleaned = cleaned[2:]
        if len(cleaned) != 64:
            raise ValueError(
                f"Expected 64 hex characters for bytes32, got length {len(cleaned)}"
            )
        try:
            bytes.fromhex(cleaned)
        except ValueError as exc:
            raise ValueError(f"Invalid hex string for bytes32: {value!r}") from exc
        return "0x" + cleaned.lower()

    raise ValueError(f"Unsupported bytes32 value type: {type(value).__name__}")


def normalize_bytes32(value: Union[str, bytes, bytearray]) -> str:
    """
    Validate a 32-byte hex digest ('0x' + 64 hex chars) and explicitly reject the
    zero-hash (0x00...00) to prevent silent bypass or 'AML: empty hash' reverts.
    """
    normalized = _bytes32_to_hex(value)
    if normalized == ZERO_BYTES32:
        raise ValueError("Explicit zero-hash (0x00...00) is not allowed for bytes32")
    return normalized


def _hex_to_bytes32(value: Union[str, bytes, bytearray]) -> bytes:
    """Convert a validated non-zero bytes32 hex string into 32 raw bytes for Web3.py calls."""
    normalized = normalize_bytes32(value)
    return bytes.fromhex(normalized[2:])


def compute_tx_id_hash(tx_id: Union[int, str]) -> str:
    """
    Compute canonical transaction ID hash matching BF-33 & Report 4 Section 1.2:
    '0x' + eth_utils.keccak(text=str(tx_id)).hex()
    """
    if isinstance(tx_id, bool):
        raise ValueError("tx_id cannot be a boolean")
    tx_id_str = str(tx_id).strip()
    if not tx_id_str:
        raise ValueError("tx_id must be a non-empty string or integer")
    digest = "0x" + keccak(text=tx_id_str).hex().lower()
    return normalize_bytes32(digest)


def compute_feature_hash(feature_vector: Sequence[float]) -> str:
    """
    Compute deterministic SHA-256 over a canonically JSON-serialized float vector:
    '0x' + hashlib.sha256(json.dumps([float(v) for v in vec], separators=(',', ':')).encode('utf-8')).hexdigest()
    """
    if feature_vector is None or isinstance(feature_vector, (str, bytes, bytearray)):
        raise ValueError("feature_vector must be a sequence of numeric values")
    floats: List[float] = []
    for idx, val in enumerate(feature_vector):
        if isinstance(val, bool):
            raise ValueError(f"Feature at index {idx} cannot be boolean")
        fval = float(val)
        if math.isnan(fval) or math.isinf(fval):
            raise ValueError(f"Feature at index {idx} must be finite, got {val!r}")
        floats.append(fval)
    if not floats:
        raise ValueError("feature_vector must not be empty")
    canonical_json = json.dumps(floats, separators=(",", ":")).encode("utf-8")
    digest = "0x" + hashlib.sha256(canonical_json).hexdigest().lower()
    return normalize_bytes32(digest)


def compute_fallback_payload_hash(
    tx_id: Union[int, str],
    risk_score: int,
    prob_illicit: Optional[float],
    model_version: str,
) -> str:
    """
    Deterministic non-zero bytes32 digest used ONLY for demo/legacy paths that omit
    both featureHash and a feature vector (never confused with 271D BF-33 hashes).
    """
    payload = f"fallback:{tx_id}:{risk_score}:{prob_illicit}:{model_version}".encode("utf-8")
    digest = "0x" + hashlib.sha256(payload).hexdigest().lower()
    return normalize_bytes32(digest)


def load_calibration_thresholds(
    config_path: Union[str, Path] = DEFAULT_CALIBRATION_CONFIG_PATH,
) -> Tuple[int, int]:
    """
    Load (T_warn, T_block) from data/calibration_config.json when present,
    falling back to canonical defaults (40, 75).
    """
    path = Path(config_path)
    if not path.is_file():
        return DEFAULT_WARN_THRESHOLD, DEFAULT_BLOCK_THRESHOLD

    try:
        with path.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)
        thresholds = (
            payload.get("smart_contract")
            or payload.get("smart_contract_thresholds")
            or {}
        )
        t_warn = int(thresholds.get("T_warn", DEFAULT_WARN_THRESHOLD))
        t_block = int(thresholds.get("T_block", DEFAULT_BLOCK_THRESHOLD))
    except (OSError, ValueError, TypeError):
        return DEFAULT_WARN_THRESHOLD, DEFAULT_BLOCK_THRESHOLD

    if not (0 < t_warn < t_block <= 100):
        raise ValueError(
            f"Invalid thresholds in {path}: T_warn={t_warn}, T_block={t_block}"
        )
    return t_warn, t_block


def prob_to_risk_score(prob_illicit: float) -> int:
    """Convert an AI illicit probability in [0.0, 1.0] to an integer risk score in [0, 100]."""
    if isinstance(prob_illicit, bool) or not isinstance(prob_illicit, (int, float)):
        raise ValueError(f"Invalid probability type: {type(prob_illicit).__name__}")
    prob_val = float(prob_illicit)
    if math.isnan(prob_val) or math.isinf(prob_val) or prob_val < 0.0 or prob_val > 1.0:
        raise ValueError(f"Illicit probability must be between 0.0 and 1.0, got {prob_illicit}")
    return int(round(prob_val * 100))


def validate_risk_score(score: int) -> int:
    """Ensure risk score is an integer in [0, 100] before sending an on-chain transaction."""
    if isinstance(score, bool) or not isinstance(score, int):
        raise ValueError(f"Risk score must be an integer, got {type(score).__name__}")
    if score < 0 or score > 100:
        raise ValueError(f"Risk score must be between 0 and 100, got {score}")
    return score


def _has_value(record: Dict[str, Any], key: str) -> bool:
    return key in record and record[key] is not None and str(record[key]).strip() != ""


def normalize_ai_record(
    record: Dict[str, Any],
    default_model_version: str = "hybrid-gat-resnet-v1",
    allow_tampered: bool = False,
) -> AIRiskPrediction:
    """
    Normalize a raw prediction dictionary (legacy schema OR BF-33 screening_records.json
    schema) into AIRiskPrediction.

    Supported keys:
      - Identifier: 'tx_id', 'txId', 'node_idx' (plus optional 'txIdHash' / 'tx_id_hash')
      - Feature hash / vector:
          * 'featureHash' / 'feature_hash' (validated non-zero bytes32), OR
          * 'features' / 'feature_vector' (hashed via compute_feature_hash), OR
          * deterministic fallback payload hash
      - Score / probability:
          * 'risk_score' or 'risk_score_uint8' (int in 0..100), OR
          * 'prob_illicit' / 'illicit_prob' (float in 0.0..1.0), OR
          * 'risk_score_float' (float in 0.0..1.0 or 0.0..100.0), OR
          * 'probabilities' ([prob_licit, prob_illicit])
    """
    raw_id = record.get("tx_id", record.get("txId", record.get("node_idx")))
    if raw_id is None or str(raw_id).strip() == "":
        raise ValueError(
            f"Missing transaction identifier ('tx_id' or 'txId') in record: {record}"
        )
    if isinstance(raw_id, bool):
        raise ValueError("Transaction identifier cannot be a boolean")
    tx_id = str(raw_id).strip()
    if tx_id.startswith("-") and tx_id[1:].isdigit():
        raise ValueError(f"Transaction identifier must be non-negative, got {tx_id}")

    is_tampered = bool(record.get("is_tampered", False))
    if is_tampered and not allow_tampered:
        raise ValueError(
            f"Refusing tampered AI record for tx_id={tx_id} "
            "(pass allow_tampered=True / include_tampered=True to inspect)"
        )

    raw_tx_id_hash = record.get("txIdHash", record.get("tx_id_hash"))
    if raw_tx_id_hash is not None and str(raw_tx_id_hash).strip() != "":
        tx_id_hash = normalize_bytes32(raw_tx_id_hash)
    else:
        tx_id_hash = compute_tx_id_hash(tx_id)

    prob_illicit: Optional[float] = None
    if _has_value(record, "risk_score"):
        raw_score = float(record["risk_score"])
        if not raw_score.is_integer():
            raise ValueError(f"Risk score must be an integer value, got {record['risk_score']}")
        risk_score = validate_risk_score(int(raw_score))
        if _has_value(record, "prob_illicit"):
            prob_illicit = float(record["prob_illicit"])
        elif _has_value(record, "risk_score_float"):
            rsf = float(record["risk_score_float"])
            prob_illicit = rsf if 0.0 <= rsf <= 1.0 else round(rsf / 100.0, 6)
    elif _has_value(record, "risk_score_uint8"):
        raw_score = float(record["risk_score_uint8"])
        if not raw_score.is_integer():
            raise ValueError(
                f"risk_score_uint8 must be an integer value, got {record['risk_score_uint8']}"
            )
        risk_score = validate_risk_score(int(raw_score))
        if _has_value(record, "prob_illicit"):
            prob_illicit = float(record["prob_illicit"])
        elif _has_value(record, "risk_score_float"):
            rsf = float(record["risk_score_float"])
            prob_illicit = rsf if 0.0 <= rsf <= 1.0 else round(rsf / 100.0, 6)
    elif _has_value(record, "prob_illicit"):
        prob_illicit = float(record["prob_illicit"])
        risk_score = prob_to_risk_score(prob_illicit)
    elif _has_value(record, "illicit_prob"):
        prob_illicit = float(record["illicit_prob"])
        risk_score = prob_to_risk_score(prob_illicit)
    elif _has_value(record, "risk_score_float"):
        rsf = float(record["risk_score_float"])
        if math.isnan(rsf) or math.isinf(rsf) or rsf < 0.0 or rsf > 100.0:
            raise ValueError(f"risk_score_float out of range: {rsf}")
        if rsf <= 1.0:
            prob_illicit = rsf
            risk_score = prob_to_risk_score(rsf)
        else:
            prob_illicit = round(rsf / 100.0, 6)
            risk_score = validate_risk_score(int(round(rsf)))
    elif "probabilities" in record and record["probabilities"] is not None:
        probs = list(record["probabilities"])
        if len(probs) != 2:
            raise ValueError(f"Expected 2 class probabilities [Licit, Illicit], got {probs}")
        prob_illicit = float(probs[1])
        risk_score = prob_to_risk_score(prob_illicit)
    else:
        raise ValueError(
            f"Record for tx_id={tx_id} must contain 'risk_score', 'risk_score_uint8', "
            "'prob_illicit', 'risk_score_float', or 'probabilities'"
        )

    raw_label = record.get("predicted_label", record.get("pred_label"))
    if raw_label is None or str(raw_label).strip() == "":
        predicted_label = "Illicit" if risk_score >= 50 else "Licit"
    else:
        predicted_label = str(raw_label).strip()

    model_version = str(record.get("model_version", default_model_version))

    raw_registered_hash = record.get(
        "registered_onchain_featureHash",
        record.get("original_featureHash"),
    )
    raw_recalculated_hash = record.get("recalculated_offchain_featureHash")

    registered_feature_hash = (
        normalize_bytes32(raw_registered_hash)
        if raw_registered_hash is not None and str(raw_registered_hash).strip() != ""
        else None
    )
    recalculated_feature_hash = (
        normalize_bytes32(raw_recalculated_hash)
        if raw_recalculated_hash is not None and str(raw_recalculated_hash).strip() != ""
        else None
    )

    raw_feature_hash = record.get(
        "featureHash",
        record.get("feature_hash", raw_registered_hash),
    )
    raw_features = record.get(
        "features",
        record.get("feature_vector", record.get("featureVector")),
    )
    if raw_feature_hash is not None and str(raw_feature_hash).strip() != "":
        feature_hash = normalize_bytes32(raw_feature_hash)
        feature_hash_source: FeatureHashSource = "screening_record"
    elif raw_features is not None:
        feature_hash = compute_feature_hash(raw_features)
        feature_hash_source = "vector_174d" if len(raw_features) == 174 else "vector_271d"
    else:
        feature_hash = compute_fallback_payload_hash(
            tx_id=tx_id,
            risk_score=risk_score,
            prob_illicit=prob_illicit,
            model_version=model_version,
        )
        feature_hash_source = "fallback_payload"

    return AIRiskPrediction(
        tx_id=tx_id,
        tx_id_hash=tx_id_hash,
        feature_hash=feature_hash,
        feature_hash_source=feature_hash_source,
        risk_score=risk_score,
        prob_illicit=prob_illicit,
        predicted_label=predicted_label,
        model_version=model_version,
        is_tampered=is_tampered,
        registered_feature_hash=registered_feature_hash,
        recalculated_feature_hash=recalculated_feature_hash,
    )


def extract_predictions_from_model_probs(
    tx_ids: Sequence[Union[int, str]],
    probabilities: Sequence[Sequence[float]],
    model_version: str = "gat-resnet-v1",
    feature_vectors: Optional[Sequence[Sequence[float]]] = None,
) -> List[AIRiskPrediction]:
    """
    Convert 2-class probability outputs (e.g. GATResNet Softmax output [N, 2] or
    sklearn predict_proba [N, 2]) into a list of AIRiskPrediction objects.
    When feature_vectors are supplied, each row is hashed via compute_feature_hash.
    """
    if len(tx_ids) != len(probabilities):
        raise ValueError(
            f"Length mismatch: {len(tx_ids)} tx_ids vs {len(probabilities)} probability rows"
        )
    if feature_vectors is not None and len(feature_vectors) != len(tx_ids):
        raise ValueError(
            f"Length mismatch: {len(tx_ids)} tx_ids vs {len(feature_vectors)} feature rows"
        )

    predictions: List[AIRiskPrediction] = []
    for idx, (tx_id, prob_row) in enumerate(zip(tx_ids, probabilities)):
        rec: Dict[str, Any] = {
            "tx_id": str(tx_id),
            "probabilities": list(prob_row),
            "model_version": model_version,
        }
        if feature_vectors is not None:
            rec["feature_vector"] = list(feature_vectors[idx])
        predictions.append(normalize_ai_record(rec))
    return predictions


def _extract_records_from_json_payload(payload: Any, path: Path) -> List[Dict[str, Any]]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if "clean_records" in payload or "tampered_records" in payload:
            combined: List[Dict[str, Any]] = []
            for key, default_tampered in (("clean_records", False), ("tampered_records", True)):
                if key in payload and payload[key] is not None:
                    section = payload[key]
                    if not isinstance(section, list):
                        raise ValueError(
                            f"Expected list for '{key}' in {path}, got {type(section).__name__}"
                        )
                    for item in section:
                        if not isinstance(item, dict):
                            raise ValueError(
                                f"Expected object item in '{key}' of {path}, got {type(item).__name__}"
                            )
                        item_copy = dict(item)
                        if "is_tampered" not in item_copy:
                            item_copy["is_tampered"] = default_tampered
                        combined.append(item_copy)
            return combined
        for key in ("screening_records", "predictions", "records", "items"):
            if key in payload and isinstance(payload[key], list):
                return payload[key]
    raise ValueError(f"JSON file must contain a list of prediction objects: {path}")


def load_screening_records(
    file_path: Union[str, Path],
    include_tampered: bool = False,
) -> List[AIRiskPrediction]:
    """
    Load BF-33 screening_records.json (array or {'predictions': [...]} / {'records': [...]})
    and skip records marked is_tampered=True unless include_tampered=True.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Screening records file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)

    records = _extract_records_from_json_payload(payload, path)
    predictions: List[AIRiskPrediction] = []
    skipped_tampered = 0
    for item in records:
        if not isinstance(item, dict):
            raise ValueError(f"Expected object item in {path}, got {type(item).__name__}")
        if bool(item.get("is_tampered", False)) and not include_tampered:
            skipped_tampered += 1
            continue
        predictions.append(normalize_ai_record(item, allow_tampered=include_tampered))

    if skipped_tampered:
        print(
            f"[WARN] Skipped {skipped_tampered} tampered record(s) from {path} "
            "(pass include_tampered=True to include)"
        )
    return predictions


def load_ai_predictions_from_file(
    file_path: Union[str, Path],
    include_tampered: bool = False,
) -> List[AIRiskPrediction]:
    """
    Load AI predictions from a JSON or CSV batch output file.
    Raises FileNotFoundError or ValueError transparently if the file is missing or malformed.
    """
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"AI prediction input file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".json":
        return load_screening_records(path, include_tampered=include_tampered)

    if suffix == ".csv":
        with path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            predictions: List[AIRiskPrediction] = []
            for row in reader:
                tampered_raw = str(row.get("is_tampered", "")).strip().lower()
                is_tampered = tampered_raw in {"1", "true", "yes"}
                if is_tampered and not include_tampered:
                    continue
                row_copy: Dict[str, Any] = dict(row)
                row_copy["is_tampered"] = is_tampered
                predictions.append(
                    normalize_ai_record(row_copy, allow_tampered=include_tampered)
                )
            return predictions

    raise ValueError(f"Unsupported AI prediction file format '{suffix}'. Use .json or .csv.")


def run_sklearn_model_inference(
    model_path: Union[str, Path],
    feature_csv_path: Union[str, Path],
    limit: int = 10,
) -> List[AIRiskPrediction]:
    """
    Load a trained scikit-learn baseline artifact (.joblib) from models/ and run
    predict_proba on scaled feature rows to generate AIRiskPrediction items with real
    per-row feature hashes.
    """
    m_path = Path(model_path)
    f_path = Path(feature_csv_path)
    if not m_path.is_file():
        raise FileNotFoundError(f"Trained model artifact not found at: {m_path}")
    if not f_path.is_file():
        raise FileNotFoundError(f"Feature CSV file not found at: {f_path}")

    import joblib
    import pandas as pd

    model = joblib.load(m_path)
    df = pd.read_csv(f_path, nrows=limit)

    meta_cols = {"node_idx", "txId", "tx_id", "time_step_raw", "y"}
    feature_cols = [c for c in df.columns if c not in meta_cols]
    if len(feature_cols) not in (166, 172, 174, 271):
        raise ValueError(
            f"Feature schema mismatch: expected 166, 172, 174, or 271 features, got {len(feature_cols)}"
        )

    if "txId" in df.columns:
        tx_ids = df["txId"].astype(int).tolist()
    elif "tx_id" in df.columns:
        tx_ids = df["tx_id"].astype(int).tolist()
    elif "node_idx" in df.columns:
        tx_ids = df["node_idx"].astype(int).tolist()
    else:
        tx_ids = list(range(len(df)))

    feature_matrix = df[feature_cols].to_numpy()
    probs = model.predict_proba(feature_matrix)
    return extract_predictions_from_model_probs(
        tx_ids=tx_ids,
        probabilities=probs.tolist(),
        model_version=m_path.stem,
        feature_vectors=feature_matrix.tolist(),
    )


def get_default_sample_predictions() -> List[AIRiskPrediction]:
    """
    Sample batch of AI predictions covering all 3 compliance tiers (ALLOW, WARN, BLOCK)
    using Elliptic transaction IDs for local testnet verification.
    """
    sample_records = [
        {
            "tx_id": 230425980,
            "prob_illicit": 0.12,
            "predicted_label": "Licit",
            "model_version": "gat-resnet-demo-v1",
        },
        {
            "tx_id": 230425981,
            "prob_illicit": 0.58,
            "predicted_label": "Illicit",
            "model_version": "gat-resnet-demo-v1",
        },
        {
            "tx_id": 232022460,
            "prob_illicit": 0.91,
            "predicted_label": "Illicit",
            "model_version": "gat-resnet-demo-v1",
        },
    ]
    return [normalize_ai_record(rec) for rec in sample_records]


def _extract_revert_reason(exc: Exception) -> str:
    """Extract a clean human-readable revert string from Ape or Web3 exceptions."""
    for attr in ("revert_message", "message"):
        val = getattr(exc, attr, None)
        if isinstance(val, str) and val.strip():
            text = val.strip()
            if "execution reverted:" in text:
                return text.split("execution reverted:", 1)[1].strip()
            return text
    text = str(exc).strip()
    if "execution reverted:" in text:
        return text.split("execution reverted:", 1)[1].strip()
    return text or exc.__class__.__name__


def _is_revert_error(exc: Exception) -> bool:
    """Identify deterministic EVM revert errors that must never be retried."""
    if isinstance(exc, (Web3ContractLogicError, ApeContractLogicError)):
        return True
    msg = str(exc).lower()
    return "execution reverted" in msg or "aml:" in msg or "revert" in msg


def load_contract_artifact(
    artifact_path: Union[str, Path] = DEFAULT_BUILD_ARTIFACT_PATH,
    contract_name: str = CONTRACT_NAME,
) -> Tuple[List[Dict[str, Any]], str]:
    """Load ABI and deployment bytecode from Ape's compiled .build/__local__.json."""
    path = Path(artifact_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Compiled contract artifact not found at {path}. Run `ape compile` first."
        )

    with path.open("r", encoding="utf-8") as fh:
        build_data = json.load(fh)

    contract_types = build_data.get("contractTypes", {})
    if contract_name not in contract_types:
        raise KeyError(
            f"Contract '{contract_name}' not found in {path}. Available: {list(contract_types.keys())}"
        )

    entry = contract_types[contract_name]
    abi = entry.get("abi")
    bytecode = entry.get("deploymentBytecode", {}).get("bytecode")
    if not abi or not bytecode:
        raise ValueError(f"Artifact for '{contract_name}' in {path} is missing ABI or bytecode")
    return abi, bytecode


def load_locked_abi(
    abi_path: Union[str, Path] = DEFAULT_LOCKED_ABI_PATH,
) -> List[Dict[str, Any]]:
    """Load locked ABI list from abi/AMLComplianceGatekeeper.json (no Ape build needed)."""
    path = Path(abi_path)
    if not path.is_file():
        raise FileNotFoundError(f"Locked ABI file not found at {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    abi = payload.get("abi") if isinstance(payload, dict) else payload
    if not isinstance(abi, list) or not abi:
        raise ValueError(f"Locked ABI file at {path} does not contain a valid non-empty ABI list")
    return abi


class ComplianceWeb3Client:
    """
    Direct Web3.py v7 EIP-1559 client for AMLComplianceGatekeeper.vy over HTTP RPC
    (Anvil local node or live Sepolia RPC).
    """

    def __init__(
        self,
        rpc_url: Optional[str] = None,
        private_key: Optional[str] = None,
        contract_address: Optional[str] = None,
        artifact_path: Union[str, Path] = DEFAULT_BUILD_ARTIFACT_PATH,
        abi_path: Optional[Union[str, Path]] = None,
        env_path: Optional[Union[str, Path]] = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_backoff_seconds: Sequence[float] = RETRY_BACKOFF_SECONDS,
        pending_bump_after_seconds: float = PENDING_BUMP_AFTER_SECONDS,
        receipt_timeout_seconds: float = RECEIPT_TIMEOUT_SECONDS,
    ) -> None:
        if env_path is not None:
            load_dotenv(dotenv_path=Path(env_path))
        else:
            load_dotenv()

        resolved_rpc = (rpc_url or os.environ.get("RPC_URL", "")).strip()
        if not resolved_rpc:
            raise ValueError("RPC_URL must be set in environment/.env or passed as rpc_url")

        resolved_pk = (private_key or os.environ.get("OPERATOR_PRIVATE_KEY", "")).strip()
        if not resolved_pk:
            raise ValueError(
                "OPERATOR_PRIVATE_KEY must be set in environment/.env or passed as private_key"
            )

        self.rpc_url = resolved_rpc
        self._private_key = resolved_pk
        self.account = Account.from_key(resolved_pk)
        self.operator_address = to_checksum_address(self.account.address)
        host = (urlparse(resolved_rpc).hostname or "").lower()
        if host in {"127.0.0.1", "localhost", "::1"}:
            sess = requests.Session()
            sess.trust_env = False
            self.w3 = Web3(Web3.HTTPProvider(resolved_rpc, session=sess, request_kwargs={"timeout": 30}))
        else:
            self.w3 = Web3(Web3.HTTPProvider(resolved_rpc, request_kwargs={"timeout": 30}))
        if not self.w3.is_connected():
            raise ConnectionError(f"Unable to connect to Web3 RPC at {resolved_rpc}")

        if abi_path is not None:
            self.abi = load_locked_abi(abi_path)
            self.bytecode: Optional[str] = None
        else:
            self.abi, self.bytecode = load_contract_artifact(artifact_path)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_backoff_seconds = tuple(retry_backoff_seconds)
        self.pending_bump_after_seconds = float(pending_bump_after_seconds)
        self.receipt_timeout_seconds = float(receipt_timeout_seconds)

        self.contract = None
        resolved_addr = (contract_address or os.environ.get("CONTRACT_ADDRESS", "")).strip()
        if resolved_addr:
            self.attach_contract(resolved_addr)

    def __repr__(self) -> str:
        addr = self.contract.address if self.contract is not None else None
        return (
            f"ComplianceWeb3Client(rpc_url={self.rpc_url!r}, "
            f"operator={self.operator_address!r}, contract_address={addr!r})"
        )

    def attach_contract(self, contract_address: str):
        checksum_addr = to_checksum_address(contract_address)
        self.contract = self.w3.eth.contract(address=checksum_addr, abi=self.abi)
        return self.contract

    def deploy_contract_with_receipt(
        self,
        t_warn: Optional[int] = None,
        t_block: Optional[int] = None,
    ) -> Tuple[Any, Any, float]:
        if not self.bytecode:
            raise RuntimeError(
                "Deployment bytecode is unavailable (client initialized with abi_path only). "
                "Compile with `ape compile` and initialize without abi_path to deploy."
            )
        default_warn, default_block = load_calibration_thresholds()
        warn_val = default_warn if t_warn is None else int(t_warn)
        block_val = default_block if t_block is None else int(t_block)

        factory = self.w3.eth.contract(abi=self.abi, bytecode=self.bytecode)
        constructor_call = factory.constructor(warn_val, block_val)
        start = time.perf_counter()
        receipt = self._send_contract_tx(constructor_call)
        latency_sec = time.perf_counter() - start
        if int(receipt.status) != 1 or not receipt.contractAddress:
            raise RuntimeError(
                f"Contract deployment failed (tx_hash={_bytes32_to_hex(bytes(receipt.transactionHash))})"
            )
        return self.attach_contract(receipt.contractAddress), receipt, latency_sec

    def deploy_contract(
        self,
        t_warn: Optional[int] = None,
        t_block: Optional[int] = None,
    ):
        contract, _, _ = self.deploy_contract_with_receipt(t_warn=t_warn, t_block=t_block)
        return contract

    def get_or_deploy_contract(
        self,
        contract_address: Optional[str] = None,
        t_warn: Optional[int] = None,
        t_block: Optional[int] = None,
    ) -> Tuple[Any, bool]:
        resolved_addr = (contract_address or os.environ.get("CONTRACT_ADDRESS", "")).strip()
        if resolved_addr:
            return self.attach_contract(resolved_addr), False
        if self.contract is not None:
            return self.contract, False
        return self.deploy_contract(t_warn=t_warn, t_block=t_block), True

    def _compute_eip1559_fees(self, multiplier: float = 1.0) -> Tuple[int, int]:
        latest_block = self.w3.eth.get_block("latest")
        base_fee = int(latest_block.get("baseFeePerGas", 0) or 0)
        base_priority = int(self.w3.to_wei(DEFAULT_PRIORITY_FEE_GWEI, "gwei"))
        max_priority = int(math.ceil(base_priority * multiplier))
        max_fee = int(math.ceil((base_fee * 2 + base_priority) * multiplier))
        if max_fee < max_priority:
            max_fee = max_priority
        return max_fee, max_priority

    def _try_get_receipt(self, tx_hash: Any) -> Optional[Any]:
        try:
            return self.w3.eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            return None

    def _sign_and_send_with_receipt(self, fn_call, nonce: int, gas_limit: int) -> Any:
        max_fee, max_priority = self._compute_eip1559_fees(multiplier=1.0)
        tx_params = {
            "from": self.operator_address,
            "chainId": int(self.w3.eth.chain_id),
            "nonce": nonce,
            "gas": gas_limit,
            "maxPriorityFeePerGas": max_priority,
            "maxFeePerGas": max_fee,
            "type": 2,
        }
        tx = fn_call.build_transaction(tx_params)
        signed_tx = Account.sign_transaction(tx, self._private_key)
        tx_hash = self.w3.eth.send_raw_transaction(signed_tx.raw_transaction)

        first_wait = min(self.pending_bump_after_seconds, self.receipt_timeout_seconds)
        try:
            return self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=first_wait)
        except TimeExhausted:
            # Check whether the original tx was mined right at the wait boundary
            mined_receipt = self._try_get_receipt(tx_hash)
            if mined_receipt is not None:
                return mined_receipt

            remaining = self.receipt_timeout_seconds - first_wait
            if remaining <= 0:
                raise

            # EIP-1559 replacement rule: both maxPriorityFeePerGas and maxFeePerGas must be
            # monotonically bumped by at least FEE_BUMP_MULTIPLIER (+15%) over the previous tx
            # regardless of whether baseFeePerGas dipped in newer blocks.
            recomputed_max_fee, recomputed_priority = self._compute_eip1559_fees(
                multiplier=FEE_BUMP_MULTIPLIER
            )
            bumped_priority = max(
                recomputed_priority,
                int(math.ceil(max_priority * FEE_BUMP_MULTIPLIER)),
            )
            bumped_max_fee = max(
                recomputed_max_fee,
                int(math.ceil(max_fee * FEE_BUMP_MULTIPLIER)),
                bumped_priority,
            )
            bumped_tx = fn_call.build_transaction(
                {
                    "from": self.operator_address,
                    "chainId": int(self.w3.eth.chain_id),
                    "nonce": nonce,
                    "gas": gas_limit,
                    "maxPriorityFeePerGas": bumped_priority,
                    "maxFeePerGas": bumped_max_fee,
                    "type": 2,
                }
            )
            bumped_signed = Account.sign_transaction(bumped_tx, self._private_key)
            try:
                bumped_hash = self.w3.eth.send_raw_transaction(bumped_signed.raw_transaction)
            except Web3RPCError:
                # If original tx landed while building/signing replacement ("nonce too low"),
                # recover its receipt instead of failing spuriously.
                mined_receipt = self._try_get_receipt(tx_hash)
                if mined_receipt is not None:
                    return mined_receipt
                raise
            return self.w3.eth.wait_for_transaction_receipt(bumped_hash, timeout=remaining)

    def send_explicit_gas_tx(self, fn_call, gas_limit: int) -> Any:
        """Send a transaction with an explicit gas limit (e.g. intentional BLOCK revert)
        using the same transient-RPC retry loop, returning receipts regardless of status."""
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_attempts):
            try:
                nonce = int(self.w3.eth.get_transaction_count(self.operator_address, "pending"))
                return self._sign_and_send_with_receipt(fn_call, nonce=nonce, gas_limit=int(gas_limit))
            except (Web3RPCError, ConnectionError, TimeoutError, TimeExhausted, OSError) as exc:
                last_exc = exc

            if attempt < self.max_attempts - 1:
                delay = (
                    self.retry_backoff_seconds[attempt]
                    if attempt < len(self.retry_backoff_seconds)
                    else self.retry_backoff_seconds[-1]
                )
                time.sleep(delay)

        assert last_exc is not None
        raise last_exc

    def _send_contract_tx(self, fn_call) -> Any:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_attempts):
            try:
                estimated_gas = int(fn_call.estimate_gas({"from": self.operator_address}))
                gas_limit = int(math.ceil(estimated_gas * GAS_LIMIT_BUFFER_MULTIPLIER))
                nonce = int(self.w3.eth.get_transaction_count(self.operator_address, "pending"))
                receipt = self._sign_and_send_with_receipt(fn_call, nonce=nonce, gas_limit=gas_limit)
                if int(receipt.status) != 1:
                    raise Web3ContractLogicError(
                        f"Transaction reverted on-chain (tx_hash={_bytes32_to_hex(bytes(receipt.transactionHash))})"
                    )
                return receipt
            except Web3ContractLogicError:
                raise
            except Web3RPCError as exc:
                if _is_revert_error(exc):
                    raise Web3ContractLogicError(_extract_revert_reason(exc)) from exc
                last_exc = exc
            except (ConnectionError, TimeoutError, TimeExhausted, OSError) as exc:
                last_exc = exc

            if attempt < self.max_attempts - 1:
                delay = (
                    self.retry_backoff_seconds[attempt]
                    if attempt < len(self.retry_backoff_seconds)
                    else self.retry_backoff_seconds[-1]
                )
                time.sleep(delay)

        assert last_exc is not None
        raise last_exc

    def submit_assessment(
        self,
        tx_id_hash: Union[str, bytes],
        feature_hash: Union[str, bytes],
        risk_score: int,
    ) -> Any:
        if self.contract is None:
            raise RuntimeError("No contract attached. Call deploy_contract() or attach_contract() first.")
        validate_risk_score(risk_score)
        tx_id_b32 = _hex_to_bytes32(tx_id_hash)
        feature_b32 = _hex_to_bytes32(feature_hash)
        fn_call = self.contract.functions.submitAssessment(tx_id_b32, feature_b32, risk_score)
        return self._send_contract_tx(fn_call)

    def request_demo_transaction(self, tx_id_hash: Union[str, bytes]) -> Any:
        if self.contract is None:
            raise RuntimeError("No contract attached. Call deploy_contract() or attach_contract() first.")
        tx_id_b32 = _hex_to_bytes32(tx_id_hash)
        fn_call = self.contract.functions.requestDemoTransaction(tx_id_b32)
        return self._send_contract_tx(fn_call)

    def get_assessment(self, tx_id_hash: Union[str, bytes]) -> Tuple[int, int, str, int, bool]:
        if self.contract is None:
            raise RuntimeError("No contract attached.")
        tx_id_b32 = _hex_to_bytes32(tx_id_hash)
        raw = self.contract.functions.getAssessment(tx_id_b32).call()
        return (
            int(raw[0]),
            int(raw[1]),
            _bytes32_to_hex(raw[2]),
            int(raw[3]),
            bool(raw[4]),
        )

    def preview_decision(self, risk_score: int) -> int:
        if self.contract is None:
            raise RuntimeError("No contract attached.")
        validate_risk_score(risk_score)
        return int(self.contract.functions.previewDecision(risk_score).call())


def resolve_sender_account():
    """
    Resolve the transaction signer account via Ape Framework.
    Uses APE_ACCOUNT_ALIAS if configured in environment; otherwise falls back to
    accounts.test_accounts[0] on local test networks.
    """
    if not APE_AVAILABLE or accounts is None:
        raise RuntimeError("Ape Framework is not available in this Python environment.")
    account_alias = os.environ.get("APE_ACCOUNT_ALIAS", "").strip()
    if account_alias:
        return accounts.load(account_alias)
    if len(accounts.test_accounts) > 0:
        return accounts.test_accounts[0]
    raise RuntimeError(
        "No test accounts available on current network and APE_ACCOUNT_ALIAS is not set."
    )


def get_or_deploy_gatekeeper(
    sender=None,
    contract_address: Optional[str] = None,
    t_warn: Optional[int] = None,
    t_block: Optional[int] = None,
):
    """
    Connect to an existing AMLComplianceGatekeeper contract via CONTRACT_ADDRESS (or arg),
    or deploy a fresh instance on the active Ape network using calibration thresholds.
    """
    if not APE_AVAILABLE or project is None:
        raise RuntimeError("Ape Framework is not available in this Python environment.")

    signer = sender or resolve_sender_account()
    resolved_address = (contract_address or os.environ.get("CONTRACT_ADDRESS", "")).strip()

    if resolved_address:
        return project.AMLComplianceGatekeeper.at(resolved_address), signer, False

    default_warn, default_block = load_calibration_thresholds()
    warn_val = default_warn if t_warn is None else int(t_warn)
    block_val = default_block if t_block is None else int(t_block)
    contract = project.AMLComplianceGatekeeper.deploy(warn_val, block_val, sender=signer)
    return contract, signer, True


def _parse_assessment_fields(stored: Any) -> Tuple[int, int, str, int, bool]:
    if hasattr(stored, "risk_score") and hasattr(stored, "exists"):
        return (
            int(stored.risk_score),
            int(stored.decision),
            _bytes32_to_hex(stored.feature_hash),
            int(stored.timestamp),
            bool(stored.exists),
        )
    return (
        int(stored[0]),
        int(stored[1]),
        _bytes32_to_hex(stored[2]),
        int(stored[3]),
        bool(stored[4]),
    )


def _submit_prediction_via_web3(
    client: ComplianceWeb3Client,
    prediction: AIRiskPrediction,
) -> OnChainSubmissionResult:
    if client.contract is None:
        raise RuntimeError("ComplianceWeb3Client has no attached contract.")

    receipt = client.submit_assessment(
        tx_id_hash=prediction.tx_id_hash,
        feature_hash=prediction.feature_hash,
        risk_score=prediction.risk_score,
    )

    decoded_events = client.contract.events.AssessmentRecorded().process_receipt(
        receipt, errors=DISCARD
    )
    event_verified = False
    decision_code = -1
    if decoded_events:
        evt_args = decoded_events[-1]["args"]
        decision_code = int(evt_args["decision"])
        event_verified = (
            _bytes32_to_hex(evt_args["tx_id_hash"]) == prediction.tx_id_hash
            and str(evt_args["operator"]).lower() == client.operator_address.lower()
            and int(evt_args["risk_score"]) == prediction.risk_score
            and _bytes32_to_hex(evt_args["feature_hash"]) == prediction.feature_hash
            and int(evt_args["timestamp"]) > 0
        )

    stored_score, stored_decision, stored_fhash, _, stored_exists = client.get_assessment(
        prediction.tx_id_hash
    )
    if decision_code < 0:
        decision_code = stored_decision
    decision_label = DECISION_LABELS.get(decision_code, f"UNKNOWN({decision_code})")
    is_blocked = decision_code == DECISION_BLOCK

    latest_tx_id_hash = _bytes32_to_hex(client.contract.functions.latest_tx_id_hash().call())
    latest_risk_score = int(client.contract.functions.latest_risk_score().call())
    latest_decision = int(client.contract.functions.latest_decision().call())
    total_assessments = int(client.contract.functions.total_assessments().call())

    state_verified = (
        stored_exists
        and stored_score == prediction.risk_score
        and stored_decision == decision_code
        and stored_fhash == prediction.feature_hash
        and latest_tx_id_hash == prediction.tx_id_hash
        and latest_risk_score == prediction.risk_score
        and latest_decision == decision_code
        and total_assessments >= 1
    )

    if not event_verified or not state_verified:
        raise RuntimeError(
            f"On-chain verification mismatch for tx_id={prediction.tx_id}: "
            f"event_verified={event_verified}, state_verified={state_verified}"
        )

    return OnChainSubmissionResult(
        tx_id=prediction.tx_id,
        tx_id_hash=prediction.tx_id_hash,
        feature_hash=prediction.feature_hash,
        risk_score=prediction.risk_score,
        decision_code=decision_code,
        decision_label=decision_label,
        is_blocked=is_blocked,
        tx_hash=_bytes32_to_hex(bytes(receipt.transactionHash)),
        block_number=int(receipt.blockNumber),
        gas_used=int(receipt.gasUsed),
        chain_id=int(client.w3.eth.chain_id),
        contract_address=str(client.contract.address),
        submitter=client.operator_address,
        event_verified=event_verified,
        state_verified=state_verified,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


def submit_prediction_onchain(
    contract_or_client: Any,
    prediction: AIRiskPrediction,
    sender=None,
) -> OnChainSubmissionResult:
    """
    Submit an AML assessment via Ape or ComplianceWeb3Client and verify both
    AssessmentRecorded event fields and stored AMLComplianceGatekeeper state.
    """
    validate_risk_score(prediction.risk_score)
    normalize_bytes32(prediction.tx_id_hash)
    normalize_bytes32(prediction.feature_hash)

    if isinstance(contract_or_client, ComplianceWeb3Client):
        return _submit_prediction_via_web3(contract_or_client, prediction)

    contract = contract_or_client
    signer = sender or resolve_sender_account()

    receipt = contract.submitAssessment(
        prediction.tx_id_hash,
        prediction.feature_hash,
        prediction.risk_score,
        sender=signer,
    )

    if receipt.failed:
        raise RuntimeError(
            f"Transaction failed for tx_id={prediction.tx_id} (tx_hash={receipt.txn_hash})"
        )

    decoded_events = list(receipt.decode_logs(contract.AssessmentRecorded))
    event_verified = False
    event_decision = -1
    if decoded_events:
        evt = decoded_events[-1]
        event_decision = int(evt.decision)
        event_verified = (
            _bytes32_to_hex(evt.tx_id_hash) == prediction.tx_id_hash
            and str(evt.operator).lower() == str(signer.address).lower()
            and int(evt.risk_score) == prediction.risk_score
            and _bytes32_to_hex(evt.feature_hash) == prediction.feature_hash
            and int(evt.timestamp) > 0
        )

    stored_score, stored_decision, stored_fhash, _, stored_exists = _parse_assessment_fields(
        contract.getAssessment(prediction.tx_id_hash)
    )
    decision_code = event_decision if event_decision >= 0 else stored_decision
    decision_label = DECISION_LABELS.get(decision_code, f"UNKNOWN({decision_code})")
    is_blocked = decision_code == DECISION_BLOCK

    latest_tx_id_hash = _bytes32_to_hex(contract.latest_tx_id_hash())
    latest_risk_score = int(contract.latest_risk_score())
    latest_decision = int(contract.latest_decision())
    total_assessments = int(contract.total_assessments())

    state_verified = (
        stored_exists
        and stored_score == prediction.risk_score
        and stored_decision == decision_code
        and stored_fhash == prediction.feature_hash
        and latest_tx_id_hash == prediction.tx_id_hash
        and latest_risk_score == prediction.risk_score
        and latest_decision == decision_code
        and total_assessments >= 1
    )

    if not event_verified or not state_verified:
        raise RuntimeError(
            f"On-chain verification mismatch for tx_id={prediction.tx_id}: "
            f"event_verified={event_verified}, state_verified={state_verified}"
        )

    chain_id = int(networks.provider.chain_id)

    return OnChainSubmissionResult(
        tx_id=prediction.tx_id,
        tx_id_hash=prediction.tx_id_hash,
        feature_hash=prediction.feature_hash,
        risk_score=prediction.risk_score,
        decision_code=decision_code,
        decision_label=decision_label,
        is_blocked=is_blocked,
        tx_hash=str(receipt.txn_hash),
        block_number=int(receipt.block_number),
        gas_used=int(receipt.gas_used),
        chain_id=chain_id,
        contract_address=str(contract.address),
        submitter=str(signer.address),
        event_verified=event_verified,
        state_verified=state_verified,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
    )


def submit_batch_predictions(
    predictions: Iterable[AIRiskPrediction],
    contract=None,
    sender=None,
) -> List[OnChainSubmissionResult]:
    """Submit a sequence of AIRiskPrediction items on-chain and return verified results."""
    if isinstance(contract, ComplianceWeb3Client):
        results: List[OnChainSubmissionResult] = []
        for pred in predictions:
            results.append(submit_prediction_onchain(contract, pred))
        return results

    signer = sender or resolve_sender_account()
    active_contract = contract
    if active_contract is None:
        active_contract, signer, _ = get_or_deploy_gatekeeper(sender=signer)

    results = []
    for pred in predictions:
        res = submit_prediction_onchain(active_contract, pred, sender=signer)
        results.append(res)
    return results


def _resolve_tx_id_hash_arg(tx_id_or_hash: Union[int, str, bytes, bytearray]) -> str:
    if isinstance(tx_id_or_hash, (bytes, bytearray)):
        return normalize_bytes32(tx_id_or_hash)
    if isinstance(tx_id_or_hash, str):
        cleaned = tx_id_or_hash.strip()
        if cleaned.lower().startswith("0x") and len(cleaned) == 66:
            return normalize_bytes32(cleaned)
    return compute_tx_id_hash(tx_id_or_hash)


def execute_demo_transaction(
    contract_or_client: Any,
    tx_id_or_hash: Union[int, str, bytes, bytearray],
    sender=None,
) -> DemoExecutionResult:
    """
    Call requestDemoTransaction(tx_id_hash) via Ape or ComplianceWeb3Client.
    Decodes DemoTransactionExecuted (ALLOW) or 4-arg DemoTransactionWarned (WARN),
    and cleanly catches both ape.exceptions.ContractLogicError and
    web3.exceptions.ContractLogicError on BLOCK/unassessed reverts without crashing.
    """
    tx_id_hash = _resolve_tx_id_hash_arg(tx_id_or_hash)

    if isinstance(contract_or_client, ComplianceWeb3Client):
        client = contract_or_client
        if client.contract is None:
            raise RuntimeError("ComplianceWeb3Client has no attached contract.")
        try:
            receipt = client.request_demo_transaction(tx_id_hash)
        except Web3ContractLogicError as exc:
            reason = _extract_revert_reason(exc)
            _, decision_code, _, _, exists = client.get_assessment(tx_id_hash)
            label = (
                DECISION_LABELS.get(decision_code, "BLOCK")
                if exists
                else "UNASSESSED"
            )
            return DemoExecutionResult(
                tx_id_hash=tx_id_hash,
                allowed=False,
                decision_label=label,
                revert_reason=reason,
            )

        executed_events = client.contract.events.DemoTransactionExecuted().process_receipt(
            receipt, errors=DISCARD
        )
        warned_events = client.contract.events.DemoTransactionWarned().process_receipt(
            receipt, errors=DISCARD
        )
        if executed_events:
            event_name = "DemoTransactionExecuted"
            decision_label = "ALLOW"
        elif warned_events:
            evt_args = warned_events[-1]["args"]
            if (
                _bytes32_to_hex(evt_args["tx_id_hash"]) != tx_id_hash
                or "risk_score" not in evt_args
                or "timestamp" not in evt_args
            ):
                raise RuntimeError(
                    f"DemoTransactionWarned 4-arg event verification failed for {tx_id_hash}"
                )
            event_name = "DemoTransactionWarned"
            decision_label = "WARN"
        else:
            raise RuntimeError(
                f"Expected DemoTransactionExecuted or DemoTransactionWarned event for {tx_id_hash}"
            )

        return DemoExecutionResult(
            tx_id_hash=tx_id_hash,
            allowed=True,
            decision_label=decision_label,
            revert_reason=None,
            event_name=event_name,
            tx_hash=_bytes32_to_hex(bytes(receipt.transactionHash)),
            block_number=int(receipt.blockNumber),
            gas_used=int(receipt.gasUsed),
        )

    contract = contract_or_client
    signer = sender or resolve_sender_account()
    try:
        receipt = contract.requestDemoTransaction(tx_id_hash, sender=signer)
    except (ApeContractLogicError, Web3ContractLogicError) as exc:
        reason = _extract_revert_reason(exc)
        _, decision_code, _, _, exists = _parse_assessment_fields(
            contract.getAssessment(tx_id_hash)
        )
        label = (
            DECISION_LABELS.get(decision_code, "BLOCK")
            if exists
            else "UNASSESSED"
        )
        return DemoExecutionResult(
            tx_id_hash=tx_id_hash,
            allowed=False,
            decision_label=label,
            revert_reason=reason,
        )

    if receipt.failed:
        return DemoExecutionResult(
            tx_id_hash=tx_id_hash,
            allowed=False,
            decision_label="BLOCK",
            revert_reason="Transaction failed",
            tx_hash=str(receipt.txn_hash),
            block_number=int(receipt.block_number),
            gas_used=int(receipt.gas_used),
        )

    executed_events = list(receipt.decode_logs(contract.DemoTransactionExecuted))
    warned_events = list(receipt.decode_logs(contract.DemoTransactionWarned))
    if executed_events:
        event_name = "DemoTransactionExecuted"
        decision_label = "ALLOW"
    elif warned_events:
        evt = warned_events[-1]
        if (
            _bytes32_to_hex(evt.tx_id_hash) != tx_id_hash
            or not hasattr(evt, "risk_score")
            or not hasattr(evt, "timestamp")
        ):
            raise RuntimeError(
                f"DemoTransactionWarned 4-arg event verification failed for {tx_id_hash}"
            )
        event_name = "DemoTransactionWarned"
        decision_label = "WARN"
    else:
        raise RuntimeError(
            f"Expected DemoTransactionExecuted or DemoTransactionWarned event for {tx_id_hash}"
        )

    return DemoExecutionResult(
        tx_id_hash=tx_id_hash,
        allowed=True,
        decision_label=decision_label,
        revert_reason=None,
        event_name=event_name,
        tx_hash=str(receipt.txn_hash),
        block_number=int(receipt.block_number),
        gas_used=int(receipt.gas_used),
    )


def _select_predictions(
    ai_output_path: Optional[str] = None,
    screening_records_path: Optional[str] = None,
    model_path: Optional[str] = None,
    feature_csv_path: Optional[str] = None,
    include_tampered: bool = False,
) -> List[AIRiskPrediction]:
    resolved_model = (model_path or os.environ.get("MODEL_PATH", "")).strip()
    resolved_features = (feature_csv_path or os.environ.get("FEATURE_INPUT_PATH", "")).strip()
    resolved_screening = (
        screening_records_path or os.environ.get("SCREENING_RECORDS_PATH", "")
    ).strip()
    resolved_ai_output = (ai_output_path or os.environ.get("AI_OUTPUT_PATH", "")).strip()

    if resolved_model:
        if not resolved_features:
            raise ValueError("FEATURE_INPUT_PATH must be provided when MODEL_PATH is set.")
        print(f"[INFO] Running inference with model '{resolved_model}' on '{resolved_features}'")
        return run_sklearn_model_inference(resolved_model, resolved_features)
    if resolved_screening:
        print(f"[INFO] Loading BF-33 screening records from: {resolved_screening}")
        return load_screening_records(resolved_screening, include_tampered=include_tampered)
    if resolved_ai_output:
        print(f"[INFO] Loading AI predictions from file: {resolved_ai_output}")
        return load_ai_predictions_from_file(
            resolved_ai_output, include_tampered=include_tampered
        )

    print(
        "[INFO] Using sample AI model predictions "
        "(ALLOW / WARN / BLOCK tiers) for local testnet integration run."
    )
    return get_default_sample_predictions()


def _print_run_summary(
    results: List[OnChainSubmissionResult],
    demo_results: List[DemoExecutionResult],
    total_assessments: int,
    latest_score: int,
    latest_decision: int,
    output_json: str,
) -> None:
    print("=== ON-CHAIN AML ASSESSMENT SUBMISSION RESULTS ===")
    for item in results:
        print(
            f"- tx_id={item.tx_id} | tx_id_hash={item.tx_id_hash[:14]}... "
            f"| score={item.risk_score}/100 | decision={item.decision_label} ({item.decision_code}) "
            f"| blocked={item.is_blocked} | gas={item.gas_used} "
            f"| block={item.block_number} | tx_hash={item.tx_hash}"
        )

    print("\n=== ON-CHAIN DEMO TRANSACTION GATEKEEPER RESULTS ===")
    for demo in demo_results:
        status_str = "ALLOWED" if demo.allowed else f"BLOCKED ({demo.revert_reason})"
        event_str = demo.event_name or "Revert"
        print(
            f"- tx_id_hash={demo.tx_id_hash[:14]}... | tier={demo.decision_label} "
            f"| outcome={status_str} | event={event_str} | gas={demo.gas_used}"
        )

    latest_label = DECISION_LABELS.get(latest_decision, f"UNKNOWN({latest_decision})")
    print(
        f"\n[SUCCESS] Total assessments recorded on-chain: {total_assessments} "
        f"| Latest score: {latest_score} ({latest_label})"
    )

    if output_json:
        out_path = Path(output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "submissions": [asdict(r) for r in results],
            "demo_executions": [asdict(d) for d in demo_results],
        }
        with out_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        print(f"[INFO] Saved transaction receipts to {out_path}")


def _run_ape_flow(
    predictions: List[AIRiskPrediction],
    contract_address: Optional[str],
    output_json: Optional[str] = None,
) -> None:
    contract, signer, was_deployed = get_or_deploy_gatekeeper(contract_address=contract_address)
    chain_id = int(networks.provider.chain_id)
    network_name = networks.provider.network.name

    action_str = "Deployed new" if was_deployed else "Connected to existing"
    print(f"[INFO] Network: {network_name} (chain_id={chain_id})")
    print(f"[INFO] {action_str} {CONTRACT_NAME} at: {contract.address}")
    print(f"[INFO] Submitter / Owner account: {signer.address}")
    print(
        f"[INFO] Active thresholds: WARN >= {contract.warning_threshold()}, "
        f"BLOCK >= {contract.blocking_threshold()}\n"
    )

    results = submit_batch_predictions(predictions, contract=contract, sender=signer)
    demo_results = [
        execute_demo_transaction(contract, res.tx_id_hash, sender=signer)
        for res in results
    ]

    _print_run_summary(
        results=results,
        demo_results=demo_results,
        total_assessments=int(contract.total_assessments()),
        latest_score=int(contract.latest_risk_score()),
        latest_decision=int(contract.latest_decision()),
        output_json=(output_json or os.environ.get("BRIDGE_RECEIPT_OUT", "")).strip(),
    )


def _run_web3_flow(
    predictions: List[AIRiskPrediction],
    rpc_url: Optional[str],
    contract_address: Optional[str],
    output_json: Optional[str] = None,
) -> None:
    client = ComplianceWeb3Client(rpc_url=rpc_url, contract_address=contract_address)
    contract, was_deployed = client.get_or_deploy_contract(contract_address=contract_address)
    chain_id = int(client.w3.eth.chain_id)

    action_str = "Deployed new" if was_deployed else "Connected to existing"
    print(f"[INFO] Web3 HTTP RPC: {client.rpc_url} (chain_id={chain_id})")
    print(f"[INFO] {action_str} {CONTRACT_NAME} at: {contract.address}")
    print(f"[INFO] Submitter / Operator account: {client.operator_address}")
    print(
        f"[INFO] Active thresholds: WARN >= {contract.functions.warning_threshold().call()}, "
        f"BLOCK >= {contract.functions.blocking_threshold().call()}\n"
    )

    results = submit_batch_predictions(predictions, contract=client)
    demo_results = [
        execute_demo_transaction(client, res.tx_id_hash)
        for res in results
    ]

    _print_run_summary(
        results=results,
        demo_results=demo_results,
        total_assessments=int(contract.functions.total_assessments().call()),
        latest_score=int(contract.functions.latest_risk_score().call()),
        latest_decision=int(contract.functions.latest_decision().call()),
        output_json=(output_json or os.environ.get("BRIDGE_RECEIPT_OUT", "")).strip(),
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AMLComplianceGatekeeper Ape/Web3.py integration bridge"
    )
    parser.add_argument("--rpc-url", default=None, help="HTTP RPC endpoint (uses Web3.py v7 EIP-1559 path)")
    parser.add_argument("--contract-address", default=None, help="Existing AMLComplianceGatekeeper address")
    parser.add_argument("--ai-output", default=None, help="Path to JSON/CSV AI predictions")
    parser.add_argument("--screening-records", default=None, help="Path to BF-33 screening_records.json")
    parser.add_argument("--include-tampered", action="store_true", help="Include is_tampered records")
    parser.add_argument("--receipt-out", default=None, help="Optional JSON output path for receipts")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    """Entrypoint for `ape run ape_bridge` and direct Python CLI execution."""
    load_dotenv()

    # When invoked via `ape run ape_bridge`, sys.argv contains Ape CLI tokens; only parse
    # custom CLI flags when explicit argv is provided or invoked directly as script.
    parsed = None
    if argv is not None:
        parsed = _build_arg_parser().parse_args(list(argv))
    elif Path(sys.argv[0]).name == "ape_bridge.py":
        parsed = _build_arg_parser().parse_args(sys.argv[1:])

    predictions = _select_predictions(
        ai_output_path=parsed.ai_output if parsed else None,
        screening_records_path=parsed.screening_records if parsed else None,
        include_tampered=bool(parsed.include_tampered) if parsed else False,
    )

    rpc_override = (parsed.rpc_url if parsed else None) or os.environ.get("RPC_URL", "").strip()
    contract_addr = parsed.contract_address if parsed else None

    # Use Web3.py EIP-1559 path when an external RPC_URL / --rpc-url is explicitly configured
    # and Ape is not already connected to an active provider.
    ape_connected = bool(APE_AVAILABLE and networks is not None and networks.active_provider is not None)
    if rpc_override and not ape_connected:
        _run_web3_flow(
            predictions=predictions,
            rpc_url=rpc_override,
            contract_address=contract_addr,
            output_json=parsed.receipt_out if parsed else None,
        )
        return

    if not APE_AVAILABLE or networks is None:
        raise RuntimeError("Neither Ape active provider nor RPC_URL is available.")

    receipt_out = parsed.receipt_out if parsed else None
    if ape_connected:
        _run_ape_flow(
            predictions=predictions,
            contract_address=contract_addr,
            output_json=receipt_out,
        )
    else:
        with networks.parse_network_choice("ethereum:local:test"):
            _run_ape_flow(
                predictions=predictions,
                contract_address=contract_addr,
                output_json=receipt_out,
            )


if __name__ == "__main__":
    main()
