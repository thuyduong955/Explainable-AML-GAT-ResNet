# `contracts/` — Smart Contract Vyper & Hướng dẫn Tái hiện BF-35

Thư mục này chứa lớp **On-chain AML Compliance Gatekeeper** viết bằng **Vyper `^0.4.0`** (biên dịch chuẩn bằng `vyper 0.4.3` qua **Ape Framework**). Contract lưu trữ bất biến kết quả đánh giá rủi ro rửa tiền (AML risk score `0–100` và `feature_hash` SHA-256 của vector đặc trưng `174` chiều) và thực thi chính sách `ALLOW` / `WARN` / `BLOCK` on-chain.

## Thành phần liên quan trong phạm vi BF-35

| Thành phần | Đường dẫn | Vai trò |
| :--- | :--- | :--- |
| **Smart Contract chính (Production / BF-35)** | [`contracts/AMLComplianceGatekeeper.vy`](./AMLComplianceGatekeeper.vy) | Contract chuẩn Báo cáo Tuần 4 (Mục 1.3), đã đồng bộ ngưỡng `174D` (`BF-28`) và tối ưu gas H5 |
| **ABI đã khóa phiên bản** | [`abi/AMLComplianceGatekeeper.json`](../abi/AMLComplianceGatekeeper.json) | ABI chuẩn (21 hàm, 6 event) kèm `source_sha256` để Dashboard (`Web3.py`) và `BF-36` dùng trực tiếp (xem [`abi/README.md`](../abi/README.md)) |
| **Bộ kiểm thử tự động Anvil + Fuzzing** | [`tests/test_compliance_gatekeeper.py`](../tests/test_compliance_gatekeeper.py) | Bao phủ 8 cặp test chức năng (`T3-01..08`), 6 kịch bản bảo mật/toàn vẹn (`T4-01..06`, `200` ca Hypothesis fuzzing/test), kiểm tra khớp `174D` và đo gas `H5` |
| **Fixture kiểm thử giả mạo T4-06** | [`tests/fixtures/screening_records_t406.json`](../tests/fixtures/screening_records_t406.json) | Dữ liệu kiểm thử độc lập 5 mẫu sạch + 5 mẫu tampered để chạy được ngay cả khi chưa kéo dữ liệu `BF-33` |
| **Báo cáo kết quả kiểm thử BF-35** | [`tests/bf35_test_report.md`](../tests/bf35_test_report.md) | Bảng tổng hợp kết quả pass 100% và thông số gas thực đo trên Anvil |
| **Cầu nối AI ↔ Blockchain (Bridge)** | [`scripts/ape_bridge.py`](../scripts/ape_bridge.py) | Script nạp bản ghi `BF-33` / đầu ra AI và gửi giao dịch on-chain (xem [`scripts/README.md`](../scripts/README.md)) |
| **Contract Sprint 1 (Legacy)** | [`contracts/AMLGatekeeper.vy`](./AMLGatekeeper.vy) | Bản prototype Sprint 1 (`BF-9`/`BF-10`), giữ nguyên để đảm bảo tương thích ngược (`tests/test_gatekeeper.py`) |

---

## 1. Đặc tả `AMLComplianceGatekeeper.vy` (Chuẩn 174D)

### 1.1. Ngưỡng & Enum quyết định (Khớp `data/calibration_config.json["smart_contract"]`)

