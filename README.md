# Explainable Hybrid GAT-ResNet Ensemble for AML Compliance

**Môn học:** IS355 - Blockchain Technology  
**Nhóm:** Snakes  
**Giảng viên hướng dẫn:** Lê Võ Đình Kha
## 📌 Giới thiệu đồ án
Dự án xây dựng hệ thống phát hiện giao dịch rửa tiền (AML - Anti-Money Laundering) trên mạng lưới Bitcoin (Elliptic Dataset, 203,769 nodes, 234,355 edges, 49 time steps), kết hợp thực thi tuân thủ on-chain trên Ethereum EVM:
- **Multi-Modal Hybrid AI & Robustness:** Kết hợp 166 đặc trưng gốc Elliptic, 5 đặc trưng tô-pô NetworkX và đặc trưng stacking 5-seed Out-of-Fold (OOF) từ GAT-ResNet đưa vào mô hình học máy dạng cây (Random Forest / XGBoost) hiệu chỉnh xác suất bằng Platt Scaling; kiểm thử đa seed, ablation và đánh giá độ bền hậu dark-market shutdown.
- **Dual-Level Explainable AI (XAI):** Tích hợp Integrated Gradients, GAT Attention Subgraph và TreeSHAP để giải thích trực quan nguyên nhân dự đoán cho từng giao dịch.
- **On-Chain AML Compliance Gatekeeper:** Lưu trữ bất biến điểm rủi ro (`0–100`) kèm mã băm `feature_hash` (SHA-256) và thực thi chính sách 3 mức (`ALLOW < 40`, `WARN 40–74`, `BLOCK >= 75`) thông qua Smart Contract Vyper (`AMLComplianceGatekeeper.vy`) trên Ape Framework, kiểm thử bảo mật/fuzzing trên Foundry Anvil và triển khai đo đạc thực tế trên Ethereum Sepolia Testnet.

## 👥 Thành viên nhóm
1. **Lâm Thị Thùy Dương** (Nhóm trưởng) - Core AI, OOF Calibration, GNN Baselines & Review PR
2. **Nguyễn Thái Thiện Ý** - Data Pipeline, NetworkX Topology & Baselines/Ablation
3. **Huỳnh Trần Ái Nữ** - Data Pipeline, Mapping, Data Audit & Post-Shutdown Robustness
4. **Đỗ Hoàng Bảo** - ML Environment, Multi-Seed XAI & TreeSHAP Waterfalls
5. **Trương Minh Hiếu** - Blockchain Infrastructure, Pytest v1 & Streamlit Dashboard
6. **Võ Hoàng Quý** - Smart Contract Vyper, On-chain Integration Bridge & Sepolia Benchmark

## 📁 Cấu trúc thư mục Monorepo
- `data/`: Lưu trữ file dữ liệu đã qua tiền xử lý. *(Lưu ý: Không push các file CSV thô dung lượng lớn lên đây)*.
- `notebooks/`: Các file Jupyter Notebook (.ipynb) để phân tích dữ liệu và chạy thực nghiệm đồ thị.
- `models/`: Chứa file trọng số mô hình đã huấn luyện (.pt, .pkl).
- `contracts/`: Mã nguồn Smart Contract (.vy) của nền tảng Ape Framework.
- `tests/`: Kịch bản kiểm thử (pytest) cho Smart Contract và On-chain logic.
- `dashboard/`: Mã nguồn giao diện ứng dụng (Streamlit).
- `scripts/`: Công cụ trích xuất embedding, attention và top-K đặc trưng bằng Integrated Gradients. Xem [hướng dẫn BF-25](scripts/BF-25.md).

## Google Drive:
https://drive.google.com/drive/u/0/folders/1aV42mozY_-CTx8g2Xo32qp7b3QjiAUSn 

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

## 🚀 QUY TRÌNH LÀM VIỆC VỚI GIT (TEAM BẮT BUỘC ĐỌC)

**⚠️ QUY TẮC TỐI THƯỢNG: TUYỆT ĐỐI KHÔNG PUSH TRỰC TIẾP LÊN NHÁNH `main` ⚠️**  
Tất cả các tính năng, đoạn code mới phải được phát triển trên một nhánh (branch) riêng biệt và gộp vào `main` thông qua **Pull Request (PR)**.

### Bước 1: Kéo code mới nhất về máy (Pull)
Trước khi bắt đầu làm một task Jira mới, hãy đảm bảo bạn đang ở nhánh `main` và cập nhật code mới nhất từ GitHub về máy:
```bash
git checkout main
git pull origin main
```

### Bước 2: Tạo nhánh làm việc riêng (Branching)
Mỗi task trên Jira sẽ tương ứng với một nhánh riêng.
**Quy tắc đặt tên nhánh:** loại-công-việc/Mã-Jira-mô-tả-ngắn.
**Ví dụ:** Ý đang làm task BF-4 tải dữ liệu thì: `git checkout -b feature/BF-4-load-data`

### Bước 3: Code và Lưu thay đổi (Commit)
Sau khi hoàn thành công việc trong thư mục của mình, tiến hành lưu lại code.
**Quy tắc bắt buộc:** Thông điệp commit phải luôn bắt đầu bằng mã Jira để hệ thống tự động cập nhật thẻ trên bảng Kanban.
**Ví dụ:**
```bash
git add .
git commit -m "BF-4: Hoàn thành load 3 file CSV bằng pandas"
```

### Bước 4: Đẩy nhánh lên GitHub (Push)
Đẩy nhánh cá nhân chứa code mới của bạn lên GitHub.
**Ví dụ:**
```bash
git push origin feature/BF-4-load-data
```
Nếu là lần push đầu tiên của nhánh này, Git có thể yêu cầu dùng lệnh:
```bash
git push --set-upstream origin feature/BF-4-load-data
```
### Bước 5: Tạo Pull Request (PR) để nghiệm thu và Gộp code
1. Truy cập vào trang GitHub của dự án.
2. GitHub sẽ tự động hiển thị thông báo màu xanh lá cây với nút "Compare & pull request" ở ngay đầu trang, hãy bấm vào đó.
3. Viết mô tả ngắn gọn về những gì bạn đã làm trong PR này.
4. Ở mục Reviewers (bên phải), hãy tag/assign Dương (hoặc người kiểm tra chéo) vào để review code.
5. Nhấn "Create pull request".
6. Sau khi code được kiểm tra và xác nhận không có lỗi (Approve), sẽ được Merge pull request để chính thức trộn code của bạn vào nhánh `main`.
