"""Publish extended, seed-keyed BF-31 outputs and audit against BF-28."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
from scipy.sparse import csr_matrix
from scipy.stats import rankdata
import torch

from models.gat_resnet import GATResNet
from scripts.explain_gat_resnet import explain_node, load_test_graph


STACK_COLUMNS = ("gat_prob_illicit_pct", "gat_logit_margin_z", "gat_entropy_pct")
FEATURES = 165


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def align_stacking(raw, times):
    """Use the BF-28 percentile/standardization recipe within each snapshot."""
    aligned = np.empty_like(raw, dtype=np.float32)
    for t in np.unique(times):
        indices = np.flatnonzero(times == t)
        prob, margin, entropy = raw[indices].T
        aligned[indices, 0] = rankdata(prob, method="average") / len(indices)
        aligned[indices, 1] = (margin - float(margin.mean())) / max(float(margin.std()), 1e-6)
        aligned[indices, 2] = rankdata(entropy, method="average") / len(indices)
    return aligned


def audit_inputs(args, nodes, edge_index):
    tx_to_idx = json.loads(args.mapping.read_text(encoding="utf-8"))
    graph_indices = np.asarray([tx_to_idx[str(tx)] for tx in nodes.tx_id], dtype=np.int64)
    edges = pd.read_csv(args.indexed_edges).iloc[:, :2].to_numpy(dtype=np.int64)
    local = np.full(len(tx_to_idx), -1, dtype=np.int64)
    local[graph_indices] = np.arange(len(graph_indices))
    if edges.min() < 0 or edges.max() >= len(local):
        raise ValueError("Indexed edge endpoints are out of bounds")
    endpoints = local[edges]
    endpoints = endpoints[(endpoints >= 0).all(axis=1)]
    indexed_edges = np.unique(np.concatenate((endpoints, endpoints[:, ::-1])), axis=0)
    np.testing.assert_array_equal(indexed_edges, edge_index.cpu().numpy().T)

    hybrid = torch.load(args.hybrid, weights_only=True, map_location="cpu")
    if tuple(hybrid["feature_names"][-3:]) != STACK_COLUMNS:
        raise ValueError("Unexpected Stage 2 stacking columns")
    reference = hybrid["x_hybrid"][graph_indices, -3:].numpy()
    stacking = torch.load(args.stacking, weights_only=True, map_location="cpu")
    raw = stacking["z_gat_stack_3d"].numpy()
    if raw.shape != (len(local), 3):
        raise ValueError("Expected BF-28's shared 2-D stacking matrix")
    times = nodes.time_step.to_numpy()
    np.testing.assert_allclose(align_stacking(raw[graph_indices], times), reference, rtol=0, atol=1e-6)
    return graph_indices, reference


def build_egos(graph, cases, batch_nodes=5000, batch_cases=256):
    """Yield disjoint batches of induced three-hop neighborhoods in case order."""
    members, targets, edge_parts, counts = [], [], [], []
    offset = 0
    for node in cases:
        reached = {int(node)}
        frontier = reached.copy()
        for _ in range(3):
            frontier = {
                int(dst) for src in frontier
                for dst in graph.indices[graph.indptr[src]:graph.indptr[src + 1]]
            } - reached
            reached |= frontier
        subset = np.asarray(sorted(reached), dtype=np.int64)
        if counts and (offset + len(subset) > batch_nodes or len(counts) >= batch_cases):
            yield np.concatenate(members), np.concatenate(edge_parts, axis=1), np.array(targets), np.array(counts)
            members, targets, edge_parts, counts, offset = [], [], [], [], 0
        subgraph = graph[subset][:, subset].tocoo()
        edge_parts.append(np.stack((subgraph.row, subgraph.col)).astype(np.int64) + offset)
        targets.append(int(subset.searchsorted(node)) + offset)
        members.append(subset)
        counts.append(len(subset))
        offset += len(subset)
    if counts:
        yield np.concatenate(members), np.concatenate(edge_parts, axis=1), np.array(targets), np.array(counts)


def integrate_batch(model, x, edges, targets, counts, steps, alpha_batch):
    """Integrate each target logit independently using disjoint graph copies."""
    points, weights = np.polynomial.legendre.leggauss(steps)
    alphas = x.new_tensor((points + 1) / 2)
    weights = x.new_tensor(weights / 2)
    integrated = torch.zeros_like(x)
    count = len(x)
    for alpha, weight in zip(alphas.split(alpha_batch), weights.split(alpha_batch), strict=True):
        offsets = torch.arange(len(alpha), device=x.device) * count
        repeated = (x.unsqueeze(0) * alpha[:, None, None]).reshape(-1, x.shape[1]).requires_grad_()
        edge_copies = (edges.unsqueeze(0) + offsets[:, None, None]).transpose(0, 1).reshape(2, -1)
        target_copies = targets.unsqueeze(0) + offsets[:, None]
        score = model(repeated, edge_copies)[target_copies, 1].sum()
        gradient, = torch.autograd.grad(score, repeated)
        integrated += (gradient.reshape(len(alpha), *x.shape) * weight[:, None, None]).sum(dim=0)
    attribution = integrated * x
    component = torch.repeat_interleave(torch.arange(len(counts), device=x.device), counts, output_size=count)
    signed = x.new_zeros((len(counts), x.shape[1])).index_add_(0, component, attribution)
    magnitude = torch.zeros_like(signed).index_add_(0, component, attribution.abs())
    with torch.no_grad():
        actual = model(x, edges)[targets, 1]
        baseline = model(torch.zeros_like(x), edges)[targets, 1]
    return attribution[targets], signed, magnitude, signed.sum(dim=1) - (actual - baseline), actual


def export_ig(model, x, edges, cases, logits, node_ids, path, args, label):
    src, dst = edges.cpu().numpy()
    graph = csr_matrix((np.ones(len(src), dtype=np.uint8), (src, dst)), shape=(len(x), len(x)))
    arrays = [np.empty((len(cases), FEATURES), dtype=np.float32) for _ in range(3)]
    deltas = np.empty(len(cases), dtype=np.float32)
    start = 0
    for members, egos, targets, counts in build_egos(graph, cases):
        end = start + len(counts)
        edge_tensor, target_tensor, count_tensor = [
            torch.as_tensor(value, device=x.device) for value in (egos, targets, counts)
        ]
        target, signed, absolute, delta, actual = integrate_batch(
            model, x[members], edge_tensor, target_tensor, count_tensor, args.steps, args.alpha_batch,
        )
        torch.testing.assert_close(actual, logits[cases[start:end], 1], atol=2e-4, rtol=1e-4)
        for dest, value in zip(arrays, (target, signed, absolute), strict=True):
            dest[start:end] = value.detach().cpu().numpy()
        deltas[start:end] = delta.detach().cpu().numpy()
        if end == len(cases) or end // 8192 > start // 8192:
            print(f"{label}: IG {end}/{len(cases)}", flush=True)
        start = end
    for array in [*arrays, deltas]:
        if not np.isfinite(array).all():
            raise ValueError(f"Nonfinite IG in {label}")
    np.savez_compressed(path, tx_id=node_ids[cases], feature_index=np.arange(FEATURES),
                        target_attribution=arrays[0], neighborhood_signed=arrays[1],
                        neighborhood_absolute=arrays[2], convergence_delta=deltas)
    return float(np.max(np.abs(deltas)))


def export_seed(args, seed, x, edges, nodes, graph_indices, reference, root):
    legacy = args.bf31 / f"seed{seed}"
    checkpoint_dir = args.bf31 / "checkpoints" / f"seed{seed}"
    weights = Path("models/best_gat_resnet.pt") if seed == 0 else checkpoint_dir / "best_gat_resnet.pt"
    report = json.loads((legacy / "run.json").read_text(encoding="utf-8"))
    digest = sha256(weights)
    if digest != report["checkpoint_sha256"]:
        raise ValueError(f"Checkpoint hash does not match BF-31 seed {seed}")
    if seed:
        training = json.loads((checkpoint_dir / "training.json").read_text(encoding="utf-8"))
        if training["checkpoint_sha256"] != digest or training["seed"] != seed:
            raise ValueError(f"Training provenance does not match seed {seed}")
    else:
        training = {"seed": 0, "checkpoint_origin": "original BF-23", "checkpoint_sha256": digest,
                    "source": "models/best_gat_resnet.pt", "training_details": "BF-23 notebook"}
    model = GATResNet().to(x.device).eval().requires_grad_(False)
    model.load_state_dict(torch.load(weights, weights_only=True, map_location="cpu"), strict=True)
    with torch.no_grad():
        logits, embeddings, attention = model.forward_with_attention(x, edges)
        prob = logits.softmax(dim=1)
        entropy = -(prob * prob.clamp_min(1e-12).log()).sum(1)
        raw = torch.stack((prob[:, 1], logits[:, 1] - logits[:, 0], entropy), dim=1).cpu().numpy()
    ids = nodes.tx_id.to_numpy()
    aligned = align_stacking(raw, nodes.time_step.to_numpy())
    old = pd.read_csv(legacy / "nodes.csv")
    np.testing.assert_array_equal(old.tx_id, ids)
    np.testing.assert_allclose(old.prob_illicit, raw[:, 0], atol=2e-5, rtol=2e-5)

    seed_dir = root / f"seed{seed}"
    seed_dir.mkdir()
    np.savez_compressed(seed_dir / "stage_provenance.npz", tx_id=ids, node_index=graph_indices,
                        time_step=nodes.time_step.to_numpy(), label=nodes.label.to_numpy(),
                        logits=logits.cpu().numpy(), probabilities=prob.cpu().numpy(), raw_stacking=raw,
                        bf31_test_stacking=aligned, bf28_stage2_stacking=reference, stacking_columns=STACK_COLUMNS,
                        hidden=embeddings.cpu().numpy())
    arrays = {"tx_id": ids}
    for layer, (index, coefficients) in enumerate(attention, 1):
        arrays[f"edge_index_{layer}"] = index.cpu().numpy()
        arrays[f"attention_{layer}"] = coefficients.cpu().numpy()
    np.savez_compressed(seed_dir / "attention_weights.npz", **arrays)

    if args.scope == "all":
        cases = np.arange(len(nodes))
    elif args.scope == "labeled":
        cases = np.flatnonzero(nodes.label.to_numpy() >= 0)
    else:
        cases = pd.Index(ids).get_indexer([case["tx_id"] for case in json.loads((legacy / "explanations.json").read_text())])
    if not len(cases) or (cases < 0).any():
        raise ValueError(f"Seed {seed} has no valid IG case selection")
    # The same target and baseline as Captum are required before writing a batch.
    probe = int(cases[0])
    small = explain_node(model, x, edges, probe, logits[probe, 1], FEATURES, args.steps)
    src, dst = edges.cpu().numpy()
    graph = csr_matrix((np.ones(len(src), dtype=np.uint8), (src, dst)), shape=(len(x), len(x)))
    members, egos, targets, counts = next(build_egos(graph, [probe]))
    direct = integrate_batch(model, x[members], torch.as_tensor(egos, device=x.device),
                             torch.as_tensor(targets, device=x.device), torch.as_tensor(counts, device=x.device),
                             args.steps, args.alpha_batch)
    expected = [row["absolute_attribution"] for row in sorted(small["features"], key=lambda row: row["feature_index"])]
    np.testing.assert_allclose(direct[2][0].detach().cpu().numpy(), expected, atol=0.002, rtol=0.01)
    max_delta = export_ig(model, x, edges, cases, logits, ids, seed_dir / "integrated_gradients.npz", args, f"seed{seed}")
    provenance = {
        "seed": seed, "checkpoint_sha256": digest, "ig_scope": args.scope, "ig_rows": len(cases),
        "ig_steps": args.steps, "max_abs_ig_delta": max_delta, "test_nodes": len(ids),
        "stage1_preprocessing": "BF-23 raw CSV signed log1p + train-only scaler; audited indexed graph",
        "stage2_reference": "BF-28 shared aggregated OOF stacked signals",
        "stage2_mean_absolute_delta_by_column": np.abs(aligned - reference).mean(axis=0).tolist(),
        "stage2_max_absolute_delta_by_column": np.abs(aligned - reference).max(axis=0).tolist(),
    }
    with (seed_dir / "stage_provenance.json").open("x", encoding="utf-8") as record:
        json.dump(provenance, record, indent=2)
    models = root / "checkpoints"
    models.mkdir(exist_ok=True)
    shutil.copyfile(weights, models / f"best_gat_resnet_seed{seed}.pt")
    with (models / f"training_seed{seed}.json").open("x", encoding="utf-8") as record:
        json.dump(training, record, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "bf31", "mapping", "indexed-edges", "hybrid", "stacking", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--scope", choices=["all", "labeled", "cases"], default="all")
    parser.add_argument("--steps", type=int, default=128)
    parser.add_argument("--alpha-batch", type=int, default=8)
    parser.add_argument("--seeds", type=int, choices=range(5), nargs="+", default=list(range(5)))
    args = parser.parse_args()
    if args.output.exists() or args.steps < 2 or args.alpha_batch < 1 or len(set(args.seeds)) != len(args.seeds):
        parser.error("Use a new output directory, valid integration settings and unique seeds")
    x, edges, nodes = load_test_graph(args.data)
    graph_indices, reference = audit_inputs(args, nodes, edges)
    x, edges = x.to(args.device), edges.to(args.device)
    args.output.mkdir(parents=True)
    model_dir = args.output / "checkpoints"
    model_dir.mkdir()
    for seed in args.seeds:
        with TemporaryDirectory(dir=args.output, prefix=".bf31-v2-") as stage:
            root = Path(stage)
            export_seed(args, seed, x, edges, nodes, graph_indices, reference, root)
            for path in (root / "checkpoints").iterdir():
                path.rename(model_dir / path.name)
            (root / f"seed{seed}").rename(args.output / f"seed{seed}")
    print(f"Exported BF-31 provenance to {args.output}")


if __name__ == "__main__":
    main()
