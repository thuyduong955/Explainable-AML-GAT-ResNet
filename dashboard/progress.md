# BF-27 · AML Gatekeeper Dashboard

Chạy từ thư mục gốc repository. Nếu đã tạo `contracts/.venv` cho BF-8 trên Windows, có thể dùng cùng môi trường để chạy dashboard và Ape:

```powershell
.\contracts\.venv\Scripts\Activate.ps1
python -m pip install -r dashboard/requirements.txt
python -m streamlit run dashboard/app.py
```

Giữ nguồn mặc định **BF-25 seed 0**, chọn `txId 880701` hoặc `12661090`, rồi bấm **Xem kết quả**. Dashboard đọc lô kết quả đã xuất trong [`bf25_seed0.json`](bf25_seed0.json) và hiển thị dự đoán, top-10 Integrated Gradients, đồ thị attention và chỉ số topo. Chọn nguồn **Dữ liệu mô phỏng** để dùng [`demo_cases.json`](demo_cases.json) với ba mức điểm `12`, `55` và `91`.

### Ghi lên local chain

Chạy từ nhánh BF-27 sau khi đã tích hợp bản `main` có [cầu nối BF-26](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/blob/main/scripts/README.md) và cài Ape/Vyper. Từ thư mục gốc, `Test-Path scripts/ape_bridge.py` cần trả về `True`.

Bấm **Ghi lên blockchain** sau khi chọn giao dịch và bấm **Xem kết quả**. App dùng tài khoản test Ape trên `ethereum:local:test` và triển khai `AMLGatekeeper` ở lần gửi đầu tiên của phiên. Trạng thái chain mất khi tiến trình Streamlit dừng. Sau khi xác minh event và assessment, app hiển thị quyết định, điểm, chain ID, block, thời điểm block theo UTC, hash và địa chỉ contract. Hai case BF-25 dự kiến trả về `BLOCK` với điểm `100`. Dùng nguồn mô phỏng để kiểm tra cả `ALLOW`, `WARN` và `BLOCK`.

## Nguồn dữ liệu BF-25 seed 0

