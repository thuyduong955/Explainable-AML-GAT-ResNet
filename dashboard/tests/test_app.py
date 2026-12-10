import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dashboard import chain
from dashboard.artifacts import FIXTURE_PATH


AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("BF27_DEMO_PATH", str(FIXTURE_PATH))
    monkeypatch.setattr(chain, "bridge_available", lambda: False)
    return AppTest.from_file(str(APP_PATH), default_timeout=15)


def test_demo_shows_matching_prediction_and_explanation(app):
    app.run()
    assert "Dữ liệu mô phỏng" in app.warning[0].value

    app.selectbox(key="tx_id").select(900003).run()
    app.button(key="analyze").click().run()

    assert not app.exception
    assert app.metric[0].value == "91/100"
    assert [heading.value for heading in app.subheader] == [
        "Dự đoán AI", "Giải thích XAI", "Trạng thái on-chain"
    ]
    assert app.get("vega_lite_chart") or app.get("arrow_vega_lite_chart")
    assert app.expander[0].label == "Cạnh trong đồ thị attention"
    assert "BF-26" in app.info[0].value


def test_default_dataset_shows_real_prediction_attention_and_topology(app, monkeypatch):
    monkeypatch.delenv("BF27_DEMO_PATH", raising=False)
    app.run()
    assert not app.warning
    assert app.selectbox(key="tx_id").value == 880701
    app.button(key="analyze").click().run()

    assert not app.exception
    assert app.metric[0].value == "100/100"
    assert any("157749" in caption.value for caption in app.caption)
    assert any("Integrated Gradients" in caption.value for caption in app.caption)
    assert {item.label for item in app.expander} == {"Chỉ số topo", "Cạnh trong đồ thị attention"}
    assert app.get("graphviz_chart")

    app.radio[0].set_value("Dữ liệu mô phỏng").run()
    assert "Dữ liệu mô phỏng" in app.warning[0].value
    assert not app.metric


def test_invalid_external_artifact_is_reported(app, monkeypatch, tmp_path):
    batch = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    batch["cases"][0]["prob_illicit"] = 1.25
    artifact = tmp_path / "demo.json"
    artifact.write_text(json.dumps(batch), encoding="utf-8")
    monkeypatch.setenv("BF27_DEMO_PATH", str(artifact))

    app.run()

    assert not app.exception
    assert "prob_illicit" in app.error[0].value
    assert not app.selectbox


def test_external_artifact_without_xai_shows_missing_status(app, monkeypatch, tmp_path):
    batch = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    batch["source"] = "model_export"
    del batch["cases"][0]["explanation"]
    artifact = tmp_path / "export.json"
    artifact.write_text(json.dumps(batch), encoding="utf-8")
    monkeypatch.setenv("BF27_DEMO_PATH", str(artifact))

    app.run()
    app.button(key="analyze").click().run()

    assert not app.exception
    assert not app.warning
    assert app.metric[0].value == "12/100"
    assert "Chưa có kết quả XAI" in app.info[0].value


def test_only_explicit_write_submits_and_result_stays_with_case(app, monkeypatch):
    send = Mock(return_value=SimpleNamespace(
        decision_label="ALLOW",
        risk_score=12,
        block_number=2,
        chain_id=1337,
        tx_hash="0xreceipt",
        contract_address="0xcontract",
        event_verified=True,
        state_verified=True,
        timestamp_utc="2026-12-08T00:00:00+00:00",
    ))
    monkeypatch.setattr(chain, "bridge_available", lambda: True)
    monkeypatch.setattr(chain, "submit_to_local_chain", send)

    app.run()
    app.button(key="analyze").click().run()
    send.assert_not_called()
    app.button(key="write_chain").click().run()
    app.run()

    assert not app.exception
    assert app.success[0].value == "Đã xác nhận: ALLOW"
    assert app.code[0].value == "0xreceipt"
    assert any("2026-12-08T00:00:00+00:00" in caption.value for caption in app.caption)
    send.assert_called_once()
    case, model_version, address = send.call_args.args
    assert (case.tx_id, case.risk_score, model_version, address) == (900001, 12, "demo-fixture-v1", None)

    app.selectbox(key="tx_id").select(900002).run()
    assert not app.success
    assert not [button for button in app.button if button.key == "write_chain"]
    app.button(key="analyze").click().run()
    assert app.metric[0].value == "55/100"
    assert not app.success
    send.assert_called_once()


@pytest.mark.parametrize(
    "response",
    [RuntimeError("RPC unavailable"), SimpleNamespace(event_verified=False, state_verified=True)],
)
def test_failed_or_unverified_write_never_displays_success(app, monkeypatch, response):
    send = Mock(side_effect=response) if isinstance(response, Exception) else Mock(return_value=response)
    monkeypatch.setattr(chain, "bridge_available", lambda: True)
    monkeypatch.setattr(chain, "submit_to_local_chain", send)

    app.run()
    app.button(key="analyze").click().run()
    app.button(key="write_chain").click().run()

    assert not app.exception
    assert app.error and not app.success
    assert app.metric[0].value == "12/100"
    send.assert_called_once()
