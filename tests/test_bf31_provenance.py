import numpy as np
from scipy.sparse import csr_matrix
import torch

from models.gat_resnet import GATResNet
from scripts.explain_gat_resnet import explain_node
from scripts.export_bf31_provenance import align_stacking, build_egos, integrate_batch


def test_ig_disjoint_batch_matches_captum_for_each_case():
    torch.manual_seed(31)
    model = GATResNet(hidden_channels=8, heads=2).eval().requires_grad_(False)
    x = torch.randn(6, 165)
    edges = torch.tensor([[0, 1, 1, 2, 3, 4], [1, 0, 2, 1, 4, 3]])
    cases = [0, 2, 3, 5]
    graph = csr_matrix((np.ones(edges.shape[1]), tuple(edges.numpy())), shape=(6, 6))
    members, ego_edges, targets, counts = next(build_egos(graph, cases))
    target, signed, absolute, delta, actual = integrate_batch(
        model, x[members], torch.from_numpy(ego_edges), torch.from_numpy(targets), torch.from_numpy(counts), 16, 4,
    )
    with torch.no_grad():
        logits = model(x, edges)
    torch.testing.assert_close(actual, logits[cases, 1])
    for i, node in enumerate(cases):
        single = explain_node(model, x, edges, node, logits[node, 1], 165, 16)
        entries = sorted(single["features"], key=lambda feature: feature["feature_index"])
        for got, key in [(target, "target_attribution"), (signed, "signed_attribution"),
                         (absolute, "absolute_attribution")]:
            np.testing.assert_allclose(got[i], [entry[key] for entry in entries], atol=3e-6)
        np.testing.assert_allclose(delta[i], single["convergence_delta"], atol=3e-6)


def test_align_stacking_restarts_rank_and_scale_per_snapshot():
    raw = np.array([[0.5, 2, 0.7], [0.9, 4, 0.3], [0.5, 10, 0.8], [0.5, 10, 0.8]], dtype=np.float32)
    got = align_stacking(raw, np.array([35, 35, 36, 36]))
    np.testing.assert_array_equal(got, [[0.5, -1, 1], [1, 1, 0.5], [0.75, 0, 0.75], [0.75, 0, 0.75]])
