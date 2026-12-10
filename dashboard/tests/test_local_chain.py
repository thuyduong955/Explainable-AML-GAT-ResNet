from datetime import datetime
from pathlib import Path

import pytest

from dashboard import chain
from dashboard.artifacts import BF25_PATH, FIXTURE_PATH


AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


@pytest.mark.parametrize(
    ("artifact", "expected"),
    [
        (FIXTURE_PATH, [(900001, 12, 0, "ALLOW"), (900002, 55, 1, "WARN"), (900003, 91, 2, "BLOCK")]),
        (BF25_PATH, [(880701, 100, 2, "BLOCK")]),
    ],
    ids=["fixture-tiers", "bf25-export"],
)
def test_dashboard_records_and_verifies_onchain(monkeypatch, artifact, expected):
    if not chain.bridge_available():
        pytest.skip("Requires scripts/ape_bridge.py from BF-26")
    pytest.importorskip("ape")
    pytest.importorskip("ape_vyper")
    from ape import networks, project

    monkeypatch.setenv("BF27_DEMO_PATH", str(artifact))
    app = AppTest.from_file(str(APP_PATH), default_timeout=30).run()

    for tx_id, score, _, label in expected:
        app.selectbox(key="tx_id").select(tx_id).run()
        app.button(key="analyze").click().run()
        app.button(key="write_chain").click().run()

        assert not app.exception and not app.error
        assert app.metric[0].value == f"{score}/100"
        assert app.success[0].value == f"Đã xác nhận: {label}"

    app.run()
    submissions = {item.tx_id: item for item in app.session_state["chain_submissions"].values()}
    contract_address = app.session_state["contract_address"]
    with networks.parse_network_choice(chain.LOCAL_NETWORK) as provider:
        contract = project.AMLGatekeeper.at(contract_address)
        assert contract.total_assessed() == len(expected)
        for tx_id, score, decision, _ in expected:
            result = submissions[tx_id]
            assessment = contract.get_tx_assessment(tx_id)
            assert assessment.assessed
            assert (assessment.risk_score, assessment.decision) == (score, decision)
            assert datetime.fromisoformat(result.timestamp_utc).timestamp() == assessment.timestamp
            receipt = provider.get_receipt(result.tx_hash)
            event, = receipt.decode_logs(contract.RiskScoreUpdated)
            assert (event.tx_id, event.risk_score, event.decision) == (tx_id, score, decision)
