import json
from pathlib import Path

import pytest

from dashboard.artifacts import FIXTURE_PATH


AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
APP_PATH = Path(__file__).resolve().parents[1] / "app.py"


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("BF27_DEMO_PATH", str(FIXTURE_PATH))
    return AppTest.from_file(str(APP_PATH), default_timeout=15)


def test_demo_shows_matching_prediction_and_explanation(app):
    app.run()
    assert "Dữ liệu mô phỏng" in app.warning[0].value

    app.selectbox(key="tx_id").select(900003).run()
    app.button(key="analyze").click().run()

    assert not app.exception
    assert app.metric[0].value == "91/100"
    assert [heading.value for heading in app.subheader] == ["Dự đoán AI", "Giải thích XAI"]
    assert [button.label for button in app.button] == ["Xem kết quả"]
    assert app.get("vega_lite_chart") or app.get("arrow_vega_lite_chart")
    assert app.expander[0].label == "Cạnh trong đồ thị attention"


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


@pytest.mark.parametrize(("field", "value"), [("prob_illicit", 1.25), ("risk_score", 101)])
def test_invalid_external_artifact_is_reported(app, monkeypatch, tmp_path, field, value):
    batch = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    batch["cases"][0][field] = value
    artifact = tmp_path / "demo.json"
    artifact.write_text(json.dumps(batch), encoding="utf-8")
    monkeypatch.setenv("BF27_DEMO_PATH", str(artifact))

    app.run()

    assert not app.exception
    assert field in app.error[0].value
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


def test_exported_score_is_displayed_independently_of_probability(app, monkeypatch, tmp_path):
    batch = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    batch["cases"][0]["risk_score"] = 0
    artifact = tmp_path / "calibrated.json"
    artifact.write_text(json.dumps(batch), encoding="utf-8")
    monkeypatch.setenv("BF27_DEMO_PATH", str(artifact))

    app.run()
    app.button(key="analyze").click().run()

    assert not app.exception
    assert app.metric[0].value == "0/100"
    assert any("Xác suất Illicit: 12.00%" in item.value for item in app.markdown)

    app.selectbox(key="tx_id").select(900002).run()
    assert not app.metric
    app.button(key="analyze").click().run()
    assert app.metric[0].value == "55/100"
