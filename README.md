# Explainable Hybrid GAT-ResNet Ensemble for AML Compliance

**Môn học:** IS355 – Blockchain Technology  
**Nhóm:** No. 7 – Snakes  
**Giảng viên hướng dẫn:** Lê Võ Đình Kha  
**Repository:** https://github.com/thuyduong955/Explainable-AML-GAT-ResNet  

---

## 📌 Giới thiệu đồ án

Dự án xây dựng hệ thống phát hiện giao dịch rửa tiền (**AML – Anti-Money Laundering**) trên mạng lưới Bitcoin (**Elliptic Dataset**, 203,769 nodes, 234,355 edges, 49 time steps) kết hợp thực thi tuân thủ on-chain trên Ethereum EVM, gồm **3 trụ cột chính**:

1. **Multi-Modal Hybrid AI & Post-Shutdown Robustness (`BF-22` – `BF-34`):**  
   Kết hợp 166 đặc trưng gốc Elliptic + 5 đặc trưng tô-pô mạng lưới NetworkX (`in_degree`, `out_degree`, `in_out_ratio`, `pagerank`, `clustering`) + đặc trưng stacking 5-seed Out-of-Fold (OOF) GAT-ResNet đưa vào mô hình cây (Random Forest / XGBoost) hiệu chỉnh xác suất bằng Platt Scaling; kiểm thử đa seed (`[0..4]`), ablation (`T1`, `T2`) và đánh giá độ bền hậu dark-market shutdown (`T7-01`, `H4`).
2. **Dual-Level Explainable AI (`BF-25`, `BF-31`, `BF-32`):**  
   Giải thích kết quả dự đoán ở hai cấp độ bằng **Integrated Gradients**, **GAT Attention Subgraph** và **TreeSHAP** (xuất biểu đồ waterfall cho 3 mức rủi ro).
3. **Standalone On-Chain AML Compliance Gatekeeper (`BF-35`, `BF-36`):**  
   Smart Contract Vyper `0.4.3` ([`contracts/AMLComplianceGatekeeper.vy`](contracts/AMLComplianceGatekeeper.vy)) quản lý qua **Ape Framework** & **Web3.py v7**, lưu trữ bất biến điểm rủi ro (`0–100`) cùng dấu vân tay `feature_hash` (SHA-256) và thực thi chính sách 3 mức (`< 40: ALLOW`, `40–74: WARN`, `>= 75: BLOCK`) trên **Foundry Anvil** cục bộ và mạng thử nghiệm công khai **Ethereum Sepolia Testnet**. *(Phạm vi đồ án mô phỏng cổng compliance EVM trên testnet, không tuyên bố chặn giao dịch Bitcoin mainnet lịch sử).*

---

## 👥 Thành viên nhóm

| STT | Họ tên | Vai trò chính |
| :---: | :--- | :--- |
| 1 | **Lâm Thị Thùy Dương** *(Nhóm trưởng)* | Core AI, OOF Calibration (`BF-28`), GNN Baselines (`BF-29`), tích hợp & review PR |
| 2 | **Nguyễn Thái Thiện Ý** | Data Pipeline, NetworkX Topology (`BF-24`), Baselines & Ablation (`BF-30`) |
| 3 | **Huỳnh Trần Ái Nữ** | Data Pipeline, ID Mapping, Data Audit (`BF-33`) & Post-Shutdown Robustness (`BF-34`) |
| 4 | **Đỗ Hoàng Bảo** | ML Environment, Multi-Seed XAI (`BF-25`, `BF-31`) & TreeSHAP Waterfalls (`BF-32`) |
| 5 | **Trương Minh Hiếu** | Blockchain Infrastructure (`BF-8`), Pytest v1 (`BF-10`) & Streamlit Dashboard (`BF-27`) |
| 6 | **Võ Hoàng Quý** | Smart Contract Vyper (`BF-9`, `BF-35`), Integration Bridge (`BF-26`) & Sepolia Benchmark (`BF-36`) |

