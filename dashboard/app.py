import logging
import os
from pathlib import Path

import streamlit as st
from graphviz import Digraph

from dashboard import chain
from dashboard.artifacts import BF25_PATH, FIXTURE_PATH, DemoCase, load_demo_batch


logger = logging.getLogger(__name__)


def render_explanation(case: DemoCase) -> None:
    st.subheader("Giải thích XAI")
    explanation = case.explanation
    if explanation is None:
        st.info("Chưa có kết quả XAI cho giao dịch này.")
        return

    st.caption(f"Phương pháp: {explanation.method}")
    contributions = (
        "Đóng góp vào logit Illicit"
        if explanation.method == "Integrated Gradients"
        else "Điểm đóng góp"
    )
    st.bar_chart(
        {
            "Đặc trưng": [name for name, _ in explanation.top_features],
            contributions: [value for _, value in explanation.top_features],
        },
        x="Đặc trưng",
        y=contributions,
    )
    if explanation.attention_edges:
        with st.expander("Cạnh trong đồ thị attention", expanded=True):
            if explanation.attention_scope:
                st.caption(explanation.attention_scope)
            graph = Digraph(graph_attr={"rankdir": "LR"})
            graph.node(str(case.node_idx), fillcolor="#c7e4fc", style="filled")
            for source, target, weight in explanation.attention_edges:
                graph.edge(str(source), str(target), label=f"{weight:.3g}")
            st.graphviz_chart(graph)
            st.table([
                {"Node nguồn": str(source), "Node đích": str(target), "Trọng số": weight}
                for source, target, weight in explanation.attention_edges
            ])
    else:
        st.caption("Chưa có cạnh attention trong dữ liệu của giao dịch này.")


def render_prediction(case: DemoCase, model_version: str) -> None:
    st.subheader("Dự đoán AI")
    st.metric("Rủi ro AML", f"{case.risk_score}/100")
    st.write(f"Phân loại: **{case.predicted_label}**")
    st.write(f"Xác suất Illicit: {case.prob_illicit:.2%}")
    st.caption(f"Model: {model_version} · Node: {case.node_idx}")
    if case.time_step is not None:
        st.caption(f"Bước thời gian Elliptic: {case.time_step}")
    if case.topology:
        with st.expander("Chỉ số topo", expanded=True):
            st.table([
                {"Chỉ số": name, "Giá trị": f"{value:.6g}"}
                for name, value in case.topology
            ])


def render_onchain(case: DemoCase, model_version: str, case_key: tuple) -> None:
    st.subheader("Trạng thái on-chain")
    st.caption(f"Ape · {chain.LOCAL_NETWORK}")
    if not chain.bridge_available():
        st.info("Để ghi lên blockchain, chạy từ nhánh đã tích hợp cầu nối BF-26 từ main.")
        return

    submissions = st.session_state.setdefault("chain_submissions", {})
    if case_key not in submissions and st.button("Ghi lên blockchain", key="write_chain"):
        try:
            with st.spinner("Đang gửi và xác minh giao dịch…"):
                result = chain.submit_to_local_chain(
                    case, model_version, st.session_state.get("contract_address")
                )
                if not (result.event_verified and result.state_verified):
                    raise RuntimeError("Cầu nối chưa xác minh event và assessment.")
            submissions[case_key] = result
            st.session_state["contract_address"] = result.contract_address
        except Exception:
            logger.exception("Unable to verify local chain submission for tx_id=%s", case.tx_id)
            st.error("Không thể gửi hoặc xác minh giao dịch. Kiểm tra nhật ký trước khi gửi lại.")
            return

    result = submissions.get(case_key)
    if result is None:
        st.info("Chưa gửi giao dịch.")
        return

    st.success(f"Đã xác nhận: {result.decision_label}")
    st.write(f"Điểm đã ghi: {result.risk_score}/100 · Block {result.block_number}")
    st.write(f"Chain ID: {result.chain_id}")
    st.caption(f"Thời điểm ghi nhận (UTC): {result.timestamp_utc}")
    st.caption("Transaction hash")
    st.code(result.tx_hash, language=None)
    st.caption("Contract address")
    st.code(result.contract_address, language=None)


def main() -> None:
    st.set_page_config(page_title="AML Gatekeeper", layout="wide")
    st.title("AML Gatekeeper")
    st.caption("Đánh giá rủi ro theo giao dịch Elliptic")

    configured_path = os.environ.get("BF27_DEMO_PATH")
    if configured_path:
        path = Path(configured_path)
    else:
        source = st.radio("Nguồn dữ liệu", ("BF-25 seed 0", "Dữ liệu mô phỏng"), horizontal=True)
        path = BF25_PATH if source == "BF-25 seed 0" else FIXTURE_PATH
    try:
        batch = load_demo_batch(path)
    except (OSError, ValueError) as exc:
        st.error(f"Không đọc được dữ liệu demo từ {path.name}. {exc}")
        return

    if batch.source == "fixture":
        st.warning("Dữ liệu mô phỏng. Điểm AI và biểu đồ XAI dùng để kiểm thử giao diện.")
    else:
        st.caption(f"Dữ liệu mô hình đã xuất · {path.name}")

    tx_id = st.selectbox(
        "Giao dịch", list(batch.cases), format_func=lambda value: f"txId {value}", key="tx_id"
    )
    case = batch.cases[tx_id]
    case_key = (batch.source, batch.model_version, case)
    if st.button("Xem kết quả", key="analyze", type="primary"):
        st.session_state["analyzed_case"] = case_key
    if st.session_state.get("analyzed_case") != case_key:
        return

    prediction_col, explanation_col, onchain_col = st.columns([1.2, 2, 1.4])
    with prediction_col:
        render_prediction(case, batch.model_version)
    with explanation_col:
        render_explanation(case)
    with onchain_col:
        render_onchain(case, batch.model_version, case_key)


if __name__ == "__main__":
    main()
