"""Export one five-seed TreeSHAP waterfall per BF-28 risk tier."""

import argparse
import json
from pathlib import Path

import matplotlib
import numpy as np
import torch

from scripts.analyze_bf32_xai import MODEL, SEEDS

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import shap


TIERS = (("ALLOW", 0, 39), ("WARN", 40, 74), ("BLOCK", 75, 100))
MAX_DISPLAY = 10


def select_cases(records, tx_ids, node_indices, times, scores):
    """Prefer BF-33 cases with verified metadata, then use the tier's median score."""
    by_id = {int(tx_id): i for i, tx_id in enumerate(tx_ids)}
    for tier, low, high in TIERS:
        candidates = np.flatnonzero((scores >= low) & (scores <= high))
        if not len(candidates):
            raise ValueError(f"No BF-28 test transaction has tier {tier}")
        for record in records:
            if record["is_tampered"] or record["decision_label"] != tier:
                continue
            position = by_id.get(int(record["txId"]))
            if (position is not None
                    and node_indices[position] == record["node_idx"]
                    and times[position] == record["time_step"]
                    and scores[position] == record["risk_score_uint8"]
                    and low <= scores[position] <= high):
                yield tier, position, "BF-33"
                break
        else:
            distance = np.abs(scores[candidates] - np.median(scores[candidates]))
            order = np.lexsort((tx_ids[candidates], times[candidates], distance))
            yield tier, candidates[order[0]], "BF-28 median tier score"


def export_waterfall(path, tier, tx_id, time, score, selection, base, values, features, feature_names):
    explanation = shap.Explanation(values=values, base_values=base, data=features, feature_names=feature_names)
    shap.plots.waterfall(explanation, max_display=MAX_DISPLAY, show=False)
    fig = plt.gcf()
    fig.set_size_inches(10, 7.8)
    fig.subplots_adjust(left=0.36, right=0.95, bottom=0.16, top=0.81)
    fig.suptitle(f"{tier}  |  Transaction {tx_id}", fontsize=17, fontweight="bold", y=0.98)
    fig.text(0.5, 0.925, f"Elliptic test t = {time}  |  Calibrated risk score {score}/100",
             ha="center", fontsize=12)
    fig.text(0.5, 0.041, "Hybrid-3D-174 Random Forest  ·  Mean TreeSHAP across 5 seeds",
             ha="center", fontsize=11)
    fig.text(0.5, 0.016, "SHAP axis: illicit probability before Platt calibration",
             ha="center", fontsize=10)
    fig.savefig(path, dpi=180, bbox_inches="tight", pad_inches=0.16, metadata={
        "Title": f"BF-32 {tier} waterfall for tx {tx_id}",
        "Description": f"t={time}, calibrated risk={score}, case source={selection}, "
                       f"base={base:.8g}, pre-Platt f(x)={base + values.sum():.8g}, "
                       f"max_display={MAX_DISPLAY}",
    })
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shap", type=Path, required=True, help="BF-32 seed-wise Local SHAP NPZ")
    parser.add_argument("--calibrated", type=Path, required=True, help="BF-28 calibrated hybrid artifact")
    parser.add_argument("--screening-records", type=Path, required=True, help="BF-33 screening_records.json")
    parser.add_argument("--output", type=Path, default=Path("outputs/figures"))
    args = parser.parse_args()
    artifact = torch.load(args.calibrated, map_location="cpu", weights_only=True)
    if artifact["selected_model"] != MODEL or tuple(artifact["seeds"]) != SEEDS:
        raise ValueError("Expected BF-28 Hybrid-3D-174_RandomForest seeds 0–4")
    records = json.loads(args.screening_records.read_text(encoding="utf-8-sig"))["screening_records"]
    with np.load(args.shap, allow_pickle=False) as bundle:
        indices, times, tx_ids = bundle["node_indices"], bundle["time_step"], bundle["tx_ids"]
        names = bundle["feature_names"].tolist()
        if (names != list(artifact["feature_names"]) or len(names) != 174
                or tuple(bundle["seeds"]) != SEEDS
                or bundle["model_output"].item() != "uncalibrated_rf_probability"
                or np.any((times < 35) | (times > 49))
                or len(np.unique(tx_ids)) != len(tx_ids)):
            raise ValueError("SHAP inputs must describe the same 174-feature BF-28 test model")
        scores = artifact["risk_score_uint8"][indices].numpy().astype(int)
        codes = artifact["decision_code"][indices].numpy()
        np.testing.assert_array_equal(codes, np.digitize(scores, [40, 75]))
        by_seed, bases = bundle["shap_values_by_seed"], bundle["base_values_by_seed"]
        if by_seed.shape != (len(SEEDS), len(tx_ids), len(names)) or bases.shape != (len(SEEDS),):
            raise ValueError("Incomplete five-seed SHAP or baseline arrays")
        mean_base = float(bases.mean(dtype=np.float64))
        np.testing.assert_allclose(mean_base, bundle["base_value"], rtol=0, atol=1e-7)
        cases = list(select_cases(records, tx_ids, indices, times, scores))
        args.output.mkdir(parents=True, exist_ok=True)
        for tier, row, selection in cases:
            attribution = by_seed[:, row].mean(axis=0, dtype=np.float64)
            np.testing.assert_allclose(attribution, bundle["shap_values"][row], rtol=0, atol=1e-7)
            features = artifact["x_hybrid"][indices[row]].numpy()
            path = args.output / f"shap_waterfall_{tier.lower()}.png"
            export_waterfall(path, tier, tx_ids[row], times[row], scores[row], selection,
                             mean_base, attribution, features, names)
            print(tier, int(tx_ids[row]), int(times[row]), int(scores[row]), selection, path)


if __name__ == "__main__":
    main()