---

## 📊 Kết quả nổi bật & Bằng chứng Triển khai (`main`)

- **Smart Contract live trên Ethereum Sepolia Testnet (`chain_id = 11155111`):**
  - **Contract address:** [`0xD4f8366f7c71769F821D1D3e5ed98D3a2C5DE44D`](https://sepolia.etherscan.io/address/0xD4f8366f7c71769F821D1D3e5ed98D3a2C5DE44D) (`T_warn = 40`, `T_block = 75`)
  - **Metadata công khai:** [`deployments/sepolia.json`](deployments/sepolia.json) | **ABI khóa phiên bản:** [`abi/AMLComplianceGatekeeper.json`](abi/AMLComplianceGatekeeper.json)
- **Kiểm thử & Bảo mật On-chain (`BF-35` & `BF-36`):**
  - **51/51 tests PASS:** `34` test Anvil (`T3-01..08`, `T4-01..06`, **600 ca Hypothesis fuzzing**, phát hiện **5/5** ca sửa trộm dữ liệu AI `T4-06`), `9` regression test Sprint 1, `8` test dry-run `BF-36` (xem [`tests/bf35_test_report.md`](tests/bf35_test_report.md)).
  - **Anvil Gas (`T5-01`, 61 giao dịch):** `deploy = 858,498 gas`, `submitAssessment` trung bình **`103,765.10 gas <= 130,000 gas`** (**đạt H5** nhờ bit-packing 2 slot) — chi tiết tại [`results/anvil_t501_gas_profile.csv`](results/anvil_t501_gas_profile.csv).
  - **Sepolia Benchmark (`T5-01` & `T5-02`, 13 giao dịch thực tế):** **`100%` xác nhận on-chain**, độ trễ trung bình **`11.40s`** (`median = 11.30s`, `p95 = 14.41s`, đạt vượt mục tiêu `<= 24s`), tổng phí `0.012063 ETH` — chi tiết tại [`results/sepolia_benchmark_results.csv`](results/sepolia_benchmark_results.csv) và [`results/sepolia_benchmark_summary.json`](results/sepolia_benchmark_summary.json).
- **Thực nghiệm AI, XAI & Robustness:**
  - Cấu hình ngưỡng & chỉ số hiệu chuẩn tại [`data/calibration_config.json`](data/calibration_config.json); tập mẫu sàng lọc kiểm thử tại [`data/screening_records.json`](data/screening_records.json); bảng kết quả `T1` / `T2` / `T7-01` / `H4` tại `data/` và toàn bộ biểu đồ tại [`outputs/figures/`](outputs/figures/).

---

## 📁 Cấu trúc thư mục Monorepo

- `contracts/`: Smart Contract Vyper chính thức [`AMLComplianceGatekeeper.vy`](contracts/AMLComplianceGatekeeper.vy) (`BF-35`, Vyper `0.4.3`), bản prototype Sprint 1 `AMLGatekeeper.vy`, và [hướng dẫn cài đặt & tái hiện BF-35](contracts/README.md).
- `abi/`: File ABI đã khóa phiên bản [`AMLComplianceGatekeeper.json`](abi/AMLComplianceGatekeeper.json) kèm `source_sha256` để Dashboard (`Web3.py`) và script tích hợp sử dụng trực tiếp không cần biên dịch lại Vyper (xem [`abi/README.md`](abi/README.md)).
- `deployments/`: Thông tin triển khai công khai trên Ethereum Sepolia Testnet ([`deployments/sepolia.json`](deployments/sepolia.json)).
- `results/`: Dữ liệu đo gas Anvil (`anvil_t501_gas_profile.csv`) và kết quả benchmark Sepolia (`sepolia_benchmark_results.csv`, `sepolia_benchmark_summary.json`).
- `scripts/`:
  - **On-chain Integration & Benchmark:** [`ape_bridge.py`](scripts/ape_bridge.py), [`benchmark_t501_anvil.py`](scripts/benchmark_t501_anvil.py), [`deploy_sepolia.py`](scripts/deploy_sepolia.py), [`benchmark_sepolia.py`](scripts/benchmark_sepolia.py) — xem [`scripts/README.md`](scripts/README.md).
  - **XAI & Provenance Pipeline:** `explain_gat_resnet.py`, `train_bf31_gat_resnet.py`, `export_bf31_provenance.py`, `export_bf32_waterfalls.py` — xem [`BF-25.md`](scripts/BF-25.md), [`BF-31.md`](scripts/BF-31.md), [`BF-31-stage-provenance.md`](scripts/BF-31-stage-provenance.md), [`BF-32.md`](scripts/BF-32.md).
- `tests/`: Bộ kiểm thử tự động cho Smart Contract & Sepolia (`test_compliance_gatekeeper.py`, `test_bf36_benchmark_scripts.py`, `test_gatekeeper.py`, `bf35_test_report.md`, `fixtures/`) và XAI (`test_explain_gat_resnet.py`, `test_bf31_provenance.py`).
- `data/`: Cấu hình hiệu chuẩn (`calibration_config.json`), tập mẫu sàng lọc (`screening_records.json`), các bảng kết quả thực nghiệm (`t1_*`, `t2_*`, `t7_*`, `h4_*`, `baselines_ablation_*`, `gnn_baselines_*`) và script tiền xử lý. *(Không push file CSV Elliptic thô dung lượng lớn lên Git — xem [`data/README.md`](data/README.md)).*
- `notebooks/`: Các Jupyter Notebook huấn luyện, trích xuất topo/OOF GAT, ablation, kiểm toán dữ liệu và kiểm thử robustness hậu shutdown (xem [`notebooks/README.md`](notebooks/README.md)).
- `models/`: Kiến trúc và trọng số GAT-ResNet (`gat_resnet.py`, `best_gat_resnet.pt`, `gat_resnet_preds.pt` — xem [`models/README.md`](models/README.md)).
- `outputs/figures/`: Các biểu đồ thực nghiệm (`T1`, `T2`, `T7-01`, `H4` SHAP concept drift, stage 1 OOF audit).
- `dashboard/`: Tài liệu đặc tả giao diện Streamlit Dashboard ([`dashboard/README.md`](dashboard/README.md); mã nguồn giao diện phát triển trên nhánh `feature/BF-27-streamlit-dashboard`).
- File cấu hình ở thư mục gốc: [`.env.example`](.env.example), [`ape-config.yaml`](ape-config.yaml), [`requirements-bf25.txt`](requirements-bf25.txt).

### Google Drive nhóm (Dataset thô & Artifact dung lượng lớn)
https://drive.google.com/drive/u/0/folders/1aV42mozY_-CTx8g2Xo32qp7b3QjiAUSn  
*(Lưu các file CSV Elliptic gốc, checkpoint trọng số và đầu ra OOF/XAI dung lượng lớn `outputs/bf25/`).*

---

## 🛠 Hướng dẫn Cài đặt & Chạy Tái hiện nhanh

### 1. Clone repository & tạo môi trường ảo Python (`.venv`)
```powershell
git clone https://github.com/thuyduong955/Explainable-AML-GAT-ResNet
cd Explainable-AML-GAT-ResNet

# Windows (PowerShell)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```
*(Linux / macOS: `python3 -m venv .venv && source .venv/bin/activate`).*

### 2. Cài đặt thư viện theo phân hệ cần chạy
- **Phân hệ Smart Contract, Kiểm thử Anvil & Benchmark Sepolia (`BF-35` / `BF-36`):**
  ```powershell
  pip install eth-ape ape-vyper vyper web3 pytest hypothesis python-dotenv
  ```
  Cài thêm **Foundry `anvil`** (`>= 1.9.0`) vào `PATH` (xem hướng dẫn chi tiết cho Windows/Linux tại [`contracts/README.md`](contracts/README.md)).
- **Phân hệ XAI (`BF-25` / `BF-31` / `BF-32`):**
  ```powershell
  pip install -r requirements-bf25.txt
  ```

### 3. Các lệnh kiểm chứng nhanh (Local Anvil — không cần `.env`)
```powershell
# Biên dịch Smart Contract Vyper (0.4.3)
ape compile --force

# Chạy bộ kiểm thử BF-35 (T3, T4, 600 ca fuzzing, T4-06 & H5 gas) + Sprint 1 regression
pytest tests/test_compliance_gatekeeper.py -v --hypothesis-show-statistics
ape test tests/test_gatekeeper.py

# Chạy cầu nối AI <-> Smart Contract trên dữ liệu screening_records.json
python scripts/ape_bridge.py --screening-records data/screening_records.json

# Chạy đo gas T5-01 trên Anvil & kiểm thử script BF-36
python scripts/benchmark_t501_anvil.py --out results/anvil_t501_gas_profile.csv
pytest tests/test_bf36_benchmark_scripts.py -v
```

### 4. Triển khai & Benchmark trên Ethereum Sepolia (Tùy chọn)
Sao chép [`.env.example`](.env.example) thành `.env` và điền `SEPOLIA_RPC_URL`, `OPERATOR_PRIVATE_KEY` (**tuyệt đối không commit `.env` hay private key**), sau đó chạy:
```powershell
python scripts/deploy_sepolia.py --out deployments/sepolia.json
python scripts/benchmark_sepolia.py --input data/screening_records.json --deployment deployments/sepolia.json --out results/sepolia_benchmark_results.csv --summary-out results/sepolia_benchmark_summary.json
```

---

## 🚀 QUY TRÌNH LÀM VIỆC VỚI GIT (TEAM BẮT BUỘC ĐỌC)

**⚠️ QUY TẮC TỐI THƯỢNG: TUYỆT ĐỐI KHÔNG PUSH TRỰC TIẾP LÊN NHÁNH `main` ⚠️**  
Tất cả các tính năng, đoạn code mới phải được phát triển trên một nhánh (branch) riêng biệt và gộp vào `main` thông qua **Pull Request (PR)**. Không commit `.env`, private key, seed phrase, RPC API key hoặc các file CSV Elliptic thô dung lượng lớn.

### Bước 1: Kéo code mới nhất về máy (Pull)
Trước khi bắt đầu làm một task Jira mới, hãy đảm bảo bạn đang ở nhánh `main` và cập nhật code mới nhất từ GitHub về máy:
```bash
git checkout main
git pull origin main
```

### Bước 2: Tạo nhánh làm việc riêng (Branching)
Mỗi task trên Jira sẽ tương ứng với một nhánh riêng.  
**Quy tắc đặt tên nhánh:** `loại-công-việc/Mã-Jira-mô-tả-ngắn`.  
**Ví dụ:** `git checkout -b feature/BF-36-sepolia-benchmark`

### Bước 3: Code và Lưu thay đổi (Commit)
Sau khi hoàn thành công việc trong thư mục của mình, tiến hành lưu lại code.  
**Quy tắc bắt buộc:** Thông điệp commit phải luôn bắt đầu bằng mã Jira để hệ thống tự động cập nhật thẻ trên bảng Kanban.  
**Ví dụ:**
```bash
git add <file_cần_commit>
git commit -m "BF-36: Cập nhật tài liệu README tổng cho nhánh main"
```

### Bước 4: Đẩy nhánh lên GitHub (Push)
```bash
git push -u origin feature/BF-36-sepolia-benchmark
```

### Bước 5: Tạo Pull Request (PR) để nghiệm thu và Gộp code
1. Truy cập trang GitHub của dự án và bấm **Compare & pull request**.
2. Mô tả ngắn gọn các thay đổi trong PR và tag/assign người review (Dương hoặc thành viên kiểm tra chéo).
3. Sau khi được duyệt (**Approve**), nhấn **Merge pull request** để gộp code vào nhánh `main`.
