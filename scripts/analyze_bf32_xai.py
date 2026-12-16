"""Assemble BF-32 TreeSHAP artifacts (Hybrid-1D-172) and compare them with BF-31 explanations."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import matplotlib
import numpy as np
import pandas as pd
from scipy.stats import rankdata
import torch

matplotlib.use("Agg")
import matplotlib.pyplot as plt


SEEDS = tuple(range(5))
RAW_FEATURES = tuple(
    [f"local_feat_{i}" for i in range(1, 94)] + [f"agg_feat_{i}" for i in range(1, 73)]
)
TOPO_FEATURES = (
    "in_degree_scaled",
    "out_degree_scaled",
    "in_out_ratio_scaled",
    "pagerank_scaled",
    "clustering_scaled",
)
GAT_FEATURES = ("gat_prob_illicit_pct",)
EXPECTED_FEATURES = 1 + len(RAW_FEATURES) + len(TOPO_FEATURES) + len(GAT_FEATURES)  # 172
MODEL = "Hybrid-1D-172_RandomForest"
IG_DELTA_THRESHOLD = 0.01


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def assemble_shap(source, calibrated, nodes, output, stacking_path=None):
    paths = [source / f"shap_seed_{seed}.npz" for seed in SEEDS]
    paths.extend([source / "hybrid_shap_test.npz", source / "txid_to_idx.json", calibrated])
    if stacking_path is not None:
        paths.append(stacking_path)
    hashes = {path.name: file_hash(path) for path in paths}

    artifact = torch.load(calibrated, map_location="cpu", weights_only=True)
    if artifact["selected_model"] != MODEL or tuple(artifact["seeds"]) != SEEDS:
        raise ValueError("Expected the selected BF-28 Hybrid-1D-172 Random Forest and seed order 0–4")
    names = tuple(artifact["feature_names"])
    if (len(names) != EXPECTED_FEATURES
            or names[0] != "time_step"
            or names[1:166] != RAW_FEATURES
            or names[166:171] != TOPO_FEATURES
            or names[171:] != GAT_FEATURES):
        raise ValueError("Unexpected order or names of the 172 hybrid features")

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

    if stacking_path is not None:
        stack_bundle = torch.load(stacking_path, map_location="cpu", weights_only=True)
        z_1d = stack_bundle["z_gat_stack_1d"].numpy()
        np.testing.assert_allclose(z_1d[node_index], values[:, -1:], rtol=0, atol=1e-6)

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
        output / "data/hybrid_shap_test.npz",
        shap_values=mean,
        shap_values_by_seed=shap_by_seed,
        base_value=np.float32(np.mean(base_values)),
        base_values_by_seed=np.asarray(base_values, dtype=np.float32),
        tx_ids=tx_ids,
        node_indices=node_index,
        time_step=times,
        y_true=labels,
        feature_names=np.asarray(names),
        seeds=np.asarray(SEEDS),
        model_output="uncalibrated_rf_probability",
    )

    groups = ["Raw_Elliptic_166"] * 166 + ["NetworkX_Topo_5"] * 5 + ["GAT_OOF_Stack"] * 1
    train_means = np.asarray(train_means)
    average = train_means.mean(axis=0)
    ranking = pd.DataFrame({
        "feature": names,
        "modality": groups,
        "mean_abs_shap_train": average,
        "std_abs_shap_train": train_means.std(axis=0, ddof=1),
        "importance_share_pct": 100 * average / average.sum(),
    }).sort_values("mean_abs_shap_train", ascending=False, kind="stable").reset_index(drop=True)
    ranking.insert(0, "rank", np.arange(1, len(ranking) + 1))
    ranking.to_csv(output / "data/hybrid_shap_ranking.csv", index=False)
    shares = ranking.groupby("modality")["importance_share_pct"].sum().to_dict()
    plot_beeswarm(names, mean, values, ranking["feature"].head(20), output / "outputs/figures/shap_summary_hybrid.png")
    return tx_ids, shap_by_seed, values[:, -1:], shares, hashes, residuals


def plot_beeswarm(names, shap, values, top_features, path):
    fig, axis = plt.subplots(figsize=(10, 8.2))
    extent = float(np.max(np.abs(shap[:, [names.index(f) for f in top_features]])))
    for row, name in enumerate(top_features):
        col = names.index(name)
        contribution = shap[:, col]
        feature = values[:, col]
        lower, upper = np.quantile(feature, [0.05, 0.95])
        color = np.clip((feature - lower) / (upper - lower), 0, 1) if upper > lower else np.full(len(feature), 0.5)
        bins = np.floor(contribution / (max(extent, 1e-8) / 120)).astype(int)
        offsets = np.zeros(len(contribution))
        bin_order = np.argsort(bins, kind="stable")
        for indices in np.split(bin_order, np.flatnonzero(np.diff(bins[bin_order])) + 1):
            packed = np.arange(len(indices))
            offsets[indices] = np.where(packed % 2 == 0, 1, -1) * ((packed + 1) // 2)
        offsets *= 0.36 / max(np.max(np.abs(offsets)), 1)
        points = axis.scatter(
            contribution, row + offsets, c=color, cmap="coolwarm", vmin=0, vmax=1,
            s=4, alpha=0.58, linewidths=0,
        )
    axis.axvline(0, color="#77818d", linewidth=0.8)
    axis.set_yticks(range(len(top_features)), top_features)
    axis.invert_yaxis()
    axis.set_xlabel("Mean five-seed TreeSHAP contribution to raw RF probability")
    axis.set_title("Hybrid-1D-172 Random Forest · top 20 features")
    scale = fig.colorbar(points, ax=axis, shrink=0.7, ticks=[0, 1])
    scale.ax.set_yticklabels(["Low", "High"])
    scale.set_label("Feature value within each row")
    fig.tight_layout()
    fig.savefig(path, dpi=170)
    plt.close(fig)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def seed_inputs(roots, seed):
    folders = [root / f"seed{seed}" for root in roots if (root / f"seed{seed}").is_dir()]
    if len(folders) != 1:
        raise ValueError(f"Expected one BF-31 directory for seed {seed}, found {len(folders)}")
    folder, = folders
    full = folder / "integrated_gradients.npz"
    if full.is_file():
        return folder, folder / "stage_provenance.json", [full]
    manifest = folder / "stage_provenance_all_test.json"
    parts = sorted(read_json(manifest)["ig_files"], key=lambda item: item["start_row_inclusive"])
    cursor = 0
    for part in parts:
        if part["start_row_inclusive"] != cursor or part["end_row_exclusive"] <= cursor:
            raise ValueError(f"Invalid IG row ranges for seed {seed}")
        cursor = part["end_row_exclusive"]
    if cursor != read_json(manifest)["ig_rows"] or not parts:
        raise ValueError(f"Incomplete IG row ranges for seed {seed}")
    return folder, manifest, [folder / part["file"] for part in parts]


def load_ig(paths, rows):
    keys = ("tx_id", "target_attribution", "neighborhood_absolute", "convergence_delta")
    arrays = {key: [] for key in keys}
    for path in paths:
        with np.load(path, allow_pickle=False) as data:
            count = len(data["tx_id"])
            np.testing.assert_array_equal(data["feature_index"], np.arange(len(RAW_FEATURES)))
            for key in keys:
                values = data[key]
                expected = (count, len(RAW_FEATURES)) if "attribution" in key or key == "neighborhood_absolute" else (count,)
                if values.shape != expected or not np.isfinite(values).all():
                    raise ValueError(f"Invalid {key} in {path.name}")
                arrays[key].append(values)
    merged = {key: np.concatenate(value) for key, value in arrays.items()}
    if len(merged["tx_id"]) != rows or np.any(merged["neighborhood_absolute"] < 0):
        raise ValueError("Unexpected BF-31 attribution coverage or magnitude")
    return merged


def row_spearman(left, right):
    def centered_ranks(values):
        ranks = rankdata(values, axis=1)
        return ranks - ranks.mean(axis=1, keepdims=True)

    left, right = centered_ranks(left), centered_ranks(right)
    norm = np.linalg.norm(left, axis=1) * np.linalg.norm(right, axis=1)
    return np.divide(
        np.einsum("ij,ij->i", left, right),
        norm,
        out=np.full(len(left), np.nan),
        where=norm > 0,
    )


def stable_ranks(values):
    order = np.argsort(-values, axis=1, kind="stable")
    ranks = np.empty_like(order)
    np.put_along_axis(ranks, order, np.arange(1, values.shape[1] + 1)[None, :], axis=1)
    return ranks


def write_attention(path, seed, ids, selected, directory):
    kept = np.zeros(len(ids), dtype=bool)
    kept[selected] = True
    output = directory / "bf32_attention_context.csv.gz"
    summaries = []
    with np.load(path, allow_pickle=False) as data:
        np.testing.assert_array_equal(data["tx_id"], ids)
        for layer, heads in enumerate((4, 4, 1), start=1):
            src, dst = data[f"edge_index_{layer}"]
            weights = data[f"attention_{layer}"]
            if (weights.shape != (len(src), heads)
                    or np.any((src < 0) | (src >= len(ids)) | (dst < 0) | (dst >= len(ids)))
                    or not np.isfinite(weights).all()
                    or np.any(weights < 0)):
                raise ValueError(f"Invalid attention for seed {seed}, layer {layer}")
            mask = kept[dst] & (src != dst)
            src, dst, weights = src[mask], dst[mask], weights[mask]
            for head in range(heads):
                frame = pd.DataFrame({"src_tx_id": ids[src], "dst_tx_id": ids[dst], "attention": weights[:, head]})
                frame = frame.sort_values(["dst_tx_id", "attention", "src_tx_id"], ascending=[True, False, True])
                top = frame.groupby("dst_tx_id", sort=False).head(5).assign(seed=seed, layer=layer, head=head)
                header = not output.exists()
                top[["seed", "layer", "head", "src_tx_id", "dst_tx_id", "attention"]].to_csv(
                    output, mode="a", header=header, index=False, compression="gzip", float_format="%.9g",
                )
                summaries.append({
                    "seed": seed,
                    "layer": layer,
                    "head": head,
                    "transactions_with_incoming_edges": top.dst_tx_id.nunique(),
                    "exported_edges": len(top),
                })
    return summaries


def comparison_metrics(frame):
    columns = ("spearman_neighborhood", "spearman_target", "top5_overlap_count", "top10_overlap_count")
    result = {"paired_cases": len(frame)}
    for name in columns:
        valid = frame[name].dropna()
        result[f"mean_{name}"] = float(valid.mean()) if len(valid) else None
    for name in columns[:2]:
        result[f"defined_{name}"] = int(frame[name].count())
    return result


def compare(args, nodes, ids, shap_by_seed, stage2_reference, directory):
    rows, features, attention, hashes = [], [], [], {}
    stacking_audit = {}
    observed = nodes.set_index("tx_id").loc[ids]
    for seed in SEEDS:
        folder, manifest_path, paths = seed_inputs(args.bf31, seed)
        manifest = read_json(manifest_path)
        if manifest["seed"] != seed or manifest["ig_scope"] != "all" or manifest["ig_rows"] != len(nodes):
            raise ValueError(f"BF-31 seed {seed} requires a full-test export")
        checkpoint_dir = args.checkpoints or folder.parent / "checkpoints"
        checkpoint = checkpoint_dir / f"best_gat_resnet_seed{seed}.pt"
        training_file = checkpoint_dir / f"training_seed{seed}.json"
        training = read_json(training_file)
        digest = file_hash(checkpoint)
        if training["seed"] != seed or digest != training["checkpoint_sha256"] or digest != manifest["checkpoint_sha256"]:
            raise ValueError(f"Checkpoint does not match the BF-31 export for seed {seed}")

        with np.load(folder / "stage_provenance.npz", allow_pickle=False) as stage:
            seed_ids = stage["tx_id"]
            np.testing.assert_array_equal(seed_ids, nodes["tx_id"])
            np.testing.assert_array_equal(stage["label"], nodes["label"])
            np.testing.assert_array_equal(stage["time_step"], nodes["time_step"])
            positions = pd.Index(seed_ids).get_indexer(ids)
            if (positions < 0).any():
                raise ValueError(f"Missing BF-31 transactions in seed {seed}")

            # Column 0 of bf28_stage2_stacking corresponds to gat_prob_illicit_pct
            bf31_stage2_1d = stage["bf28_stage2_stacking"][positions, :stage2_reference.shape[1]]
            max_diff = float(np.max(np.abs(bf31_stage2_1d.astype(np.float64) - stage2_reference.astype(np.float64))))
            exact_match = bool(np.array_equal(bf31_stage2_1d, stage2_reference))
            stacking_audit[str(seed)] = {
                "exact_match_with_bf31_provenance": exact_match,
                "max_abs_diff": max_diff,
            }
            if not exact_match:
                print(
                    f"[Note] Seed {seed}: BF-31 stage_provenance.npz bf28_stage2_stacking[:, 0] differs from "
                    f"172-d artifact (max_abs_diff={max_diff:.6g}) due to updated Stage-1 OOF stacking.",
                    flush=True,
                )

        ig = load_ig(paths, len(nodes))
        np.testing.assert_array_equal(ig["tx_id"], seed_ids)
        tree = np.abs(shap_by_seed[seed, :, 1:166])
        target = np.abs(ig["target_attribution"][positions])
        neighborhood = ig["neighborhood_absolute"][positions]
        delta = ig["convergence_delta"][positions]
        tree_rank, ig_rank = stable_ranks(tree), stable_ranks(neighborhood)
        rows.append(pd.DataFrame({
            "seed": seed,
            "tx_id": ids,
            "label": observed["label"].to_numpy(),
            "time_step": observed["time_step"].to_numpy(),
            "spearman_neighborhood": row_spearman(tree, neighborhood),
            "spearman_target": row_spearman(tree, target),
            "top5_overlap_count": ((tree_rank <= 5) & (ig_rank <= 5)).sum(axis=1),
            "top10_overlap_count": ((tree_rank <= 10) & (ig_rank <= 10)).sum(axis=1),
            "ig_convergence_delta": delta,
            "ig_abs_delta_gt_threshold": np.abs(delta) > IG_DELTA_THRESHOLD,
        }))
        features.append(pd.DataFrame({
            "seed": seed,
            "feature": RAW_FEATURES,
            "mean_abs_tree_shap": tree.mean(axis=0),
            "mean_abs_ig_target": target.mean(axis=0),
            "mean_abs_ig_neighborhood": neighborhood.mean(axis=0),
            "mean_tree_shap_rank": tree_rank.mean(axis=0),
            "mean_ig_neighborhood_rank": ig_rank.mean(axis=0),
        }))
        attention_path = folder / "attention_weights.npz"
        attention.extend(write_attention(attention_path, seed, seed_ids, positions, directory))
        sources = [manifest_path, folder / "stage_provenance.npz", attention_path, training_file, *paths]
        hashes.update({f"bf31_seed{seed}/{p.name}": file_hash(p) for p in sources})
        hashes[f"bf31_seed{seed}/checkpoint"] = digest
        print(f"Compared seed {seed}: {len(ids):,} transactions", flush=True)

    result = pd.concat(rows, ignore_index=True)
    result.to_csv(directory / "bf32_shap_ig_comparison.csv", index=False, float_format="%.9g")
    pd.concat(features, ignore_index=True).to_csv(directory / "bf32_feature_comparison.csv", index=False)
    pd.DataFrame(attention).to_csv(directory / "bf32_attention_context.csv", index=False)
    unmatched = nodes.loc[~nodes.tx_id.isin(ids), ["tx_id", "label", "time_step"]]
    unmatched.assign(reason="missing_labeled_test_shap").to_csv(directory / "bf32_unmatched_cases.csv", index=False)
    return result, len(unmatched), hashes, stacking_audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--bf31", type=Path, nargs="+", required=True)
    parser.add_argument("--checkpoints", type=Path, help="Shared directory for BF-31 checkpoint and training files")
    parser.add_argument("--calibrated", type=Path, required=True)
    parser.add_argument("--stacking", type=Path, help="Optional path to BF-28 elliptic_gat_oof_stacking.pt")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Choose a new output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    seed_zero, _, _ = seed_inputs(args.bf31, 0)
    with np.load(seed_zero / "stage_provenance.npz", allow_pickle=False) as stage:
        nodes = pd.DataFrame({key: stage[key] for key in ("tx_id", "label", "time_step")})
    if nodes.tx_id.duplicated().any() or set(nodes.time_step) != set(range(35, 50)):
        raise ValueError("Expected unique BF-31 transactions covering test time steps 35–49")

    with TemporaryDirectory(dir=args.output.parent, prefix=".bf32-") as directory:
        output = Path(directory) / "export"
        (output / "data").mkdir(parents=True)
        (output / "outputs/figures").mkdir(parents=True)
        ids, shap, stack, shares, hashes, residuals = assemble_shap(
            args.source, args.calibrated, nodes, output, stacking_path=args.stacking
        )
        result, unmatched, checkpoints, stacking_audit = compare(args, nodes, ids, shap, stack, output / "data")
        flagged = result.ig_abs_delta_gt_threshold
        summary = {
            "model": MODEL,
            "feature_count": EXPECTED_FEATURES,
            "seeds": SEEDS,
            "test_nodes": len(nodes),
            "labeled_test_nodes": len(ids),
            "test_shape_by_seed": list(shap.shape),
            "modality_share_pct": shares,
            "shap_additivity_max_errors_by_seed": residuals,
            "shap_scope": "BF-28 labeled test transactions, t=35..49",
            "matching": "same transaction ID and run seed, distinct Stage 1 and Stage 2 models",
            "stage2_stacking_col0_audit": stacking_audit,
            "unique_paired_transactions": len(ids),
            "unmatched_test_transactions": unmatched,
            "common_features": len(RAW_FEATURES),
            **comparison_metrics(result),
            "metrics_by_seed": {str(seed): comparison_metrics(frame) for seed, frame in result.groupby("seed")},
            "ig_abs_delta_threshold": IG_DELTA_THRESHOLD,
            "ig_abs_delta_gt_threshold": int(flagged.sum()),
            "sensitivity_without_flagged_rows": comparison_metrics(result.loc[~flagged]),
            "source_sha256": hashes | checkpoints,
        }
        (output / "data/bf32_summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
        output.rename(args.output.resolve())
    print(f"Exported BF-32 to {args.output}")


if __name__ == "__main__":
    main()