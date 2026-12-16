# BF-35 Automated Verification Report (174D Alignment & Locked ABI)

- **Date:** 2026-12-09
- **Owner:** Võ Hoàng Quý (Smart Contract Vyper & On-chain Integration)
- **Branch:** `feature/BF-35-aml-compliance-gatekeeper` (synced with `origin/main` `b1ab0ed`)
- **Contract:** [`contracts/AMLComplianceGatekeeper.vy`](../contracts/AMLComplianceGatekeeper.vy) (Vyper `0.4.3`, `eth-ape 0.8.52`)
- **Locked ABI:** [`abi/AMLComplianceGatekeeper.json`](../abi/AMLComplianceGatekeeper.json) (`source_sha256: 0x05231af7e0c4cb1642f29de898729af7816178e3d8cfebd17da771d7f3a507d6`)
- **Inputs Verified:**
  - [`data/calibration_config.json`](../data/calibration_config.json) (`BF-28`, `Hybrid-3D-174_RandomForest`, `feature_count = 174`)
  - [`data/bf33_screening_records.json`](../data/bf33_screening_records.json) (`BF-33`, `174` features, `6` clean test records + `5` tampered `T4-06` records)

---

## 1. Alignment Check: Contract Constants vs. `data/calibration_config.json` (174D)

| Parameter | `calibration_config.json["smart_contract"]` | `AMLComplianceGatekeeper.vy` | Status |
| :--- | :--- | :--- | :---: |
| `contract_file` | `contracts/AMLComplianceGatekeeper.vy` | `contracts/AMLComplianceGatekeeper.vy` | PASS |
| `T_warn` | `40` | `DEFAULT_WARN_THRESHOLD = 40` / `warning_threshold = 40` | PASS |
| `T_block` | `75` | `DEFAULT_BLOCK_THRESHOLD = 75` / `blocking_threshold = 75` | PASS |
| `mapping["0"]` | `"ALLOW"` | `DECISION_ALLOW = 0` (`score < 40`) | PASS |
| `mapping["1"]` | `"WARN"` | `DECISION_WARN = 1` (`40 <= score < 75`) | PASS |
| `mapping["2"]` | `"BLOCK"` | `DECISION_BLOCK = 2` (`score >= 75`) | PASS |
| `MAX_SCORE` | `100` | `MAX_SCORE = 100` | PASS |

### Canonical Report 4 ABI Terminology Mapping
| Conceptual Term (Task Prompt) | Canonical Report 4 Section 1.3 ABI (`AMLComplianceGatekeeper.vy`) |
| :--- | :--- |
| `recordRiskScore` | `submitAssessment(tx_id_hash: bytes32, feature_hash: bytes32, risk_score: uint8)` |
| `RiskEvaluated` event | `AssessmentRecorded(tx_id_hash*, operator*, risk_score, decision, feature_hash, timestamp)` |
| `onlyOwner` access control | `assert msg.sender == self.owner, "AML: only owner"` (`setThresholds`, `setOperator`, `transferOwnership`) |
| `onlyOracle` access control | `assert self.authorized_operators[msg.sender], "AML: unauthorized"` (`submitAssessment`) |

---

## 2. Automated Test Suite Results (100% Pass)

| Suite | Command | Result | Duration |
| :--- | :--- | :--- | :---: |
| **Vyper Compilation** | `.\.venv\Scripts\ape.exe compile --force` | **PASS** (`Vyper 0.4.3`, `AMLComplianceGatekeeper.vy` + `AMLGatekeeper.vy`) | — |
| **Sprint 1 Regression (`BF-10`)** | `.\.venv\Scripts\ape.exe test tests/test_gatekeeper.py` | **9 passed, 0 failed** | `2.74s` |
| **Anvil Full Suite (`T3`, `T4`, `H5`, `174D`, Bridge)** | `.\.venv\Scripts\pytest.exe tests/test_compliance_gatekeeper.py -v -s --hypothesis-show-statistics` | **34 passed, 0 failed, 0 warnings** | `28.86s` |
| **Bridge CLI on Real BF-33 174D JSON** | `.\.venv\Scripts\python.exe scripts/ape_bridge.py --screening-records data/bf33_screening_records.json` | **PASS** (`6` clean records recorded; `ALLOW`/`WARN`/`BLOCK` demo enforced; `5` tampered skipped) | `~10s` |

---

## 3. Detailed Coverage Breakdown (`T3`, `T4`, `174D`, `H5`)