| Hằng số trong Contract | Giá trị | Khóa trong `data/calibration_config.json` | Quy tắc phân loại |
| :--- | :---: | :--- | :--- |
| `MAX_SCORE` | `100` | — | Điểm rủi ro hợp lệ nằm trong `[0, 100]` |
| `DEFAULT_WARN_THRESHOLD` | `40` | `smart_contract.T_warn = 40` | Ngưỡng cảnh báo mặc định khi deploy |
| `DEFAULT_BLOCK_THRESHOLD` | `75` | `smart_contract.T_block = 75` | Ngưỡng chặn mặc định khi deploy |
| `DECISION_ALLOW` | `0` | `smart_contract.mapping["0"] = "ALLOW"` | `risk_score < warning_threshold` (`0–39`) |
| `DECISION_WARN` | `1` | `smart_contract.mapping["1"] = "WARN"` | `warning_threshold <= risk_score < blocking_threshold` (`40–74`) |
| `DECISION_BLOCK` | `2` | `smart_contract.mapping["2"] = "BLOCK"` | `risk_score >= blocking_threshold` (`75–100`) |

### 1.2. Ánh xạ thuật ngữ khái niệm ↔ Canonical ABI (Report 4, Mục 1.3)

| Thuật ngữ mô tả chung | Tên chuẩn trong `AMLComplianceGatekeeper.vy` |
| :--- | :--- |
| `recordRiskScore` | `submitAssessment(tx_id_hash: bytes32, feature_hash: bytes32, risk_score: uint8)` |
| `RiskEvaluated` (event) | `AssessmentRecorded(tx_id_hash*, operator*, risk_score, decision, feature_hash, timestamp)` |
| `onlyOwner` | `assert msg.sender == self.owner, "AML: only owner"` |
| `onlyOracle` | `assert self.authorized_operators[msg.sender], "AML: unauthorized"` |

### 1.3. Biến trạng thái công khai & Tối ưu Gas H5 (`PackedAssessment`)

- **8 getter công khai:** `owner()`, `authorized_operators(address)`, `warning_threshold()`, `blocking_threshold()`, `latest_tx_id_hash()`, `latest_risk_score()`, `latest_decision()`, `total_assessments()`.
- **Tối ưu Gas H5 (Manual Bit-Packing):** Do trình biên dịch Vyper `0.4.3` không tự động đóng gói (auto-pack) các trường trong `struct`, contract lưu nội bộ bằng `PackedAssessment` gồm **2 storage slot**:
  - `packed_meta: uint256` nén `[0..7] = risk_score | [8..15] = decision | [16] = exists | [17..80] = timestamp`
  - `feature_hash: bytes32` lưu đầy đủ SHA-256 `32 byte` của vector đặc trưng `174` chiều.
  - Hàm `getAssessment(tx_id_hash)` tự động giải nén và trả về đúng struct `Assessment(risk_score, decision, feature_hash, timestamp, exists)`. Nhờ đó gas trung bình của `submitAssessment()` trên Anvil đạt **`99,828.7 gas`** (thấp hơn rõ rệt ngưỡng **`<= 130,000 gas`** của giả thuyết H5).

### 1.4. Giao diện Hàm, Sự kiện & Chuỗi Revert chuẩn

- **Write Functions:**
  - `__init__(t_warn: uint8, t_block: uint8)`: Khởi tạo ngưỡng (`0 < t_warn < t_block <= 100`), gán deployer làm `owner` kiêm `authorized_operator`, phát `OperatorUpdated` và `ThresholdsUpdated`.
  - `submitAssessment(tx_id_hash: bytes32, feature_hash: bytes32, risk_score: uint8)`: *(Operator only)* Ghi bất biến đánh giá mới (chống ghi đè trùng lặp), cập nhật `latest_*` và `total_assessments`, phát `AssessmentRecorded`.
  - `requestDemoTransaction(tx_id_hash: bytes32) -> bool`: Kiểm tra đánh giá on-chain (fail-closed nếu chưa đánh giá). Trả `True` + phát `DemoTransactionExecuted` (`ALLOW`) hoặc `DemoTransactionWarned` (`WARN`, 4 tham số); **revert** nếu `BLOCK`.
  - `setThresholds(new_warn: uint8, new_block: uint8)`: *(Owner only)* Cập nhật ngưỡng và phát `ThresholdsUpdated`.
  - `setOperator(operator: address, status: bool)`: *(Owner only)* Cấp hoặc thu hồi quyền operator và phát `OperatorUpdated`.
  - `transferOwnership(new_owner: address)`: *(Owner only)* Chuyển quyền sở hữu và phát `OwnershipTransferred`.
