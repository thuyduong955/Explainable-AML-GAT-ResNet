# `abi/` — Locked Smart Contract ABI Artifacts

Thư mục này lưu file ABI đã khóa phiên bản của Smart Contract Vyper để **Dashboard (`Streamlit` + `Web3.py`)**, **script benchmark Sepolia (`BF-36`)** và các thành viên khác có thể tương tác trực tiếp với contract đã deploy **mà không cần cài đặt Ape Framework hay biên dịch lại Vyper**.

> **Lưu ý kiến trúc:** Thư mục `abi/` được đặt tách biệt bên ngoài `contracts/` một cách có chủ đích để `ape compile` không nhầm lẫn file JSON này là contract interface và ghi đè `deploymentBytecode` trong `.build/__local__.json`.

## Danh sách file

- [`AMLComplianceGatekeeper.json`](./AMLComplianceGatekeeper.json):
  - **Contract:** `AMLComplianceGatekeeper` (nguồn: [`contracts/AMLComplianceGatekeeper.vy`](../contracts/AMLComplianceGatekeeper.vy))
  - **Trình biên dịch:** `vyper 0.4.3`
  - **Phiên bản khóa:** `v2-bf35-174d` (khớp `data/calibration_config.json["smart_contract"]`: `T_warn = 40`, `T_block = 75`, `0 = ALLOW`, `1 = WARN`, `2 = BLOCK`)
  - **`source_sha256`:** `0x05231af7e0c4cb1642f29de898729af7816178e3d8cfebd17da771d7f3a507d6`
  - **Nội dung `abi`:** 1 constructor (`__init__`), 21 hàm (5 write, 2 view, 8 state getters, 6 constant getters) và 6 events chuẩn.

## Cách sử dụng với `Web3.py` (Dashboard / Integration)

```python
import json
from pathlib import Path
from web3 import Web3

artifact = json.loads(Path("abi/AMLComplianceGatekeeper.json").read_text(encoding="utf-8"))
w3 = Web3(Web3.HTTPProvider("<SEPOLIA_OR_ANVIL_RPC_URL>"))
contract = w3.eth.contract(address=Web3.to_checksum_address("<CONTRACT_ADDRESS>"), abi=artifact["abi"])

# Đọc trạng thái compliance của một giao dịch đã được ghi on-chain
tx_id_hash = Web3.keccak(text="54785412")
risk_score, decision, feature_hash, timestamp, exists = contract.functions.getAssessment(tx_id_hash).call()
print(f"exists={exists}, score={risk_score}, decision={decision}, feature_hash=0x{feature_hash.hex()}")
```

## Kiểm tra tính toàn vẹn (`source_sha256`)

Tính khớp giữa mã nguồn `contracts/AMLComplianceGatekeeper.vy`, ABI đã khóa `abi/AMLComplianceGatekeeper.json`, và ngưỡng trong `data/calibration_config.json` được kiểm tra tự động khi chạy:

```powershell
pytest tests/test_compliance_gatekeeper.py -k "calibration_config or locked_abi" -v
```
