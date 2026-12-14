# BF-31 · Truy xuất nguồn từ GAT-ResNet sang Hybrid-3D-174

Bản bổ sung nạp đúng năm checkpoint đã bàn giao, kiểm tra SHA-256 và tái lập đường suy luận BF-23 từ ba CSV gốc. Script đối chiếu cạnh test với `elliptic_edgelist_indexed.csv`. Giữ tiền xử lý cũ cho các checkpoint cũ. Ma trận đặc trưng đã scale của Stage 2 được đọc từ `elliptic_hybrid_calibrated.pt`.

```powershell
python -m scripts.export_bf31_provenance --data data/raw --bf31 outputs/bf25 `
  --mapping data/txid_to_idx.json --indexed-edges data/elliptic_edgelist_indexed.csv `
  --hybrid data/elliptic_hybrid_calibrated.pt --stacking data/elliptic_gat_oof_stacking.pt `
  --device cuda --output outputs/bf25/bf31-extended
```

Kết quả bổ sung được xuất riêng với bộ CSV/JSON BF-31 đã bàn giao. Các file NPZ dùng được với `allow_pickle=False`.

- `stage_provenance.npz` gồm mã giao dịch, node index, time step, nhãn, logits và xác suất hai lớp `[licit, illicit]`, hidden vector 100 chiều, ba tín hiệu GAT thô và hai ma trận stacking có cùng thứ tự cột.
- `attention_weights.npz` lưu edge index và hệ số theo từng head cho từng lớp. Edge index trỏ vào mảng `tx_id` cùng file. Self-loop được giữ theo đầu ra GAT.
- `integrated_gradients.npz` lưu attribution có dấu của node đích và tổng attribution có dấu/cộng độ lớn trong lân cận ba hop, cả 165 cột. Dùng baseline 0 và logit illicit như BF-31. Mặc định tính mọi node test. `--scope labeled` chỉ tính node test có nhãn. `--scope cases` dùng các ca BF-31 đã lưu để kiểm tra nhanh.
- `stage_provenance.json` ghi hash checkpoint, phạm vi IG và độ lệch theo cột với bộ BF-28. Thư mục `checkpoints/` lưu năm state dict và năm bản ghi. Seed 0 lấy provenance từ checkpoint gốc và notebook BF-23.

`bf31_test_stacking` là percentile xác suất, z-score logit margin và percentile entropy của **chính checkpoint BF-31**, chuẩn hóa theo time step. `bf28_stage2_stacking` là ba cột **thực sự có trong ma trận Hybrid-3D-174**, đối chiếu với artifact OOF Stage 2. BF-28 lấy trung bình tín hiệu từ các lượt OOF trước khi căn chỉnh. So sánh hai ma trận để đo sai khác, không dùng nhận dạng seed làm bằng chứng hai pipeline đã dùng cùng trọng số. Các giá trị BF-31 trong cửa sổ 35–49 là kết quả suy luận test.