- **View Functions:**
  - `getAssessment(tx_id_hash: bytes32) -> Assessment`
  - `previewDecision(risk_score: uint8) -> uint8`
- **6 Events chuẩn:** `AssessmentRecorded`, `DemoTransactionExecuted`, `DemoTransactionWarned(tx_id_hash*, caller*, risk_score, timestamp)`, `ThresholdsUpdated`, `OperatorUpdated`, `OwnershipTransferred`.
- **Chuỗi Revert chuẩn:** `"AML: invalid thresholds"`, `"AML: unauthorized"`, `"AML: empty id"`, `"AML: empty hash"`, `"AML: score > 100"`, `"AML: already assessed"`, `"AML: not assessed"`, `"AML: transaction blocked"`, `"AML: only owner"`, `"AML: zero address"`.

---

## 2. Hướng dẫn Cài đặt & Tái hiện toàn bộ BF-35 từ đầu

Các bước sau đã được kiểm chứng trên **Windows 11 (PowerShell 5.1)** với Python `3.11.8`, `eth-ape 0.8.52`, `ape-vyper 0.8.13`, `vyper 0.4.3`, `web3 7.16.0`, `pytest 8.4.2`, `hypothesis 6.170.27`, và **Foundry `anvil 1.9.0`**. *(Lưu ý: bộ test chạy trực tiếp `anvil` qua Web3.py nên **không** cần cài plugin `ape-foundry`).*

### Bước 1: Tạo môi trường ảo `.venv` và cài đặt thư viện

Chạy tại thư mục gốc của repository:

- **Windows (PowerShell):**
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\Activate.ps1
  python -m pip install --upgrade pip
  pip install eth-ape ape-vyper vyper web3 pytest hypothesis python-dotenv
  ```
- **Linux / macOS:**
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  python3 -m pip install --upgrade pip
  pip install eth-ape ape-vyper vyper web3 pytest hypothesis python-dotenv
  ```

