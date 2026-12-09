# `scripts/`

Thư mục này chứa script tích hợp (Integration Bridge) [`ape_bridge.py`](./ape_bridge.py) sử dụng **Ape Framework** và **Web3.py v7** để kết nối đầu ra điểm rủi ro từ mô hình AI (`174D` Hybrid GAT-ResNet Ensemble) với Smart Contract Vyper [`AMLComplianceGatekeeper.vy`](../contracts/AMLComplianceGatekeeper.vy).

> Để xem hướng dẫn cài đặt môi trường `.venv`, biên dịch Vyper và chạy bộ test `T3`/`T4`/`H5` trên Anvil, xem [`contracts/README.md`](../contracts/README.md) và [`abi/README.md`](../abi/README.md).

## Luồng hoạt động của [`ape_bridge.py`](./ape_bridge.py)

1. **Chuẩn hóa đầu ra AI & Băm định danh (`AIRiskPrediction`, `normalize_ai_record`):**
   - Hỗ trợ schema `BF-33` (`data/bf33_screening_records.json` / `data/screening_records.json` với khóa gốc `"screening_records"`, `txId`, `txIdHash`, `featureHash` hoặc `registered_onchain_featureHash` / `recalculated_offchain_featureHash`, `risk_score_uint8`, `risk_score_float`, `pred_label`, `decision`, `is_tampered`) thông qua `load_screening_records`.
   - Hỗ trợ cả schema legacy (`.csv` / `.json` với `tx_id`, `prob_illicit`, `risk_score`) và chạy suy luận trực tiếp từ model artifact (`MODEL_PATH` + `FEATURE_INPUT_PATH` hỗ trợ `166`, `174` hoặc `271` đặc trưng).
   - Tính `tx_id_hash = "0x" + keccak(text=str(tx_id)).hex()` (`compute_tx_id_hash`) và `feature_hash` (SHA-256 vector đặc trưng qua `compute_feature_hash`). Từ chối giá trị rỗng `0x00...00` (`normalize_bytes32`).
   - Tự động lọc bỏ bản ghi `is_tampered=True` (như 5 mẫu tấn công `T4-06` trong `BF-33`) trừ khi truyền cờ `--include-tampered` / `include_tampered=True`.
2. **Kết nối / Deploy Smart Contract (`get_or_deploy_gatekeeper`, `ComplianceWeb3Client`):**
   - Tự động đọc ngưỡng mặc định `(T_warn=40, T_block=75)` từ `data/calibration_config.json["smart_contract"]` (fallback `smart_contract_thresholds`).
   - **Ape Path:** Kết nối `project.AMLComplianceGatekeeper.at(CONTRACT_ADDRESS)` hoặc deploy mới `project.AMLComplianceGatekeeper.deploy(t_warn, t_block, sender=signer)`.
   - **Web3.py v7 EIP-1559 Path (`ComplianceWeb3Client`):** Nạp `.env` (`RPC_URL`, `OPERATOR_PRIVATE_KEY` — không hardcode/log key), đọc ABI & bytecode từ `.build/__local__.json`, tự động ước lượng gas (`* 1.15`), tính phí EIP-1559, retry exponential backoff (`2s, 4s, 8s`) cho lỗi RPC tạm thời, bump phí `+15%` nếu pending > 60s (timeout 120s), và tự động bỏ qua system proxy **chỉ cho loopback** (`127.0.0.1` / `localhost` / `::1`) khi gọi Anvil cục bộ.
3. **Ghi nhận Assessment & Thực thi Gatekeeper Demo (`submit_prediction_onchain`, `execute_demo_transaction`):**
   - Gọi `submitAssessment(tx_id_hash, feature_hash, risk_score)`, kiểm chứng event `AssessmentRecorded` và đọc ngược `getAssessment(tx_id_hash)`, `latest_*`, `total_assessments`.
   - Gọi `requestDemoTransaction(tx_id_hash)`, giải mã `DemoTransactionExecuted` (`ALLOW`) hoặc 4-arg `DemoTransactionWarned` (`WARN`), và bắt sạch cả `ape.exceptions.ContractLogicError` lẫn `web3.exceptions.ContractLogicError` khi `BLOCK` revert mà không crash.

---

## Hướng dẫn chạy

Kích hoạt môi trường ảo `.venv` tại thư mục gốc của dự án rồi chạy:

```powershell
# 1. Chạy qua Ape CLI với bộ mẫu mặc định (ALLOW / WARN / BLOCK)
ape run ape_bridge

# 2. Chạy trực tiếp bằng Python trên bộ mẫu 174D thật từ BF-33 (tự lọc bỏ 5 mẫu tamper T4-06)
python scripts/ape_bridge.py --screening-records data/bf33_screening_records.json

# 3. Chạy qua Web3.py EIP-1559 tới node Anvil đang mở (cần đặt OPERATOR_PRIVATE_KEY trong .env/env)
python scripts/ape_bridge.py --rpc-url http://127.0.0.1:8545 --screening-records data/bf33_screening_records.json
```

### Tùy chọn dòng lệnh (CLI Flags)

