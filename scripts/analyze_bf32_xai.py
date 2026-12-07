"""Assemble BF-32 TreeSHAP artifacts and compare them with BF-31 explanations."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import matplotlib
import numpy as np
import pandas as pd
from scipy.stats import spearmanr
import torch

from models.gat_resnet import GATResNet
from scripts.explain_gat_resnet import explain_node, load_test_graph

matplotlib.use("Agg")
import matplotlib.pyplot as plt


SEEDS = tuple(range(5))
RAW_FEATURES = tuple(
    [f"local_feat_{i}" for i in range(1, 94)] + [f"agg_feat_{i}" for i in range(1, 73)]
)
MODEL = "Hybrid-3D-174_RandomForest"


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def assemble_shap(source, calibrated, nodes, output):
    paths = [source / f"shap_seed_{seed}.npz" for seed in SEEDS]
    paths.extend([source / "hybrid_shap_test.npz", source / "txid_to_idx.json", calibrated])
    hashes = {path.name: file_hash(path) for path in paths}
    artifact = torch.load(calibrated, map_location="cpu", weights_only=True)
    if artifact["selected_model"] != MODEL or tuple(artifact["seeds"]) != SEEDS:
        raise ValueError("Expected the selected BF-28 Random Forest and seed order 0–4")
    names = tuple(artifact["feature_names"])
    if len(set(names)) != 174 or names[1:166] != RAW_FEATURES:
        raise ValueError("Unexpected order or names of the 174 hybrid features")
    mapping = json.loads((source / "txid_to_idx.json").read_text(encoding="utf-8"))
    tx_by_index = {int(index): int(tx_id) for tx_id, index in mapping.items()}
    if sorted(tx_by_index) != list(range(len(mapping))):
        raise ValueError("Elliptic node indices must be contiguous and unique")

    with np.load(source / "hybrid_shap_test.npz", allow_pickle=False) as bundle:
        node_index = bundle["tx_ids"]
        labels, times = bundle["y_true"], bundle["time_step"]
        mean_reference = bundle["shap_values"]
        if tuple(bundle["seeds"]) != SEEDS:
            raise ValueError("Unexpected seed order in aggregate SHAP export")
    tx_ids = np.array([tx_by_index[int(index)] for index in node_index], dtype=np.int64)
    observed = nodes.set_index("tx_id")
    labeled = observed.index[observed.label >= 0]
    if len(np.unique(tx_ids)) != len(tx_ids) or set(tx_ids) != set(labeled):
        raise ValueError("Mapped SHAP transactions differ from the BF-31 labeled test set")
    observed = observed.loc[tx_ids]
    np.testing.assert_array_equal(observed["label"], labels)
    np.testing.assert_array_equal(observed["time_step"], times)
    matrix = artifact["x_hybrid"]
    if tuple(matrix.shape) != (len(mapping), len(names)):
        raise ValueError("The hybrid matrix does not match the Elliptic mapping")
    values = matrix[node_index].numpy()
    if not np.isfinite(values).all():
        raise ValueError("The hybrid test features must be finite")

    per_seed, train_means, base_values, residuals = [], [], [], []
    for path in paths[:len(SEEDS)]:
        with np.load(path, allow_pickle=False) as seed:
            sv_train, sv_test = seed["sv_train"], seed["sv_test"]
            if sv_train.shape != (29894, len(names)) or sv_test.shape != (len(tx_ids), len(names)):
                raise ValueError(f"Unexpected SHAP matrix shape in {path.name}")
            if not np.isfinite(sv_train).all() or not np.isfinite(sv_test).all():
                raise ValueError(f"Non-finite SHAP values in {path.name}")
            per_seed.append(sv_test.astype(np.float32, copy=False))
            train_means.append(np.abs(sv_train.astype(np.float64)).mean(axis=0))
            base_values.append(float(seed["base_value"]))
            residuals.append(float(seed["additivity_err"]))
    shap_by_seed = np.stack(per_seed)
    mean = shap_by_seed.mean(axis=0, dtype=np.float64).astype(np.float32)
    np.testing.assert_allclose(mean, mean_reference, rtol=0, atol=1e-7)
    np.savez_compressed(
        output / "data/hybrid_shap_test.npz", shap_values=mean, shap_values_by_seed=shap_by_seed,
        base_value=np.float32(np.mean(base_values)), base_values_by_seed=np.asarray(base_values, dtype=np.float32),
        tx_ids=tx_ids, node_indices=node_index, time_step=times, y_true=labels,
        feature_names=np.asarray(names), seeds=np.asarray(SEEDS), model_output="uncalibrated_rf_probability",
    )

    groups = ["Raw_Elliptic_166"] * 166 + ["NetworkX_Topo_5"] * 5 + ["GAT_OOF_Stack"] * 3
    train_means = np.asarray(train_means)
    average = train_means.mean(axis=0)
    ranking = pd.DataFrame({
        "feature": names, "modality": groups, "mean_abs_shap_train": average,
        "std_abs_shap_train": train_means.std(axis=0, ddof=1),
        "importance_share_pct": 100 * average / average.sum(),
    }).sort_values("mean_abs_shap_train", ascending=False, kind="stable").reset_index(drop=True)
    ranking.insert(0, "rank", np.arange(1, len(ranking) + 1))
    ranking.to_csv(output / "data/hybrid_shap_ranking.csv", index=False)
    shares = ranking.groupby("modality")["importance_share_pct"].sum().to_dict()
    plot_beeswarm(names, mean, values, ranking["feature"].head(20), output / "outputs/figures/shap_summary_hybrid.png")
    return tx_ids, shap_by_seed, shares, hashes, residuals


def plot_beeswarm(names, shap, values, top_features, path):
    fig, axis = plt.subplots(figsize=(10, 8.2))
    extent = float(np.max(np.abs(shap[:, [names.index(f) for f in top_features]])))
    for row, name in enumerate(top_features):
        col = names.index(name)
        contribution = shap[:, col]
        feature = values[:, col]
        lower, upper = np.quantile(feature, [0.05, 0.95])
        color = np.clip((feature - lower) / (upper - lower), 0, 1) if upper > lower else np.full(len(feature), 0.5)
        # Pack each horizontal bin around its feature row.
        bins = np.floor(contribution / (max(extent, 1e-8) / 120)).astype(int)
        offsets = np.zeros(len(contribution))
        bin_order = np.argsort(bins, kind="stable")
        for indices in np.split(bin_order, np.flatnonzero(np.diff(bins[bin_order])) + 1):
            packed = np.arange(len(indices))
            offsets[indices] = np.where(packed % 2 == 0, 1, -1) * ((packed + 1) // 2)
        offsets *= 0.36 / max(np.max(np.abs(offsets)), 1)
        points = axis.scatter(contribution, row + offsets, c=color, cmap="coolwarm", vmin=0, vmax=1,
                              s=4, alpha=0.58, linewidths=0)
    axis.axvline(0, color="#77818d", linewidth=0.8)
    axis.set_yticks(range(len(top_features)), top_features)
    axis.invert_yaxis()
    axis.set_xlabel("Mean five-seed TreeSHAP contribution to raw RF probability")
    axis.set_title("Hybrid-3D-174 Random Forest · top 20 features")
    scale = fig.colorbar(points, ax=axis, shrink=0.7, ticks=[0, 1])
    scale.ax.set_yticklabels(["Low", "High"])
    scale.set_label("Feature value within each row")
    fig.tight_layout()
    fig.savefig(path, dpi=170)
    plt.close(fig)


def stable_ranks(values):
    order = np.argsort(-values, kind="stable")
    ranks = np.empty(len(order), dtype=int)
    ranks[order] = np.arange(1, len(order) + 1)
    return ranks


def compare(bf31, x, edges, nodes, tx_ids, shap_by_seed, output):
    node_by_tx = {int(tx_id): i for i, tx_id in enumerate(nodes.tx_id)}
    shap_by_tx = {int(tx_id): i for i, tx_id in enumerate(tx_ids)}
    rows, features, incoming, skipped, hashes = [], [], [], [], {}
    for seed in SEEDS:
        folder = bf31 / f"seed{seed}"
        report = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        weights = Path("models/best_gat_resnet.pt") if seed == 0 else bf31 / "checkpoints" / f"seed{seed}" / "best_gat_resnet.pt"
        hashes[f"bf31_seed{seed}"] = file_hash(weights)
        if hashes[f"bf31_seed{seed}"] != report["checkpoint_sha256"]:
            raise ValueError(f"Checkpoint does not match the BF-31 export for seed {seed}")
        model = GATResNet().eval().requires_grad_(False)
        model.load_state_dict(torch.load(weights, map_location="cpu", weights_only=True), strict=True)
        with torch.no_grad():
            logits = model(x, edges)
        attention = pd.read_csv(folder / "attention.csv", usecols=[
            "src_tx_id", "dst_tx_id", "layer", "head", "attention", "is_self_loop",
        ])
        cases = json.loads((folder / "explanations.json").read_text(encoding="utf-8"))
        for case in cases:
            tx_id = int(case["tx_id"])
            if tx_id not in shap_by_tx:
                skipped.append({"seed": seed, "tx_id": tx_id, "reason": "missing_labeled_test_shap"})
                continue
            node = node_by_tx[tx_id]
            # Recompute all raw-feature attributions on the exact BF-31 checkpoint and case.
            ig = explain_node(model, x, edges, node, logits[node, 1], len(RAW_FEATURES), report["integration_steps"])
            entries = sorted(ig["features"], key=lambda f: f["feature_index"])
            tree = shap_by_seed[seed, shap_by_tx[tx_id], 1:166]
            magnitude = np.asarray([f["absolute_attribution"] for f in entries])
            target = np.asarray([f["target_attribution"] for f in entries])
            tree_rank, ig_rank = stable_ranks(np.abs(tree)), stable_ranks(magnitude)
            rows.append({
                "seed": seed, "tx_id": tx_id, "label": int(nodes.iloc[node].label),
                "time_step": int(nodes.iloc[node].time_step),
                "spearman_neighborhood": spearmanr(np.abs(tree), magnitude).statistic,
                "spearman_target": spearmanr(np.abs(tree), np.abs(target)).statistic,
                "top5_overlap_count": int(np.sum((tree_rank <= 5) & (ig_rank <= 5))),
                "top10_overlap_count": int(np.sum((tree_rank <= 10) & (ig_rank <= 10))),
                "ig_convergence_delta": ig["convergence_delta"],
            })
            for j, name in enumerate(RAW_FEATURES):
                features.append({
                    "seed": seed, "tx_id": tx_id, "feature": name, "tree_shap": tree[j],
                    "ig_neighborhood_abs": magnitude[j], "ig_target": target[j],
                    "tree_shap_rank": tree_rank[j], "ig_rank": ig_rank[j],
                })
            selected = attention[(attention.dst_tx_id == tx_id) & ~attention.is_self_loop]
            selected = selected.sort_values(["layer", "head", "attention", "src_tx_id"],
                                            ascending=[True, True, False, True]).groupby(["layer", "head"]).head(5)
            incoming.append(selected.assign(seed=seed))
        print(f"Compared seed {seed}", flush=True)
    if not rows:
        raise ValueError("No BF-31 cases match the labeled TreeSHAP test set")
    result = pd.DataFrame(rows)
    result.to_csv(output / "data/bf32_shap_ig_comparison.csv", index=False)
    pd.DataFrame(features).to_csv(output / "data/bf32_feature_comparison.csv", index=False)
    pd.DataFrame(skipped, columns=["seed", "tx_id", "reason"]).to_csv(output / "data/bf32_unmatched_cases.csv", index=False)
    pd.concat(incoming, ignore_index=True).to_csv(output / "data/bf32_attention_context.csv", index=False)
    return result, skipped, hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--bf31", type=Path, required=True)
    parser.add_argument("--calibrated", type=Path, required=True)
    parser.add_argument("--elliptic", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    x, edges, nodes = load_test_graph(args.elliptic)
    with TemporaryDirectory(dir=args.output.parent, prefix=".bf32-") as directory:
        output = Path(directory) / "export"
        (output / "data").mkdir(parents=True)
        (output / "outputs/figures").mkdir(parents=True)
        ids, shap, shares, hashes, residuals = assemble_shap(args.source, args.calibrated, nodes, output)
        result, skipped, checkpoints = compare(args.bf31, x, edges, nodes, ids, shap, output)
        summary = {
            "model": MODEL, "seeds": SEEDS, "labeled_test_nodes": len(ids),
            "test_shape_by_seed": list(shap.shape), "modality_share_pct": shares,
            "shap_additivity_max_errors_by_seed": residuals,
            "paired_cases": len(result), "unique_paired_transactions": int(result.tx_id.nunique()),
            "unmatched_cases": len(skipped), "common_features": len(RAW_FEATURES),
            "mean_spearman_neighborhood": result.spearman_neighborhood.mean(),
            "mean_spearman_target": result.spearman_target.mean(),
            "mean_top5_overlap_count": result.top5_overlap_count.mean(),
            "mean_top10_overlap_count": result.top10_overlap_count.mean(),
            "source_sha256": hashes | checkpoints,
        }
        (output / "data/bf32_summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
        output.rename(args.output.resolve())
    print(f"Exported BF-32 to {args.output}")


if __name__ == "__main__":
    main()