Cài đặt **Foundry (`anvil`)** nếu máy chưa có:
- **Linux / macOS / Git Bash:** `curl -L https://foundry.paradigm.xyz | bash && foundryup`
- **Windows:** Tải bản phát hành `foundry_nightly_win32_amd64.zip` (hoặc bản release ổn định `>= 1.9.0`) từ Foundry GitHub Releases và giải nén `anvil.exe` vào `PATH` (hoặc trực tiếp vào `.venv\Scripts\`).

Kiểm tra nhanh phiên bản công cụ:
```powershell
vyper --version
ape --version
anvil --version
```

### Bước 2: Biên dịch Smart Contract & kiểm tra ABI đã khóa

```powershell
ape compile --force
```
- Kết quả thành công sẽ tạo artifact tại `.build/__local__.json` (đã nằm trong `.gitignore`) cho cả `AMLComplianceGatekeeper.vy` và `AMLGatekeeper.vy`.
- File ABI đã khóa nằm tại [`abi/AMLComplianceGatekeeper.json`](../abi/AMLComplianceGatekeeper.json) với `source_sha256` khớp với mã nguồn `contracts/AMLComplianceGatekeeper.vy` (được kiểm tra tự động ở Bước 4).

### Bước 3: Chạy Regression Test Sprint 1 (`AMLGatekeeper.vy`)

```powershell
ape test tests/test_gatekeeper.py
```
- **Kết quả kỳ vọng:** `9 passed, 0 failed`.

### Bước 4: Chạy toàn bộ bộ kiểm thử BF-35 trên Anvil (`T3`, `T4`, Fuzzing, `174D`, `H5`)

```powershell
pytest tests/test_compliance_gatekeeper.py -v -s --hypothesis-show-statistics
```
*(Nếu không kích hoạt `.venv`, chạy trực tiếp `.\.venv\Scripts\pytest.exe tests/test_compliance_gatekeeper.py -v -s --hypothesis-show-statistics` trên Windows).*

**Cơ chế tự động của bộ test:**
- Tự khởi chạy tiến trình `anvil` cục bộ trên cổng trống ngẫu nhiên (`127.0.0.1:<port>`) và tự đóng sạch sau khi chạy xong — không cần bật sẵn Anvil thủ công.
- Kiểm tra khớp hằng số & ABI giữa `contracts/AMLComplianceGatekeeper.vy`, `data/calibration_config.json["smart_contract"]`, và `abi/AMLComplianceGatekeeper.json`.
- Chạy đủ `T3-01..T3-08`, `T4-01..T4-06` với `200` ca Hypothesis fuzzing cho mỗi bài `T4-01`, `T4-03`, `T4-04`.
- Tự kiểm tra `T4-06` trên fixture độc lập `tests/fixtures/screening_records_t406.json`; nếu trong workspace có file `data/bf33_screening_records.json` (hoặc `data/screening_records.json`) từ `BF-33`, test sẽ **tự động chạy thêm** bài kiểm thử toàn vẹn 174D trên toàn bộ 6 mẫu sạch + 5 mẫu tamper thật (ngược lại bài test phụ này tự `skip` sạch mà không làm fail suite).

### Bước 5: Chạy thử Integration Bridge CLI (Tùy chọn)

- Chạy với bộ mẫu mặc định (3 mức `ALLOW` / `WARN` / `BLOCK`) trên local Ape testnet:
  ```powershell
  python scripts/ape_bridge.py
  ```
- Chạy trực tiếp trên bộ dữ liệu 174D từ `BF-33` (nếu đã có file `data/bf33_screening_records.json`):
  ```powershell
  python scripts/ape_bridge.py --screening-records data/bf33_screening_records.json
  ```
  *(Script sẽ tự động bỏ qua 5 bản ghi `is_tampered=True`, nộp 6 bản ghi sạch lên on-chain và gọi `requestDemoTransaction` cho đủ 3 nhóm `ALLOW`, `WARN`, `BLOCK`).*

### Bảng tóm tắt kết quả tái hiện kỳ vọng

| Hạng mục kiểm chứng | Kết quả chuẩn |
| :--- | :--- |
| `ape compile --force` | Thành công, 0 lỗi (Vyper `0.4.3`) |
| `ape test tests/test_gatekeeper.py` | `9 passed, 0 failed` |
| `pytest tests/test_compliance_gatekeeper.py` | **`34 passed, 0 failed`** *(khi có `data/bf33_screening_records.json`)* hoặc `33 passed, 1 skipped` *(khi chưa có file `BF-33`)* |
| Hypothesis Fuzzing (`T4-01`, `T4-03`, `T4-04`) | `200/200` passing examples cho mỗi kịch bản |
| T4-06 Off-chain Feature Tampering | `5/5` (`100%`) phát hiện sai lệch SHA-256 trên cả fixture và dữ liệu `174D` |
| H5 Gas Profiling (`submitAssessment` × 10 lần cold) | Mean **`99,828.7 gas`** (`<= 130,000 gas`) |

Chi tiết từng test case xem tại [`tests/bf35_test_report.md`](../tests/bf35_test_report.md).

### Bước 6: Đo Gas T5-01 trên Anvil & Triển khai Sepolia (`BF-36`)

- Chạy đo gas **T5-01** đầy đủ 6 đường chạy × 10 lần gọi (`deploy` + `60` calls) trên Anvil cục bộ:
  ```powershell
  python scripts/benchmark_t501_anvil.py --out results/anvil_t501_gas_profile.csv
  pytest tests/test_bf36_benchmark_scripts.py -v -s
  ```
  - Kết quả thực đo chuẩn trên Anvil `1.9.0` ([`results/anvil_t501_gas_profile.csv`](../results/anvil_t501_gas_profile.csv)): `deploy = 858,498 gas`, `submitAssessment mean = 103,765.10 gas` (`<= 130,000` H5 **PASS**), `ALLOW = 25,824`, `WARN = 26,128`, `BLOCK revert = 24,190`, `setThresholds = 35,994`, `setOperator mean = 47,863.80`.
- Để deploy thật lên **Ethereum Sepolia** và chạy benchmark **T5-01/T5-02**, tạo `.env` từ [`.env.example`](../.env.example) rồi chạy [`scripts/deploy_sepolia.py`](../scripts/deploy_sepolia.py) và [`scripts/benchmark_sepolia.py`](../scripts/benchmark_sepolia.py) theo hướng dẫn chi tiết tại [`scripts/README.md`](../scripts/README.md).

---

## 3. Lưu ý & Xử lý lỗi thường gặp (Troubleshooting)

1. **Lỗi `UnicodeDecodeError: 'charmap'` trên Windows khi chạy `ape compile`:**
   - Trình biên dịch Vyper standalone đọc file bằng mã hóa mặc định của Windows. Luôn giữ comment/docstring trong file `.vy` bằng **tiếng Anh ASCII không dấu**.
2. **Không đặt file `.json` (ABI hoặc địa chỉ deploy) vào trong `contracts/`:**
   - Ape sẽ biên dịch mọi file JSON trong `contracts/` thành contract interface và ghi đè mất `deploymentBytecode` trong `.build/__local__.json`. Luôn để ABI trong `abi/` và địa chỉ deploy trong `deployments/`.
3. **Lỗi timeout kết nối Anvil khi máy bật Proxy hệ thống (`HTTP_PROXY` / `HTTPS_PROXY`):**
   - Cả `tests/test_compliance_gatekeeper.py` và `scripts/ape_bridge.py` đã tự cấu hình `requests.Session` với `trust_env = False` **riêng cho loopback** (`127.0.0.1`, `localhost`, `::1`), đồng thời giữ nguyên cấu hình proxy cho RPC bên ngoài (như Sepolia).
4. **Máy Windows chưa cài C++ Build Tools khi cài `eth-ape`:**
   - Dùng Python `3.11` (có sẵn prebuilt wheel cho phần lớn phụ thuộc như `ckzg`, `cryptography`, `vyper`). Nếu chỉ cần chạy Dashboard hoặc gọi contract đã deploy, thành viên chỉ cần cài `web3` và đọc file [`abi/AMLComplianceGatekeeper.json`](../abi/AMLComplianceGatekeeper.json) mà không cần cài Ape hay Vyper.
5. **Bảo mật khóa riêng (Private Key):**
   - Tuyệt đối không commit file `.env`, private key, seed phrase hay RPC API key. Các khóa dùng trong `tests/test_compliance_gatekeeper.py` là bộ dev key công khai mặc định của Anvil (`accounts[0..4]`), chỉ dùng cho local test.

---

## 4. Ghi chú Legacy — `AMLGatekeeper.vy` (Sprint 1: BF-9 / BF-10)

File [`contracts/AMLGatekeeper.vy`](./AMLGatekeeper.vy) là phiên bản cơ bản của Sprint 1 lưu `tx_id: uint256` và `risk_score: uint256` (`set_risk_score`, `record_tx_risk`, `set_thresholds`, `set_operator`, `transfer_ownership`, `get_tx_assessment`, `is_tx_blocked`). Contract này được giữ nguyên chỉ để bảo toàn lịch sử Sprint 1 và regression test `tests/test_gatekeeper.py`; toàn bộ luồng tích hợp mới (`BF-35`, `BF-36`, Dashboard) sử dụng **`AMLComplianceGatekeeper.vy`**.
