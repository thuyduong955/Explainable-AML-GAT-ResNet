# `scripts/`

Thư mục này chứa script tích hợp (Integration Bridge) sử dụng **Ape Framework** và **Web3.py v7** để kết nối đầu ra điểm rủi ro từ mô hình AI với Smart Contract Vyper [`AMLComplianceGatekeeper.vy`](../contracts/AMLComplianceGatekeeper.vy).

## Luồng hoạt động của [`ape_bridge.py`](./ape_bridge.py)

1. **Chuẩn hóa đầu ra AI & Băm định danh (`AIRiskPrediction`, `normalize_ai_record`):**
   - Hỗ trợ cả schema cũ (`tx_id`, `prob_illicit`, `risk_score`, `.csv` / `.json`), chạy suy luận từ model artifact (`MODEL_PATH` + `FEATURE_INPUT_PATH`), và schema `BF-33` `screening_records.json` (`txId`, `txIdHash`, `featureHash`, `risk_score_uint8`, `risk_score_float`, `pred_label`, `decision`, `is_tampered`) qua `load_screening_records`.
   - Tính `tx_id_hash = "0x" + keccak(text=str(tx_id)).hex()` (`compute_tx_id_hash`) và `feature_hash` (SHA-256 vector đặc trưng qua `compute_feature_hash`, hoặc fallback payload hash chỉ cho dữ liệu demo/legacy không có vector). Từ chối `0x00...00` (`normalize_bytes32`).
   - Tự động lọc bỏ bản ghi `is_tampered=True` trừ khi bật `include_tampered=True`.
2. **Kết nối / Deploy Smart Contract (`get_or_deploy_gatekeeper`, `ComplianceWeb3Client`):**
   - Đọc ngưỡng mặc định `(T_warn=40, T_block=75)` từ `data/calibration_config.json` (nếu có).
   - **Ape Path:** Kết nối `project.AMLComplianceGatekeeper.at(CONTRACT_ADDRESS)` hoặc deploy mới `project.AMLComplianceGatekeeper.deploy(t_warn, t_block, sender=signer)`.
   - **Web3.py v7 EIP-1559 Path (`ComplianceWeb3Client`):** Nạp `.env` (`RPC_URL`, `OPERATOR_PRIVATE_KEY` — không hardcode/log key), đọc ABI & bytecode từ `.build/__local__.json`, tự động ước lượng gas (`* 1.15`), tính phí EIP-1559, retry exponential backoff (`2s, 4s, 8s`) cho lỗi RPC tạm thời, và bump phí `+15%` nếu pending > 60s (timeout 120s).
3. **Ghi nhận Assessment & Thực thi Gatekeeper Demo (`submit_prediction_onchain`, `execute_demo_transaction`):**
   - Gọi `submitAssessment(tx_id_hash, feature_hash, risk_score)`, kiểm chứng event `AssessmentRecorded` và đọc ngược `getAssessment(tx_id_hash)`, `latest_*`, `total_assessments`.
   - Gọi `requestDemoTransaction(tx_id_hash)`, giải mã `DemoTransactionExecuted` (`ALLOW`) hoặc 4-arg `DemoTransactionWarned` (`WARN`), và bắt sạch cả `ape.exceptions.ContractLogicError` lẫn `web3.exceptions.ContractLogicError` khi `BLOCK` revert mà không crash.

---

## Hướng dẫn chạy

Kích hoạt môi trường ảo `.venv` tại thư mục gốc của dự án rồi chạy bằng Ape CLI hoặc Python:

```bash
ape run ape_bridge
```

Hoặc chạy trực tiếp qua Python (local Ape testnet hoặc Web3 HTTP RPC như Anvil / Sepolia):

```bash
python scripts/ape_bridge.py
python scripts/ape_bridge.py --rpc-url http://127.0.0.1:8545
```

### Cấu hình qua biến môi trường (Tùy chọn)

Không đặt private key hoặc RPC secret trực tiếp trong mã nguồn (dùng `.env` hoặc biến môi trường):

| Biến môi trường | Ý nghĩa |
| :--- | :--- |
| `RPC_URL` | HTTP RPC endpoint (Anvil `http://127.0.0.1:8545` hoặc Sepolia RPC) cho `ComplianceWeb3Client`. |
| `OPERATOR_PRIVATE_KEY` | Private key của authorized operator để ký EIP-1559 transaction (chỉ đọc từ `.env`/env). |
| `CONTRACT_ADDRESS` | Địa chỉ contract `AMLComplianceGatekeeper` đã deploy sẵn (nếu bỏ trống, script tự deploy mới). |
| `APE_ACCOUNT_ALIAS` | Alias tài khoản Ape dùng để ký giao dịch trên Ape provider (mặc định `accounts.test_accounts[0]`). |
| `SCREENING_RECORDS_PATH` | Đường dẫn tới file `screening_records.json` theo schema `BF-33`. |
| `AI_OUTPUT_PATH` | Đường dẫn tới file `.json` hoặc `.csv` chứa đầu ra dự đoán AI. |
| `MODEL_PATH` | Đường dẫn tới model artifact (`.joblib`) trong `models/` để chạy suy luận trực tiếp. |
| `FEATURE_INPUT_PATH` | Đường dẫn tới file CSV chứa 166 đặc trưng chuẩn hóa (dùng kèm `MODEL_PATH`). |
| `BRIDGE_RECEIPT_OUT` | Đường dẫn file `.json` để xuất kết quả submission và demo execution. |

---

## Tái sử dụng trong Dashboard / Test

```python
from ape import networks
from scripts.ape_bridge import (
    execute_demo_transaction,
    extract_predictions_from_model_probs,
    get_or_deploy_gatekeeper,
    submit_batch_predictions,
)

with networks.parse_network_choice("ethereum:local:test"):
    contract, signer, _ = get_or_deploy_gatekeeper()
    predictions = extract_predictions_from_model_probs(
        tx_ids=[230425980, 232022460],
        probabilities=[[0.88, 0.12], [0.09, 0.91]],
    )
    results = submit_batch_predictions(predictions, contract=contract, sender=signer)
    demo_outcomes = [execute_demo_transaction(contract, r.tx_id_hash, sender=signer) for r in results]
```
