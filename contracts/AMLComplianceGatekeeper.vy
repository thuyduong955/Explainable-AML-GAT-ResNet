# pragma version ^0.4.0
"""
@title AML Compliance Gatekeeper
@notice On-chain compliance contract storing immutable AML risk assessments
        (tx_id_hash, feature_hash, risk_score, decision) and enforcing
        ALLOW / WARN / BLOCK rules for demo transaction requests.
@dev Uses manual H5 bit-packing (PackedAssessment) to pack
     (risk_score, decision, exists, timestamp) into a single uint256 slot
     while preserving the exact external Assessment ABI on getAssessment().
"""

# ==============================================================================
# CONSTANTS
# ==============================================================================
MAX_SCORE: public(constant(uint8)) = 100

DEFAULT_WARN_THRESHOLD: public(constant(uint8)) = 40
DEFAULT_BLOCK_THRESHOLD: public(constant(uint8)) = 75

DECISION_ALLOW: public(constant(uint8)) = 0
DECISION_WARN: public(constant(uint8)) = 1
DECISION_BLOCK: public(constant(uint8)) = 2

# Typed decimal masks for Vyper 0.4.3 bitwise operations (H5 bit-packing)
MASK_8: constant(uint256) = 255
MASK_64: constant(uint256) = 18446744073709551615


# ==============================================================================
# STRUCTS & EVENTS
# ==============================================================================
struct Assessment:
    risk_score: uint8
    decision: uint8
    feature_hash: bytes32
    timestamp: uint256
    exists: bool


struct PackedAssessment:
    packed_meta: uint256   # [0..7]=risk_score | [8..15]=decision | [16]=exists | [17..80]=timestamp
    feature_hash: bytes32  # Full 32-byte SHA-256 digest of 174-feature hybrid vector


event AssessmentRecorded:
    tx_id_hash: indexed(bytes32)
    operator: indexed(address)
    risk_score: uint8
    decision: uint8
    feature_hash: bytes32
    timestamp: uint256


event DemoTransactionExecuted:
    tx_id_hash: indexed(bytes32)
    caller: indexed(address)
    timestamp: uint256


event DemoTransactionWarned:
    tx_id_hash: indexed(bytes32)
    caller: indexed(address)
    risk_score: uint8
    timestamp: uint256


event ThresholdsUpdated:
    old_warn: uint8
    old_block: uint8
    new_warn: uint8
    new_block: uint8
    caller: indexed(address)


event OperatorUpdated:
    operator: indexed(address)
    status: bool
    caller: indexed(address)


event OwnershipTransferred:
    previous_owner: indexed(address)
    new_owner: indexed(address)


# ==============================================================================
# STATE VARIABLES
# ==============================================================================
owner: public(address)
authorized_operators: public(HashMap[address, bool])
warning_threshold: public(uint8)
blocking_threshold: public(uint8)

# Internal packed storage; external callers read via getAssessment(tx_id_hash) -> Assessment
packed_assessments: HashMap[bytes32, PackedAssessment]

latest_tx_id_hash: public(bytes32)
latest_risk_score: public(uint8)
latest_decision: public(uint8)
total_assessments: public(uint256)


# ==============================================================================
# CONSTRUCTOR
# ==============================================================================
@deploy
def __init__(t_warn: uint8, t_block: uint8):
    assert t_warn > 0 and t_warn < t_block and t_block <= MAX_SCORE, "AML: invalid thresholds"
    self.owner = msg.sender
    self.authorized_operators[msg.sender] = True
    self.warning_threshold = t_warn
    self.blocking_threshold = t_block

    log OperatorUpdated(operator=msg.sender, status=True, caller=msg.sender)
    log ThresholdsUpdated(
        old_warn=0,
        old_block=0,
        new_warn=t_warn,
        new_block=t_block,
        caller=msg.sender,
    )


# ==============================================================================
# INTERNAL HELPERS
# ==============================================================================
@internal
@view
def _classify_decision(risk_score: uint8) -> uint8:
    if risk_score < self.warning_threshold:
        return DECISION_ALLOW
    elif risk_score < self.blocking_threshold:
        return DECISION_WARN
    else:
        return DECISION_BLOCK