| Flag | Ý nghĩa |
| :--- | :--- |
| `--rpc-url <URL>` | HTTP RPC endpoint (Anvil hoặc Sepolia) — kích hoạt luồng `ComplianceWeb3Client` (Web3.py EIP-1559). |
| `--contract-address <ADDR>` | Gắn vào địa chỉ `AMLComplianceGatekeeper` đã deploy sẵn thay vì deploy mới. |
| `--screening-records <PATH>` | Đường dẫn file JSON `BF-33` (ví dụ `data/bf33_screening_records.json`). |
| `--ai-output <PATH>` | Đường dẫn file `.json` hoặc `.csv` chứa đầu ra dự đoán AI. |
| `--include-tampered` | Bao gồm cả các bản ghi có `is_tampered=True` (mặc định bị lọc bỏ để bảo vệ on-chain). |
| `--receipt-out <PATH>` | Xuất toàn bộ kết quả submission và demo execution ra file JSON. |

### Cấu hình qua biến môi trường (Tùy chọn)

Không đặt private key hoặc RPC secret trực tiếp trong mã nguồn (dùng `.env` hoặc biến môi trường):

| Biến môi trường | Ý nghĩa |
| :--- | :--- |
| `RPC_URL` | HTTP RPC endpoint (Anvil `http://127.0.0.1:8545` hoặc Sepolia RPC) cho `ComplianceWeb3Client`. |
| `OPERATOR_PRIVATE_KEY` | Private key của authorized operator để ký EIP-1559 transaction (chỉ đọc từ `.env`/env). |
| `CONTRACT_ADDRESS` | Địa chỉ contract `AMLComplianceGatekeeper` đã deploy sẵn (nếu bỏ trống, script tự deploy mới). |
| `APE_ACCOUNT_ALIAS` | Alias tài khoản Ape dùng để ký giao dịch trên Ape provider (mặc định `accounts.test_accounts[0]`). |
| `SCREENING_RECORDS_PATH` | Đường dẫn tới file `bf33_screening_records.json` / `screening_records.json` theo schema `BF-33`. |
| `AI_OUTPUT_PATH` | Đường dẫn tới file `.json` hoặc `.csv` chứa đầu ra dự đoán AI. |
| `MODEL_PATH` | Đường dẫn tới model artifact (`.joblib`) trong `models/` để chạy suy luận trực tiếp. |
| `FEATURE_INPUT_PATH` | Đường dẫn tới file CSV chứa `166`, `174` hoặc `271` đặc trưng chuẩn hóa (dùng kèm `MODEL_PATH`). |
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

---

## Công cụ Triển khai & Benchmark On-chain (`BF-36`: T5-01 Anvil & T5-01/T5-02 Sepolia)

| Script | Mục đích | Output mặc định |
| :--- | :--- | :--- |
| [`benchmark_t501_anvil.py`](./benchmark_t501_anvil.py) | Đo gas **T5-01** trên Anvil cục bộ cho `deploy` + 6 đường chạy × 10 lần gọi (`61` dòng, kiểm chứng H5 `<= 130,000 gas`) | [`results/anvil_t501_gas_profile.csv`](../results/anvil_t501_gas_profile.csv) |
| [`deploy_sepolia.py`](./deploy_sepolia.py) | Deploy `AMLComplianceGatekeeper.vy` (`T_warn=40, T_block=75`) lên Ethereum Sepolia (khóa `chain_id=11155111`, kiểm tra `source_sha256` của ABI khóa) | `deployments/sepolia.json` |
| [`benchmark_sepolia.py`](./benchmark_sepolia.py) | Chạy **T5-01 & T5-02** trên Sepolia từ `data/bf33_screening_records.json` (tự lọc bỏ `is_tampered`, gửi tx thật `status=0` cho nhánh `BLOCK` với gas limit `60,000`, tự lấy giá spot ETH/USD từ CoinGecko hoặc `--eth-usd-price`) | `results/sepolia_benchmark_results.csv`, `results/sepolia_benchmark_summary.json` |

### 1. Chạy T5-01 trên Anvil cục bộ (Không cần `.env`)

```powershell
python scripts/benchmark_t501_anvil.py --out results/anvil_t501_gas_profile.csv
pytest tests/test_bf36_benchmark_scripts.py -v -s
```

### 2. Triển khai & Benchmark thật trên Ethereum Sepolia Testnet

1. Sao chép [`.env.example`](../.env.example) thành `.env` (`.env` đã nằm trong `.gitignore`, **tuyệt đối không commit**):
   ```powershell
   Copy-Item .env.example .env
   ```
   Điền `SEPOLIA_RPC_URL` (Alchemy / Infura) và `OPERATOR_PRIVATE_KEY` (ví test có `>= 0.05 SepoliaETH` cho 6 mẫu hoặc `>= 0.25 SepoliaETH` cho 30 mẫu).
2. Deploy contract và lưu metadata công khai vào `deployments/sepolia.json`:
   ```powershell
   python scripts/deploy_sepolia.py --out deployments/sepolia.json
   ```
3. Chạy benchmark `T5-01` & `T5-02` trên dữ liệu 174D (`data/bf33_screening_records.json`):
   ```powershell
   python scripts/benchmark_sepolia.py --input data/bf33_screening_records.json --deployment deployments/sepolia.json --out results/sepolia_benchmark_results.csv --summary-out results/sepolia_benchmark_summary.json
   ```
   *(Nếu máy không truy cập được CoinGecko API, truyền tường minh `--eth-usd-price <GIA_ETH_USD>`; script sẽ không tự bịa tỷ giá).*

