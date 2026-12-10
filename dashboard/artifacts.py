"""Read a batch of matched prediction and explanation exports for the demo."""

import json
import math
from dataclasses import dataclass
from pathlib import Path


FIXTURE_PATH = Path(__file__).with_name("demo_cases.json")
BF25_PATH = Path(__file__).with_name("bf25_seed0.json")


@dataclass(frozen=True)
class Explanation:
    method: str
    top_features: tuple[tuple[str, float], ...]
    attention_edges: tuple[tuple[int, int, float], ...]
    attention_scope: str | None = None


@dataclass(frozen=True)
class DemoCase:
    tx_id: int
    node_idx: int
    predicted_label: str
    prob_illicit: float
    explanation: Explanation | None
    time_step: int | None = None
    topology: tuple[tuple[str, float], ...] = ()
    exported_risk_score: int | None = None

    @property
    def risk_score(self) -> int:
        if self.exported_risk_score is not None:
            return self.exported_risk_score
        return round(self.prob_illicit * 100)


@dataclass(frozen=True)
class DemoBatch:
    source: str
    model_version: str
    cases: dict[int, DemoCase]


def _object(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{field} phải là một JSON object.")
    return value


def _nonempty_text(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} phải là chuỗi có nội dung.")
    return value.strip()


def _uint256(value, field: str) -> int:
    if type(value) is not int or not 0 <= value < 2**256:
        raise ValueError(f"{field} phải là số nguyên không âm trong miền uint256.")
    return value


def _finite_number(value, field: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} phải là một số hữu hạn.")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} phải là một số hữu hạn.") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} phải là một số hữu hạn.")
    return number


def _probability(value, field: str) -> float:
    number = _finite_number(value, field)
    if not 0 <= number <= 1:
        raise ValueError(f"{field} phải nằm trong khoảng từ 0 đến 1.")
    return number


def _parse_explanation(value) -> Explanation | None:
    if value is None:
        return None
    fields = _object(value, "explanation")
    method = _nonempty_text(fields.get("method"), "explanation.method")
    features = fields.get("top_features")
    edges = fields.get("attention_edges", [])
    if not isinstance(features, list) or not features:
        raise ValueError("explanation.top_features phải có ít nhất một đặc trưng.")
    if not isinstance(edges, list):
        raise ValueError("explanation.attention_edges phải là một danh sách.")

    top_features = []
    for item in features:
        feature = _object(item, "top_features[]")
        name = _nonempty_text(feature.get("name"), "top_features[].name")
        score = _finite_number(feature.get("value"), "top_features[].value")
        top_features.append((name, score))
    if len({name for name, _ in top_features}) != len(top_features):
        raise ValueError("explanation.top_features có tên đặc trưng trùng nhau.")

    attention_edges = []
    for item in edges:
        edge = _object(item, "attention_edges[]")
        attention_edges.append((
            _uint256(edge.get("source_node_idx"), "attention_edges[].source_node_idx"),
            _uint256(edge.get("target_node_idx"), "attention_edges[].target_node_idx"),
            _probability(edge.get("weight"), "attention_edges[].weight"),
        ))
    scope = fields.get("attention_scope")
    if scope is not None:
        scope = _nonempty_text(scope, "explanation.attention_scope")
    return Explanation(method, tuple(top_features), tuple(attention_edges), scope)


def load_demo_batch(path: Path = FIXTURE_PATH) -> DemoBatch:
    with path.open(encoding="utf-8") as file:
        batch = _object(json.load(file), "Demo artifact")

    version = batch.get("schema_version")
    if type(version) is not int or version != 1:
        raise ValueError("schema_version phải là 1.")
    source = batch.get("source")
    if source not in ("fixture", "model_export"):
        raise ValueError("source phải là fixture hoặc model_export.")
    model_version = _nonempty_text(batch.get("model_version"), "model_version")
    records = batch.get("cases")
    if not isinstance(records, list) or not records:
        raise ValueError("cases phải có ít nhất một giao dịch.")

    cases = {}
    node_indices = set()
    for index, item in enumerate(records):
        try:
            record = _object(item, "Case")
            tx_id = _uint256(record.get("tx_id"), "tx_id")
            node_idx = _uint256(record.get("node_idx"), "node_idx")
            if tx_id in cases or node_idx in node_indices:
                raise ValueError("tx_id hoặc node_idx bị trùng.")
            label = record.get("predicted_label")
            if label not in ("Licit", "Illicit"):
                raise ValueError("predicted_label phải là Licit hoặc Illicit.")
            time_step = record.get("time_step")
            if time_step is not None:
                time_step = _uint256(time_step, "time_step")
            topology = _object(record.get("topology", {}), "topology")
            risk_score = None
            if "risk_score" in record:
                risk_score = record["risk_score"]
                if type(risk_score) is not int or not 0 <= risk_score <= 100:
                    raise ValueError("risk_score phải là số nguyên từ 0 đến 100.")
            cases[tx_id] = DemoCase(
                tx_id=tx_id,
                node_idx=node_idx,
                predicted_label=label,
                prob_illicit=_probability(record.get("prob_illicit"), "prob_illicit"),
                explanation=_parse_explanation(record.get("explanation")),
                time_step=time_step,
                topology=tuple(
                    (_nonempty_text(name, "topology key"), _finite_number(value, f"topology.{name}"))
                    for name, value in topology.items()
                ),
                exported_risk_score=risk_score,
            )
            node_indices.add(node_idx)
        except ValueError as exc:
            raise ValueError(f"cases[{index}]: {exc}") from exc
    return DemoBatch(source, model_version, cases)
