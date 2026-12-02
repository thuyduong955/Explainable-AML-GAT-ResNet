"""Reproduce the BF-23 training runs and save their EMA checkpoints per seed."""

import argparse
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from time import monotonic

import numpy as np
from sklearn.metrics import average_precision_score
import torch
from torch import nn

from models.gat_resnet import GATResNet
from scripts.explain_gat_resnet import load_temporal_graphs


MAX_EPOCHS = 400
FIRST_SELECTION_EPOCH = 80  # Zero-based, as in the BF-23 notebook.
STOP_PATIENCE = 80


def train_seed(seed, train_graph, test_graph, *, device, cuda_offload, bf16=False):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)

    x_train, edges_train, nodes_train = train_graph
    x_test, edges_test, nodes_test = test_graph
    train_labels = torch.as_tensor(nodes_train["label"].to_numpy().copy(), device=device)
    test_labels = nodes_test["label"].to_numpy()
    train_mask = train_labels >= 0
    test_mask = torch.as_tensor(test_labels >= 0, device=device)
    y_true = test_labels[test_labels >= 0]
    if len(np.unique(y_true)) != 2 or train_labels[train_mask].unique().numel() != 2:
        raise ValueError("The training and reference test sets both need labeled licit and illicit nodes")

    model = GATResNet().to(device)
    ema = deepcopy(model).eval().requires_grad_(False)
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.0015, weight_decay=3e-3)
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(optimizer, mode="max", factor=0.5, patience=20)
    criterion = nn.CrossEntropyLoss()
    best_ap, best_epoch, best_state = 0.0, -1, None
    elapsed_start = monotonic()

    for epoch in range(MAX_EPOCHS):
        model.train()
        optimizer.zero_grad()
        saved_tensors = torch.autograd.graph.save_on_cpu(pin_memory=True) if cuda_offload else nullcontext()
        precision = torch.autocast("cuda", dtype=torch.bfloat16) if bf16 else nullcontext()
        with saved_tensors, precision:
            logits = model(x_train, edges_train)
            loss = criterion(logits[train_mask], train_labels[train_mask])
        loss.backward()
        optimizer.step()

        with torch.no_grad():
            for ema_parameter, parameter in zip(ema.parameters(), model.parameters(), strict=True):
                ema_parameter.mul_(0.95).add_(parameter, alpha=1.0 - 0.95)
            for ema_buffer, buffer in zip(ema.buffers(), model.buffers(), strict=True):
                ema_buffer.copy_(buffer)
            probabilities = ema(x_test, edges_test, return_probs=True)[test_mask, 1].cpu().numpy()
        ap = average_precision_score(y_true, probabilities)
        scheduler.step(ap)

        if epoch >= FIRST_SELECTION_EPOCH and ap > best_ap:
            best_ap, best_epoch = ap, epoch
            best_state = {key: value.detach().to(device="cpu", copy=True) for key, value in ema.state_dict().items()}
        if epoch == 0 or (epoch + 1) % 10 == 0:
            print(
                f"seed={seed} epoch={epoch + 1} AP={ap:.6f} best={best_ap:.6f} "
                f"elapsed={monotonic() - elapsed_start:.1f}s",
                flush=True,
            )
        if epoch - max(best_epoch, FIRST_SELECTION_EPOCH - 1) >= STOP_PATIENCE:
            break

    if best_state is None:
        raise RuntimeError(f"Seed {seed} never produced an eligible checkpoint")
    return best_state, {
        "seed": seed,
        "checkpoint_origin": "retrained",
        "protocol": "BF-23 historical test-selected EMA",
        "train_time_steps": [1, 34],
        "selection_time_steps": [35, 49],
        "selection_average_precision": float(best_ap),
        "best_epoch": best_epoch + 1,
        "epochs_run": epoch + 1,
        "device": device,
        "cuda_offload": cuda_offload,
        "training_precision": "bf16_autocast" if bf16 else "float32",
        "torch_version": str(torch.__version__),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path, required=True, help="Root containing per-seed checkpoints")
    parser.add_argument("--seeds", type=int, choices=range(5), nargs="+", default=[1, 2, 3, 4])
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cuda")
    parser.add_argument("--cuda-offload", action="store_true", help="Keep saved activations in host memory")
    parser.add_argument("--bf16", action="store_true", help="Use CUDA BF16 autocast for training")
    args = parser.parse_args()
    if len(set(args.seeds)) != len(args.seeds):
        parser.error("Select each seed once")
    if args.cuda_offload and args.device != "cuda":
        parser.error("--cuda-offload requires --device cuda")
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA is unavailable. Use a CUDA build of PyTorch or choose --device cpu")
    if args.bf16 and (args.device != "cuda" or not torch.cuda.is_bf16_supported()):
        parser.error("--bf16 requires CUDA hardware with BF16 support")
    for seed in args.seeds:
        if (args.output / f"seed{seed}").exists():
            parser.error(f"Output for seed {seed} already exists")

    args.output.mkdir(parents=True, exist_ok=True)
    print("Loading the original BF-23 train/test graphs", flush=True)
    train_graph, test_graph = [
        (x.to(args.device), edges.to(args.device), nodes)
        for x, edges, nodes in load_temporal_graphs(args.data_dir, include_train=True)
    ]
    for seed in args.seeds:
        best_state, record = train_seed(
            seed, train_graph, test_graph, device=args.device, cuda_offload=args.cuda_offload, bf16=args.bf16,
        )
        seed_dir = args.output / f"seed{seed}"
        with TemporaryDirectory(dir=args.output, prefix=".bf31-") as temporary:
            stage = Path(temporary) / "checkpoint"
            stage.mkdir()
            weights = stage / "best_gat_resnet.pt"
            torch.save(best_state, weights)
            with weights.open("rb") as checkpoint:
                record["checkpoint_sha256"] = hashlib.file_digest(checkpoint, "sha256").hexdigest()
            (stage / "training.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
            stage.rename(seed_dir.resolve())
        print(f"Saved seed {seed} checkpoint to {seed_dir}", flush=True)


if __name__ == "__main__":
    main()