- `predictions.csv`, `nodes.csv`, `explanations.json`, `attention.csv` và `run.json` đến từ [cùng một lượt BF-25 trên Drive](https://drive.google.com/drive/folders/1H4cgP9Dqp4xomQGnuj9gSRC7GGi_m5AH). Hai giao dịch đã đối chiếu theo `tx_id` và checkpoint `115e5bed…`. Nhãn `Illicit` của hai case tương ứng với xác suất `1.0` và ngưỡng gắn cờ `0.90` trong `run.json`.
- Biểu đồ dùng `signed_attribution` từ [đầu ra BF-25](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/blob/main/scripts/BF-25.md), với `fN` là cột CSV gốc có chỉ số `N`. Đồ thị lấy các cạnh layer 3, head 0 chạm node được chọn, bỏ self-loop. Chiều mũi tên là chiều truyền thông tin của GAT. Node và cạnh được ánh xạ qua [`txid_to_idx.json`](https://drive.google.com/file/d/1sAsReEEtA3tts6_YjM6E0vtFv1PB7mJK/view).
- Chỉ số topo là các giá trị gốc trong [`elliptic_topo_features.csv`](https://github.com/thuyduong955/Explainable-AML-GAT-ResNet/blob/main/data/elliptic_topo_features.csv) trên `main`, ghép bằng `node_idx`.

## Chạy với bộ kết quả khác

BF-23 và BF-25 có thể xuất kết quả trước buổi demo rồi ghép theo `tx_id` và phiên bản mô hình. Dashboard nhận một JSON có cùng cấu trúc với `bf25_seed0.json`:

- `schema_version`: `1`. `source`: `model_export` cho kết quả thật, `fixture` cho dữ liệu mô phỏng. `model_version`: phiên bản chung của lô dự đoán và giải thích.
- Mỗi phần tử trong `cases` có `tx_id` là Elliptic `txId` gốc, `node_idx` là index trong graph, `predicted_label` là `Licit` hoặc `Illicit` và `prob_illicit` trong `[0, 1]`. Có thể thêm `time_step` và `topology` dưới dạng object tên chỉ số → giá trị. Điểm lưu on-chain là `round(prob_illicit * 100)`.
- `explanation` chứa `method`, `top_features` gồm các cặp `name` và `value`, và `attention_edges` tùy chọn gồm `source_node_idx`, `target_node_idx` và `weight`. Dùng `attention_scope` để ghi rõ layer, head và cách lọc cạnh. Có thể bỏ `explanation` nếu chưa có dữ liệu XAI.

Dùng `txid_to_idx.json` hoặc `tx_ids` trong dữ liệu tiền xử lý để ghép ID. `elliptic_features_scaled.csv` chỉ có 166 cột đặc trưng. Sau khi xuất file, chạy:

```powershell
$env:BF27_DEMO_PATH = 'D:\path\to\demo_export.json'
python -m streamlit run dashboard/app.py
```

## Kiểm thử

```powershell
ape test tests/test_gatekeeper.py
python -m pytest dashboard/tests
```

BF-10 kiểm tra contract. AppTest kiểm tra dữ liệu BF-25, bộ mô phỏng, giao diện và lỗi gửi giao dịch. Khi có BF-26 và Ape/Vyper, test tích hợp gửi cả ba mức từ fixture và case thật `880701`, rồi đối chiếu event, assessment và thời điểm block.

## Các phần còn thiếu để hoàn thiện BF-27

Đối chiếu với [README của dashboard](README.md), nguồn yêu cầu của task. Trạng thái trong bảng phản ánh nhánh BF-27 hiện tại.

| Hạng mục | Trạng thái hiện tại | Phụ thuộc / việc cần làm | Tiêu chí hoàn thành |
|---|---|---|---|
| 1. Dự đoán AI và cách chạy mô hình | Dashboard mặc định đọc đầu ra batch thật của GAT-ResNet seed 0 cho hai giao dịch. | **BF-23.** Nếu phạm vi demo yêu cầu nạp model/preprocessor trong app, cần bổ sung chế độ suy luận trực tiếp. | Hiển thị prediction thật và truy về phiên bản checkpoint, notebook và schema của lượt chạy. |
| 2. XAI thật cho từng giao dịch | Biểu đồ top-K dùng Integrated Gradients từ BF-25 và khớp `txId` với dự đoán. | Xuất thêm case điểm thấp và trung bình nếu demo yêu cầu cả ba mức với XAI thật. | Biểu đồ theo đúng giao dịch và ghi rõ phương pháp giải thích. |
| 3. Đồ thị attention và chỉ số topo | Cả hai case BF-25 có đồ thị con, bảng cạnh và topo. | Với lô khác, xuất cạnh và ghép topo qua mapping tương ứng. | Hiển thị đúng node, cạnh và chỉ số của giao dịch được chọn. |
| 4. Nối cầu Ape và chốt mạng demo | BF-26 có trên GitHub `main`. Dashboard dùng `ethereum:local:test` và API `AMLGatekeeper` của BF-26. | Tích hợp `main` vào nhánh demo. Chốt contract và mạng theo yêu cầu demo trước khi triển khai cấu hình RPC hoặc chuyển sang BF-35. | Từ dashboard, event và assessment trên mạng demo khớp `tx_id`, điểm nguyên và quyết định. |
| 5. Thời điểm và metadata giao dịch | Hiển thị model version, tên mạng, chain ID, block, thời điểm block UTC, hash và trạng thái. | Khi đổi mạng demo, xác minh thông tin hiển thị với provider thực tế. | Người xem xác định được thời điểm ghi nhận, mạng, phiên bản mô hình và trạng thái xác nhận. |
| 6. Lỗi dữ liệu và lỗi blockchain trong cấu hình demo | Test UI đã kiểm tra artifact sai, lỗi gửi mô phỏng và kết quả chưa xác minh. | Kiểm tra trường hợp thiếu artifact hoặc sai phiên bản/schema ở bước nạp hay xuất batch. Diễn tập lỗi kết nối, lỗi ký/gửi và xác minh trên cấu hình mạng demo. | UI báo đúng nguyên nhân có thể xác định. Trạng thái xác nhận chỉ xuất hiện khi đã xác minh giao dịch. |
| 7. Kiểm thử tích hợp và bằng chứng demo | Có test cho fixture và `txId 880701` qua BF-26 local chain. | Chạy lại trên nhánh và mạng được chọn để demo. Lưu kết quả test, ảnh giao diện và hash của lượt demo. | Cùng một `txId` đi qua giao diện, prediction, XAI và contract. Điểm và quyết định khớp với event và assessment đọc lại. |
