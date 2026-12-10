"""Use the BF-26 bridge with a local Ape chain for dashboard demos."""

from dataclasses import replace
from datetime import UTC, datetime
from importlib.util import find_spec
from threading import Lock

from dashboard.artifacts import DemoCase


LOCAL_NETWORK = "ethereum:local:test"
# Ape's active provider is shared in the Python process.
_provider_lock = Lock()


def bridge_available() -> bool:
    return find_spec("scripts.ape_bridge") is not None


def submit_to_local_chain(case: DemoCase, model_version: str, contract_address: str | None):
    from ape import accounts, networks, project
    from scripts import ape_bridge

    prediction = ape_bridge.AIRiskPrediction(
        tx_id=case.tx_id,
        risk_score=case.risk_score,
        prob_illicit=case.prob_illicit,
        predicted_label=case.predicted_label,
        model_version=model_version,
    )
    with _provider_lock, networks.parse_network_choice(LOCAL_NETWORK) as provider:
        signer = accounts.test_accounts[0]
        if contract_address:
            contract = project.AMLGatekeeper.at(contract_address)
        else:
            contract = project.AMLGatekeeper.deploy(sender=signer)
        result = ape_bridge.submit_prediction_onchain(contract, prediction, sender=signer)
        block_timestamp = provider.get_block(result.block_number).timestamp
        return replace(result, timestamp_utc=datetime.fromtimestamp(block_timestamp, UTC).isoformat())
