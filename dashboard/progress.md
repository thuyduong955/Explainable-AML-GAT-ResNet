# BF-27 · Trực quan hóa dự đoán AML

Trong demo hai phần, BF-27 đọc kết quả đã xuất để trình bày dự đoán và giải thích. Bước gửi assessment và yêu cầu giao dịch trên mạng kiểm thử chạy riêng theo [BF-35](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/pull/31). Dùng cùng `txId` và cùng điểm rủi ro khi trình bày hai bước như một luồng liên tục.

## Chạy Streamlit

Từ thư mục gốc repo, dùng môi trường Python đã có hoặc tạo mới bằng `python -m venv dashboard/.venv`. Ví dụ với môi trường riêng của dashboard trên PowerShell:

```powershell
.\dashboard\.venv\Scripts\Activate.ps1
python -m pip install -r dashboard/requirements.txt
python -m streamlit run dashboard/app.py
```

Giữ nguồn mặc định **BF-25 seed 0**, chọn `txId 880701` hoặc `12661090`, rồi bấm **Xem kết quả**. Dashboard đọc lô kết quả đã xuất trong [`bf25_seed0.json`](bf25_seed0.json) và hiển thị dự đoán, top-10 Integrated Gradients, đồ thị attention và chỉ số topo. Chọn nguồn **Dữ liệu mô phỏng** để dùng [`demo_cases.json`](demo_cases.json) với ba mức điểm `12`, `55` và `91`.

Để chạy riêng Streamlit, chỉ cần các gói trong `dashboard/requirements.txt` và một bộ dữ liệu JSON đọc được. Môi trường `contracts/.venv` cũng dùng được nếu đã cài các gói đó.

## Nguồn dữ liệu BF-25 seed 0

- `predictions.csv`, `nodes.csv`, `explanations.json`, `attention.csv` và `run.json` đến từ [cùng một lượt BF-25 trên Drive](https://drive.google.com/drive/folders/1H4cgP9Dqp4xomQGnuj9gSRC7GGi_m5AH). Hai giao dịch đã đối chiếu theo `tx_id` và checkpoint `115e5bed…`. Nhãn `Illicit` của hai case tương ứng với xác suất `1.0` và ngưỡng gắn cờ `0.90` trong `run.json`.
- Biểu đồ dùng `signed_attribution` từ [đầu ra BF-25](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/blob/main/scripts/BF-25.md), với `fN` là cột CSV gốc có chỉ số `N`. Đồ thị lấy các cạnh layer 3, head 0 chạm node được chọn, bỏ self-loop. Chiều mũi tên là chiều truyền thông tin của GAT. Node và cạnh được ánh xạ qua [`txid_to_idx.json`](https://drive.google.com/file/d/1sAsReEEtA3tts6_YjM6E0vtFv1PB7mJK/view).
- Chỉ số topo là các giá trị gốc trong [`elliptic_topo_features.csv`](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/blob/main/data/elliptic_topo_features.csv) trên `main`, ghép bằng `node_idx`.

## Chạy với bộ kết quả khác

BF-23 và BF-25 có thể xuất kết quả trước buổi demo rồi ghép theo `tx_id` và phiên bản mô hình. Dashboard nhận một JSON có cùng cấu trúc với `bf25_seed0.json`:

- `schema_version`: `1`. `source`: `model_export` cho kết quả thật, `fixture` cho dữ liệu mô phỏng. `model_version`: phiên bản chung của lô dự đoán và giải thích.
- Mỗi phần tử trong `cases` có `tx_id` là Elliptic `txId` gốc, `node_idx` là index trong graph, `predicted_label` là `Licit` hoặc `Illicit` và `prob_illicit` trong `[0, 1]`. Có thể thêm `time_step` và `topology` dưới dạng object tên chỉ số → giá trị.
- Nếu lượt chạy đã xuất điểm rủi ro riêng, thêm `risk_score` là số nguyên từ `0` đến `100`. Dashboard hiển thị trực tiếp điểm này, kể cả `0`. Với bộ dữ liệu chỉ có xác suất, dashboard hiển thị `round(prob_illicit * 100)`.
- `explanation` chứa `method`, `top_features` gồm các cặp `name` và `value`, và `attention_edges` tùy chọn gồm `source_node_idx`, `target_node_idx` và `weight`. Dùng `attention_scope` để ghi rõ layer, head và cách lọc cạnh. Có thể bỏ `explanation` nếu chưa có dữ liệu XAI.

Dùng `txid_to_idx.json` hoặc `tx_ids` trong dữ liệu tiền xử lý để ghép ID. `elliptic_features_scaled.csv` chỉ có 166 cột đặc trưng. Sau khi xuất file, chạy:

```powershell
$env:BF27_DEMO_PATH = 'D:\path\to\demo_export.json'
python -m streamlit run dashboard/app.py
```

## Kiểm thử

```powershell
python -m pip install pytest
python -m pytest dashboard/tests
```

AppTest kiểm tra lựa chọn giao dịch, dữ liệu BF-25, biểu đồ, đồ thị, điểm đã xuất và phản hồi khi JSON sai định dạng. Bộ kiểm thử contract chạy riêng.