# ==============================================================================
# EXTERNAL WRITE FUNCTIONS
# ==============================================================================
@external
def submitAssessment(tx_id_hash: bytes32, feature_hash: bytes32, risk_score: uint8):
    """
    @notice Submit an immutable AML risk assessment for a transaction hash.
    @param tx_id_hash Keccak-256 hash of the transaction identifier.
    @param feature_hash SHA-256 hash of the 174-feature hybrid vector.
    @param risk_score Calibrated AML risk score in range 0..100.
    """
    assert self.authorized_operators[msg.sender], "AML: unauthorized"
    assert tx_id_hash != empty(bytes32), "AML: empty id"
    assert feature_hash != empty(bytes32), "AML: empty hash"
    assert risk_score <= MAX_SCORE, "AML: score > 100"

    existing_meta: uint256 = self.packed_assessments[tx_id_hash].packed_meta
    assert ((existing_meta >> 16) & 1) == 0, "AML: already assessed"

    decision: uint8 = self._classify_decision(risk_score)
    packed_meta: uint256 = (
        convert(risk_score, uint256)
        | (convert(decision, uint256) << 8)
        | (convert(1, uint256) << 16)
        | ((block.timestamp & MASK_64) << 17)
    )
    self.packed_assessments[tx_id_hash] = PackedAssessment(
        packed_meta=packed_meta,
        feature_hash=feature_hash,
    )

    self.latest_tx_id_hash = tx_id_hash
    self.latest_risk_score = risk_score
    self.latest_decision = decision
    self.total_assessments += 1

    log AssessmentRecorded(
        tx_id_hash=tx_id_hash,
        operator=msg.sender,
        risk_score=risk_score,
        decision=decision,
        feature_hash=feature_hash,
        timestamp=block.timestamp,
    )


@external
def requestDemoTransaction(tx_id_hash: bytes32) -> bool:
    """
    @notice Enforce on-chain ALLOW / WARN / BLOCK compliance rule for a demo transaction.
    @param tx_id_hash Keccak-256 hash of the assessed transaction identifier.
    @return True for ALLOW and WARN tiers; reverts for UNASSESSED or BLOCK.
    """
    meta: uint256 = self.packed_assessments[tx_id_hash].packed_meta
    exists: bool = ((meta >> 16) & 1) == 1
    assert exists, "AML: not assessed"

    decision: uint8 = convert((meta >> 8) & MASK_8, uint8)
    if decision == DECISION_BLOCK:
        raise "AML: transaction blocked"

    if decision == DECISION_ALLOW:
        log DemoTransactionExecuted(
            tx_id_hash=tx_id_hash,
            caller=msg.sender,
            timestamp=block.timestamp,
        )
    else:
        risk_score: uint8 = convert(meta & MASK_8, uint8)
        log DemoTransactionWarned(
            tx_id_hash=tx_id_hash,
            caller=msg.sender,
            risk_score=risk_score,
            timestamp=block.timestamp,
        )

    return True


@external
def setThresholds(new_warn: uint8, new_block: uint8):
    """
    @notice Update warning and blocking thresholds (owner only).
    """
    assert msg.sender == self.owner, "AML: only owner"
    assert new_warn > 0 and new_warn < new_block and new_block <= MAX_SCORE, "AML: invalid thresholds"

    old_warn: uint8 = self.warning_threshold
    old_block: uint8 = self.blocking_threshold
    self.warning_threshold = new_warn
    self.blocking_threshold = new_block

    log ThresholdsUpdated(
        old_warn=old_warn,
        old_block=old_block,
        new_warn=new_warn,
        new_block=new_block,
        caller=msg.sender,
    )


@external
def setOperator(operator: address, status: bool):
    """
    @notice Grant or revoke operator submission privileges (owner only).
    """
    assert msg.sender == self.owner, "AML: only owner"
    assert operator != empty(address), "AML: zero address"

    self.authorized_operators[operator] = status
    log OperatorUpdated(operator=operator, status=status, caller=msg.sender)


@external
def transferOwnership(new_owner: address):
    """
    @notice Transfer contract ownership to a new address (owner only).
    """
    assert msg.sender == self.owner, "AML: only owner"
    assert new_owner != empty(address), "AML: zero address"

    previous_owner: address = self.owner
    self.owner = new_owner
    log OwnershipTransferred(previous_owner=previous_owner, new_owner=new_owner)


# ==============================================================================
# EXTERNAL VIEW FUNCTIONS
# ==============================================================================
@external
@view
def getAssessment(tx_id_hash: bytes32) -> Assessment:
    """
    @notice Retrieve the stored compliance assessment for tx_id_hash.
    """
    rec: PackedAssessment = self.packed_assessments[tx_id_hash]
    meta: uint256 = rec.packed_meta
    return Assessment(
        risk_score=convert(meta & MASK_8, uint8),
        decision=convert((meta >> 8) & MASK_8, uint8),
        feature_hash=rec.feature_hash,
        timestamp=(meta >> 17) & MASK_64,
        exists=((meta >> 16) & 1) == 1,
    )


@external
@view
def previewDecision(risk_score: uint8) -> uint8:
    """
    @notice Preview decision tier (0=ALLOW, 1=WARN, 2=BLOCK) under current thresholds.
    """
    assert risk_score <= MAX_SCORE, "AML: score > 100"
    return self._classify_decision(risk_score)