### T3 — Functional Test Pairs (8/8 Passed on Anvil `1.9.0`)
- `T3-01`: `__init__(40, 75)` valid + emits `OperatorUpdated` & `ThresholdsUpdated`; invalid `(75, 40)` / `(0, 75)` reverts `"AML: invalid thresholds"` — **PASSED**
- `T3-02`: `submitAssessment()` records score, `feature_hash`, `decision`, increments `total_assessments`, emits `AssessmentRecorded`; duplicate reverts `"AML: already assessed"` — **PASSED**
- `T3-03`: `requestDemoTransaction()` ALLOW emits `DemoTransactionExecuted`; unassessed reverts `"AML: not assessed"` — **PASSED**
- `T3-04`: `requestDemoTransaction()` WARN emits 4-arg `DemoTransactionWarned(tx_id_hash, caller, risk_score, timestamp)`; BLOCK reverts `"AML: transaction blocked"` — **PASSED**
- `T3-05`: `setThresholds(30, 80)` owner succeeds + emits `ThresholdsUpdated`; non-owner reverts `"AML: only owner"` — **PASSED**
- `T3-06`: `setOperator(addr, True)` owner succeeds + emits `OperatorUpdated`; zero address reverts `"AML: zero address"` — **PASSED**
- `T3-07`: `transferOwnership(new_owner)` owner succeeds + emits `OwnershipTransferred`; non-owner reverts `"AML: only owner"` — **PASSED**
- `T3-08`: `getAssessment()` returns full `Assessment` struct; `previewDecision(75) == 2`; `previewDecision(105)` reverts `"AML: score > 100"` — **PASSED**

### T4 — Security, Integrity & Hypothesis Fuzzing (6/6 Passed on Anvil `1.9.0`)
- `T4-01` (Unauthorized operator): Deterministic + **200/200 Hypothesis fuzz examples** passed (`100%` revert `"AML: unauthorized"`, zero state mutation) — **PASSED**
- `T4-02` (Replay/duplicate overwrite): Reverts `"AML: already assessed"`, original `BLOCK` record intact — **PASSED**
- `T4-03` (Score boundaries & overflow): Exact boundaries `{0, 39, 40, 74, 75, 100}` + invalid `{101, 255}` + **200/200 Hypothesis `uint8` fuzz examples** passed — **PASSED**
- `T4-04` (Invalid thresholds): Invalid pairs `(0,75), (75,75), (80,40), (40,101)` + **200/200 Hypothesis pair fuzz examples** passed (`100%` revert `"AML: invalid thresholds"`) — **PASSED**
- `T4-05` (Fail-closed unassessed & operator revocation): Unassessed call reverts `"AML: not assessed"`; revoked operator immediately blocked with `"AML: unauthorized"` — **PASSED**
- `T4-06` (Off-chain feature tampering):
  - Self-contained fixture check: **5/5 (`100%`)** SHA-256 mismatch detected vs. on-chain `getAssessment().feature_hash` — **PASSED**
  - Real `data/bf33_screening_records.json` (174D):
    - **6/6 clean test records (`t = 35`)** submitted on Anvil: `54785412` (14, ALLOW), `69354384` (28, ALLOW), `30443779` (52, WARN), `67576672` (68, WARN), `87186547` (85, BLOCK), `68991711` (93, BLOCK) — all `txIdHash` verified against `eth_utils.keccak`, all `requestDemoTransaction` outcomes verified (`2 ALLOW`, `2 WARN`, `2 BLOCK` revert).
    - **5/5 tampered `T4-06` records** (`54785412_T406_1`..`87186547_T406_5`, `local_feat_1 += 1e-4`): verified `registered_onchain_featureHash == onchain getAssessment().feature_hash` and `recalculated_offchain_featureHash != registered_onchain_featureHash` (**5/5 integrity alerts triggered**) — **PASSED**

### H5 — Gas Profiling on Anvil `1.9.0` (Target: `mean <= 130,000 gas`)
| Operation | Measured Gas (Anvil `1.9.0`) | Target / Notes |
| :--- | :---: | :--- |
| `submitAssessment()` (10 cold calls — **mean**) | **`99,828.7`** | **PASS (`<= 130,000` H5 limit)** |
| `submitAssessment()` (calls #2..#10 steady mean) | `95,093.2` | Min `91,136` / Call #1 cold `latest_*` = `142,448` |
| `requestDemoTransaction(ALLOW)` | `25,824` | Read-only + `DemoTransactionExecuted` |
| `requestDemoTransaction(WARN)` | `26,128` | Read-only + 4-arg `DemoTransactionWarned` |
| `requestDemoTransaction(BLOCK revert)` | `24,190` | Reverts `"AML: transaction blocked"` |
| `setThresholds(35, 80)` | `35,994` | Owner only + `ThresholdsUpdated` |
| `setOperator(op, True)` | `47,865` | Owner only + `OperatorUpdated` |
